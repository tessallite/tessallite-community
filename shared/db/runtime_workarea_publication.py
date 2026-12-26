"""Atomic receipt staging and runtime workarea publication."""
from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from datetime import timedelta
from typing import Any, Mapping

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shared.db.runtime import (
    ExecutionReceipt,
    ExecutionReceiptDraft,
    RuntimeDatabaseUnavailable,
    RuntimeReceiptCommitUnknown,
    RuntimeReceiptConflict,
    _commit_acknowledgement_is_uncertain,
    _validated_existing_hash,
    receipt_content_hash,
    stage_execution_receipt,
)
from shared.db.runtime_workarea_contracts import (
    CAPACITY_ID,
    WorkareaCapacity,
    WorkareaCapacityExceeded,
    WorkareaCleanupError,
    WorkareaGeneration,
    WorkareaGenerationState,
    WorkareaLimitExceeded,
    WorkareaLimits,
    WorkareaStateError,
    WorkareaUsage,
    now_utc,
    session_factory_or_default,
    uuid_value,
    workarea_limits,
)
from shared.db.runtime_workarea_lifecycle import (
    read_database_started_at,
    read_workarea_generation,
    retire_workarea_generation,
)
from shared.dry_run_write_fence import refuse_under_dry_run

logger = logging.getLogger(__name__)


def _validate_usage(usage: WorkareaUsage, limits: WorkareaLimits) -> None:
    if (
        isinstance(usage.row_count, bool)
        or not isinstance(usage.row_count, int)
        or isinstance(usage.byte_count, bool)
        or not isinstance(usage.byte_count, int)
    ):
        raise TypeError("workarea usage row and byte counts must be integers")
    if usage.row_count < 0 or usage.byte_count < 0:
        raise WorkareaLimitExceeded("workarea usage cannot be negative")
    if usage.row_count > limits.operand_max_rows:
        raise WorkareaLimitExceeded("workarea row usage exceeds the operand limit")
    if usage.byte_count > limits.operand_max_bytes:
        raise WorkareaLimitExceeded("workarea byte usage exceeds the operand limit")


async def _generation_for_finalization(
    session: AsyncSession,
    generation_id: uuid.UUID,
) -> WorkareaGeneration:
    generation = await session.get(
        WorkareaGeneration,
        generation_id,
        with_for_update=True,
    )
    if generation is None:
        raise WorkareaStateError("workarea generation metadata is missing")
    return generation


async def _cleanup_building_generations(
    generation_ids: tuple[uuid.UUID, ...],
    *,
    factory: async_sessionmaker[AsyncSession],
    limits: WorkareaLimits,
) -> None:
    for generation_id in generation_ids:
        current = await read_workarea_generation(
            generation_id,
            session_factory=factory,
        )
        if current is not None and current.state == WorkareaGenerationState.BUILDING.value:
            await retire_workarea_generation(
                generation_id,
                drop_relation=True,
                session_factory=factory,
                limits=limits,
            )


async def _read_finalized_generations(
    generation_ids: tuple[uuid.UUID, ...],
    usages: Mapping[uuid.UUID, WorkareaUsage],
    effective_draft: ExecutionReceiptDraft | None,
    *,
    factory: async_sessionmaker[AsyncSession],
) -> tuple[tuple[WorkareaGeneration, ...], ExecutionReceipt | None] | None:
    """Read back only after an uncertain transport-level final commit.

    With no staged receipt (``effective_draft`` is None) the published state
    of the generations alone shows that the commit landed.
    """
    if effective_draft is None:
        async with factory() as session:
            rows = []
            for generation_id in generation_ids:
                generation = await session.get(WorkareaGeneration, generation_id)
                usage = usages[generation_id]
                if (
                    generation is None
                    or generation.state != WorkareaGenerationState.PUBLISHED.value
                    or generation.row_count != usage.row_count
                    or generation.byte_count != usage.byte_count
                ):
                    return None
                rows.append(generation)
            return tuple(rows), None
    content = effective_draft.validate()
    expected_hash = receipt_content_hash(effective_draft.canonical_identity(content))
    async with factory() as session:
        rows: list[WorkareaGeneration] = []
        for generation_id in generation_ids:
            generation = await session.get(WorkareaGeneration, generation_id)
            if generation is None:
                return None
            if generation.state != WorkareaGenerationState.PUBLISHED.value:
                return None
            usage = usages[generation_id]
            if (
                generation.row_count != usage.row_count
                or generation.byte_count != usage.byte_count
            ):
                return None
            # Bug-10043 / EXT-R1 F05: reused PUBLISHED generations keep their
            # *original* receipt_id. Newly published ones must match this
            # request's draft. Accept either case when usage matches.
            if generation.receipt_id is None:
                return None
            if (
                generation.receipt_id != effective_draft.receipt_id
                and generation.state == WorkareaGenerationState.PUBLISHED.value
            ):
                # Reused path — original receipt retained; parent receipt
                # still verified below via effective_draft.receipt_id.
                pass
            elif generation.receipt_id != effective_draft.receipt_id:
                return None
            rows.append(generation)
        receipt = await session.get(ExecutionReceipt, effective_draft.receipt_id)
        if receipt is None:
            return None
        if _validated_existing_hash(receipt) != expected_hash:
            raise RuntimeReceiptConflict(
                f"Receipt {effective_draft.receipt_id} already contains different canonical content."
            )
        return tuple(rows), receipt


