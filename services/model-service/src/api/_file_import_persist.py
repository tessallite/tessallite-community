"""Persist a mapped AtScale / dbt / Cube bundle as new models (one copy for all three).

Imports always create new models; they never merge into an existing one. Lane 9
(plan §3 item 12) adds two import parameters: the target model name (single-model
imports) and an existing project connection to bind instead of a placeholder.
"""
from __future__ import annotations

import uuid as _uuid
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from fastapi import status as http_status
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.project_access import load_scoped_record
from shared.audit.logger import audit_required
from shared.db.model_write_lock_guard import model_write_lock_exempt
from shared.dry_run_write_fence import dry_run_write_fence
from shared.db.models import Model, Project, ProjectConnection
from shared.importers.import_warnings import make_import_warning
from shared.model_snapshot.importer import prepare_snapshot_for_import
from shared.model_snapshot.rehydrator import rehydrate_into_live
from shared.semantic.fact_group_assistant import suggest_fact_groups
from shared.model_snapshot.slug_utils import insert_model_with_slug_retry, slugify
from shared.schemas.pydantic_models import ModelCreate
from src.api.personas import seed_technical_persona
from src.licensing_guard import enforce_import_model_cap


_DISPLAY_NAME = TypeAdapter(ModelCreate.model_fields["display_name"].rebuild_annotation())


def _import_identity(snapshot: dict[str, Any], model_name: str | None) -> tuple[str, str]:
    model = snapshot.get("model", {})
    slug = model.get("slug", "")
    if model_name is not None:
        slug = slugify(model_name, fallback=slug or "imported_model", separator="_")
    try:
        name = _DISPLAY_NAME.validate_python(model_name or model.get("display_name") or slug)
    except ValidationError as exc:
        field = "model_name" if model_name is not None else "model.display_name"
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid {field}: {exc.errors()[0]['msg']}",
        ) from exc
    return slug, name


async def _import_connection_id(
    db: AsyncSession,
    *,
    project_id: UUID,
    connection_id: UUID | None,
    source: str,
    warnings: list,
) -> str:
    """The chosen project connection, or a new unconfigured placeholder (Bug-7307)."""
    if connection_id is not None:
        conn = await load_scoped_record(db, ProjectConnection, connection_id, project_id=project_id)
        if conn is None:
            raise HTTPException(
                status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="connection_id is not a connection of this project",
            )
        return str(conn.id)
    # Bug-7307: a clearly unconfigured placeholder instead of silently binding to an
    # arbitrary existing project connection.
    from shared.security.credential_crypto import encrypt_json

    placeholder = ProjectConnection(
        project_id=project_id,
        display_name=f"({source} import — configure me)",
        connection_type="postgresql",
        encrypted_credentials=encrypt_json({}),
        config={"unconfigured": True, "import_placeholder": True},
    )
    db.add(placeholder)
    await db.flush()
    warnings.append(
        make_import_warning(
            # One catalogued code per import format (Bug-8141: codes are
            # enumerable without running the code; an unknown source fails).
            code={
                "dbt": "dbt.connection_placeholder",
                "cube": "cube.connection_placeholder",
                "atscale": "atscale.connection_placeholder",
            }[source],
            params={"connection": placeholder.display_name},
            detail=(
                "Created an unconfigured placeholder connection for "
                "imported models. Configure it with real credentials and "
                "rebind data sources before querying."
            ),
        )
    )
    return str(placeholder.id)


def _seed_fact_groups(snapshot: dict[str, Any]) -> None:
    """Bug-10327: an imported model without fact groups starts with the suggested ones.

    dbt, Cube and AtScale carry no fact groups, and the FactGroup contract (D1)
    refuses a model whose facts have none. The Lane 3a assistant's suggestion (facts
    linked by fact-to-fact joins share a group, with the dimensions they reach) is
    applied as the starting point; the modeller changes it like any authored group.
    """
    if snapshot.get("fact_groups"):
        return
    groups, slugs = [], set()
    for suggestion in suggest_fact_groups(snapshot.get("tables") or [], snapshot.get("joins") or []):
        group_id = str(_uuid.uuid4())
        name = suggestion.name[:255] or "Facts"
        base = slugify(name, fallback="facts", separator="_")[:120]
        slug, n = base, 1
        while slug in slugs:
            n += 1
            slug = f"{base}_{n}"
        slugs.add(slug)
        groups.append({
            "id": group_id,
            "name": name,
            "slug": slug,
            "table_bindings": [
                {"id": str(_uuid.uuid4()), "fact_group_id": group_id, "model_table_id": table_id}
                for table_id in suggestion.member_table_ids
            ],
        })
    snapshot["fact_groups"] = groups


