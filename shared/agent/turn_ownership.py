"""Who may complete an agent turn, and the recovery of turns whose processes ended.

One contract for every writer of an unfinished turn in the agent service
(reservation, re-run, persistence, judge verdict, error finalisation) and for
restart recovery, which runs at every agent-service start and on the
scheduler's recurring reconciliation.

A turn records ``owner_process_ids``: every process allowed to complete it
(``shared/process_presence.py``). Its creator is the first. A process that
re-runs it under the same idempotency key (the loser of a concurrent first
attempt, or a retry after the stale cutoff) joins the set atomically while the
turn is still ``streaming``: concurrent computation into one durable turn is
the accepted contract, and the last legitimate writer wins. A turn that has
reached ``judge_pending`` admits no further computation: it awaits the
verdict on the answer already stored. Every write locks the row and applies
only while the writer is in the set.

Recovery closes an unfinished turn only when every owner's process has ended,
and decides that inside the same UPDATE, so a join committed first keeps the
turn open. It empties the set: no late writer, including one whose presence
connection was lost before it noticed, can replace the recovery outcome. A
turn with no recorded owners (NULL) was written before ownership was
recorded (only the agent service writes turns, always after taking its
presence); an agent-service start closes it, and so does the scheduler's
recurring pass, for a tenant the start could not reach.
"""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import and_, cast, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.ext.asyncio import AsyncSession

from shared.core_restart import REASON, abandoned_owners, active_tenant_slugs
from shared.db.models import AgentConversation, AgentTurn
from shared.process_presence import current_owner

logger = logging.getLogger(__name__)

UNFINISHED = ("streaming", "judge_pending")
# A deferred review covers answers and planner-written clarifications and refusals.
RELEASED = ("ok", "clarify", "refused")
_OWNERS = ARRAY(UUID(as_uuid=True))
RESTART_ANSWER = REASON + ". Please try again."


class TurnClosed(RuntimeError):
    """This process may no longer write the turn: recovery closed it."""


def may_write(turn: AgentTurn) -> bool:
    """Whether this process is allowed to write ``turn``'s outcome.

    A process without a presence (a tool, a test) is outside restart recovery
    and keeps the ordinary behaviour; so does a turn with no recorded owners.
    """
    me = current_owner()
    if me is None or turn.owner_process_ids is None:
        return True
    return me in turn.owner_process_ids


