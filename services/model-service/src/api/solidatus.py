"""Solidatus integration API — config CRUD, validate, preview, sync.

Phase 1: config CRUD, validate (fake client).
Phase 2: export-preview from GovernanceGraph.
Phase 4: mapper + dry-run sync (this file).

Tokens are Fernet-encrypted before storage and never returned in responses.
"""
from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select

from shared.auth.project_access import load_scoped_record
from shared.audit.logger import audit
from shared.db.models import Project, SolidatusConnection, SolidatusSyncRun, SolidatusObjectMapping
from shared.db.session import get_tenant_db

from shared.schemas.pydantic_models import (
    SolidatusConnectionCreate,
    SolidatusConnectionResponse,
    SolidatusConnectionUpdate,
    SolidatusExportPreviewRequest,
    SolidatusExportPreviewResponse,
    SolidatusObjectMappingResponse,
    SolidatusSyncRequest,
    SolidatusSyncResponse,
    SolidatusSyncRunResponse,
    SolidatusValidateRequest,
    SolidatusValidateResponse,
)
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role
from src.governance_exporter import build_governance_graph
from src.governance_helpers import (
    require_active_connection,
    decrypt_credentials,
    encrypt_credentials,
    forget_sent_objects,
    get_model,
    not_found,
    require_double_validation_allowed,
    validate_governance_graph,
)
from src.solidatus_client import SolidatusClient
from src.governance_test_double import approved_double_url
from src.solidatus_sync import build_solidatus_payload, run_solidatus_sync
from src.governance_helpers import require_exportable_snapshot as _require_exportable_snapshot

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/solidatus",
    tags=["solidatus"],
)




def _solidatus_effective_dry_run(body: SolidatusSyncRequest, base_url: str = "") -> bool:
    if body.dry_run:
        return True
    if approved_double_url(base_url, "solidatus") is not None:
        return False
    # The real Solidatus write contract is unavailable. Keep the API refusal
    # for ordinary URLs; only the explicit disposable double can run push.
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail={
            "code": "solidatus_push_not_implemented",
            "message": (
                "Live push to Solidatus is not implemented yet — only "
                "dry_run=true (preview) is supported. The real Solidatus "
                "API contract is unavailable."
            ),
        },
    )

def _connection_to_response(c: SolidatusConnection) -> SolidatusConnectionResponse:
    return SolidatusConnectionResponse(
        id=c.id,
        project_id=c.project_id,
        model_id=c.model_id,
        display_name=c.display_name,
        base_url=c.base_url,
        auth_type=c.auth_type,
        workspace_id=c.workspace_id,
        model_ref=c.model_ref,
        sync_scope=c.sync_scope,
        is_active=c.is_active,
        created_at=c.created_at,
        updated_at=c.updated_at,
    )

# ---------------------------------------------------------------------------
# Config CRUD
# ---------------------------------------------------------------------------

