"""P4.2 — working-table physical selection checks.

Authority: ``work/tessallite-2-0-migration-plan.md`` P4.2 / Working tables.

Immediately before choosing a published workarea relation, verify it still
exists, is readable, and has the expected columns. A planning-time miss is a
missed saved result (caller tries another exact route). A miss after execution
has started is a bounded database-table error — never empty/partial rows.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Sequence

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.runtime_workarea_contracts import WorkareaColumn
from shared.postgres_collation import COLUMN_COLLATION_CATALOGUE, COLLATION_DEFINITION, PostgresCollation
from shared.saved_result_physical_probe import (
    PhysicalProbeResult,
    PhysicalProbeStatus,
    probe_postgresql_relation_columns,
)


class WorkareaSelectionStatus(str, Enum):
    OK = "ok"
    MISSING = "missing"
    SCHEMA_MISMATCH = "schema_mismatch"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class WorkareaSelectionVerdict:
    status: WorkareaSelectionStatus
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.status is WorkareaSelectionStatus.OK

    @property
    def planning_miss(self) -> bool:
        """True when the planner must try another exact route."""
        return self.status in (
            WorkareaSelectionStatus.MISSING,
            WorkareaSelectionStatus.SCHEMA_MISMATCH,
        )


class WorkareaRelationGoneError(RuntimeError):
    """Bounded error when a working table disappears after execution starts."""

    def __init__(self, relation_name: str, *, detail: str | None = None) -> None:
        self.relation_name = relation_name
        message = (
            f"Working table {relation_name!r} disappeared after execution started"
        )
        if detail:
            message = f"{message}: {detail}"
        super().__init__(message)


class WorkareaPhysicalSelectionError(RuntimeError):
    """Planning-time miss: working table not selectable; try another route."""

    def __init__(
        self,
        relation_name: str,
        *,
        status: WorkareaSelectionStatus,
        reason: str | None = None,
    ) -> None:
        self.relation_name = relation_name
        self.status = status
        self.reason = reason
        super().__init__(
            f"Working table {relation_name!r} not selectable ({status.value}"
            + (f": {reason}" if reason else "")
            + ")"
        )


def expected_workarea_column_names(
    columns: Sequence[WorkareaColumn] | Iterable[WorkareaColumn],
) -> frozenset[str]:
    return frozenset(str(column.name) for column in columns)


def evaluate_workarea_probe(
    probe: PhysicalProbeResult,
    *,
    expected_columns: frozenset[str] | set[str] | None = None,
) -> WorkareaSelectionVerdict:
    """Map a live probe (+ optional expected columns) to a selection verdict."""
    if probe.status is PhysicalProbeStatus.MISSING:
        return WorkareaSelectionVerdict(
            status=WorkareaSelectionStatus.MISSING,
            reason="physical_identity_missing",
        )
    if probe.status is PhysicalProbeStatus.UNAVAILABLE:
        return WorkareaSelectionVerdict(
            status=WorkareaSelectionStatus.UNAVAILABLE,
            reason="physical_probe_unavailable",
        )
    live = probe.columns or frozenset()
    if expected_columns is not None:
        missing = frozenset(expected_columns) - live
        if missing:
            return WorkareaSelectionVerdict(
                status=WorkareaSelectionStatus.SCHEMA_MISMATCH,
                reason="physical_schema_mismatch",
            )
    return WorkareaSelectionVerdict(status=WorkareaSelectionStatus.OK)


async def select_workarea_relation(
    db: AsyncSession,
    relation_name: str,
    *,
    expected_columns: Sequence[WorkareaColumn] | Iterable[WorkareaColumn] | None = None,
    default_schema: str = "workarea",
) -> WorkareaSelectionVerdict:
    """Selection-time check for one working-table relation.

    ``relation_name`` is the bare generation relation (``operand_<hex>``);
    physical identity is ``workarea.<relation_name>``.
    """
    qualified = relation_name
    if "." not in relation_name:
        qualified = f"{default_schema}.{relation_name}"
    columns = tuple(expected_columns) if expected_columns is not None else None
    expected = expected_workarea_column_names(columns) if columns is not None else None
    probe = await probe_postgresql_relation_columns(
        db,
        qualified,
        default_schema=default_schema,
    )
    verdict = evaluate_workarea_probe(probe, expected_columns=expected)
    if not verdict.ok:
        return verdict
    comparisons = {column.name: column.collation for column in columns or () if column.collation is not None}
    if not comparisons:
        return verdict
    try:
        async with db.begin_nested():
            rows = (await db.execute(text(f"""
                SELECT a.attname, {COLLATION_DEFINITION}
                {COLUMN_COLLATION_CATALOGUE}
                WHERE c.oid = pg_catalog.to_regclass(:relation)
                  AND a.attnum > 0 AND NOT a.attisdropped
                  AND a.atttypid = 'pg_catalog.text'::pg_catalog.regtype
                """), {"relation": qualified})).mappings()
            live = {row["attname"]: PostgresCollation.from_catalogue(row) for row in rows}
    except SQLAlchemyError:
        return WorkareaSelectionVerdict(WorkareaSelectionStatus.UNAVAILABLE, "physical_probe_unavailable")
    if any(live.get(name) != proof for name, proof in comparisons.items()):
        return WorkareaSelectionVerdict(WorkareaSelectionStatus.SCHEMA_MISMATCH, "physical_schema_mismatch")
    return verdict


def covering_aggregate_blocks_workarea_admission(
    *,
    covering_aggregate_ready: bool,
) -> bool:
    """P4.2: a ready covering aggregate stops new working-table admission."""
    return bool(covering_aggregate_ready)



def schema_fingerprint_for_columns(
    columns: Sequence[WorkareaColumn] | Iterable[WorkareaColumn],
) -> str:
    """Stable hash of working-table columns and their text comparison."""
    parts = []
    for column in columns:
        name = str(getattr(column, "name", "") or "").strip()
        kind = str(getattr(column, "sql_type", "") or getattr(column, "data_type", "") or "").strip()
        if not name:
            continue
        collation = getattr(column, "collation", None)
        suffix = "" if collation is None else ":" + json.dumps([collation.name, collation.definition])
        parts.append(f"{name}:{kind.upper()}{suffix}")
    payload = "\n".join(sorted(parts))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalize_semantic_fingerprint(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    # Accept raw fingerprints or hex digests; keep at most 64 chars for the column.
    return text[:64]

__all__ = [
    "WorkareaPhysicalSelectionError",
    "WorkareaRelationGoneError",
    "WorkareaSelectionStatus",
    "WorkareaSelectionVerdict",
    "covering_aggregate_blocks_workarea_admission",
    "evaluate_workarea_probe",
    "expected_workarea_column_names",
    "normalize_semantic_fingerprint",
    "schema_fingerprint_for_columns",
    "select_workarea_relation",
]