async def lock_for_write(db: AsyncSession, *criteria: Any) -> AgentTurn | None:
    """Lock the turn matching ``criteria`` for a write by this process.

    None when no turn matches; ``TurnClosed`` when one does but this process
    is not, or no longer, one of its owners. The row lock is held until the
    caller's transaction ends, so recovery cannot close the turn in between.
    """
    turn = (await db.execute(
        select(AgentTurn).where(*criteria).with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if turn is not None and not may_write(turn):
        raise TurnClosed(f"turn {turn.id} was closed for this process")
    return turn


async def lock_conversation(db: AsyncSession, conversation_id: Any) -> None:
    """Writers of both rows lock the conversation first, then the turn.

    Admission and feedback already lock the active conversation. Answer
    persistence must reacquire it after the reservation transaction ends.
    Turn-only writers (verdict, recovery and failure) need no parent lock.
    """
    await db.execute(
        select(AgentConversation.id)
        .where(AgentConversation.id == conversation_id)
        .with_for_update()
    )


async def touch_conversation_activity(db: AsyncSession, conversation_id: Any) -> None:
    """Record conversation activity inside the caller's locked transaction.

    Called atomically with turn admission (new placeholder or stale-turn
    takeover) while the conversation row lock is held, so inactivity retention
    cannot soft-delete a conversation that has just accepted new work.
    """
    await db.execute(
        update(AgentConversation)
        .where(
            AgentConversation.id == conversation_id,
            AgentConversation.deleted_at.is_(None),
        )
        .values(last_active_at=func.clock_timestamp())
        .execution_options(synchronize_session=False)
    )


async def join_turn(db: AsyncSession, turn: AgentTurn) -> bool:
    """Make this process an owner of a streaming turn it will re-run.

    The status check, the join, and the conversation activity update are one
    transaction, committed at once so recovery sees the new owner and retention
    sees the renewed activity. False when the turn is no longer ``streaming``
    (its answer awaits the verdict, it finished, or recovery closed it):
    ``turn`` is then reloaded from the database so the caller replays its
    current state instead of re-running it.
    """
    conversation_id = getattr(turn, "conversation_id", None)
    me = current_owner()
    if me is None:
        # A process without a presence (a tool, a test) is outside restart
        # recovery and keeps the ordinary reservation behaviour, while still
        # recording renewed conversation activity atomically.
        if conversation_id is not None:
            await touch_conversation_activity(db, conversation_id)
            await db.commit()
        return True
    mine = literal(me, UUID(as_uuid=True))
    current = func.coalesce(AgentTurn.owner_process_ids, cast([], _OWNERS))
    joined = await db.execute(
        update(AgentTurn)
        .where(AgentTurn.id == turn.id, AgentTurn.status == "streaming")
        .values(owner_process_ids=func.array_append(
            func.array_remove(current, mine, type_=_OWNERS), mine, type_=_OWNERS,
        ))
        .execution_options(synchronize_session=False)
    )
    if joined.rowcount > 0 and conversation_id is not None:
        await touch_conversation_activity(db, conversation_id)
    await db.commit()
    if joined.rowcount > 0:
        return True
    await db.execute(
        select(AgentTurn).where(AgentTurn.id == turn.id)
        .execution_options(populate_existing=True)
    )
    return False


async def close_abandoned_turns(db: AsyncSession, *, unowned: bool = False) -> tuple[int, int]:
    """Close one tenant's unfinished turns whose every owner has ended.

    With ``unowned`` it also closes unfinished turns that record no owners.
    A turn another writer is completing (it holds the row lock) is decided
    after that writer commits: the UPDATE re-checks the status, so a turn
    the judge-pending reaper or a verdict finished first is left alone. A
    ``judge_pending`` answer was never vetted: it becomes an ``error`` turn with the restart notice and every unreleased
    answer field cleared, so no projection can release it. A retry asks the
    question again. Returns the interrupted streaming and review
    counts. Idempotent: a closed turn is finished and has no owners.
    """
    # An async answer is already released. Only its reviewer is unfinished.
    # Recheck the marker and verdict in the UPDATE after any row-lock wait.
    pending_async = and_(
        AgentTurn.status.in_(RELEASED),
        AgentTurn.llm_plan.contains({"_async_review": True}),
        AgentTurn.judge_verdict.is_(None),
    )
    owners = (await db.execute(
        select(func.unnest(AgentTurn.owner_process_ids, type_=UUID(as_uuid=True))).distinct()
        .where(or_(AgentTurn.status.in_(UNFINISHED), pending_async))
    )).scalars().all()
    await db.rollback()
    ended = await abandoned_owners(owners)
    closable = []
    if ended:
        closable.append(and_(
            func.cardinality(AgentTurn.owner_process_ids) > 0,
            AgentTurn.owner_process_ids.contained_by(cast(sorted(ended), _OWNERS)),
        ))
    if unowned:
        closable.append(AgentTurn.owner_process_ids.is_(None))
    if not closable:
        return 0, 0
    which = or_(*closable)
    closed = {"owner_process_ids": [], "status": "error", "answer_text": RESTART_ANSWER}
    async with db.begin():
        streaming = await db.execute(
            update(AgentTurn)
            .where(AgentTurn.status == "streaming", which)
            .values(**closed)
            .execution_options(synchronize_session=False)
        )
        reviews = await db.execute(
            update(AgentTurn)
            .where(AgentTurn.status == "judge_pending", which)
            .values(**closed, llm_raw_response=None,
                    **dict.fromkeys(AgentTurn.UNRELEASED_ANSWER_FIELDS))
            .execution_options(synchronize_session=False)
        )
        async_reviews = await db.execute(
            update(AgentTurn)
            .where(pending_async, which)
            .values(owner_process_ids=[], judge_verdict="unknown", judge_reasoning=REASON)
            .execution_options(synchronize_session=False)
        )
    return streaming.rowcount, reviews.rowcount + async_reviews.rowcount


async def recover_abandoned_turns(tenant_session_factory, *, unowned: bool = False) -> dict[str, int]:
    """Close abandoned turns in every active tenant.

    One unreachable tenant database is logged, counted and skipped (Bug-10488):
    it must not stop the agent service from starting, and the scheduler's
    recurring reconciliation visits it again.
    """
    failed = interrupted_reviews = tenants_failed = 0
    for tenant in await active_tenant_slugs():
        try:
            factory = await tenant_session_factory(tenant)
            async with factory() as db:
                tenant_failed, tenant_reviews = await close_abandoned_turns(db, unowned=unowned)
        except Exception:
            logger.exception("Abandoned-turn recovery failed for tenant %s; skipped", tenant)
            tenants_failed += 1
            continue
        failed += tenant_failed
        interrupted_reviews += tenant_reviews
    return {"agent_turns_failed": failed, "agent_turns_review_interrupted": interrupted_reviews,
            "tenants_failed": tenants_failed}
