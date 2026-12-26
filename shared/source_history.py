"""Recorded source executions as optimizer demand, checked against the deployment.

Logical analysis only (architecture "Value"): an execution counts when the
fields it recorded are valid in the deployed model. No recorded execution is
re-bound or re-run through the query router.
"""
from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import Uuid, any_, cast, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import Model, QueryLog
from shared.miss_reason_taxonomy import coverage_refuting_reason_codes, reason_refutes_broader_coverage
from shared.workload_context import workload_runs
from shared.deployed_shape import AdvisorShape, recorded_fields_invalid

#: Execution ids read per statement.
_ID_BATCH = 1000


async def valid_source_execution_ids(
    db: AsyncSession, model_id: UUID, shape: AdvisorShape | None, execution_ids: Iterable[UUID],
) -> set[UUID] | None:
    """None when the deployment flags no field invalid; otherwise the ids whose
    recorded usage is all valid in the deployed model.

    The verdict holds for the deployment ``shape`` was read from: once the
    model has been deployed again, no execution counts until the caller reads
    the new deployment.
    """
    if shape is None or not shape.has_invalid_workload_fields:
        return None
    ids = list(dict.fromkeys(execution_ids))
    generation = (await db.execute(
        select(Model.deployed_version_id, Model.deploy_epoch).where(Model.id == model_id)
    )).one_or_none()
    if not ids or generation is None or (str(generation[0]), int(generation[1] or 0)) != (
        str(shape.version_id), shape.deploy_epoch,
    ):
        return set()
    valid: set[UUID] = set()
    for start in range(0, len(ids), _ID_BATCH):
        batch = ids[start:start + _ID_BATCH]
        rows = (await db.execute(
            workload_runs(model_id).where(QueryLog.id == any_(cast(batch, ARRAY(Uuid))))
        )).all()
        bad = {row.query_log_id for row in rows
               if recorded_fields_invalid(shape, row.binding_facts, row.required_grain, require_usage=True)}
        valid.update(row.query_log_id for row in rows if row.query_log_id not in bad)
    return valid


def valid_execution_filter(valid_ids: set[UUID] | None):
    if valid_ids is None:
        return ()
    return (QueryLog.id == any_(cast(list(valid_ids), ARRAY(Uuid))),)


def execution_refutes_coverage(bind: dict | None, route: dict | None) -> bool:
    """Read a recorded population refusal from an eligible execution's evidence."""
    reason = bind.get("counted_miss_reason") if isinstance(bind, dict) else None
    if isinstance(reason, str) and reason_refutes_broader_coverage(reason):
        return True
    skips = route.get("aggregate_skipped_reasons") if isinstance(route, dict) else None
    return isinstance(skips, list) and any(
        isinstance(code, str) and code in coverage_refuting_reason_codes() for code in skips
    )
