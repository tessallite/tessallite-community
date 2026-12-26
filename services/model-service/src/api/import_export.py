"""Per-model export + cross-tenant import (Phase 6).

Routes:

  GET    /projects/{p}/models/{m}/snapshot-export           — download bundle
  POST   /projects/{p}/models/snapshot-import               — create from bundle

The export bundle is the live snapshot wrapped in a small envelope so the
import side can recognise the format and refuse strangers. Connections
never travel; the importer asks the caller for a connection_mapping
keyed by the *exporter's* connection ids.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.task_admission import TaskAdmission
from shared.aggregate_rebuild_trigger import trigger_model_refresh
from shared.audit.logger import audit_required
from shared.auth import authority_fence
from shared.auth.identity import user_identity_matches
from shared.auth.project_access import verified_group_binding
from shared.db.models import (
    Model,
    ModelVersion,
    ProjectConnection,
    UserAccessBinding,
)
from shared.db.session import get_system_db, get_tenant_db
from shared.importers.import_warnings import ImportWarningResponse
from shared.model_snapshot import (
    SNAPSHOT_SCHEMA_VERSION,
    SnapshotSchemaError,
    SnapshotVersionError,
    consistent_read_session,
    snapshot_model,
)
from shared.model_snapshot.project_rehydrator import aggregate_not_imported_warnings
from shared.model_snapshot.rehydrator import (
    ModelImportError,
    append_authentic_import_version,
    import_model_snapshot,
)
from src.api._security_epoch import bump_security_epoch
from src.api._model_lock import acquire_model_definition_lock
from src.api.calendar import check_calendar_keys_ahead
from src.api.personas import seed_technical_persona
from src.api.versions import (
    finish_model_publication,
    join_types_would_be_inferred,
    prepare_model_publication,
    stage_model_publication,
)
from src.auth.middleware import (
    CurrentUser,
    forbid_embed_user,
    is_human_tenant_admin_or_system_admin,
)
from src.licensing_guard import enforce_import_model_cap
from src.auth.rbac import caller_has_role, require_role
from src.auth.model_access import ensure_model_access as _ensure_model_access

router = APIRouter(tags=["import-export"])

EXPORT_FORMAT = "tessallite-model/v1"

# Bug-6264 (import sibling): certification is admin-only governance, conferred
# only via the certify/deprecate endpoints. The snapshot-import bundle is
# caller-supplied, unsigned JSON. A non-admin import carrying non-draft
# certification is refused before rehydration, preserving the submitted values
# rather than changing their meaning. Admin importers may restore an
# admin-conferred status (they already hold certify authority).


# One task per tenant/model hint. Each replica starts empty. Pending aggregates
# survive restart and the scheduled refresh sweep also handles overflow.
# BACKGROUND_TASK_MAX_ENTRIES includes reservations and running tasks.
_import_rebuild_tasks: set[asyncio.Task] = set()
_task_admission = TaskAdmission(_import_rebuild_tasks)


# ---------------------------------------------------------------------------
# Authorization (binding-only — F-021-04 hard cutover, decision #9)
# ---------------------------------------------------------------------------
# There is NO zero-binding bootstrap-admin grant: a project with no binding
# for the caller denies. Human tenant/system admins still bypass.



async def _ensure_project_access(
    project_id: UUID, current_user: CurrentUser, tenant_db: AsyncSession
) -> None:
    if is_human_tenant_admin_or_system_admin(current_user):
        return
    user_identity = current_user.email or current_user.user_id
    rows = await tenant_db.execute(
        select(UserAccessBinding).where(
            user_identity_matches(UserAccessBinding.user_identity, user_identity),
            verified_group_binding(current_user),
            UserAccessBinding.project_id == project_id,
        )
    )
    if rows.scalars().first() is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No access binding for this project",
        )


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class ExportBundle(BaseModel):
    schema_version: int
    export_format: str
    exported_at: datetime
    exported_from: dict[str, str]
    model_display_name: str
    model_slug: str
    snapshot: dict[str, Any]


class ConnectionStub(BaseModel):
    """A connection referenced by the export bundle's data sources/targets."""
    id: UUID
    role: str  # "source" | "target"
    display_name: Optional[str] = None
    connection_type: Optional[str] = None


