"""YAML model export/import endpoints.

POST /projects/{project_id}/export/yaml  — export project as YAML zip
POST /projects/{project_id}/import/yaml  — import YAML zip, persist models

Version diff lives on the model-versions surface (``versions.py``), which is
the single, wired diff implementation (``shared/model_snapshot/differ.py``).
The previously-duplicated, never-wired YAML diff endpoint + its ``diff.py``
module were removed (F-020-10).
"""
from __future__ import annotations

import io
import logging
import uuid as _uuid
import zipfile
from typing import Any
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel

from shared.audit.logger import audit_required
from shared.auth.middleware import CurrentUser, require_tenant_admin
from shared.connector_qualify import registered_relation
from shared.db.models import Model, ProjectConnection
from shared.db.session import get_tenant_db
from shared.model_snapshot.importer import prepare_snapshot_for_import
from shared.db.model_write_lock_guard import model_write_lock_exempt
from shared.model_snapshot.rehydrator import OneFactViolationError, rehydrate_into_live
from src.api._file_import_persist import _seed_fact_groups
from src.api._file_import_upload import read_yaml_upload
from src.api.connections import _connection_introspect_via_router
from src.auth.forwarding import forward_token
from src.api.personas import seed_technical_persona
from shared.model_snapshot.consistent_read import consistent_read_session
from shared.model_snapshot.serialiser import snapshot_model
from shared.model_snapshot.slug_utils import insert_model_with_slug_retry
from shared.importers.import_warnings import (
    ImportWarningResponse,
    make_import_warning,
    normalize_import_warnings,
)
from shared.model_snapshot.yaml_deserialiser import (
    YamlImportError,
    parse_project_yaml,
    yaml_hierarchy_key_encoding_errors,
)
from shared.model_snapshot.yaml_serialiser import (
    YamlExportUnsupportedError,
    project_to_yaml,
    snapshot_to_yaml,
)
from sqlalchemy import func, select
from src.licensing_guard import enforce_demo_source_locked, enforce_import_model_cap
from starlette.responses import StreamingResponse

logger = logging.getLogger(__name__)
router = APIRouter()


class YamlImportResponse(BaseModel):
    models_parsed: int
    models_created: int
    # Bug-8141 / Bug-10257: structured records (code, params, detail) so the UI
    # renders them through the import-warning catalogue, not raw English.
    warnings: list[ImportWarningResponse]
    model_names: list[str]


