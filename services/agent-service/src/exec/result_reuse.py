"""Presentation-only follow-ups ("show that as a table").

A follow-up can change how an answer is shown or what it means. A change of
meaning plans a new query. A change of presentation asks the SAME question
again: the earlier turn's query plan is run through the governed query once
more and the result is shown the way the user asked.

RULE (owner decision, Bug-11321): the query-router's execution receipt is an
internal log. The agent never looks one up. Running the earlier question again
applies the caller's current access by construction, so no separate proof of
access is needed and none is kept.
"""
from __future__ import annotations

import copy
import json
import logging
from dataclasses import dataclass
from typing import Any, Collection
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import AgentTurn
from src.tools.spec import (
    PresentResultToolCall,
    QueryToolCall,
    ToolCallParseError,
    parse_tool_call,
)

logger = logging.getLogger(__name__)

# Limitation reasons (stable codes, recorded in guardrail_actions).
NO_PRIOR_RESULT = "no_prior_result"
UNSUPPORTED_RESULT_KIND = "unsupported_result_kind"
MODEL_NOT_AVAILABLE = "model_not_available"

_LIMITATION_MESSAGES = {
    NO_PRIOR_RESULT: (
        "There is no earlier result in this conversation that I can show again."
    ),
    UNSUPPORTED_RESULT_KIND: (
        "I can only re-show an earlier single query result, and the earlier "
        "answer was not one. Ask the question again and say how you want it shown."
    ),
    MODEL_NOT_AVAILABLE: (
        "The model behind the earlier result is no longer available to you "
        "here, so I cannot show that result again."
    ),
}


def limitation_message(reason: str) -> str:
    return _LIMITATION_MESSAGES.get(reason, _LIMITATION_MESSAGES[NO_PRIOR_RESULT])


@dataclass
class ReuseLimitation:
    """The earlier question cannot be asked again; the turn explains why."""

    reason: str
    source_turn: Any | None = None

    @property
    def message(self) -> str:
        return limitation_message(self.reason)


@dataclass
class PresentationReuse:
    """The earlier question, to be run again and shown as requested."""

    request: PresentResultToolCall
    call: QueryToolCall
    source_turn_id: str
    source_turn_index: int
    source_plan: dict[str, Any]

    def trace(self) -> dict[str, Any]:
        return {
            "analytical_execution": True,
            "presentation": self.request.presentation,
            "source_turn_id": self.source_turn_id,
            "source_turn_index": self.source_turn_index,
        }


def _latest_result_turn(turns: list[Any], exclude_turn_id: UUID | None) -> Any | None:
    """The most recent completed turn that carries a result identity."""
    for turn in reversed(turns):
        if exclude_turn_id is not None and getattr(turn, "id", None) == exclude_turn_id:
            continue
        if getattr(turn, "status", None) != "ok":
            continue
        meta = getattr(turn, "result_meta", None)
        if isinstance(meta, dict) and meta.get("result_id"):
            return turn
    return None


async def bind_presentation_reuse(
    db: AsyncSession,
    *,
    conversation_id: UUID,
    request: PresentResultToolCall,
    allowed_model_ids: Collection[UUID],
    exclude_turn_id: UUID | None = None,
) -> PresentationReuse | ReuseLimitation:
    """Find the earlier question a presentation-only follow-up refers to."""
    rows_q = await db.execute(
        select(AgentTurn)
        .where(AgentTurn.conversation_id == conversation_id)
        .order_by(AgentTurn.turn_index)
    )
    turns = list(rows_q.scalars().all())
    source = _latest_result_turn(turns, exclude_turn_id)
    if source is None:
        return ReuseLimitation(NO_PRIOR_RESULT)

    plan = source.llm_plan if isinstance(source.llm_plan, dict) else {}
    query_plan = plan.get("query")
    if not isinstance(query_plan, dict) or not query_plan.get("model_id"):
        return ReuseLimitation(UNSUPPORTED_RESULT_KIND, source)
    try:
        call = parse_tool_call(json.dumps({"query": query_plan}, default=str))
    except ToolCallParseError:
        return ReuseLimitation(UNSUPPORTED_RESULT_KIND, source)
    if not isinstance(call, QueryToolCall):
        return ReuseLimitation(UNSUPPORTED_RESULT_KIND, source)
    try:
        model_uuid = UUID(str(call.model_id))
    except ValueError:
        return ReuseLimitation(UNSUPPORTED_RESULT_KIND, source)
    if model_uuid not in set(allowed_model_ids or ()):
        return ReuseLimitation(MODEL_NOT_AVAILABLE, source)

    return PresentationReuse(
        request=request,
        call=call,
        source_turn_id=str(source.id),
        source_turn_index=int(source.turn_index),
        source_plan=copy.deepcopy(plan),
    )


def stamp_presentation_reuse(outcome: Any, reuse: PresentationReuse) -> None:
    """Record on the new turn that it re-asked an earlier question."""
    trace = reuse.trace()
    if isinstance(outcome.result_meta, dict):
        meta = dict(outcome.result_meta)
        meta["presentation_reuse"] = trace
        outcome.result_meta = meta
    if isinstance(outcome.semantic_query, dict):
        semantic = dict(outcome.semantic_query)
        semantic["presentation_reuse"] = trace
        outcome.semantic_query = semantic
    if isinstance(outcome.plan, dict):
        plan = dict(outcome.plan)
        plan["presentation_reuse"] = {
            "presentation": reuse.request.presentation,
            "source_turn_id": reuse.source_turn_id,
        }
        outcome.plan = plan
    actions = list(outcome.guardrail_actions or [])
    actions.append({
        "layer": "presentation_reuse",
        "action": "rerun",
        "reason": "presentation_only_follow_up",
    })
    outcome.guardrail_actions = actions


def limitation_plan(request: PresentResultToolCall, limitation: ReuseLimitation) -> dict[str, Any]:
    """Keep the earlier query plan as the conversation's previous plan."""
    plan: dict[str, Any] = {}
    source = limitation.source_turn
    source_plan = getattr(source, "llm_plan", None) if source is not None else None
    if isinstance(source_plan, dict) and isinstance(source_plan.get("query"), dict):
        plan["query"] = copy.deepcopy(source_plan["query"])
    plan["presentation_reuse"] = {
        "presentation": request.presentation,
        "status": "unavailable",
        "reason": limitation.reason,
        "source_turn_id": str(source.id) if source is not None else None,
    }
    return plan
