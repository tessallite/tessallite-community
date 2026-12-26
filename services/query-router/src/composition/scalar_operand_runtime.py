"""Scalar view of the existing composite workarea owner.

Binding/routing and pre-source reuse belong to the selected-program API seam.
Zero-key staging, secured generations, combination, cleanup and final-answer
retention belong to row_aligned_runtime, including ungrouped totals (Bug-11082).
"""
from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shared.db.runtime_workarea import (
    WorkareaColumn,
    WorkareaLimits,
    WorkareaReservation,
    WorkareaUsage,
)
from src.composition.row_aligned_contract import ROW_ALIGNED_VALUE_COLUMN, refuse
from src.composition.row_aligned_runtime import stage_and_combine_row_aligned_operands
from src.composition.semantic_program import PreparedSemanticProgram

if TYPE_CHECKING:
    from src.api.query_contracts import DeferredExecutionEvidence


SCALAR_OPERAND_COLUMN = ROW_ALIGNED_VALUE_COLUMN


@dataclass(frozen=True, slots=True)
class ScalarOperandRuntimeResult:
    """Unpublished total, with the same generations as the common workarea."""

    output_value: Decimal | int | None
    output_column: WorkareaColumn
    reservations: tuple[WorkareaReservation, ...]
    usages: Mapping[uuid.UUID, WorkareaUsage]
    evidence: tuple["DeferredExecutionEvidence", ...]
    staging_elapsed_ms: int
    combine_elapsed_ms: int
    output_descriptors: tuple[Mapping[str, Any], ...] = ()


async def stage_and_combine_scalar_operands(
    program: PreparedSemanticProgram,
    evidence: Sequence["DeferredExecutionEvidence"],
    request_id: Any,
    tenant_id: str,
    project_id: Any,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    limits: WorkareaLimits | None = None,
) -> ScalarOperandRuntimeResult:
    """Keep the scalar caller contract; use the existing zero-key owner."""
    declaration = getattr(getattr(program, "selected", None), "semantic_program", None)
    output = declaration.get("output") if isinstance(declaration, Mapping) else None
    if not isinstance(output, Mapping) or output.get("shape") not in {"scalar", "measure"}:
        raise refuse("the pinned output declaration must have scalar or measure shape")
    runtime = await stage_and_combine_row_aligned_operands(
        program, evidence, request_id, tenant_id, project_id,
        session_factory=session_factory,
        limits=limits,
    )
    # The common owner validates exactly one typed row for a declared total,
    # including NULL, before leaving its cleanup-protected execution boundary.
    return ScalarOperandRuntimeResult(
        output_value=runtime.rows[0][runtime.output_column.name],
        output_column=runtime.output_column,
        reservations=runtime.reservations,
        usages=runtime.usages,
        evidence=runtime.evidence,
        staging_elapsed_ms=runtime.staging_elapsed_ms,
        combine_elapsed_ms=runtime.combine_elapsed_ms,
        output_descriptors=runtime.output_descriptors,
    )


__all__ = [
    "SCALAR_OPERAND_COLUMN",
    "ScalarOperandRuntimeResult",
    "stage_and_combine_scalar_operands",
]
