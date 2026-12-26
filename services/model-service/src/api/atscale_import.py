"""AtScale SML import endpoint.

POST /projects/{project_id}/import/atscale — accepts AtScale SML zip,
parses SML objects and persists them into the target project.
"""
from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel

from shared.auth.middleware import CurrentUser, require_tenant_admin
from shared.db.session import get_tenant_db
from shared.importers.atscale_mapper import MapResult, map_atscale_to_tessallite
from shared.importers.atscale_parser import SmlParseError, parse_sml_project
from shared.importers.import_warnings import (
    ImportWarningResponse,
    normalize_import_warnings,
)
from src.api._file_import_persist import persist_import_bundle
from src.api._file_import_upload import read_yaml_upload
from src.licensing_guard import enforce_demo_source_locked

logger = logging.getLogger(__name__)
router = APIRouter()


class AtScaleImportResponse(BaseModel):
    models_parsed: int
    models_created: int
    model_names: list[str]
    warnings: list[ImportWarningResponse]
    bundle: dict[str, Any]


@router.post(
    "/projects/{project_id}/import/atscale",
    response_model=AtScaleImportResponse,
    tags=["atscale-import"],
)
async def import_atscale_sml(
    project_id: UUID,
    file: UploadFile = File(...),
    # Bug-7309: preview. When true, the loss/warning report is returned after
    # every check of the real import, WITHOUT persisting anything
    # (models_created=0) so the admin can review what would not transfer before
    # committing. Plain bool default (not Query(...)) so a direct in-process call
    # of this handler still defaults to False rather than a truthy FieldInfo.
    dry_run: bool = False,
    # Lane 9 import parameters: target model name (single-model files) and an
    # existing project connection to bind instead of a placeholder.
    model_name: str | None = None,
    connection_id: UUID | None = None,
    current_user: CurrentUser = Depends(require_tenant_admin),
):
    await enforce_demo_source_locked(current_user.tenant_id)

    files, _is_zip = await read_yaml_upload(
        file,
        single_file_allowed=False,
        wrong_type_detail="Upload must be a .zip file containing an AtScale SML project directory",
        # combined/ holds convenience aggregations that duplicate the objects
        # already present in the individual files.
        skip_dirs=frozenset({"__MACOSX", "combined"}),
    )
    try:
        parsed = parse_sml_project(files)
    except SmlParseError as exc:
        raise HTTPException(
            status_code=422,
            detail={"errors": exc.errors},
        )

    result: MapResult = map_atscale_to_tessallite(parsed)

    async for db in get_tenant_db(current_user.tenant_id):
        model_names = await persist_import_bundle(
            db,
            project_id=project_id,
            bundle=result.bundle,
            warnings=result.warnings,
            source="atscale",
            source_label="AtScale",
            actor=current_user.email or current_user.user_id,
            model_name=model_name,
            connection_id=connection_id,
            dry_run=dry_run,
        )
        return AtScaleImportResponse(
            models_parsed=len(result.bundle.get("models", [])),
            models_created=0 if dry_run else len(model_names),
            model_names=model_names,
            warnings=normalize_import_warnings(result.warnings, source="atscale"),
            bundle=result.bundle,
        )

    raise HTTPException(status_code=500, detail="DB session exhausted")