@router.post(
    "/projects/{project_id}/export/yaml",
    tags=["yaml-export"],
)
async def export_project_yaml(
    project_id: UUID,
    current_user: CurrentUser = Depends(require_tenant_admin),
):
    # Bug-8380: project metadata, connections, model enumeration, and every
    # model snapshot must come from one committed point in time.
    async with consistent_read_session(current_user.tenant_id) as db:
        from shared.db.models import Project
        project = await db.get(Project, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")

        conn_result = await db.execute(
            select(ProjectConnection).where(ProjectConnection.project_id == project_id)
        )
        connections = list(conn_result.scalars().all())

        conn_map = {str(c.id): c.display_name for c in connections}

        model_result = await db.execute(
            select(Model).where(Model.project_id == project_id)
        )
        models = list(model_result.scalars().all())

        # Bug-5727: track invalid entities that the YAML serialiser will
        # silently drop (is_invalid=True measures/dimensions). Log a warning
        # for each so the export is auditable, and surface the count in a
        # response header.
        total_dropped = 0
        omitted_sections: set[str] = set()

        export_failures = []
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for model in models:
                snap = await snapshot_model(model.id, db, include_aggregates=True)
                slug = model.slug or str(model.id)
                try:
                    model_yaml = snapshot_to_yaml(
                        snap,
                        project_name=project.slug,
                        connection_names=conn_map,
                        omitted_sections=omitted_sections,
                    )
                except YamlExportUnsupportedError as exc:
                    export_failures.append({"model": slug, "code": exc.code, "message": str(exc)})
                    logger.warning("YAML export skipped model %r (%s)", slug, exc.code)
                    continue
                for section in ("measures", "dimensions"):
                    for field in snap.get(section, []):
                        if field.get("is_invalid"):
                            total_dropped += 1
                            logger.warning(
                                "YAML export omitted invalid field %r in model %r",
                                field.get("name"), slug,
                            )
                zf.writestr(f"models/{slug}.yaml", model_yaml)

            zf.writestr("project.yaml", project_to_yaml(
                {"slug": project.slug, "display_name": project.display_name},
                [
                    {"display_name": c.display_name, "connection_type": c.connection_type}
                    for c in connections
                ],
                export_failures=export_failures,
            ))

        await audit_required(
            db, action="project.export", severity="warn",
            actor_email=current_user.email,
            target_type="project", target_id=project_id,
            target_name=project.display_name,
            detail={
                "format": "yaml",
                "models_exported": len(models) - len(export_failures),
            },
        )
        await db.commit()

        buf.seek(0)
        filename = f"{project.slug}-export.zip"
        headers: dict[str, str] = {
            "Content-Disposition": f'attachment; filename="{filename}"',
        }
        if export_failures:
            headers["X-Tessallite-Export-Failed-Models"] = str(len(export_failures))
        if omitted_sections:
            headers["X-Tessallite-Export-Omitted-Sections"] = ",".join(
                sorted(omitted_sections)
            )
            logger.info(
                "YAML export for project %s: governance/acceleration sections "
                "omitted (not representable in YAML format): %s",
                project.slug, ", ".join(sorted(omitted_sections)),
            )
        if total_dropped > 0:
            headers["X-Tessallite-Export-Dropped"] = str(total_dropped)
            logger.warning(
                "YAML export for project %s: %d invalid entities omitted",
                project.slug, total_dropped,
            )
        return StreamingResponse(
            buf,
            media_type="application/zip",
            headers=headers,
        )

    raise HTTPException(status_code=500, detail="DB session exhausted")


def _declared_loss(model: str, loss: str) -> ImportWarningResponse:
    return make_import_warning(
        code="yaml_import.declared_loss",
        detail=f"Model '{model}': {loss}",
        params={"model": model, "loss": loss},
    )


def _yaml_structure_invalid(errors: list[str]) -> HTTPException:
    return HTTPException(status_code=422, detail={
        "error_code": "YAML_STRUCTURE_INVALID", "errors": errors, "message": "\n".join(errors),
    })


async def _read_missing_column_types(
    snapshot: dict[str, Any], project_id: UUID, connection_id: str,
    request: Request, discovered: dict[tuple[str, str], dict[str, str]],
) -> None:
    """Older YAML can name columns without providing their source types."""
    tables = {row["id"]: row for row in snapshot.get("tables", [])}
    missing = []
    for column in snapshot.get("columns", []):
        if "data_type" in column:
            continue
        table = tables[column["model_table_id"]]
        physical_name = table["physical_name"]
        key = (connection_id, physical_name)
        if key not in discovered:
            discovered[key] = {}
            try:
                relation = registered_relation(physical_name)
                # This introspection endpoint selects a schema within the
                # connection's catalogue. Do not infer a different catalogue
                # or schema for an unqualified or three-part name.
                if relation.db and not relation.catalog:
                    rows = await _connection_introspect_via_router(
                        "discover-columns",
                        {"project_id": str(project_id), "connection_id": connection_id,
                         "schema": relation.db, "table": relation.name},
                        forward_token(request),
                    )
                    if isinstance(rows, list):
                        discovered[key] = {
                            row["column_name"]: row["data_type"] for row in rows
                            if isinstance(row, dict) and isinstance(row.get("column_name"), str)
                            and isinstance(row.get("data_type"), str) and row["data_type"].strip()
                            and len(row["data_type"]) <= 64
                        }
            except (ValueError, HTTPException, httpx.RequestError):
                pass
        name = column["column_name"]
        data_type = discovered[key].get(name)
        if data_type is None:
            missing.append(f"{table['alias']}.{name}")
        else:
            column["data_type"] = data_type
    if missing:
        raise HTTPException(status_code=422, detail={
            "error_code": "YAML_COLUMN_TYPES_REQUIRED",
            "message": f"Model '{snapshot['model']['slug']}': state the source data_type in tables.columns for "
                       + ", ".join(sorted(missing)) + ".",
        })


@router.post(
    "/projects/{project_id}/import/yaml",
    response_model=YamlImportResponse,
    tags=["yaml-export"],
)
async def import_project_yaml(
    project_id: UUID,
    request: Request,
    file: UploadFile = File(...),
    connection_id: UUID | None = Form(None),
    current_user: CurrentUser = Depends(require_tenant_admin),
):
    await enforce_demo_source_locked(current_user.tenant_id)

    files, _is_zip = await read_yaml_upload(
        file, single_file_allowed=False, wrong_type_detail="Upload must be a .zip file",
        include_member=lambda name: name == "project.yaml" or name.startswith("models/"),
    )
    project_content = files.get("project.yaml")
    model_contents = {name: content for name, content in files.items() if name.startswith("models/")}

    if not project_content:
        raise HTTPException(status_code=400, detail="Missing project.yaml in zip")

    try:
        bundle = parse_project_yaml(project_content, model_contents)
    except YamlImportError as exc:
        raise _yaml_structure_invalid(exc.errors) from exc

    all_warnings: list[ImportWarningResponse | str] = [
        _declared_loss(failure["model"], failure["message"])
        for failure in bundle.get("export_failures", [])
    ]
    model_names: list[str] = []

    models_to_import = len(bundle.get("models", []))

    async for db in get_tenant_db(current_user.tenant_id):
        from shared.db.models import Project
        project = await db.get(Project, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")

        conn_rows = (await db.execute(
            select(ProjectConnection.id, ProjectConnection.display_name)
            .where(ProjectConnection.project_id == project_id)
        )).all()
        connection_names = {str(found_id): name for found_id, name in conn_rows}
        connections_by_name: dict[str, list[str]] = {}
        for found_id, name in conn_rows:
            connections_by_name.setdefault(name, []).append(str(found_id))
        if connection_id is not None and str(connection_id) not in connection_names:
            raise HTTPException(status_code=422, detail={
                "error_code": "YAML_CONNECTION_INVALID",
                "message": "The selected connection does not belong to this project.",
            })

        model_connections = []
        discovered: dict[tuple[str, str], dict[str, str]] = {}
        for model_snap in bundle.get("models", []):
            slug = model_snap["model"]["slug"]
            name = model_snap.get("connection_name")
            matches = connections_by_name.get(name, [])
            if len(matches) == 1:
                model_conn_id = matches[0]
            elif connection_id is not None:
                model_conn_id = str(connection_id)
                if name:
                    selected = connection_names[model_conn_id]
                    all_warnings.append(make_import_warning(
                        code="yaml_import.connection_selected",
                        detail=f"Model '{slug}' names '{name}'; bound to selected connection '{selected}'.",
                        params={"model": slug, "requested": name, "connection": selected},
                    ))
            elif model_snap.get("tables") or name:
                raise HTTPException(status_code=422, detail={
                    "error_code": "YAML_CONNECTION_REQUIRED",
                    "message": (
                        f"Model '{slug}': select a project connection or specify a unique "
                        "project connection name in model.connection."
                    ),
                })
            else:
                # An empty model needs no data source.
                model_snap["data_sources"] = []
                model_connections.append(None)
                continue
            await _read_missing_column_types(model_snap, project_id, model_conn_id, request, discovered)
            encoding_errors = yaml_hierarchy_key_encoding_errors(model_snap)
            if encoding_errors:
                raise _yaml_structure_invalid([f"Model '{slug}': {error}" for error in encoding_errors])
            model_connections.append(model_conn_id)

        # Hold the model-cap lock only after any read-only source discovery.
        async def _count_models() -> int:
            r = await db.execute(select(func.count()).select_from(Model))
            return int(r.scalar() or 0)

        await enforce_import_model_cap(models_to_import, _count_models, db=db)

        existing_q = await db.execute(
            select(Model.slug).where(Model.project_id == project_id)
        )
        existing_slugs = {r[0] for r in existing_q.all()}

        for model_snap, model_conn_id in zip(bundle.get("models", []), model_connections):
            snap_model = model_snap.get("model", {})
            slug = snap_model.get("slug", "")
            all_warnings.extend(model_snap.get("warnings", []))
            for loss in model_snap.get("declared_losses", []):
                all_warnings.append(_declared_loss(slug, loss))

            # Bug-7295: inject the resolved project_connection_id into
            # placeholder data sources (by recorded connection name where
            # present) and LOG which sources were bound so the importer has
            # an auditable trail of auto-binding decisions.
            bound_sources: list[str] = []
            for ds in model_snap.get("data_sources", []):
                if not ds.get("project_connection_id"):
                    ds["project_connection_id"] = model_conn_id
                    ds_name = ds.get("name") or ds.get("id") or "(unnamed)"
                    bound_sources.append(ds_name)
            if bound_sources:
                logger.info(
                    "YAML import: auto-bound %d unbound data source(s) in "
                    "model %r to connection %s: %s",
                    len(bound_sources), slug, model_conn_id,
                    ", ".join(bound_sources),
                )
                all_warnings.append(
                    make_import_warning(
                        code="yaml_import.sources_auto_bound",
                        detail=(
                            f"Model '{slug}': auto-bound {len(bound_sources)} "
                            f"data source(s) to connection {model_conn_id}: "
                            + ", ".join(bound_sources)
                        ),
                        params={
                            "model": slug,
                            "count": len(bound_sources),
                            "sources": bound_sources,
                        },
                    )
                )

            new_model_id = _uuid.uuid4()
            try:
                rewritten, _missing = prepare_snapshot_for_import(
                    model_snap, new_model_id=new_model_id,
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail={
                    "error_code": "YAML_STRUCTURE_INVALID", "message": str(exc),
                }) from exc
            rewritten.setdefault("model", {})
            if snap_model.get("display_name"):
                rewritten["model"]["display_name"] = snap_model["display_name"]

            # F-020-19/22: headroom-safe collision suffixing + race-safe insert.
            # Bug-6291: insert_model_with_slug_retry now enforces the BI-safe
            # slug contract.  Catch the ValueError and surface a clear 422
            # naming the offending model so YAML authors know what to fix.
            try:
                new_model, candidate = await insert_model_with_slug_retry(
                    db,
                    project_id=project_id,
                    base_slug=slug,
                    existing_slugs=existing_slugs,
                    display_name=snap_model.get("display_name") or slug,
                    new_model_id=new_model_id,
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"YAML model '{slug}' has an invalid slug: {exc}. "
                        f"Rename the model in the YAML file using only "
                        f"letters, digits, and underscores (e.g. "
                        f"'sales_model' instead of 'sales-model')."
                    ),
                ) from exc
            rewritten["model"]["slug"] = candidate
            # YAML carries no fact groups (declared in ``not_exported``), and
            # the fact-population contract refuses a model whose facts have
            # none, so every YAML model with a fact table was refused. Start
            # from the suggested groups, as the dbt, Cube and AtScale imports
            # do (Bug-10327); the modeller edits them like authored groups.
            _seed_fact_groups(rewritten)

            # Bug-6291: rehydrate_into_live -> _insert_personas now
            # validates persona slugs against the BI-safe contract.
            # Catch ValueError and surface as a clear 422.
            try:
                # Bug-7982 R7: DELIBERATE non-holder. Rehydrates into a model
                # created in THIS transaction, so no other writer can reference
                # it yet and there is nothing to serialise against. Declared
                # explicitly so the runtime write guard does not report (and
                # thereby drown out) a benign wholesale rebuild.
                async with model_write_lock_exempt(
                    db, "import: wholesale rebuild into a model created in this transaction"
                ):
                    await rehydrate_into_live(
                        new_model_id, rewritten, db,
                        actor=current_user.email or current_user.user_id,
                        force_aggregate_pending=True,
                        force_pocket_stale=True,
                        preserve_destination_seed=True,
                        import_warnings=all_warnings,
                    )
            except OneFactViolationError as exc:
                raise HTTPException(status_code=422, detail={
                    "error_code": "YAML_FACT_STRUCTURE_INVALID", "message": str(exc),
                }) from exc
            except ValueError as exc:
                raise HTTPException(status_code=422, detail={
                    "error_code": "YAML_STRUCTURE_INVALID", "message": str(exc),
                }) from exc
            await audit_required(
                db, action="model.import", severity="warn",
                actor_email=current_user.email or current_user.user_id,
                target_type="model", target_id=new_model_id,
                target_name=snap_model.get("display_name") or candidate,
                detail={"project_id": str(project_id), "format": "yaml"},
            )
            # Bug-6138: importer-created models bypass create_model, so seed the
            # canonical Technical persona here too (idempotent).
            await seed_technical_persona(db, new_model_id)
            model_names.append(candidate)

        await db.commit()

        return YamlImportResponse(
            models_parsed=models_to_import,
            models_created=len(model_names),
            # Parser warnings from the bundle are free text; they are kept as
            # legacy records with their detail, never re-worded by heuristics.
            warnings=normalize_import_warnings(all_warnings, source="yaml_import"),
            model_names=model_names,
        )

    raise HTTPException(status_code=500, detail="DB session exhausted")