async def persist_import_bundle(
    db: AsyncSession,
    *,
    project_id: UUID,
    bundle: dict[str, Any],
    warnings: list,
    source: str,
    source_label: str,
    actor: str,
    model_name: str | None = None,
    connection_id: UUID | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Create one model per bundle model; return the slugs the models received.

    A dry run applies every check of the real import in the same transaction
    (model cap, connection, slug, snapshot and rehydration rules) inside the
    no-write fence, then rolls the transaction back, so the preview refuses
    exactly what the import would refuse and persists nothing.
    """
    models = bundle.get("models", [])
    if model_name is not None:
        model_name = model_name.strip()
        if not model_name:
            raise HTTPException(
                status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="model_name must not be blank",
            )
        if len(models) > 1:
            raise HTTPException(
                status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    f"model_name applies to a single-model import; this file holds "
                    f"{len(models)} models"
                ),
            )

    project = await db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    if not models:
        return []

    with dry_run_write_fence(active=dry_run):
        created = await _create_models(
            db, project_id=project_id, models=models, warnings=warnings,
            source=source, source_label=source_label, actor=actor,
            model_name=model_name, connection_id=connection_id,
        )
    if dry_run:
        await db.rollback()
    else:
        await db.commit()
    return created


async def _create_models(
    db: AsyncSession,
    *,
    project_id: UUID,
    models: list[dict[str, Any]],
    warnings: list,
    source: str,
    source_label: str,
    actor: str,
    model_name: str | None,
    connection_id: UUID | None,
) -> list[str]:
    # Admit the entire bundle before writing even the placeholder connection.
    identities = [_import_identity(snapshot, model_name) for snapshot in models]

    # Bug-7468: enforce the licensed model cap BEFORE creating any models.
    async def _count_models() -> int:
        r = await db.execute(select(func.count()).select_from(Model))
        return int(r.scalar() or 0)

    # Bug-6567: pass db so imports and direct creates serialise via
    # the same advisory lock, preventing concurrent cap bypass.
    await enforce_import_model_cap(len(models), _count_models, db=db)

    default_conn_id = await _import_connection_id(
        db, project_id=project_id, connection_id=connection_id,
        source=source, warnings=warnings,
    )

    existing_q = await db.execute(select(Model.slug).where(Model.project_id == project_id))
    existing_slugs = {r[0] for r in existing_q.all()}

    created: list[str] = []
    for model_snap, (slug, display_name) in zip(models, identities, strict=True):
        # Bind data sources that carry no connection to the chosen one.
        for ds in model_snap.get("data_sources", []):
            if not ds.get("project_connection_id"):
                ds["project_connection_id"] = default_conn_id

        new_model_id = _uuid.uuid4()
        try:
            rewritten, _missing = prepare_snapshot_for_import(
                model_snap, new_model_id=new_model_id,
            )
        except ValueError as exc:
            # Every snapshot refusal is a ValueError subclass; a clean 422.
            raise HTTPException(
                status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"The {source_label} model cannot be imported: {exc}",
            ) from exc
        rewritten.setdefault("model", {})
        rewritten["model"]["display_name"] = display_name

        # F-020-19/22: headroom-safe collision suffixing + race-safe insert.
        # Bug-7622: a non-BI-safe slug raises ValueError; surface it as a
        # clean 422. The open transaction rolls back on exit — no partial
        # models committed.
        try:
            _new_model, candidate = await insert_model_with_slug_retry(
                db,
                project_id=project_id,
                base_slug=slug,
                existing_slugs=existing_slugs,
                display_name=display_name,
                new_model_id=new_model_id,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid model slug in {source_label} import: {exc}",
            ) from exc
        rewritten["model"]["slug"] = candidate
        _seed_fact_groups(rewritten)

        # Bug-7982 R7: DELIBERATE non-holder. This rehydrates into a model created in THIS transaction, so no other writer can reference it yet and there is nothing to serialise against. Declared explicitly so the runtime write guard does not report (and thereby drown out) a benign wholesale rebuild.
        async with model_write_lock_exempt(
            db, "import: wholesale rebuild into a model created in this transaction"
        ):
            try:
                await rehydrate_into_live(
                    new_model_id, rewritten, db,
                    actor=actor,
                    force_aggregate_pending=True,
                    force_pocket_stale=True,
                    preserve_destination_seed=True,
                    import_warnings=warnings,
                )
            except ValueError as exc:
                # Every rehydration refusal (schema, one-fact, value, version,
                # alias) is a ValueError subclass: a clean refusal, never a 500
                # (Bug-10327); nothing is committed.
                raise HTTPException(
                    status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"The {source_label} model cannot be imported: {exc}",
                ) from exc
        await audit_required(
            db, action="model.import", severity="warn", actor_email=actor,
            target_type="model", target_id=new_model_id,
            target_name=display_name or candidate,
            detail={"project_id": str(project_id), "format": source},
        )
        # Bug-6138: importer-created models bypass create_model, so seed the
        # canonical Technical persona here too (idempotent — a no-op if the
        # imported bundle already carried one).
        await seed_technical_persona(db, new_model_id)
        created.append(candidate)
    return created