class ExportPreviewResponse(BaseModel):
    bundle: ExportBundle
    connections_required: list[ConnectionStub]
    definition_hash: str


class ImportRequest(BaseModel):
    bundle: ExportBundle
    target_project_id: UUID
    target_slug: Optional[str] = Field(default=None, max_length=64)
    target_display_name: Optional[str] = Field(default=None, max_length=255)
    connection_mapping: dict[str, str] = Field(default_factory=dict)
    # Authoritative original connection records from the export file. The
    # server validates connector compatibility against these, not the snapshot's
    # redundant source_type copy.
    connections_required: list[ConnectionStub] = Field(default_factory=list)
    deploy_immediately: bool = False
    hosted_modely_id: UUID | None = None
    fixture_only: bool = False
    backup_definition_hash: str | None = None


class ImportResponse(BaseModel):
    model_id: UUID
    slug: str
    display_name: str
    deployed_version_id: Optional[UUID] = None
    fixture: dict[str, Any] | None = None
    # Aggregates of the bundle that were not created because they do not fit
    # the imported model, each with the reason.
    warnings: list[ImportWarningResponse] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

@router.get(
    "/projects/{project_id}/models/{model_id}/snapshot-export",
    response_model=ExportPreviewResponse,
    # Bug-7300 (F-020-03): a model snapshot bundle discloses the full
    # governance/security configuration — row_security_rules (predicate
    # expressions, claim names, mapping-table wiring), data_tags / CLS
    # column classification, and personas with default_filters (data-scoping
    # values) — plus every measure formula. This is model-authoring output,
    # not a viewer read: gate it at ``modeler`` to match the sibling
    # single-model export surface (LookML export, lookml_export.py). A viewer
    # (the lowest bound role) must not be able to download the exact
    # row-security predicates and sensitive-column classification that scope
    # their own access. Model-DEFINITION export stays at modeler+ (user decision
    # 2026-08-19: only the credential-bearing PROJECT export is admin-gated).
    # The in-handler _ensure_model_access adds binding-existence defence in
    # depth (both are bootstrap-free, F-021-04).
    dependencies=[require_role("modeler")],
)
async def export_model(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ExportPreviewResponse:
    bundle: Optional[ExportBundle] = None
    connections: list[ConnectionStub] = []
    # Bug-8380: the snapshot, connection stubs, and response
    # model metadata form one export bundle and must share one observation point.
    async with consistent_read_session(current_user.tenant_id) as tenant_db:
        model = await _ensure_model_access(project_id, model_id, current_user, tenant_db)
        # The bundle is the draft. It carries no deploy pointer, so no reader
        # can take the draft for the deployed version.
        snap = await snapshot_model(model_id, tenant_db, include_aggregates=True)
        # Resolve connection display info for every source/target so the
        # importer UI can show "this bundle wants a Postgres connection
        # called 'analytics'; pick a local one" without inventing names.
        conn_ids: dict[str, str] = {}  # id -> role
        for t in snap.get("data_targets", []) or []:
            cid = t.get("project_connection_id")
            if cid:
                conn_ids[cid] = "target"
        for s in snap.get("data_sources", []) or []:
            cid = s.get("project_connection_id")
            if cid:
                # A connection used by any source must stay source-constrained
                # even when a target uses the same connection too.
                conn_ids[cid] = "source"
        if conn_ids:
            rows = await tenant_db.execute(
                select(ProjectConnection).where(
                    ProjectConnection.id.in_([UUID(c) for c in conn_ids.keys()])
                )
            )
            for c in rows.scalars().all():
                connections.append(
                    ConnectionStub(
                        id=c.id,
                        role=conn_ids[str(c.id)],
                        display_name=c.display_name,
                        connection_type=c.connection_type,
                    )
                )
        bundle = ExportBundle(
            schema_version=SNAPSHOT_SCHEMA_VERSION,
            export_format=EXPORT_FORMAT,
            exported_at=datetime.now(timezone.utc),
            exported_from={
                "tenant_id": str(current_user.tenant_id),
                "project_id": str(project_id),
                "model_id": str(model_id),
            },
            model_display_name=model.display_name,
            model_slug=model.slug,
            snapshot=snap,
        )
        # The bundle carries the full definition, security rules included.
        await audit_required(
            tenant_db, action="model.export", severity="warn",
            actor_email=current_user.email,
            target_type="model", target_id=model_id,
            target_name=model.display_name,
            detail={"project_id": str(project_id), "format": EXPORT_FORMAT},
        )
        await tenant_db.commit()
    assert bundle is not None
    from src.api.hosted_modely import definition_hash

    return ExportPreviewResponse(bundle=bundle, connections_required=connections,
                                 definition_hash=definition_hash(snap))


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

@router.post(
    "/projects/{project_id}/models/snapshot-import",
    response_model=ImportResponse,
    dependencies=[require_role("modeler")],
)
async def import_model(
    project_id: UUID,
    body: ImportRequest = Body(...),
    current_user: CurrentUser = Depends(forbid_embed_user),
    system_db: AsyncSession = Depends(get_system_db),
) -> ImportResponse:
    expected_format = "tessallite-hosted-modely/v1" if body.hosted_modely_id else EXPORT_FORMAT
    if body.bundle.export_format != expected_format:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported export_format {body.bundle.export_format!r}",
        )
    if body.target_project_id != project_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="target_project_id must match the URL project id",
        )

    calendar_keys_checked: frozenset = frozenset()
    if body.deploy_immediately:
        # The source is read before the publication takes its locks.
        async for probe_db in get_tenant_db(current_user.tenant_id):
            await _ensure_project_access(project_id, current_user, probe_db)
            calendar_keys_checked = await check_calendar_keys_ahead(
                probe_db, project_id=project_id, snapshot=body.bundle.snapshot,
                current_user=current_user, connection_mapping=body.connection_mapping,
            )

    async with authority_fence.publication_tenant_db(
        current_user.tenant_id, get_tenant_db, publish=body.deploy_immediately,
    ) as tenant_db:
        await _ensure_project_access(project_id, current_user, tenant_db)
        fixture = None
        if body.fixture_only and body.hosted_modely_id is None:
            raise HTTPException(400, "Fixture maintenance requires a hosted model")
        if body.hosted_modely_id is not None:
            if not is_human_tenant_admin_or_system_admin(current_user):
                raise HTTPException(403, "Hosted maintenance requires a tenant administrator")
            from src.api.hosted_modely import prepare_reseed

            await _ensure_model_access(project_id, body.hosted_modely_id, current_user, tenant_db)
            model, fixture = await prepare_reseed(
                tenant_db, project_id, body.hosted_modely_id, body, current_user.tenant_id,
            )
            if body.fixture_only:
                return ImportResponse(model_id=model.id, slug=model.slug,
                                      display_name=model.display_name, fixture=fixture)
        if body.deploy_immediately:
            # The importer normalises legacy join types before it saves v1.
            # Check the submitted definition while the inference is still visible.
            if join_types_would_be_inferred(body.bundle.snapshot):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "This bundle has legacy join types that do not say which "
                        "rows each join keeps. Import as a draft, review the inferred "
                        "join types, then save and deploy."
                    ),
                )
            await authority_fence.acquire_authority_fence(
                tenant_db, tenant_id=current_user.tenant_id, exclusive=False,
                system_db=system_db, project_id=project_id,
            )

        # Bug-7468: enforce the licensed model cap BEFORE creating the model.
        from sqlalchemy import func as sa_func

        async def _count_models() -> int:
            r = await tenant_db.execute(
                select(sa_func.count()).select_from(Model)
            )
            return int(r.scalar() or 0)

        # Bug-6567: pass db so imports and direct creates serialise via
        # the same advisory lock, preventing concurrent cap bypass.
        if body.hosted_modely_id is None:
            await enforce_import_model_cap(1, _count_models, db=tenant_db)

        target_display = (body.target_display_name or body.bundle.model_display_name).strip()
        identity_warnings: list[ImportWarningResponse] = []
        original_connection_types = {
            str(stub.id): stub.connection_type
            for stub in body.connections_required
            if stub.connection_type
        }
        try:
            new_model, aggregates_not_imported = await import_model_snapshot(
                body.bundle.snapshot,
                tenant_db,
                project_id=project_id,
                target_slug=body.target_slug or body.bundle.model_slug or target_display,
                target_display_name=target_display,
                connection_mapping=body.connection_mapping,
                original_connection_types=original_connection_types,
                # Certification authority is the caller's project binding, as
                # on the certify routes.
                is_admin=await caller_has_role(tenant_db, current_user, project_id, "admin"),
                actor=current_user.email or current_user.user_id,
                import_warnings=identity_warnings,
                replace_model_id=body.hosted_modely_id,
            )
        except ModelImportError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except (ValueError, SnapshotSchemaError, SnapshotVersionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        new_model_id = new_model.id
        target_slug = new_model.slug

        # Bug-6138: seed the canonical Technical persona for imported models so
        # the v1 snapshot below includes it (idempotent — no-op if the bundle
        # already carried a technical persona).
        await seed_technical_persona(tenant_db, new_model_id)
        if body.hosted_modely_id is not None:
            # The replaced personas and row security apply to live reads at once.
            await bump_security_epoch(tenant_db, new_model_id)

        deployed_id: Optional[UUID] = None
        if body.deploy_immediately:
            # A refused publication rolls back the new model and its first
            # saved version together. No other request can see this model yet.
            deployed_id = await append_authentic_import_version(
                new_model_id,
                tenant_db,
                summary=f"Imported from {body.bundle.exported_from.get('model_id')}",
                created_by=current_user.email or current_user.user_id,
            )
            await acquire_model_definition_lock(tenant_db, new_model_id)
            version = await tenant_db.get(ModelVersion, deployed_id)
            assert version is not None
            publication_checks = await prepare_model_publication(
                tenant_db, new_model, version, current_user=current_user, system_db=system_db,
                calendar_keys_checked=calendar_keys_checked,
            )
            await stage_model_publication(
                tenant_db, new_model, version, project_id=project_id,
                model_id=new_model_id, model_display_name=target_display,
                current_user=current_user, system_db=system_db, checks=publication_checks,
            )
            committed_epoch = new_model.deploy_epoch

        await audit_required(
            tenant_db, action="model.import", severity="warn",
            actor_email=current_user.email,
            target_type="model", target_id=new_model_id,
            target_name=target_display,
            detail={
                "project_id": str(project_id),
                "format": EXPORT_FORMAT,
                "source_model_id": body.bundle.exported_from.get("model_id"),
                "deployed_version_id": str(deployed_id) if deployed_id else None,
            },
        )
        await tenant_db.commit()

        if deployed_id is not None:
            await finish_model_publication(
                tenant_db, project_id=project_id, model_id=new_model_id,
                model_display_name=target_display, version_id=deployed_id,
                committed_epoch=committed_epoch, current_user=current_user,
            )
        elif body.hosted_modely_id is None:
            # Imported aggregates land pending. Give the scheduler a chance
            # to rebuild them now as it did for draft imports before.
            _task_admission.try_start(
                trigger_model_refresh(current_user.tenant_id, new_model_id),
                on_full="Import refresh capacity reached. Pending aggregates remain scheduled.",
            )

        return ImportResponse(
            model_id=new_model_id,
            slug=target_slug,
            display_name=target_display,
            deployed_version_id=deployed_id,
            fixture=fixture,
            warnings=identity_warnings + aggregate_not_imported_warnings(
                target_display, aggregates_not_imported
            ),
        )
