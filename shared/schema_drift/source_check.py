"""Live source check for a model, and the table-presence record it shares with
the scheduled drift check (Bug-8484).

The Model Health tab's "Re-check model" button must do more than replay the
last scheduler scan: it must actually contact the source.
``queue_model_source_check`` probes every source table a model registers
THROUGH the query router (never a direct source connection — gateway-only
access), each distinct physical table once, a bounded number at a time and
within one overall time budget, after the caller's metadata transaction has
ended. The result states how many of the model's tables were checked and how
many were not, so a partial check is never reported as a complete one.

A confirmed-absent table is recorded as a ``table_removed``
``SchemaChangeEvent``. One absence is recorded once: acknowledging the event
does not let the next check record it again. The absence ends when the source
answers for the table again; only then can a later absence be recorded. Both
writers, this check and the scheduler's drift job, use
``record_missing_table`` and ``record_table_present``.

Answers are ordered by when the source was asked, not by when a writer gets
to record them. Each probe takes a tenant ordering mark before it is sent and
another after its answer arrives (``observation_mark``). An answer changes the
recorded state of a table only when its first mark is later than the mark
taken after the last accepted answer arrived, which proves the source ran it
later (``accept_observation``). An answer that agrees with the recorded state
counts as checked; one that contradicts it without that proof is discarded,
and the next check decides.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.config.settings import get_settings
from shared.connection_scope import (
    CrossProjectConnectionError,
    assert_connection_in_project,
)
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    SOURCE_OBSERVATION_MARK, DataSource, Model, ModelTable, ProjectConnection,
    SchemaChangeEvent, SourceObservation,
)
from shared.db.transaction_release import release_read_only_transaction
from shared.source_table_probe import (
    SourceTableNotFoundError,
    verify_source_table_exists,
)

logger = logging.getLogger(__name__)

#: Key written into a ``table_removed`` event's detail when its table is seen again.
_RETURNED_AT = "returned_at"


class SourceTableIdentity(NamedTuple):
    source_id: UUID
    physical_name: str
    connection_id: UUID
    connection_revision: datetime


async def source_check_targets(
    db: AsyncSession, model: Model,
) -> tuple[int, dict[SourceTableIdentity, tuple[ProjectConnection, list[UUID]]]]:
    """Group owned registrations so aliases share one probe and one recorded state."""
    tables = (await db.execute(
        select(ModelTable)
        .options(
            selectinload(ModelTable.source).selectinload(DataSource.project_connection)
        )
        .where(ModelTable.model_id == model.id)
        .execution_options(populate_existing=True)
    )).scalars().all()

    # Aliases of one physical table share a source and a physical name: one probe.
    targets: dict[SourceTableIdentity, tuple[ProjectConnection, list[UUID]]] = {}
    for table in tables:
        source = table.source
        conn = source.project_connection if source is not None else None
        if conn is None:
            continue
        # Fail-closed cross-project guard: never probe a live source through a
        # connection that belongs to a different project than the owning model.
        try:
            assert_connection_in_project(conn, model.project_id)
        except CrossProjectConnectionError:
            logger.error(
                "Source check: skipping table %s — its connection belongs to a "
                "different project than model %s (rejected fail-closed)",
                table.physical_name, model.id,
            )
            continue
        identity = SourceTableIdentity(table.source_id, table.physical_name, conn.id, conn.updated_at)
        targets.setdefault(identity, (conn, []))[1].append(table.id)

    await release_read_only_transaction(db)
    return len(tables), targets


async def observation_mark(db: AsyncSession) -> int:
    """The next tenant ordering mark; take one before a probe is sent and one after it answers.

    Marks come from one sequence for every process, so a probe whose first
    mark is greater than another probe's answer mark was sent after that
    answer had arrived.
    """
    mark = await db.scalar(select(SOURCE_OBSERVATION_MARK.next_value()))
    await release_read_only_transaction(db)
    return mark


async def accept_observation(
    db: AsyncSession, identity: SourceTableIdentity, *, sent_after: int, answered_by: int,
    present: bool, table_ids: list[UUID],
    registrations: dict[UUID, tuple[ModelTable, SourceTableIdentity]],
) -> tuple[list[ModelTable], bool]:
    """Decide whether an authoritative answer counts, and whether it is the newest.

    Returns the still-current registrations the answer covers (empty when it
    is discarded) and whether it demonstrably follows the last accepted
    answer, in which case the caller records its verdict and columns.

    The caller holds the model definition lock, which serializes every writer
    of a source's record, and has re-read ``registrations`` under it: a
    registration or connection edit discards the answer. ``sent_after`` is
    the mark taken before the probe was sent, ``answered_by`` a mark taken
    after its answer arrived.

    - No recorded state, or ``sent_after`` is later than the recorded
      ``answered_by``: the source ran this probe after the recorded answer,
      so this answer becomes the recorded state.
    - Otherwise the order on the source is unknown. An answer that agrees
      with the recorded verdict counts as checked and widens the recorded
      span, so a later contradiction must follow it too. A contradicting
      answer is discarded.
    """
    confirmed = [
        registrations[key][0] for key in table_ids
        if key in registrations and registrations[key][1] == identity
    ]
    if not confirmed:
        return [], False
    record = await db.get(
        SourceObservation, (identity.source_id, identity.physical_name), populate_existing=True,
    )
    if record is None:
        db.add(SourceObservation(
            source_id=identity.source_id, physical_name=identity.physical_name,
            answered_by=answered_by, present=present,
        ))
        await db.flush()
        return confirmed, True
    if sent_after > record.answered_by:
        record.answered_by, record.present = answered_by, present
        return confirmed, True
    if present != record.present:
        return [], False
    record.answered_by = max(record.answered_by, answered_by)
    return confirmed, False


async def load_locked_source_tables(
    db: AsyncSession, model: Model, table_ids: list[UUID],
) -> dict[UUID, tuple[ModelTable, SourceTableIdentity]]:
    """Reload registrations under the model lock and hold their connection revisions.

    Connection edits use their own transaction. Take shared locks on the
    connection rows in connection ID order, as refresh finalization does.
    """
    rows = (await db.execute(
        select(ModelTable, ProjectConnection.id, ProjectConnection.updated_at)
        .join(DataSource, DataSource.id == ModelTable.source_id)
        .join(ProjectConnection, ProjectConnection.id == DataSource.project_connection_id)
        .where(
            ModelTable.model_id == model.id,
            DataSource.model_id == model.id,
            ProjectConnection.project_id == model.project_id,
            ModelTable.id.in_(table_ids),
        )
        .order_by(ProjectConnection.id)
        .with_for_update(read=True, of=ProjectConnection)
        .execution_options(populate_existing=True)
    )).all()
    return {
        table.id: (
            table, SourceTableIdentity(table.source_id, table.physical_name, connection_id, revision),
        )
        for table, connection_id, revision in rows
    }


@dataclass(frozen=True)
class SourceCheckResult:
    """How many of a model's registered tables the live check reached.

    A table is checked when its source answered, present or absent. It is not
    checked when it has no usable connection, its probe failed or ran out of
    time, its registration changed while the source was being checked, or its
    answer contradicts another check's answer that the source may have given
    later (``accept_observation``).
    """

    tables_checked: int = 0
    tables_not_checked: int = 0

    @property
    def complete(self) -> bool:
        """Every registered table was checked (and the model has at least one)."""
        return self.tables_checked > 0 and self.tables_not_checked == 0


async def queue_model_source_check(
    db: AsyncSession,
    *,
    model_id,
    tenant_id: str = "",
) -> SourceCheckResult:
    """Probe every source table of ``model_id`` against the live source.

    The caller commits its own writes before calling: this function ends the
    read-only transaction it opens before the probes wait on the source, then
    records the answers under the model definition lock in a new transaction
    the caller commits.
    """
    model = await db.get(Model, model_id)
    if model is None:
        return SourceCheckResult()

    total, targets = await source_check_targets(db, model)
    answers, answered_by = await _probe_tables(
        db,
        {key: conn for key, (conn, _group) in targets.items()},
        model_id=model_id, tenant_id=tenant_id,
    )

    if not answers:
        return SourceCheckResult(tables_not_checked=total)

    # Re-read before recording the answers. The model or a source connection
    # could have changed while no metadata transaction was open.
    await acquire_model_definition_lock(db, model_id)
    model = await db.get(Model, model_id, populate_existing=True)
    if model is None:
        return SourceCheckResult(tables_not_checked=total)
    registrations = await load_locked_source_tables(
        db, model, [table_id for key in answers for table_id in targets[key][1]],
    )
    checked = 0
    for identity, (sent_after, present) in answers.items():
        confirmed, newest = await accept_observation(
            db, identity, sent_after=sent_after, answered_by=answered_by, present=present,
            table_ids=targets[identity][1], registrations=registrations,
        )
        checked += len(confirmed)
        if not newest:
            continue
        if present:
            await record_table_present(db, confirmed[0])
        else:
            await record_missing_table(db, confirmed[0], origin="manual_revalidate")
    return SourceCheckResult(tables_checked=checked, tables_not_checked=total - checked)


async def _probe_tables(
    db: AsyncSession, targets: dict[SourceTableIdentity, ProjectConnection], *, model_id, tenant_id: str,
) -> tuple[dict[SourceTableIdentity, tuple[int, bool]], int]:
    """Each answer with the mark taken before its probe was sent, and one mark taken after all answers.

    Only the producer uses the metadata session. Workers wait solely on the source.
    """
    settings = get_settings()
    answers: dict[SourceTableIdentity, tuple[int, bool]] = {}

    async def probe(key: SourceTableIdentity, conn: ProjectConnection, sent_after: int) -> None:
        try:
            await verify_source_table_exists(
                key.physical_name, conn,
                model_id=model_id, source_id=key.source_id, tenant_id=tenant_id,
            )
        except SourceTableNotFoundError:
            answers[key] = (sent_after, False)
        except Exception as exc:  # An unavailable probe cannot supersede an answer.
            logger.warning("Source check: probe failed for table %s: %s", key.physical_name, exc)
        else:
            answers[key] = (sent_after, True)

    pending: set[asyncio.Task[None]] = set()
    budget = asyncio.timeout(settings.SOURCE_CHECK_TOTAL_TIMEOUT_SECONDS)
    try:
        async with budget:
            for key, conn in targets.items():
                if len(pending) >= settings.SOURCE_CHECK_CONCURRENCY:
                    _, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                sent_after = await observation_mark(db)
                pending.add(asyncio.create_task(probe(key, conn, sent_after)))
            if pending:
                await asyncio.wait(pending)
    except TimeoutError:
        if not budget.expired():
            raise
        logger.warning("Source check: probe time budget exhausted for model %s", model_id)
    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    if budget.expired():
        # Admission itself may have timed out during a metadata read.
        await db.rollback()
    if not answers:
        return answers, 0
    # Every answer has arrived before this mark. A later mark per answer
    # only narrows the span, so one mark is enough to stay correct.
    return answers, await observation_mark(db)


def _open_absences(table: Any):
    """``table_removed`` events of this registration whose table was not seen since."""
    return select(SchemaChangeEvent).where(
        SchemaChangeEvent.model_id == table.model_id,
        SchemaChangeEvent.source_id == table.source_id,
        SchemaChangeEvent.table_name == table.physical_name,
        SchemaChangeEvent.change_type == "table_removed",
        ~SchemaChangeEvent.detail.has_key(_RETURNED_AT),
    )


async def record_missing_table(
    db: AsyncSession, table: Any, *, origin: str | None = None,
) -> SchemaChangeEvent | None:
    """Record a confirmed-absent source table once per absence; the new event or None.

    An absence already recorded, acknowledged or not, is not recorded again
    until the source has answered for the table (``record_table_present``).
    The caller owns the commit.
    """
    existing = (await db.execute(
        _open_absences(table).with_only_columns(SchemaChangeEvent.id).limit(1)
    )).scalar_one_or_none()
    if existing is not None:
        return None
    detail = {"reason": "source_table_not_found"}
    if origin:
        detail["origin"] = origin
    event = SchemaChangeEvent(
        model_id=table.model_id,
        source_id=table.source_id,
        table_name=table.physical_name,
        change_type="table_removed",
        is_breaking=True,
        detail=detail,
        detected_at=datetime.now(timezone.utc),
    )
    db.add(event)
    await db.flush()
    return event


async def record_table_present(db: AsyncSession, table: Any) -> None:
    """End every recorded absence of a table whose source answered for it.

    The events stay as they are for the modeller (acknowledged or not); their
    detail records when the table was seen again. The caller owns the commit.
    """
    events = (await db.execute(_open_absences(table))).scalars().all()
    if not events:
        return
    seen = datetime.now(timezone.utc).isoformat()
    for event in events:
        event.detail = {**(event.detail or {}), _RETURNED_AT: seen}