async def finalize_workarea_generations(
    usages: Mapping[Any, WorkareaUsage],
    receipt_draft: ExecutionReceiptDraft | None,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    limits: WorkareaLimits | None = None,
) -> tuple[tuple[WorkareaGeneration, ...], ExecutionReceipt | None]:
    """Publish several generations, and their receipt when it can be written.

    RULE (owner decision, Bug-11321): the receipt is an INTERNAL LOG. The
    working tables are what the answer needs, so they are published whether or
    not the receipt is. The receipt is staged in its own savepoint: when it
    cannot be written it is logged, the generations are published with no
    receipt link, and None is returned in its place. Do not make publication
    depend on the receipt again.
    """
    refuse_under_dry_run("publish runtime working tables")
    selected_limits = limits or workarea_limits()
    if not usages:
        raise WorkareaStateError("at least one workarea generation is required")
    normalized: dict[uuid.UUID, WorkareaUsage] = {}
    for generation_id, usage in usages.items():
        generation_uuid = uuid_value(generation_id, "generation_id")
        if generation_uuid in normalized:
            raise WorkareaStateError("workarea generation identity is duplicated")
        if not isinstance(usage, WorkareaUsage):
            raise TypeError("workarea finalization requires WorkareaUsage values")
        _validate_usage(usage, selected_limits)
        normalized[generation_uuid] = usage
    generation_ids = tuple(sorted(normalized, key=str))
    if receipt_draft is not None and not isinstance(receipt_draft, ExecutionReceiptDraft):
        raise TypeError("workarea finalization requires an ExecutionReceiptDraft or None")
    effective_draft = (
        None
        if receipt_draft is None
        else receipt_draft
        if receipt_draft.receipt_id is not None
        else replace(receipt_draft, receipt_id=uuid.uuid4())
    )
    staged_draft: ExecutionReceiptDraft | None = None
    factory = await session_factory_or_default(session_factory)
    try:
        async with factory() as session:
            async with session.begin():
                capacity = await session.get(
                    WorkareaCapacity,
                    CAPACITY_ID,
                    with_for_update=True,
                )
                if capacity is None:
                    raise RuntimeDatabaseUnavailable(
                        "runtime workarea capacity metadata is not initialized"
                    )
                loaded_generations: list[WorkareaGeneration] = []
                for generation_id in generation_ids:
                    loaded_generations.append(
                        await _generation_for_finalization(session, generation_id)
                    )
                generations = tuple(loaded_generations)
                building: list[WorkareaGeneration] = []
                reused: list[WorkareaGeneration] = []
                for generation in generations:
                    state = WorkareaGenerationState(generation.state)
                    if state is WorkareaGenerationState.RETIRED:
                        raise WorkareaStateError(
                            "cannot publish a retired workarea generation"
                        )
                    if state is WorkareaGenerationState.PUBLISHED:
                        # P4.2 reuse: already-published working table participates
                        # in this parent receipt without a second admission.
                        usage = normalized[generation.generation_id]
                        if (
                            generation.row_count != usage.row_count
                            or generation.byte_count != usage.byte_count
                        ):
                            raise WorkareaStateError(
                                "reused workarea generation usage does not match metadata"
                            )
                        reused.append(generation)
                        continue
                    if state is not WorkareaGenerationState.BUILDING:
                        raise WorkareaStateError(
                            "cannot publish a workarea generation being evicted"
                        )
                    building.append(generation)
                reserved_bytes = sum(int(row.reserved_bytes) for row in building)
                if building and int(capacity.reserved_bytes) < reserved_bytes:
                    raise WorkareaStateError("workarea capacity byte accounting is corrupt")
                projected_bytes = (
                    int(capacity.reserved_bytes)
                    - reserved_bytes
                    + sum(
                        normalized[row.generation_id].byte_count for row in building
                    )
                )
                if projected_bytes > selected_limits.max_bytes:
                    raise WorkareaCapacityExceeded(
                        "measured workarea usage exceeds total runtime byte capacity"
                    )
                # A generation whose build finished already released its build
                # slot and recorded its measured rows (release_workarea_build_slot).
                builds_held = sum(1 for row in building if row.row_count is None)
                if int(capacity.active_builds) < builds_held:
                    raise WorkareaStateError("workarea capacity build accounting is corrupt")
                database_started_at = await read_database_started_at(session)
                # Bug-10314: data built before a database restart is gone (UNLOGGED);
                # never publish it as valid. The request fails boundedly and the
                # cleanup sweep reclaims the generation.
                for generation in building:
                    if (
                        generation.database_started_at is not None
                        and generation.database_started_at != database_started_at
                    ):
                        raise WorkareaStateError(
                            "the runtime database restarted after this working table "
                            "was built; it was not published"
                        )
                receipt = None
                if effective_draft is not None:
                    try:
                        async with session.begin_nested():
                            receipt = await stage_execution_receipt(
                                session=session,
                                draft=effective_draft,
                            )
                        staged_draft = effective_draft
                    except Exception:  # noqa: BLE001 - an internal log never fails the answer
                        logger.warning(
                            "Receipt of a combined answer was not recorded; "
                            "its working tables are published without it",
                            exc_info=True,
                        )
                        receipt = None
                finalized_at = now_utc()
                admit_until = finalized_at + timedelta(
                    seconds=selected_limits.admit_seconds
                )
                for generation in building:
                    usage = normalized[generation.generation_id]
                    # Disposable results leave admission at publication. Give
                    # the publisher its normal commit-readback and retirement
                    # window before the sweep takes over.
                    reusable = bool(generation.semantic_fingerprint)
                    generation.state = WorkareaGenerationState.PUBLISHED.value
                    generation.reserved_bytes = usage.byte_count
                    generation.row_count = usage.row_count
                    generation.byte_count = usage.byte_count
                    generation.receipt_id = receipt.receipt_id if receipt is not None else None
                    generation.finalized_at = finalized_at
                    generation.database_started_at = database_started_at
                    generation.orphan_purge_after = None
                    generation.admit_until = admit_until if reusable else finalized_at
                    generation.purge_after = generation.admit_until + selected_limits.cleanup_grace
                    generation.last_used_at = finalized_at
                    generation.cleanup_claimed_at = None
                    generation.cleanup_retry_after = None
                # Reused generations keep their original admit_until / receipt link.
                if building:
                    capacity.reserved_bytes = projected_bytes
                    capacity.active_builds = int(capacity.active_builds) - builds_held
                    capacity.updated_at = now_utc()
                await session.flush()
        return generations, receipt
    except DBAPIError as exc:
        if _commit_acknowledgement_is_uncertain(exc):
            try:
                resolved = await _read_finalized_generations(
                    generation_ids,
                    normalized,
                    staged_draft,
                    factory=factory,
                )
            except (RuntimeReceiptConflict, RuntimeReceiptCommitUnknown):
                raise
            except Exception as read_exc:
                raise RuntimeReceiptCommitUnknown(
                    "Workarea publication acknowledgement was uncertain and "
                    "the committed receipt/generations could not be read back."
                ) from read_exc
            if resolved is not None:
                return resolved
            try:
                await _cleanup_building_generations(
                    generation_ids,
                    factory=factory,
                    limits=selected_limits,
                )
            except BaseException as cleanup_exc:
                raise WorkareaCleanupError(
                    "workarea publication acknowledgement was uncertain and cleanup failed"
                ) from cleanup_exc
            raise RuntimeReceiptCommitUnknown(
                "Workarea publication acknowledgement was uncertain; no committed "
                "receipt and published generations were found."
            ) from exc
        try:
            await _cleanup_building_generations(
                generation_ids,
                factory=factory,
                limits=selected_limits,
            )
        except BaseException as cleanup_exc:
            raise WorkareaCleanupError(
                "workarea finalization failed and reservation cleanup failed"
            ) from cleanup_exc
        raise
    except BaseException:
        try:
            await _cleanup_building_generations(
                generation_ids,
                factory=factory,
                limits=selected_limits,
            )
        except BaseException as cleanup_exc:
            raise WorkareaCleanupError(
                "workarea finalization failed and reservation cleanup failed"
            ) from cleanup_exc
        raise


async def finalize_workarea_generation(
    generation_id: Any,
    usage: WorkareaUsage,
    receipt_draft: ExecutionReceiptDraft,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    limits: WorkareaLimits | None = None,
) -> tuple[WorkareaGeneration, ExecutionReceipt | None]:
    """Publish one generation through the multi-generation atomic primitive."""
    generations, receipt = await finalize_workarea_generations(
        {generation_id: usage},
        receipt_draft,
        session_factory=session_factory,
        limits=limits,
    )
    return generations[0], receipt


__all__ = ["finalize_workarea_generation", "finalize_workarea_generations"]
