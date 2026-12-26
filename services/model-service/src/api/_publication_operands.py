"""Resolve shared-calculation operands at the publication boundary."""
from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import Model, ModelVersion
from shared.deploy_resolver_core import snapshot_has_shape
from shared.model_snapshot.import_contracts import SnapshotSchemaError
from shared.model_snapshot.preflight import validate_snapshot_structure, validate_snapshot_variant_eligibility
from shared.recipes.schema import SemanticProgramReferenceError, published_composite_program
from shared.schemas.measure_kinds import is_composite
from shared.semantic.model_validator import snapshot_measure_structure, snapshot_operand_problem


async def validate_publication_operands(
    db: AsyncSession, model: Model, snapshot: dict,
) -> None:
    """Check remote operands under the same transaction as the pointer write.

    The caller has checked declaration shape and the selected model's operands.
    Keep the remote deployment pointers stable until the home pointer commits.
    """
    declarations = snapshot.get("semantic_programs") or []
    composite_ids = set()
    for measure in snapshot.get("measures") or []:
        if is_composite(measure):
            program_id = measure["semantic_program_id"]
            try:
                published_composite_program(declarations, program_id=program_id, measure_id=measure.get("id"))
            except SemanticProgramReferenceError as exc:
                raise SnapshotSchemaError(f"Composite measure '{measure.get('name')}': {exc}.") from exc
            composite_ids.add(str(program_id))
    external = []
    for declaration in declarations:
        for operand in (declaration.get("semantic_program") or {}).get("operands", []):
            operand_model_id = UUID(str(operand["model_id"]))
            if operand_model_id != model.id:
                external.append((declaration, operand, operand_model_id))
    if not external:
        return

    try:
        # Reserve the home pointer first. Concurrent publications then fail
        # promptly rather than each holding a share of the other's home row.
        await db.execute(
            select(Model.id).where(Model.id == model.id, Model.project_id == model.project_id)
            .with_for_update(key_share=True, nowait=True)
        )
        remote_models = {
            row.id: row for row in (await db.execute(
                select(
                    Model.id, Model.deployed_version_id, Model.last_published_version_id,
                    ModelVersion.snapshot_json,
                )
                .outerjoin(ModelVersion, and_(
                    ModelVersion.id == func.coalesce(
                        Model.deployed_version_id, Model.last_published_version_id,
                    ),
                    ModelVersion.model_id == Model.id,
                    ModelVersion.snapshot_unavailable.is_distinct_from(True),
                ))
                .where(Model.project_id == model.project_id, Model.id.in_({entry[2] for entry in external}))
                .order_by(Model.id)
                .with_for_update(read=True, nowait=True, of=Model)
            )).all()
        }
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "55P03":
            raise
        raise HTTPException(
            status_code=503, detail="An operand model is being changed. Retry publication."
        ) from exc

    structures = {}
    for declaration, operand, remote_id in external:
        remote = remote_models.get(remote_id)
        label = declaration.get("name") or declaration.get("id")
        prefix = f"Shared calculation '{label}', operand '{operand['name']}'"
        if remote is None:
            raise SnapshotSchemaError(f"{prefix}: model is missing from this project.")
        has_composite_home = (
            declaration.get("home_measure_id") is not None
            or str(declaration.get("id")) in composite_ids
        )
        if remote.deployed_version_id is None and has_composite_home:
            raise SnapshotSchemaError(f"{prefix}: publish the operand model first.")
        if remote_id not in structures:
            try:
                pinned = remote.snapshot_json
                if remote.deployed_version_id is None and remote.last_published_version_id is None:
                    # A standalone calculation can publish before its peer.
                    # Use the peer's last publication, or its latest immutable
                    # save if it has never published. Serving requires deployment.
                    pinned = (await db.execute(
                        select(ModelVersion.snapshot_json)
                        .where(
                            ModelVersion.model_id == remote_id,
                            ModelVersion.snapshot_unavailable.is_distinct_from(True),
                        )
                        .order_by(ModelVersion.version_number.desc())
                        .limit(1)
                    )).scalar_one_or_none()
                if not isinstance(pinned, dict) or not snapshot_has_shape(pinned, "measures"):
                    raise SnapshotSchemaError("the operand model has no usable version snapshot.")
                validate_snapshot_structure(pinned)
            except SnapshotSchemaError as exc:
                raise SnapshotSchemaError(f"{prefix}: {exc}") from exc
            structures[remote_id] = (pinned, snapshot_measure_structure(pinned))
        pinned, structure = structures[remote_id]
        if reason := snapshot_operand_problem(structure, operand):
            raise SnapshotSchemaError(f"{prefix}: {reason}.")
        try:
            await validate_snapshot_variant_eligibility(
                pinned, action="published", measure_ids={str(mid) for mid in operand["measure_ids"]},
            )
        except SnapshotSchemaError as exc:
            raise SnapshotSchemaError(f"{prefix}: {exc}") from exc