@router.get(
    "/config",
    response_model=list[SolidatusConnectionResponse],
    dependencies=[require_role("viewer")],
)
async def list_solidatus_configs(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[SolidatusConnectionResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await get_model(db, project_id=project_id, model_id=model_id)
        result = await db.execute(
            select(SolidatusConnection)
            .where(SolidatusConnection.model_id == model_id)
            .order_by(SolidatusConnection.created_at)
        )
        return [_connection_to_response(c) for c in result.scalars().all()]

@router.get(
    "/config/{connection_id}",
    response_model=SolidatusConnectionResponse,
    dependencies=[require_role("viewer")],
)
async def get_solidatus_config(
    project_id: UUID,
    model_id: UUID,
    connection_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> SolidatusConnectionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await get_model(db, project_id=project_id, model_id=model_id)
        conn = await load_scoped_record(db, SolidatusConnection, connection_id, model_id=model_id)
        if conn is None:
            raise not_found("Solidatus connection not found")
        return _connection_to_response(conn)

@router.post(
    "/config",
    response_model=SolidatusConnectionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("admin")],
)
async def create_solidatus_config(
    project_id: UUID,
    model_id: UUID,
    body: SolidatusConnectionCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> SolidatusConnectionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await get_model(db, project_id=project_id, model_id=model_id)
        encrypted = encrypt_credentials({"token": body.token})

        conn = SolidatusConnection(
            project_id=project_id,
            model_id=model_id,
            display_name=body.display_name,
            base_url=body.base_url,
            auth_type=body.auth_type,
            encrypted_credentials=encrypted,
            workspace_id=body.workspace_id,
            model_ref=body.model_ref,
            sync_scope=body.sync_scope,
        )
        db.add(conn)
        await db.flush()
        await audit(
            db,
            action="solidatus.config.create",
            severity="info",
            actor_email=current_user.email,
            target_type="solidatus_connection",
            target_id=conn.id,
            target_name=conn.display_name,
            detail={
                "base_url": conn.base_url,
                "sync_scope": conn.sync_scope,
                "workspace_id": conn.workspace_id,
                "model_ref": conn.model_ref,
            },
        )
        await db.commit()
        await db.refresh(conn)
        return _connection_to_response(conn)

@router.put(
    "/config/{connection_id}",
    response_model=SolidatusConnectionResponse,
    dependencies=[require_role("admin")],
)
async def update_solidatus_config(
    project_id: UUID,
    model_id: UUID,
    connection_id: UUID,
    body: SolidatusConnectionUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> SolidatusConnectionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await get_model(db, project_id=project_id, model_id=model_id)
        conn = await load_scoped_record(db, SolidatusConnection, connection_id, model_id=model_id)
        if conn is None:
            raise not_found("Solidatus connection not found")

        destination = (conn.base_url, conn.workspace_id, conn.model_ref)
        if body.display_name is not None:
            conn.display_name = body.display_name
        if body.base_url is not None:
            conn.base_url = body.base_url
        if body.auth_type is not None:
            conn.auth_type = body.auth_type
        if body.token is not None:
            conn.encrypted_credentials = encrypt_credentials({"token": body.token})
        if "workspace_id" in body.model_fields_set:
            conn.workspace_id = body.workspace_id
        if "model_ref" in body.model_fields_set:
            conn.model_ref = body.model_ref
        if body.sync_scope is not None:
            conn.sync_scope = body.sync_scope
        if body.is_active is not None:
            conn.is_active = body.is_active
        if (conn.base_url, conn.workspace_id, conn.model_ref) != destination:
            await forget_sent_objects(db, conn.id, SolidatusObjectMapping)

        changed_fields = sorted(body.model_fields_set - {"token"})
        await audit(
            db,
            action="solidatus.config.update",
            severity="info",
            actor_email=current_user.email,
            target_type="solidatus_connection",
            target_id=conn.id,
            target_name=conn.display_name,
            detail={
                "fields": changed_fields,
                "credentials_updated": body.token is not None,
            },
        )
        await db.commit()
        await db.refresh(conn)
        return _connection_to_response(conn)

@router.delete(
    "/config/{connection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("admin")],
)
async def delete_solidatus_config(
    project_id: UUID,
    model_id: UUID,
    connection_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await get_model(db, project_id=project_id, model_id=model_id)
        conn = await load_scoped_record(db, SolidatusConnection, connection_id, model_id=model_id)
        if conn is None:
            raise not_found("Solidatus connection not found")
        conn_name = conn.display_name
        await audit(
            db,
            action="solidatus.config.delete",
            severity="critical",
            actor_email=current_user.email,
            target_type="solidatus_connection",
            target_id=connection_id,
            target_name=conn_name,
        )
        await db.delete(conn)
        await db.commit()

# ---------------------------------------------------------------------------
# Validate
# ---------------------------------------------------------------------------

@router.post(
    "/validate",
    response_model=SolidatusValidateResponse,
    dependencies=[require_role("modeler")],
)
async def validate_solidatus_connection(
    project_id: UUID,
    model_id: UUID,
    body: SolidatusValidateRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> SolidatusValidateResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await get_model(db, project_id=project_id, model_id=model_id)
        conn = await load_scoped_record(db, SolidatusConnection, body.connection_id, model_id=model_id)
        if conn is None:
            raise not_found("Solidatus connection not found")

        require_active_connection(conn)

        require_double_validation_allowed(conn.base_url, "solidatus")
        creds = decrypt_credentials(conn.encrypted_credentials)
        token = creds.get("token", "")

        # Bug-7718: pass connection config to the client.
        client = SolidatusClient(
            base_url=conn.base_url,
            token=token,
            workspace_id=conn.workspace_id or "",
            model_ref=conn.model_ref or "",
        )
        status_result = await client.validate_connection()

        return SolidatusValidateResponse(
            ok=status_result.ok,
            simulated=status_result.simulated,
            base_url=status_result.base_url,
            workspace_found=status_result.workspace_found,
            model_ref_found=status_result.model_ref_found,
            warnings=status_result.warnings,
        )

# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------

@router.post(
    "/sync",
    response_model=SolidatusSyncResponse,
    dependencies=[require_role("modeler")],
)
async def solidatus_sync(
    project_id: UUID,
    model_id: UUID,
    body: SolidatusSyncRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> SolidatusSyncResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await get_model(db, project_id=project_id, model_id=model_id)
        _require_exportable_snapshot(model, body.export_draft)
        conn = await load_scoped_record(db, SolidatusConnection, body.connection_id, model_id=model_id)
        if conn is None:
            raise not_found("Solidatus connection not found")
        require_active_connection(conn)
        try:
            effective_dry_run = _solidatus_effective_dry_run(body, conn.base_url)
        except HTTPException as exc:
            # Bug-7527: a rejected live-push attempt must leave an audit trail.
            # The 501 is raised inside the pure helper, which has no DB/session,
            # so emit the SANITIZED rejection here (no credentials, no full
            # payload — only the target connection and reason) and COMMIT it
            # before re-raising, so the caller's rollback on the 501 cannot lose
            # it (the durable-rejection pattern used by auth.login_failure).
            if exc.status_code == status.HTTP_501_NOT_IMPLEMENTED:
                await audit(
                    db,
                    action="solidatus.sync.rejected",
                    severity="warn",
                    actor_email=current_user.email,
                    target_type="solidatus_connection",
                    target_id=conn.id if conn is not None else None,
                    target_name=conn.display_name if conn is not None else None,
                    detail={
                        "reason": "push_not_implemented",
                        "dry_run": body.dry_run,
                        "export_draft": body.export_draft,
                    },
                )
                await db.commit()
            raise

        await audit(
            db,
            action="solidatus.sync.trigger",
            severity="info",
            actor_email=current_user.email,
            target_type="solidatus_connection",
            target_id=conn.id,
            target_name=conn.display_name,
            detail={
                "dry_run": effective_dry_run,
                "deprecate_missing": body.deprecate_missing,
                "export_draft": body.export_draft,
            },
        )

        project = await db.execute(
            select(Project).where(Project.id == project_id)
        )
        proj = project.scalar_one_or_none()

        try:
            run = await run_solidatus_sync(
                db,
                connection_id=conn.id,
                project_id=project_id,
                model_id=model_id,
                project_slug=proj.slug if proj else "",
                model_slug=model.slug,
                dry_run=effective_dry_run,
                include_technical=body.include_technical,
                include_aggregates=body.include_aggregates,
                include_downstream_assets=body.include_downstream_assets,
                include_glossary=body.include_glossary,
                include_security_tags=body.include_security_tags,
                include_hidden_objects=body.include_hidden_objects,
                export_draft=body.export_draft,
                deprecate_missing=body.deprecate_missing,
            )

            return SolidatusSyncResponse(
                run_id=run.id,
                status=run.status,
                nodes_total=run.nodes_total,
                edges_total=run.edges_total,
                nodes_created=run.nodes_created,
                nodes_updated=run.nodes_updated,
                edges_created=run.edges_created,
                edges_updated=run.edges_updated,
                # Bug-7522: surface warnings from the run row.
                warnings=(run.result_json or {}).get("warnings", []),
                error_message=run.error_message,
            )
        except Exception as exc:
            # Bug-5987 (F-030-03): run_solidatus_sync now returns (rather
            # than raises) any failure that occurs after the SolidatusSyncRun
            # row is persisted — see the SolidatusSyncResponse built from
            # `run` above, which carries the real run_id and error_message.
            # Reaching this block therefore means the failure happened
            # BEFORE a run row could be created (e.g. the connection was
            # deleted in a race after this endpoint's own lookup above).
            # There is no persisted run to report, so returning a
            # zero-UUID "success-shaped" failure response — claiming a run
            # exists when it does not — is worse than a clear error. Fail
            # the request instead.
            logger.exception("Solidatus sync failed before a run could be persisted")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={
                    "code": "solidatus_sync_failed_before_run_created",
                    "message": f"Solidatus sync could not start: {exc}",
                },
            ) from exc

# ---------------------------------------------------------------------------
# Export preview
# ---------------------------------------------------------------------------

@router.post(
    "/export-preview",
    response_model=SolidatusExportPreviewResponse,
    dependencies=[require_role("viewer")],
)
async def solidatus_export_preview(
    project_id: UUID,
    model_id: UUID,
    body: SolidatusExportPreviewRequest | None = None,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> SolidatusExportPreviewResponse:
    if body is None:
        body = SolidatusExportPreviewRequest()
    async for db in get_tenant_db(current_user.tenant_id):
        model = await get_model(db, project_id=project_id, model_id=model_id)
        _require_exportable_snapshot(model, body.export_draft)

        if body.connection_id is not None:
            conn = await load_scoped_record(db, SolidatusConnection, body.connection_id, model_id=model_id)
            if conn is None:
                raise not_found("Solidatus connection not found")

        project = await db.execute(
            select(Project).where(Project.id == project_id)
        )
        proj = project.scalar_one_or_none()

        graph = await build_governance_graph(
            db,
            project_id=project_id,
            model_id=model_id,
            project_slug=proj.slug if proj else "",
            model_slug=model.slug,
            include_technical=body.include_technical,
            include_aggregates=body.include_aggregates,
            include_downstream_assets=body.include_downstream_assets,
            include_glossary=body.include_glossary,
            include_security_tags=body.include_security_tags,
            include_hidden_objects=body.include_hidden_objects,
            export_draft=body.export_draft,
        )

        payload = await build_solidatus_payload(db, project_id, graph)
        by_type: dict[str, int] = {}
        for node in payload.nodes:
            object_type = node.properties["tessallite_object_type"]
            by_type[object_type] = by_type.get(object_type, 0) + 1

        return SolidatusExportPreviewResponse(
            nodes_total=len(payload.nodes),
            edges_total=len(payload.edges),
            by_type=by_type,
            # Bug-7522: governance-quality warnings.
            warnings=validate_governance_graph(graph),
        )

# ---------------------------------------------------------------------------
# Sync runs (read-only)
# ---------------------------------------------------------------------------

@router.get(
    "/runs",
    response_model=list[SolidatusSyncRunResponse],
    dependencies=[require_role("viewer")],
)
async def list_solidatus_runs(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[SolidatusSyncRunResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await get_model(db, project_id=project_id, model_id=model_id)

        result = await db.execute(
            select(SolidatusSyncRun)
            .where(SolidatusSyncRun.model_id == model_id)
            .order_by(SolidatusSyncRun.started_at.desc())
            .limit(50)
        )
        return [SolidatusSyncRunResponse.model_validate(r) for r in result.scalars().all()]

@router.get(
    "/runs/{run_id}",
    response_model=SolidatusSyncRunResponse,
    dependencies=[require_role("viewer")],
)
async def get_solidatus_run(
    project_id: UUID,
    model_id: UUID,
    run_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> SolidatusSyncRunResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await get_model(db, project_id=project_id, model_id=model_id)
        run = await load_scoped_record(db, SolidatusSyncRun, run_id, model_id=model_id)
        if run is None:
            raise not_found("Solidatus sync run not found")
        return SolidatusSyncRunResponse.model_validate(run)

# ---------------------------------------------------------------------------
# Object mappings (read-only)
# ---------------------------------------------------------------------------

@router.get(
    "/mappings",
    response_model=list[SolidatusObjectMappingResponse],
    dependencies=[require_role("viewer")],
)
async def list_solidatus_mappings(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[SolidatusObjectMappingResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await get_model(db, project_id=project_id, model_id=model_id)
        result = await db.execute(
            select(SolidatusObjectMapping)
            .join(SolidatusConnection)
            .where(SolidatusConnection.model_id == model_id)
            .order_by(SolidatusObjectMapping.tessallite_object_type)
            .limit(500)
        )
        return [
            SolidatusObjectMappingResponse.model_validate(m)
            for m in result.scalars().all()
        ]
