"""Conversation + turn endpoints — Phase Agent-A4.

Phase A: canned response only ("Phase B will produce real answers"). The
turn log row is persisted in the full F2 shape regardless, so the
plumbing is exercised end-to-end before any LLM cost lands.

Endpoints:
  POST   /projects/{project_id}/agent/conversations
  GET    /projects/{project_id}/agent/conversations
  GET    /projects/{project_id}/agent/conversations/{id}
  DELETE /projects/{project_id}/agent/conversations/{id}
  POST   /projects/{project_id}/agent/conversations/{id}/messages
  POST   /projects/{project_id}/agent/conversations/{id}/stop
  POST   /projects/{project_id}/agent/conversations/{id}/turns/{turn_id}/feedback
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import threading
import weakref
from contextlib import ExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from datetime import datetime, timezone
from typing import Any, Callable, NamedTuple, Optional
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import desc, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.project_access import load_scoped_record
from shared.config.settings import get_settings
from shared.task_admission import TaskAdmission
from shared.db.models import (
    AgentConversation,
    AgentCostEntry,
    AgentTurn,
    Model,
    ProjectAgentConfig,
    Persona,
)
from shared.db.session import get_tenant_db
from shared.db.transaction_release import release_read_only_transaction
from shared.llm.adapter import build_retrying_adapter as build_adapter, classify_provider_error
from shared.llm.config_resolution import resolve_agent_llm_config
from shared.agent.turn_ownership import (
    RELEASED,
    TurnClosed,
    join_turn,
    lock_conversation,
    lock_for_write,
    may_write,
    touch_conversation_activity,
)
# The service's ONE body-parameter foreign-key scope predicate; see
# src/api/_body_scope.py for why the hand-rolled copies were consolidated.
from src.api._body_scope import ensure_ref_in_project
from src.api.input_limits import FEEDBACK_CHARACTERS
from src.api.model_personas import (
    selected_model_personas, validate_model_personas, require_model_persona_conversation,
)
from src.auth.project_access import require_project_chat_access
from src.citations.builder import public_citations
from src.auth.middleware import (
    CurrentEmbedUser,
    enforce_model_scope,
    CurrentUser,
    is_human_tenant_admin_or_system_admin,
    require_capability,
)
from src.prompt.content import prompt_text
from src.guardrails.block import apply_judge_block
from src.guardrails.budget import (
    reconcile_budget_reservation,
    record_turn_cost,
    reserve_budget,
)
from src.guardrails.llm_pricing import UsageShare, take_call_usage
from src.guardrails.output import apply_output_guardrails
from src.prompt.data import data_block
from src.planning.calculation_fallback import with_calculation_notice
from src.guardrails.errors import public_error_message, public_plan
from src.guardrails.errors import safe_persisted_error_answer as _safe_persisted_error_answer
from src.judge.judge import (
    JudgeOutcome,
    judge_facts_from_shape_trace,
    judge_requires_model_catalogue,
    run_judge,
)
from src.pipeline import (
    TurnOutcome,
    judge_dispatch_mode,
    persist_turn,
    run_turn,
)
from src.sse.events import EventPublisher, _HEARTBEAT_SENTINEL, format_heartbeat, format_raw, format_sse
from src.webhooks import dispatch_event
from src.result_meta import unknown_result_meta

logger = logging.getLogger(__name__)
_REPAIR = json.loads(prompt_text("repair.json"))
settings = get_settings()
router = APIRouter(
    prefix="/projects/{project_id}/agent/conversations",
    tags=["agent-conversations"],
)

# BACKGROUND_TASK_MAX_ENTRIES per replica, shared by streams, judges and
# webhook dispatches. The turn owns streaming and sync review state. Startup
# and the scheduler close unfinished turns once all recorded owners exit.
# Async reviews of delivered answers use paired logs. Webhook retries survive
# in the tenant DLQ. Report interrupted dispatches
# before that point without logging the payload or destination.
_background_tasks: set[asyncio.Task] = set()
_admission = TaskAdmission(_background_tasks)


# Reserve before a producer writes. Each accepted operation can leave at
# most two saves (turn and block) or one conversation or feedback save.
# Release explicitly on completion, including cancellation. Weak membership
# also covers an abandoned REST response whose callback never ran.
class _WebhookReservation:
    def __init__(self):
        self.references = 0

    def require(self):
        with _webhook_lock:
            if len(_webhook_owners) >= get_settings().BACKGROUND_TASK_MAX_ENTRIES:
                raise HTTPException(429, "Agent webhook recovery capacity reached")
            _webhook_owners.add(self)
            self.references = 1

    def retain(self, task: asyncio.Task | None = None):
        self.references += 1
        if task is not None:
            task.add_done_callback(self.release)

    def release(self, _task=None):
        if self.references:
            self.references -= 1
            if not self.references:
                with _webhook_lock:
                    _webhook_owners.discard(self)


_webhook_owners: weakref.WeakSet[_WebhookReservation] = weakref.WeakSet()
_webhook_lock = threading.Lock()
_deferred_saves: set[asyncio.Task] = set()


@asynccontextmanager
async def _notification_session(tenant_id):
    owner = _WebhookReservation()
    try:
        async with aclosing(get_tenant_db(tenant_id)) as sessions:
            async for db in sessions:
                yield db, owner
                return
        raise HTTPException(status_code=500, detail="DB session exhausted")
    finally:
        owner.release()


@dataclass(frozen=True)
class _WebhookIntent:
    reference: UUID
    tenant_id: str
    project_id: UUID
    event_type: str
    conversation_id: UUID | None = None
    turn_id: UUID | None = None


def _turn_webhook_event_type(turn) -> str:
    return "turn.refused" if turn.status == "refused" else "turn.completed"


def _report_webhook_pending(
    reference: UUID,
    *,
    tenant_id: str,
    project_id: UUID,
    event_type: str,
    conversation_id: UUID | None = None,
    turn_id: UUID | None = None,
    candidate: bool = True,
) -> None:
    parts = [
        f"id={reference}",
        f"project={project_id}",
        f"event={event_type}",
        f"tenant={tenant_id}",
    ]
    if conversation_id is not None:
        parts.append(f"conversation={conversation_id}")
    if turn_id is not None:
        parts.append(f"turn={turn_id}")
    if candidate:
        parts.append("candidate=true")
    logger.info("Agent webhook pending %s", " ".join(parts))


def _record_webhook_intent(
    *,
    tenant_id: str,
    project_id: UUID,
    event_type: str,
    conversation_id: UUID | None = None,
    turn_id: UUID | None = None,
) -> _WebhookIntent:
    intent = _WebhookIntent(
        reference=uuid4(),
        tenant_id=tenant_id,
        project_id=project_id,
        event_type=event_type,
        conversation_id=conversation_id,
        turn_id=turn_id,
    )
    _report_webhook_pending(
        intent.reference,
        tenant_id=tenant_id,
        project_id=project_id,
        event_type=event_type,
        conversation_id=conversation_id,
        turn_id=turn_id,
        candidate=True,
    )
    return intent


def _record_verdict_webhook_intents(
    *,
    tenant_id: str,
    project_id: UUID,
    turn,
) -> dict[str, _WebhookIntent]:
    intents = {
        "turn": _record_webhook_intent(
            tenant_id=tenant_id,
            project_id=project_id,
            event_type=_turn_webhook_event_type(turn),
            conversation_id=turn.conversation_id,
            turn_id=turn.id,
        ),
    }
    if turn.status == "judge_blocked":
        intents["judge"] = _record_webhook_intent(
            tenant_id=tenant_id,
            project_id=project_id,
            event_type="turn.judge_blocked",
            conversation_id=turn.conversation_id,
            turn_id=turn.id,
        )
    return intents


def _report_webhook_aborted(reference: UUID) -> None:
    logger.info("Agent webhook source-aborted id=%s", reference)


async def _report_aborted_if_uncommitted(
    tenant_id: str,
    intents: tuple[_WebhookIntent, ...] | list[_WebhookIntent],
    is_uncommitted: Callable[[AsyncSession], Any],
) -> bool:
    """Report intents as source-aborted only after a fresh tenant session
    confirms the originating write never committed. Any read failure or
    ambiguous state leaves the pending intent unconfirmed."""
    if not intents:
        return False
    try:
        async with aclosing(get_tenant_db(tenant_id)) as sessions:
            async for fdb in sessions:
                if await is_uncommitted(fdb):
                    for intent in intents:
                        _report_webhook_aborted(intent.reference)
                    return True
                return False
    except Exception:
        logger.warning("Could not verify uncommitted source write for webhook intent")
    return False


async def _conversation_absent(fdb, project_id, conversation_id, caller_owner) -> bool:
    return await _load_scoped_conversation(
        fdb, project_id, conversation_id, owner=caller_owner
    ) is None


async def _load_recovery_turn(fdb, project_id, conversation_id, caller_owner, turn_id):
    if await _conversation_absent(fdb, project_id, conversation_id, caller_owner):
        return None
    return await load_scoped_record(fdb, AgentTurn, turn_id, conversation_id=conversation_id)


async def _feedback_unchanged(
    fdb, project_id, conversation_id, caller_owner, turn_id, previous_feedback,
) -> bool:
    fresh = await _load_recovery_turn(fdb, project_id, conversation_id, caller_owner, turn_id)
    return fresh is not None and fresh.user_feedback == previous_feedback


async def _turn_still_judge_pending(fdb, project_id, conversation_id, caller_owner, turn_id) -> bool:
    fresh = await _load_recovery_turn(fdb, project_id, conversation_id, caller_owner, turn_id)
    return fresh is not None and fresh.status == "judge_pending"


async def _async_verdict_uncommitted(fdb, project_id, conversation_id, caller_owner, turn_id) -> bool:
    fresh = await _load_recovery_turn(fdb, project_id, conversation_id, caller_owner, turn_id)
    return (
        fresh is not None
        and fresh.judge_verdict is None
        and fresh.status != "judge_blocked"
    )


async def _start_webhook(
    *,
    owner: _WebhookReservation | None = None,
    intent: _WebhookIntent | None = None,
    **event,
) -> None:
    # No payload or destination in the log. A start without an outcome
    # identifies work interrupted even before its first delivery attempt.
    source_dlq_id = event.get("source_dlq_id")
    reference = source_dlq_id or (intent.reference if intent is not None else uuid4())

    def report(task: asyncio.Task) -> None:
        if task.cancelled() or task.exception() is not None or task.result() is False:
            logger.warning("Agent webhook interrupted id=%s", reference)
        elif task.result() == "skipped":
            logger.info("Agent webhook skipped id=%s", reference)
        else:
            logger.info("Agent webhook dispatch ended id=%s", reference)

    dispatch_kwargs = dict(event)
    if source_dlq_id is None:
        dispatch_kwargs.setdefault("event_id", reference)

    with _admission.reserve() as admitted:
        if not admitted and source_dlq_id is not None:
            raise HTTPException(status_code=429, detail="Agent webhook capacity reached")
        if intent is None:
            _report_webhook_pending(
                reference,
                tenant_id=event["tenant_id"],
                project_id=event["project_id"],
                event_type=event["event_type"],
                conversation_id=event.get("conversation_id"),
                turn_id=event.get("turn_id"),
                candidate=source_dlq_id is None,
            )
        if admitted:
            task = _spawn_background(dispatch_event(**dispatch_kwargs))
            if task is not None:
                task.add_done_callback(report)
            return
    # Never run a receiver's HTTP retry schedule in an interactive request.
    # Hold the pre-write reservation until the save (including any database
    # recovery) ends. Never wait for recovery from the interactive caller.
    if owner is None:
        owner = _WebhookReservation()
        owner.require()
    else:
        owner.retain()
    accepted = asyncio.Event()
    task = asyncio.create_task(
        dispatch_event(**dispatch_kwargs, defer_delivery=True, recovering=accepted)
    )
    _deferred_saves.add(task)

    def saved(done):
        owner.release()
        accepted.set()
        _deferred_saves.discard(done)
        report(done)

    task.add_done_callback(saved)
    await accepted.wait()


async def _start_judge(coro, owner=None) -> None:
    # A stream can itself dispatch a judge. Waiting for another
    # slot would deadlock at capacity. Keep the work with its current owner.
    with _admission.reserve() as admitted:
        if admitted:
            task = _spawn_background(coro)
            if owner is not None and task is not None:
                owner.retain(task)
            return
    await coro


def _spawn_background(coro) -> asyncio.Task:
    """Start a task inside a reservation."""
    task = _admission.start(coro)

    def _on_done(t: asyncio.Task) -> None:
        if t.cancelled():
            logger.warning("Agent background task interrupted: %s", t.get_name())
        # Bug-8349 R2 HIGH, defense in depth — this is the shared
        # fire-and-forget spawner for every background task in this module,
        # including every ``dispatch_event`` webhook call. Before this fix
        # the done-callback only removed the task from the keep-alive set
        # and NEVER retrieved its exception, so a failure that escaped a
        # background coroutine (despite dispatch_event's own "never raises"
        # contract) was silently discarded by asyncio with no log entry, no
        # DLQ row, and no metric — the exact failure mode this whole lane
        # exists to close. ``t.exception()`` is the documented way to
        # retrieve and thereby mark a Task's exception as retrieved (skips
        # asyncio's own separate "Task exception was never retrieved"
        # warning); guard ``cancelled()`` first since ``exception()`` raises
        # ``CancelledError`` on a cancelled task instead of returning one.
        if not t.cancelled():
            exc = t.exception()
            if exc is not None:
                logger.error(
                    "Background task failed with an unhandled exception",
                    exc_info=exc,
                )

    task.add_done_callback(_on_done)
    return task


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class ConversationCreate(BaseModel):
    persona_id: Optional[UUID] = None
    pinned_model_id: Optional[UUID] = None
    model_personas: dict[UUID, UUID] | None = None


class ConversationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    project_id: UUID
    caller_kind: str
    caller_ref: str
    persona_id: Optional[UUID] = None
    model_personas: dict[str, str] = Field(default_factory=dict)
    requires_persona_reselection: bool = False
    pinned_model_id: Optional[UUID] = None
    title: Optional[str] = None
    pinned_at: Optional[object] = None
    started_at: object
    last_active_at: object
    deleted_at: Optional[object] = None


class ConversationPatch(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)
    pinned: Optional[bool] = None
    persona_id: Optional[UUID] = None
    pinned_model_id: Optional[UUID] = None
    model_personas: dict[UUID, UUID] | None = None


class MessageSend(BaseModel):
    text: str = Field(min_length=1, max_length=8000)
    fact_group_id: UUID | None = None
    model_fact_groups: dict[UUID, UUID] | None = None
    expected_model_id: UUID | None = None
    expected_model_personas: dict[UUID, UUID] | None = None


class TurnResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    conversation_id: UUID
    turn_index: int
    user_message: str
    answer_text: Optional[str]
    status: str
    latency_ms: int
    llm_plan: Optional[dict] = None
    thought_summary: Optional[str] = None
    semantic_query: Optional[dict] = None
    routed_sql: Optional[str] = None
    route: Optional[str] = None
    citations: Optional[list] = None
    user_feedback: Optional[dict] = None
    judge_pending: bool = False
    block_message: Optional[str] = None
    judge_verdict: Optional[str] = None
    judge_reasoning: Optional[str] = None
    judge_metrics: Optional[dict] = None
    guardrail_actions: Optional[list] = None
    usage_input_tokens: int = 0
    usage_output_tokens: int = 0
    rendered_output: Optional[str] = None
    chart_type: Optional[str] = None
    calculation_steps: Optional[list] = None
    query_result_rows: Optional[int] = None
    query_result_sample: Optional[list] = None
    result_meta: Optional[dict] = None
    # Bug-5952 -- surface the persona context used for query generation.
    persona_id: Optional[UUID] = None
    persona_name: Optional[str] = None
    # Query shape editor: id of the registry entry that shaped this answer.
    shape_id: Optional[str] = None
    # The send key that reserved this turn: a client follows its own send by
    # it before the turn id reaches it.
    idempotency_key: Optional[str] = None

    @model_validator(mode="after")
    def _release_public_citations(self) -> "TurnResponse":
        if self.citations is not None:
            self.citations = public_citations(
                self.citations, query_result_rows=self.query_result_rows, result_meta=self.result_meta,
            )
        return self


# Bug-9024 — a durable ``judge_pending`` row is safe to replay (its answer is
# withheld), but a content-free response left users with no indication that
# retrying is the right action. This is a generic status message, never the
# persisted unvetted answer.
_JUDGE_PENDING_STATUS_MESSAGE = (
    "This answer is being held for review. Please try again shortly."
)


class FeedbackBody(BaseModel):
    vote: str = Field(pattern="^(up|down)$")
    comment: Optional[str] = Field(default=None, max_length=FEEDBACK_CHARACTERS)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# Bug-10064: keys of the persisted semantic trace that carry RESULT DATA, not
# the query. The pipeline embeds the shape analysis (row_sample, narration
# facts with per-series min/max rows), step first rows, computed combine
# values and KPI results into ``semantic_query`` for narration and quality
# checks. Those stay server-side: the caller-facing ``semantic_query`` is the
# query definition only, and result values never travel under a field that
# ``show_semantic_query`` (a query-visibility toggle) governs.
_SEMANTIC_QUERY_RESULT_KEYS = frozenset({
    "shape",
    "row_sample",
    "narration_facts",
    "first_row",
    "combine_value",
    "result",
    "total_count",
    "alignment",
    "bound_source_columns",
})


def strip_result_data_from_semantic_query(value: Any) -> Any:
    """Return ``value`` with every result-bearing key removed, recursively."""
    if isinstance(value, dict):
        return {
            k: strip_result_data_from_semantic_query(v)
            for k, v in value.items()
            if k not in _SEMANTIC_QUERY_RESULT_KEYS
        }
    if isinstance(value, list):
        return [strip_result_data_from_semantic_query(v) for v in value]
    return value


def _mark_review(turn: AgentTurn, dispatch: str | None) -> None:
    if dispatch == "sync":
        _enter_sync_judge_pending(turn)
    elif dispatch == "async":
        turn.llm_plan = {**(turn.llm_plan or {}), "_async_review": True}


_REVIEW_NOT_STARTED = "The review of this answer could not be started"


def _review_not_started(turn: AgentTurn) -> bool:
    """A released answer marked for a deferred review that has no verdict."""
    return (
        turn.status in RELEASED
        and (turn.llm_plan or {}).get("_async_review") is True
        and turn.judge_verdict is None
    )


def _redact_trace(
    turn: AgentTurn,
    cfg: ProjectAgentConfig,
    *,
    persona_id: Optional[UUID] = None,
    persona_name: Optional[str] = None,
) -> TurnResponse:
    """Build a TurnResponse honouring the project's visibility toggles.

    D2.5 — caller-facing trace fields are stripped when the matching
    show_* flag is False.

    F-023-01 — the conversation endpoints serve end users and embed
    consumers, so the judge-blocked original answer is NEVER serialised
    here, regardless of caller. Admins read the original via the
    role-gated trace surfaces (`/agent/log`, `/agent/calibration`).
    On a blocked turn every answer-derived artefact (chart HTML,
    calculation steps, result sample, citations) is withheld too, and
    ``judge_block_visibility="opaque"`` strips the judge reasoning.

    Round 2: ``semantic_query`` and ``thought_summary`` are also
    withheld on blocked turns — for compound/recipe/KPI turns the
    semantic trace embeds step ``first_row`` values and the computed
    ``combine_value``/``result``, and the thought summary accumulates
    narration-LLM thinking about the blocked answer.

    Bug-5952 — optional persona_id/persona_name are stamped onto the
    response so callers know which persona context was used."""
    resp = TurnResponse.model_validate(turn)
    # Remember dispatch at answer time. A later config change cannot tell
    # readers whether this particular answer was submitted for review.
    dispatched = False
    if resp.llm_plan and "_async_review" in resp.llm_plan:
        resp.llm_plan = dict(resp.llm_plan)
        dispatched = resp.llm_plan.pop("_async_review")
    resp.judge_pending = turn.status == "judge_pending" or (
        turn.status in RELEASED and dispatched is True and not resp.judge_verdict
    )
    if turn.status == "judge_blocked":
        # apply_judge_block replaces the original with public service prose.
        resp.block_message = resp.answer_text
    if turn.status in ("interrupted", "cancelled"):
        resp.answer_text = public_error_message(turn.status)
    elif turn.status == "streaming":
        resp.answer_text = public_error_message("in_progress")
    elif turn.status == "error":
        # Normalize old rows at the shared response boundary so REST reads,
        # synchronous idempotency replay, and SSE all agree. Raw diagnostics
        # remain persisted/server-side and are never used as public text.
        resp.answer_text = _safe_persisted_error_answer(turn)
    if (
        resp.result_meta is None
        and turn.status == "ok"
        and (
            getattr(turn, "query_result_rows", None) is not None
            or getattr(turn, "query_result_sample", None) is not None
        )
    ):
        # Rows written before migration 0229 have no trustworthy completeness
        # evidence. Never infer "complete" merely because the saved sample and
        # count happen to match.
        resp.result_meta = unknown_result_meta(
            rows_returned=getattr(turn, "query_result_rows", None),
        )
    # Older turns recorded cache hits only on their citations.
    if resp.result_meta is not None and not resp.result_meta.get("cache_status") and any(
        isinstance(c, dict) and c.get("route_type") == resp.route and c.get("cache_status") == "cache_hit"
        for c in resp.citations or []
    ):
        resp.result_meta = {**resp.result_meta, "cache_status": "cache_hit"}
    # The saved query trace records the governed column order before chart
    # projection. Pair it with the sample even when the trace itself is hidden.
    if (
        resp.result_meta is not None
        and resp.query_result_sample
        and isinstance(resp.semantic_query, dict)
    ):
        columns = resp.semantic_query.get("result_columns")
        if isinstance(columns, list) and all(isinstance(column, str) for column in columns):
            resp.result_meta = {**resp.result_meta, "result_columns": columns}
    # Bug-5952 -- attach persona context to the response.
    if persona_id is not None:
        resp.persona_id = persona_id
    if persona_name is not None:
        resp.persona_name = persona_name
    if not cfg.show_thought_process:
        resp.thought_summary = None
    if not cfg.show_semantic_query:
        resp.llm_plan = None
        resp.semantic_query = None
        resp.shape_id = None
    elif isinstance(resp.semantic_query, dict):
        resp.shape_id = _shape_id_from_semantic_query(turn.semantic_query)
        # Bug-10064: the query only; result data stays server-side.
        resp.semantic_query = strip_result_data_from_semantic_query(resp.semantic_query)
    if not cfg.show_physical_query:
        resp.routed_sql = None
    resp.llm_plan = public_plan(resp.llm_plan)
    # Bug-5957 — strip the raw `detail` key from each guardrail action
    # entry so internal exception strings are not exposed to end users.
    if resp.guardrail_actions:
        sanitised = []
        for entry in resp.guardrail_actions:
            if isinstance(entry, dict) and "detail" in entry:
                entry = {k: v for k, v in entry.items() if k != "detail"}
            sanitised.append(entry)
        resp.guardrail_actions = sanitised
    # Bug-8290 — ``judge_pending`` is a pre-verdict sync turn: the answer has
    # not yet been cleared by the judge, so it is withheld EXACTLY as a
    # ``judge_blocked`` turn is. The answer content itself (answer_text and the
    # answer-derived artefacts) must not be user-reachable until the verdict
    # releases the row to ``ok`` (or blocks it). A pending row exposes no answer.
    if turn.status in ("judge_blocked", "judge_pending", "error") and isinstance(resp.llm_plan, dict):
        if "clarify" in resp.llm_plan or "refuse" in resp.llm_plan:
            resp.llm_plan = None
            resp.guardrail_actions = None
    if turn.status in ("judge_blocked", "judge_pending"):
        for field in AgentTurn.UNRELEASED_ANSWER_FIELDS:
            setattr(resp, field, None)
        resp.shape_id = None
    if turn.status == "judge_pending":
        # No block message has been written yet (the verdict has not run), so
        # answer_text still holds the unvetted original — replace it with a
        # generic retry message. The caller never receives answer content, but
        # now knows why the row is empty and what action can resolve it.
        resp.answer_text = _JUDGE_PENDING_STATUS_MESSAGE
    return resp


async def _resolve_persona_name(
    db, project_id: UUID, persona_id: UUID | None
) -> str | None:
    """Bug-5952 -- resolve a model persona id to its display name.

    Scoped to ``project_id``, which must come from the URL path. The create
    and PATCH handlers prove a SUBMITTED ``persona_id`` belongs to the path
    project, but that says nothing about ids ALREADY STORED: an
    ``agent_conversations`` row carrying a foreign ``persona_id`` — written
    before those guards existed, or restored by a project import bundle —
    still resolved through a bare ``db.get`` here, and the name is stamped
    onto every ``TurnResponse``. Persona names are business-descriptive
    ("EU-Restricted Finance Analyst"), so that was a cross-project disclosure
    on a successful 200 rather than a refusal.

    A persona the path project does not own returns ``None`` — exactly what an
    unknown persona id already returned, so the response simply carries no
    persona name.
    """
    if persona_id is None:
        return None
    result = await db.execute(
        select(Persona).join(Model, Persona.model_id == Model.id)
        .where(Model.project_id == project_id)
        .where(Persona.id == persona_id)
    )
    persona = result.scalars().one_or_none()
    return persona.name if persona is not None else None


async def _require_agent_enabled(db, project_id: UUID) -> ProjectAgentConfig:
    result = await db.execute(
        select(ProjectAgentConfig).where(
            ProjectAgentConfig.project_id == project_id
        )
    )
    config = result.scalar_one_or_none()
    if config is None or not config.enabled:
        # Spec §7.1 — return 404 for disabled to avoid leaking project existence.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )
    return config


async def _require_project_access_and_agent(
    db,
    project_id: UUID,
    current_user: CurrentUser,
) -> ProjectAgentConfig:
    """Bug-5951 -- verify the caller has at least viewer access to the
    project (via ``UserAccessBinding`` or admin bypass) AND that the
    project's agent is enabled.  Previously only embed-token project
    scope was checked; regular tenant users could access any project's
    agent conversations without a binding.

    Bug-8589 HALF A -- the delegate is the service's CHAT tier
    (``src/auth/project_access.require_project_chat_access``), not the shared
    terminal directly. These nine routes gate on ``require_capability("chat")``,
    which has no ``CurrentServiceUser`` branch, so the shared terminal's
    "a service principal was already scope-authorized at the route level"
    posture had no premise here and admitted any service token to any project's
    conversation content. The chat tier refuses a service principal by type
    first, then delegates the (embed-aware) human decision unchanged."""
    await require_project_chat_access(
        db, current_user, project_id=project_id, min_role="viewer",
    )
    return await _require_agent_enabled(db, project_id)


@dataclass
class _TurnReservation:
    """Result of reserving (or deduping) a turn for a send.

    ``turn_index`` is the index the pipeline should persist into. When
    ``is_duplicate`` is True the caller must NOT run the pipeline again — it
    replays/returns the turn identified by ``existing_turn_id`` (Bug-6521).
    ``existing_status`` is the status of that pre-existing turn so the caller
    can distinguish a completed turn (replay its result) from an in-flight
    reservation (still ``streaming``).
    """

    turn_index: int
    existing_turn_id: Optional[UUID]
    existing_status: Optional[str]
    is_duplicate: bool


def _turn_working_scope(body: MessageSend, conversation) -> dict[str, Any] | None:
    """Normalize optional turn choices; persisted personas remain authoritative."""
    if "expected_model_id" in body.model_fields_set and body.expected_model_id != conversation.pinned_model_id:
        raise HTTPException(409, "The conversation model changed. Reload its current context.")
    if body.expected_model_personas is not None and {
        str(mid): str(pid) for mid, pid in body.expected_model_personas.items()
    } != dict(conversation.model_personas or {}):
        raise HTTPException(409, "The conversation personas changed. Reload their current context.")
    groups = {str(mid): str(gid) for mid, gid in (body.model_fact_groups or {}).items()}
    if body.fact_group_id is not None:
        home = getattr(conversation, "pinned_model_id", None)
        if home is None:
            raise HTTPException(422, "Select a model before selecting its fact group.")
        home = str(home)
        if home in groups and groups[home] != str(body.fact_group_id):
            raise HTTPException(422, "Conflicting fact-group choices for the selected model.")
        groups[home] = str(body.fact_group_id)
    if not groups and "expected_model_id" not in body.model_fields_set and body.expected_model_personas is None:
        return None
    return {
        "model_fact_groups": groups,
        "model_personas": dict(getattr(conversation, "model_personas", None) or {}),
        "pinned_model_id": str(conversation.pinned_model_id) if conversation.pinned_model_id else None,
    }


def _require_matching_turn_scope(turn, working_scope):
    recorded = getattr(turn, "semantic_query", None)
    prior = recorded.get("working_scope") if isinstance(recorded, dict) else None
    if prior is None and turn.status == "cancelled":
        # Stop reserved the key before the send arrived: the stopped turn
        # holds no answer, and the send replays it whatever its context.
        return
    if prior != working_scope:
        raise HTTPException(409, "This send key belongs to a different working context. Send a new message.")


# A retried send (same send key, same working context) returns its stored
# turn. No receipt is looked up: the receipt is an internal log (Bug-11321).


def _stamp_turn_scope(outcome, working_scope):
    if working_scope:
        outcome.semantic_query = {**(outcome.semantic_query or {}), "working_scope": working_scope}


def _enter_sync_judge_pending(turn: AgentTurn) -> None:
    """Mark a turn as awaiting synchronous judge review and start its review clock."""
    turn.status = "judge_pending"
    # PostgreSQL now() would include the time spent generating the answer.
    turn.judge_pending_since = func.clock_timestamp()


async def _reserve_turn(
    db,
    conversation_id: UUID,
    *,
    user_message: str,
    idempotency_key: Optional[str],
    working_scope: dict[str, Any] | None = None,
    before_write: Callable[[], None] | None = None,
) -> _TurnReservation:
    """Reserve a turn index for a send, deduping on the idempotency key.

    Bug-6521 — the streaming-retry loop (shared-ui) and the conv-client sync
    fallback both re-POST a state-changing request. Without a key, agent-service
    reserved a fresh turn per POST, so a retry duplicated the turn and its side
    effects. This helper makes the reservation idempotent per
    ``(conversation_id, idempotency_key)``:

    * No key -> reserve a fresh placeholder (legacy behaviour; keyless callers
      are never deduped — fail-safe, a legitimate first turn always runs).
    * Key + a TERMINAL turn already exists (status not ``streaming`` and not
      ``judge_pending``) -> return it as a duplicate; the caller replays the
      persisted result WITHOUT re-running the pipeline. This is the harmful case
      the bug describes: a turn that ran to completion server-side while the
      client missed the events.
    * Key + a RECENT ``streaming`` placeholder already exists -> return it as a
      duplicate (``is_duplicate=True``); the caller does NOT re-run the pipeline
      (FR-07). This prevents a retry from starting a second concurrent execution.
    * Key + a STALE ``streaming`` placeholder (older than 10 minutes) -> treat
      as dead/orphaned; the caller re-runs into the same row. This is fail-safe:
      a dead reservation is not permanently withheld.
    * Key + a ``judge_pending`` turn already exists (Bug-8290) -> the original
      request is committed but its sync-judge verdict has NOT resolved yet, so
      the durable answer is unvetted and NON-releasable. It is returned as a
      duplicate (``is_duplicate=True``) so the retry does NOT re-run the pipeline
      into a row the in-flight original still owns — but the replayed view is run
      through ``_redact_trace``/``_replay_turn_into_publisher``, which now
      withhold every judge_pending answer. So the retry NEVER serves the unvetted
      answer: it sees a content-free pending row until the verdict releases the
      row to ``ok`` (or blocks it), at which point a later fetch/retry resolves.

    Atomicity: the key is looked up again once the conversation row lock is
    held, so a request that waited on the lock while the first request
    reserved the key replays that turn instead of inserting. The partial
    unique index ``(conversation_id, idempotency_key)`` remains the final
    guarantee: an insert that still collides is rolled back to its savepoint
    only, so the caller's loaded conversation and configuration stay usable,
    and the winner's turn is returned as a duplicate whatever its status: one
    key runs one turn even under a tight race.
    """
    if idempotency_key:
        reservation = await _reservation_for_key(
            db, conversation_id, idempotency_key, working_scope, before_write,
        )
        if reservation is not None:
            return reservation

    if before_write is not None:
        before_write()

    # No key, or no existing turn for the key: reserve a fresh placeholder.
    await lock_conversation(db, conversation_id)

    if idempotency_key:
        reservation = await _reservation_for_key(
            db, conversation_id, idempotency_key, working_scope,
        )
        if reservation is not None:
            # Release the conversation lock. A commit keeps the caller's
            # loaded objects; a rollback would expire them. Stale takeovers
            # already committed inside ``join_turn``.
            if reservation.is_duplicate:
                await db.commit()
            return reservation

    # Bug-7588 -- reject a second concurrent streaming request for the same
    # conversation when no idempotency key is provided.  The FOR UPDATE
    # lock serialises this check-and-insert.  When a key IS present, the
    # idempotency logic above already handles deduplication (reuse or replay),
    # so a concurrent retry with the same key must not be blocked here.
    # Staleness threshold: streaming placeholders older than 10 minutes are
    # considered orphaned (process crash/redeploy) and are ignored so they
    # do not permanently brick the conversation.
    if not idempotency_key:
        from datetime import datetime, timedelta, timezone
        _stale_cutoff = datetime.now(timezone.utc) - timedelta(minutes=10)
        active_streaming = await db.scalar(
            select(func.count()).select_from(AgentTurn).where(
                AgentTurn.conversation_id == conversation_id,
                AgentTurn.status == "streaming",
                AgentTurn.created_at > _stale_cutoff,
            )
        )
        if active_streaming and active_streaming > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "A turn is already being processed for this conversation. "
                    "Please wait for it to complete before sending another message."
                ),
            )

    max_idx = await db.scalar(
        select(func.coalesce(func.max(AgentTurn.turn_index), -1)).where(
            AgentTurn.conversation_id == conversation_id
        )
    )
    next_idx = max_idx + 1
    placeholder = AgentTurn(
        conversation_id=conversation_id,
        turn_index=next_idx,
        user_message=user_message or "(streaming)",
        status="streaming",
        idempotency_key=idempotency_key or None,
        **({"semantic_query": {"working_scope": working_scope}} if working_scope else {}),
    )
    savepoint = await db.begin_nested()
    db.add(placeholder)
    try:
        await db.flush()
    except IntegrityError:
        # Another writer holds the key. Only the savepoint is rolled back, so
        # the objects the caller loaded before the insert are not expired.
        await savepoint.rollback()
        if idempotency_key:
            winner = await _reservation_for_key(
                db, conversation_id, idempotency_key, working_scope,
            )
            if winner is not None:
                await db.commit()
                return _TurnReservation(
                    turn_index=winner.turn_index,
                    existing_turn_id=winner.existing_turn_id,
                    existing_status=winner.existing_status,
                    is_duplicate=True,
                )
        raise
    # Record activity in the same locked transaction as the placeholder insert
    # so inactivity retention cannot soft-delete a conversation that has just
    # admitted new work.
    await touch_conversation_activity(db, conversation_id)
    await db.commit()
    await db.refresh(placeholder)
    return _TurnReservation(
        turn_index=next_idx,
        existing_turn_id=placeholder.id,
        existing_status="streaming",
        is_duplicate=False,
    )


async def _reservation_for_key(
    db, conversation_id: UUID, idempotency_key: str, working_scope, before_join=None,
) -> _TurnReservation | None:
    """The reservation for a key that already has a turn, or ``None``."""
    existing = (await db.execute(
        select(AgentTurn).where(
            AgentTurn.conversation_id == conversation_id,
            AgentTurn.idempotency_key == idempotency_key,
        )
    )).scalar_one_or_none()
    if existing is None:
        return None
    _require_matching_turn_scope(existing, working_scope)
    if existing.status == "streaming":
        # FR-07: an active streaming turn with the same key must not
        # trigger a duplicate pipeline execution. Return is_duplicate=True
        # so the caller attaches/awaits the existing execution. A stale
        # turn (older than 10 minutes) is treated as dead/orphaned and
        # allows re-execution into the same row.
        from datetime import datetime, timedelta, timezone
        _stale_cutoff = datetime.now(timezone.utc) - timedelta(minutes=10)
        is_stale = (
            existing.created_at is not None
            and existing.created_at < _stale_cutoff
        )
        if is_stale:
            if before_join is not None:
                before_join()
            # This process re-runs the turn, so it joins its owners:
            # restart recovery leaves it open while this process lives. A
            # turn that left ``streaming`` meanwhile is reloaded and
            # replayed instead.
            is_stale = await join_turn(db, existing)
        return _TurnReservation(
            turn_index=existing.turn_index,
            existing_turn_id=existing.id,
            existing_status=existing.status,
            is_duplicate=not is_stale,
        )
    # Completed/terminal — replay, do not re-run.
    return _TurnReservation(
        turn_index=existing.turn_index,
        existing_turn_id=existing.id,
        existing_status=existing.status,
        is_duplicate=True,
    )


# ---------------------------------------------------------------------------
# Ownership guard
# ---------------------------------------------------------------------------


def _is_llm_timeout(exc: BaseException) -> bool:
    return isinstance(exc, Exception) and classify_provider_error(exc)[0] == "timeout"


def _enforce_project_scope(project_id: UUID, current_user: CurrentUser) -> None:
    """Embed users with project_ids claim can only access listed projects."""
    if isinstance(current_user, CurrentEmbedUser):
        if current_user.project_ids is not None and str(project_id).lower() not in current_user.project_ids:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Embed token does not grant access to this project",
            )


def _conversation_owner(current_user: CurrentUser) -> tuple[str, str]:
    return ("embed_user" if current_user.is_embed else "tenant_user", str(current_user.user_id))


def _conversation_scope_owner(current_user: CurrentUser) -> tuple[str, str] | None:
    """Return the (caller_kind, caller_ref) SQL predicate for non-admins, or None for admins."""
    if is_human_tenant_admin_or_system_admin(current_user):
        return None
    return _conversation_owner(current_user)


async def _load_scoped_conversation(
    db,
    project_id: UUID,
    conversation_id: UUID,
    *,
    current_user: CurrentUser | None = None,
    owner: tuple[str, str] | None = None,
    populate_existing: bool = True,
    lock: bool = False,
) -> AgentConversation | None:
    """Load a conversation within its project and, for non-admins, caller scope."""
    if current_user is not None and owner is not None:
        raise ValueError("Provide either current_user or owner, not both")
    scope_owner = (
        _conversation_scope_owner(current_user)
        if current_user is not None
        else owner
    )
    ownership: dict[str, Any] = {"project_id": project_id}
    if scope_owner is not None:
        ownership["caller_kind"], ownership["caller_ref"] = scope_owner
    conv = await load_scoped_record(
        db,
        AgentConversation,
        conversation_id,
        populate_existing=populate_existing,
        with_for_update=lock,
        **ownership,
    )
    return conv if getattr(conv, "deleted_at", None) is None else None


async def _require_scoped_conversation(
    db,
    project_id: UUID,
    conversation_id: UUID,
    current_user: CurrentUser,
    *,
    populate_existing: bool = True,
    lock: bool = False,
) -> AgentConversation:
    conv = await _load_scoped_conversation(
        db,
        project_id,
        conversation_id,
        current_user=current_user,
        populate_existing=populate_existing,
        lock=lock,
    )
    if conv is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )
    return conv


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


async def _validate_pinned_model(db, project_id: UUID, model_id: UUID, current_user: CurrentUser) -> None:
    """The pinned model must belong to this project. Allow-list / persona
    membership is intentionally re-checked per turn (see assemble_prompt), so a
    later removal refuses the turn without exposing the unavailable model.

    Delegates the predicate to ``_body_scope.ensure_ref_in_project`` — the
    service's one body-FK scope guard — rather than repeating the
    get-then-compare by hand. The status stays 422; the detail is the shared
    guard's message, which additionally names the offending id. No client or
    test matched the previous string (verified by grep across the frontend,
    every service and the seed bundles)."""
    enforce_model_scope(current_user, str(model_id))
    await ensure_ref_in_project(
        db,
        Model,
        ref_id=model_id,
        project_id=project_id,
        field_name="pinned_model_id",
        noun="a model",
    )


@router.post("", response_model=ConversationResponse, status_code=201)
async def create_conversation(
    project_id: UUID,
    body: ConversationCreate,
    current_user: CurrentUser = Depends(require_capability("chat")),
) -> ConversationResponse:
    _enforce_project_scope(project_id, current_user)
    require_model_persona_conversation(None, current_user)
    choices = selected_model_personas(body)
    caller_kind, caller_ref = _conversation_owner(current_user)
    conv_id: UUID | None = None
    conv_intent: _WebhookIntent | None = None
    committed = False
    try:
        async with _notification_session(current_user.tenant_id) as (db, owner):
            await _require_project_access_and_agent(db, project_id, current_user)
            if body.pinned_model_id is not None:
                await _validate_pinned_model(db, project_id, body.pinned_model_id, current_user)
            await validate_model_personas(project_id, choices, current_user.raw_token)
            conv = AgentConversation(
                project_id=project_id,
                caller_kind=caller_kind,
                caller_ref=caller_ref,
                model_personas=choices,
                pinned_model_id=body.pinned_model_id,
            )
            owner.require()
            db.add(conv)
            await db.flush()
            conv_id = conv.id
            conv_intent = _record_webhook_intent(
                tenant_id=current_user.tenant_id,
                project_id=project_id,
                event_type="conversation.started",
                conversation_id=conv_id,
            )
            await db.commit()
            committed = True
            await db.refresh(conv)
            await release_read_only_transaction(db)
            await _start_webhook(
                owner=owner,
                intent=conv_intent,
                tenant_id=current_user.tenant_id,
                project_id=project_id,
                event_type="conversation.started",
                payload={
                    "caller_kind": conv.caller_kind,
                    "caller_ref": conv.caller_ref,
                    "started_at": conv.started_at.isoformat()
                    if conv.started_at
                    else None,
                },
                conversation_id=conv.id,
            )
            return ConversationResponse.model_validate(conv)
    except BaseException:
        if conv_intent is not None and not committed and conv_id is not None:
            await _report_aborted_if_uncommitted(
                current_user.tenant_id,
                (conv_intent,),
                lambda fdb: _conversation_absent(fdb, project_id, conv_id, (caller_kind, caller_ref)),
            )
        raise


@router.get("", response_model=list[ConversationResponse])
async def list_conversations(
    project_id: UUID,
    current_user: CurrentUser = Depends(require_capability("chat")),
) -> list[ConversationResponse]:
    _enforce_project_scope(project_id, current_user)
    caller_kind, caller_ref = _conversation_owner(current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        await _require_project_access_and_agent(db, project_id, current_user)
        result = await db.execute(
            select(AgentConversation)
            .where(
                AgentConversation.project_id == project_id,
                AgentConversation.caller_kind == caller_kind,
                AgentConversation.caller_ref == caller_ref,
                AgentConversation.deleted_at.is_(None),
            )
            .order_by(
                desc(AgentConversation.pinned_at.isnot(None)),
                desc(AgentConversation.pinned_at),
                desc(AgentConversation.last_active_at),
            )
        )
        return [
            ConversationResponse.model_validate(c)
            for c in result.scalars().all()
        ]
    raise HTTPException(status_code=500, detail="DB session exhausted")


class ChatDisplaySettings(BaseModel):
    enabled: bool
    show_thought_process: bool
    show_semantic_query: bool
    show_physical_query: bool
    feedback_enabled: bool


@router.get("/display-settings")
async def chat_display_settings(
    project_id: UUID,
    current_user: CurrentUser = Depends(require_capability("chat")),
) -> ChatDisplaySettings:
    """Expose only presentation settings under the conversation access policy."""
    _enforce_project_scope(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        cfg = await _require_project_access_and_agent(db, project_id, current_user)
        return ChatDisplaySettings.model_validate(cfg, from_attributes=True)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.get("/{conversation_id}", response_model=ConversationResponse)
async def get_conversation(
    project_id: UUID,
    conversation_id: UUID,
    current_user: CurrentUser = Depends(require_capability("chat")),
) -> ConversationResponse:
    _enforce_project_scope(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        await _require_project_access_and_agent(db, project_id, current_user)
        conv = await _require_scoped_conversation(
            db, project_id, conversation_id, current_user
        )
        return ConversationResponse.model_validate(conv)
    raise HTTPException(status_code=500, detail="DB session exhausted")


# Fast cancellation for a local worker. The locked row below is authoritative
# across workers, including a concurrent send replay.
_running_turns: dict[tuple[str, UUID], set[asyncio.Task]] = {}
_running_turns_lock = threading.Lock()


def _track_running_turn(key: tuple[str, UUID], task: asyncio.Task) -> None:
    with _running_turns_lock:
        running = _running_turns.setdefault(key, set())
        running.add(task)

    def forget(done):
        with _running_turns_lock:
            running.discard(done)
            if not running and _running_turns.get(key) is running:
                _running_turns.pop(key)

    task.add_done_callback(forget)


class StopTurn(BaseModel):
    # The send key identifies a reservation even before turn.started arrives.
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=64)
    turn_id: UUID | None = None
    # The question of a send stopped before it reserved its turn.
    user_message: str | None = Field(default=None, max_length=8000)


async def _stop_unreserved_send(db, conv: AgentConversation, body: StopTurn) -> AgentTurn:
    """Reserve the key of a send that has no turn yet as a stopped turn.

    The caller holds the conversation lock, so no send reserves the key
    meanwhile. Stop is then final at once: a send that arrives with the key
    later finds this terminal turn and replays it instead of running."""
    last = await db.scalar(
        select(func.coalesce(func.max(AgentTurn.turn_index), -1))
        .where(AgentTurn.conversation_id == conv.id)
    )
    stopped = AgentTurn(
        conversation_id=conv.id, turn_index=last + 1,
        user_message=body.user_message or "", status="cancelled",
        answer_text=public_error_message("cancelled"), idempotency_key=body.idempotency_key,
    )
    db.add(stopped)
    await db.flush()
    return stopped


@router.post("/{conversation_id}/stop")
async def stop_turn(
    project_id: UUID,
    conversation_id: UUID,
    body: StopTurn,
    current_user: CurrentUser = Depends(require_capability("chat")),
) -> dict[str, str]:
    _enforce_project_scope(project_id, current_user)
    if not body.turn_id and not body.idempotency_key:
        raise HTTPException(status_code=422, detail="Turn identifier required")
    async for db in get_tenant_db(current_user.tenant_id):
        await _require_project_access_and_agent(db, project_id, current_user)
        # Writers of both rows lock the conversation first. No send can
        # reserve a turn between the lookup below and a stopped reservation.
        conv = await _require_scoped_conversation(
            db, project_id, conversation_id, current_user, lock=True
        )
        require_model_persona_conversation(conv, current_user)
        await validate_model_personas(project_id, conv.model_personas or {}, current_user.raw_token)
        query = select(AgentTurn).where(AgentTurn.conversation_id == conversation_id)
        if body.turn_id:
            query = query.where(AgentTurn.id == body.turn_id)
        if body.idempotency_key:
            query = query.where(AgentTurn.idempotency_key == body.idempotency_key)
        # Serialize against persist_turn even if Stop reached another worker.
        # A committed answer, including one awaiting review, wins the race.
        turn = (await db.execute(query.with_for_update())).scalar_one_or_none()
        if turn is None and body.idempotency_key and not body.turn_id:
            turn = await _stop_unreserved_send(db, conv, body)
        if turn is None:
            raise HTTPException(status_code=404, detail="Turn not found")
        if turn.status == "streaming":
            turn.status = "cancelled"
            turn.answer_text = public_error_message("cancelled")
        result = {"turn_id": str(turn.id), "status": turn.status}
        key = (current_user.tenant_id, turn.id)
        await db.commit()
        if result["status"] == "cancelled":
            with _running_turns_lock:
                tasks = tuple(_running_turns.get(key, ()))
            for task in tasks:
                if not task.done() and not task.cancelling():
                    task.get_loop().call_soon_threadsafe(task.cancel)
        return result
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.get("/{conversation_id}/turns", response_model=list[TurnResponse])
async def list_turns(
    project_id: UUID,
    conversation_id: UUID,
    current_user: CurrentUser = Depends(require_capability("chat")),
) -> list[TurnResponse]:
    """Fetch every turn for a conversation in chronological order."""
    _enforce_project_scope(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        cfg = await _require_project_access_and_agent(db, project_id, current_user)
        conv = await _require_scoped_conversation(
            db, project_id, conversation_id, current_user
        )
        require_model_persona_conversation(conv, current_user)
        await validate_model_personas(project_id, conv.model_personas or {}, current_user.raw_token)
        persona_name = await _resolve_persona_name(db, project_id, conv.persona_id)
        result = await db.execute(
            select(AgentTurn)
            .where(AgentTurn.conversation_id == conversation_id)
            .order_by(AgentTurn.turn_index)
        )
        return [
            _redact_trace(
                t, cfg,
                persona_id=conv.persona_id,
                persona_name=persona_name,
            )
            for t in result.scalars().all()
        ]
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.delete("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(
    project_id: UUID,
    conversation_id: UUID,
    current_user: CurrentUser = Depends(require_capability("chat")),
) -> None:
    _enforce_project_scope(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        await _require_project_access_and_agent(db, project_id, current_user)
        conv = await _require_scoped_conversation(
            db, project_id, conversation_id, current_user, lock=True
        )
        conv.deleted_at = func.now()
        await db.commit()


@router.patch("/{conversation_id}", response_model=ConversationResponse)
async def patch_conversation(
    project_id: UUID,
    conversation_id: UUID,
    body: ConversationPatch,
    current_user: CurrentUser = Depends(require_capability("chat")),
) -> ConversationResponse:
    _enforce_project_scope(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        await _require_project_access_and_agent(db, project_id, current_user)
        conv = await _require_scoped_conversation(
            db, project_id, conversation_id, current_user, lock=True
        )
        if isinstance(current_user, CurrentEmbedUser):
            if body.title is not None or body.pinned is not None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Embed users cannot modify conversation metadata",
                )
        # Persona override is refused for a persona-bound embed token
        # regardless of the value submitted, so it is decided with the other
        # authorization checks rather than mid-mutation.
        if (
            "persona_id" in body.model_fields_set
            and isinstance(current_user, CurrentEmbedUser)
            and current_user.project_persona_id
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Embed token project persona cannot be overridden",
            )

        # EVERY body-supplied foreign key is proven BEFORE the first
        # assignment. The persona check is the one this lane added — the
        # handler used to assign ``conv.persona_id`` straight through, so an id
        # that POST /conversations refused, PATCH accepted; both now call
        # ``_validate_persona``, so the symmetry is structural. Both guards key
        # on the field being PRESENT (``model_fields_set``), never on it being
        # truthy, so an explicit null still clears the pin or the persona back
        # to the project default.
        #
        # Hoisting them above the assignments is not cosmetic. The guards issue
        # a SELECT on a session with autoflush on, so validating in-line would
        # flush the already-assigned title / pinned_at / pinned_model_id to the
        # database on the way to REFUSING the request, leaving correctness
        # resting on the session teardown's rollback rather than on the
        # handler. Nothing is written until every reference has been proven.
        if "pinned_model_id" in body.model_fields_set:
            if body.pinned_model_id is not None:
                await _validate_pinned_model(db, project_id, body.pinned_model_id, current_user)
        require_model_persona_conversation(conv, current_user)
        choices = selected_model_personas(
            body, existing=conv.model_personas, pinned_model_id=conv.pinned_model_id,
        )
        await validate_model_personas(project_id, choices, current_user.raw_token)
        if choices != dict(conv.model_personas or {}):
            # The active conversation lock serializes this boundary with reservations.
            max_idx = await db.scalar(
                select(func.coalesce(func.max(AgentTurn.turn_index), -1))
                .where(AgentTurn.conversation_id == conversation_id)
            )
            conv.ai_history_start_turn_index = max(
                conv.ai_history_start_turn_index or 0, max_idx + 1,
            )

        if body.title is not None:
            conv.title = body.title
        if body.pinned is not None:
            conv.pinned_at = func.now() if body.pinned else None
        # The model pin IS modifiable by embed users — it only ever narrows the
        # agent's access within the caller's existing scope.
        if "pinned_model_id" in body.model_fields_set:
            conv.pinned_model_id = body.pinned_model_id
        conv.model_personas = choices
        await db.commit()
        await db.refresh(conv)
        return ConversationResponse.model_validate(conv)
    raise HTTPException(status_code=500, detail="DB session exhausted")


async def _emit_turn_webhook(
    tenant_id: str,
    project_id: UUID,
    turn,
    cfg: ProjectAgentConfig,
    owner: _WebhookReservation | None = None,
    intent: _WebhookIntent | None = None,
) -> None:
    """Fire the appropriate ``turn.*`` webhook for a freshly persisted
    turn. Refused turns get ``turn.refused``; everything else gets
    ``turn.completed``.

    F-023-01 (round 2) — the payload goes through the same redaction
    gate as every user surface (``_redact_trace``), and in sync judge
    mode the callers only invoke this AFTER ``apply_judge_block``: a
    blocked turn's webhook carries the block message and redacted
    citations, never the original answer."""
    redacted = _redact_trace(turn, cfg)
    payload = {
        "turn_id": str(turn.id),
        "turn_index": turn.turn_index,
        "status": redacted.status,
        "user_message": turn.user_message,
        "answer_text": redacted.answer_text,
        "latency_ms": turn.latency_ms,
        "route": turn.route,
        "citations": redacted.citations,
        "query_result_rows": redacted.query_result_rows,
        "result_meta": redacted.result_meta,
    }
    await _start_webhook(
        owner=owner,
        intent=intent,
        tenant_id=tenant_id,
        project_id=project_id,
        event_type=_turn_webhook_event_type(turn),
        payload=payload,
        conversation_id=turn.conversation_id,
        turn_id=turn.id,
    )


async def _emit_judge_webhook(
    tenant_id: str,
    project_id: UUID,
    turn,
    cfg: ProjectAgentConfig | None = None,
    owner: _WebhookReservation | None = None,
    intent: _WebhookIntent | None = None,
) -> None:
    """Emit ``turn.judge_blocked`` whenever a turn was judge-blocked.

    Bug-6332 — keyed on ``status == "judge_blocked"`` (set by
    ``apply_judge_block``) rather than ``verdict == "fail"`` so a sync-mode
    turn withheld on a non-vetted ``unknown`` verdict (judge could not run)
    also raises the audit event, consistent with the fail-closed block.

    F-023-01 (round 2) — the reasoning is withheld from the
    outbound payload, matching what a user surface would show."""
    if turn.status != "judge_blocked":
        return
    await _start_webhook(
        owner=owner,
        intent=intent,
        tenant_id=tenant_id,
        project_id=project_id,
        event_type="turn.judge_blocked",
        payload={
            "turn_id": str(turn.id),
            "verdict": turn.judge_verdict,
            "reasoning": None,
            "metrics": turn.judge_metrics,
        },
        conversation_id=turn.conversation_id,
        turn_id=turn.id,
    )


def _blocked_unknown_outcome() -> "JudgeOutcome":
    return JudgeOutcome(
        verdict="unknown",
        reasoning="Judge could not run: internal error.",
        metrics={},
    )


class _ModelCallCost(NamedTuple):
    """The spend of one judge or repair model call and its ledger key."""

    entry_id: UUID
    llm_config_id: UUID | None
    provider: str
    input_tokens: int
    output_tokens: int
    cost_usd: float | None = None
    shares: tuple[UsageShare, ...] = ()


def _model_call_cost(
    llm_config_id, provider, input_tokens, output_tokens, cost_usd=None, shares=(),
) -> _ModelCallCost:
    """Give a returned model call its ledger key before any save is tried."""
    return _ModelCallCost(
        uuid4(), llm_config_id, provider, input_tokens, output_tokens, cost_usd, tuple(shares),
    )


async def _add_model_call_costs(db, project_id, turn, cost_records) -> None:
    """Add judge and repair spend to the turn and to the ledger, once per call.

    A call's turn usage and its ledger row are saved in the same transaction,
    so a stored ledger key means the call is fully counted. A save retried
    after a commit whose outcome is unknown therefore adds only the calls
    whose keys are not stored yet."""
    if not cost_records:
        return
    stored = set(await db.scalars(
        select(AgentCostEntry.id).where(
            AgentCostEntry.id.in_([cost.entry_id for cost in cost_records])
        )
    ))
    unsaved = [cost for cost in cost_records if cost.entry_id not in stored]
    if not unsaved:
        return
    turn.usage_input_tokens = (
        (turn.usage_input_tokens or 0) + sum(cost.input_tokens for cost in unsaved)
    )
    turn.usage_output_tokens = (
        (turn.usage_output_tokens or 0) + sum(cost.output_tokens for cost in unsaved)
    )
    for cost in unsaved:
        await record_turn_cost(
            db=db,
            project_id=project_id,
            turn_id=turn.id,
            llm_config_id=cost.llm_config_id,
            provider=cost.provider,
            input_tokens=cost.input_tokens,
            output_tokens=cost.output_tokens,
            cost_usd=cost.cost_usd,
            shares=cost.shares,
            entry_id=cost.entry_id,
        )


_INTERNAL_ERROR_ANSWER = (
    "An internal error occurred while processing your question. Please try again."
)


class _TurnRefused(Exception):
    """A reserved streaming turn the task may not run (agent switched off,
    conversation unavailable or working context changed). Only an authorized
    reservation may be settled."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def _abandon_session(db) -> None:
    """Give up a failed request transaction before recovery writes the turn.

    Rolling back releases the row locks the failed transaction holds on the
    reserved turn, so the recovery session does not wait on them. Rolling back
    also expires every ORM object attached to the session, and reading one
    afterwards would need I/O on the abandoned session; the objects are
    detached first so they keep the values already loaded. Recovery reloads
    what it writes by id on a fresh session. Never raises."""
    if isinstance(db, AsyncSession):
        db.expunge_all()
    try:
        await db.rollback()
    except Exception:
        logger.warning("Rollback of the failed request session failed")


async def _record_unfinished_turn_usage(db, project_id, llm_config_id, turn, usage_totals) -> None:
    """Record the model spend of a turn that ended before its answer was saved.

    A turn stopped by the user, cut off by a lost connection or failed in the
    pipeline has already paid for its model calls. A stopped reservation
    can be closed by another worker before the pipeline records its spend.
    Each call is already priced at the model that served it, and the spend is
    kept under each provider config that incurred it; the provider of the
    first call stands for the answer config."""
    if not (usage_totals["input"] or usage_totals["output"]):
        return
    turn.usage_input_tokens = usage_totals["input"]
    turn.usage_output_tokens = usage_totals["output"]
    shares = tuple(usage_totals.get("shares") or ())
    await record_turn_cost(
        db=db,
        project_id=project_id,
        turn_id=turn.id,
        llm_config_id=llm_config_id,
        provider=shares[0].provider if shares else "",
        input_tokens=usage_totals["input"],
        output_tokens=usage_totals["output"],
        cost_usd=usage_totals.get("cost"),
        shares=shares,
    )


async def _load_agent_config(db, project_id):
    return (await db.execute(
        select(ProjectAgentConfig).where(ProjectAgentConfig.project_id == project_id)
    )).scalar_one_or_none()


async def _block_presentation_config(db, project_id) -> ProjectAgentConfig:
    """The configuration that presents a block: the project's current one,
    or the most restrictive presentation when the project has none."""
    cfg = await _load_agent_config(db, project_id)
    if cfg is None:
        cfg = ProjectAgentConfig(project_id=project_id, judge_mode="sync", judge_block_visibility="opaque")
    return cfg


async def _block_pending_turn(db, project_id, turn, cost_records=()) -> ProjectAgentConfig:
    """Settle a turn whose synchronous review did not finish, on ``db``.

    The judge and repair spend not stored yet is added. A turn whose review is
    unresolved (still held, or ``ok`` without a saved verdict) gets the
    ``unknown`` verdict and the block: a held turn was answered under
    validated-first delivery, so a later change of judge mode never releases
    it (``apply_judge_block``). A turn whose verdict was already saved keeps
    it. The current configuration only decides how the block is presented;
    when the project has none, the most restrictive presentation is used.
    Returns that configuration."""
    await _add_model_call_costs(db, project_id, turn, cost_records)
    cfg = await _block_presentation_config(db, project_id)
    if turn.status == "judge_pending" or (
        turn.status == "ok" and turn.judge_verdict is None
    ):
        outcome = _blocked_unknown_outcome()
        turn.judge_verdict = outcome.verdict
        turn.judge_reasoning = outcome.reasoning
        turn.judge_metrics = outcome.metrics
        apply_judge_block(cfg, turn, outcome)
    return cfg


async def _settle_reserved_turn(
    tenant_id: str,
    project_id: UUID,
    *,
    caller_owner: tuple[str, str] | None,
    turn_id: UUID | None,
    conversation_id: UUID,
    turn_index: int,
    started: float,
    usage_totals: dict,
    status: str = "error",
    answer_text: str = _INTERNAL_ERROR_ANSWER,
    cost_records=(),
    refusal_reason: str | None = None,
    review_intended: bool = False,
    webhook_intents: tuple[_WebhookIntent, ...] = (),
) -> UUID | None:
    """Bring a reserved turn whose processing ended to its terminal state.

    Runs on a fresh session and finds the turn by its reservation, never
    through objects of the failed request. What it does follows the
    persisted state: a turn still ``streaming`` ends as ``status`` with the
    spend of its completed model calls; a turn held for review whose review
    failed is blocked with the judge and repair spend in ``cost_records``
    that is not stored yet; a released answer whose deferred review was
    marked but never dispatched keeps its answer and records the verdict
    ``unknown``; a turn already final, or one this process no longer owns
    (restart recovery closed it), is left as it is. Never raises: the
    scheduler's sweep closes a turn this step cannot reach."""
    which = (
        AgentTurn.conversation_id == conversation_id,
        AgentTurn.turn_index == turn_index,
    )
    if turn_id is not None:
        which += (AgentTurn.id == turn_id,)
    try:
        async for fdb in get_tenant_db(tenant_id):
            conv = await _load_scoped_conversation(
                fdb, project_id, conversation_id, owner=caller_owner
            )
            if conv is None:
                return
            try:
                turn = await lock_for_write(fdb, *which)
            except TurnClosed:
                turn = None
            if turn is None:
                break
            unanswered = turn.status in ("streaming", "cancelled")
            review_unstarted = _review_not_started(turn)
            if unanswered:
                if turn.status == "streaming":
                    turn.status = status
                    turn.answer_text = answer_text
                    if refusal_reason:
                        turn.guardrail_actions = [{"action": "turn_refused", "reason": refusal_reason}]
                turn.latency_ms = int((time.monotonic() - started) * 1000)
                if usage_totals["input"] or usage_totals["output"]:
                    cfg = await _load_agent_config(fdb, project_id)
                    await _record_unfinished_turn_usage(
                        fdb, project_id,
                        cfg.answer_llm_config_id if cfg is not None else None,
                        turn, usage_totals,
                    )
            elif turn.status == "judge_pending":
                await _block_pending_turn(fdb, project_id, turn, cost_records)
                for intent in webhook_intents:
                    _report_webhook_aborted(intent.reference)
                _record_verdict_webhook_intents(
                    tenant_id=tenant_id,
                    project_id=project_id,
                    turn=turn,
                )
            elif _review_not_started(turn):
                # The answer is released; its reviewer was never handed the
                # turn. Every caller settles before it dispatches the review.
                turn.judge_verdict = "unknown"
                turn.judge_reasoning = _REVIEW_NOT_STARTED
            else:
                break
            settled_id = getattr(turn, "id", turn_id)
            await fdb.commit()
            if unanswered:
                if review_intended and turn_id is not None:
                    # A final answer exits above, even if its commit acknowledgement was lost.
                    _report_review(tenant_id, project_id, turn_id, "answer-aborted")
                for intent in webhook_intents:
                    _report_webhook_aborted(intent.reference)
            elif review_unstarted:
                _report_review(tenant_id, project_id, settled_id, "failure_settled")
            return settled_id
    except Exception:
        logger.warning(
            "Could not settle reserved turn (turn_index=%d)", turn_index, exc_info=True,
        )


async def _fail_closed_judge_block(
    db, tenant_id, project_id, turn_id, cost_records=(), *,
    conversation_id: UUID, caller_owner: tuple[str, str] | None, turn=None, cfg=None,
    webhook_intents: dict[str, _WebhookIntent] | None = None,
):
    """Bug-6332 (fail CLOSED) — withhold the answer when the sync-judge
    orchestration itself raises.

    The answer turn is committed as ``judge_pending`` (with the original answer
    text, but NON-releasable) BEFORE the sync judge runs (Bug-8290). ``run_judge``
    is written never to raise, but the surrounding orchestration (history load,
    rubric fetch, narration repair, cost recording, commit) can. If any of that
    raises, the durable row stays ``judge_pending`` — already withheld by
    ``_redact_trace``/``list_turns`` — so the original, unvetted answer never
    reaches the user even on a fully durable failure.

    Settlement rechecks the conversation owner on a fresh tenant session
    using identifiers captured before the judge transaction. A failed
    flush has already expired the caller's objects, so nothing is read from
    them. The caller's session is abandoned first (``_abandon_session``) so its
    row locks are released. ``_block_pending_turn`` then blocks a turn still
    held, keeps a verdict whose save did commit, and adds the judge and repair
    spend in ``cost_records`` that is not stored yet, so each call is counted
    once whatever the failed commit did.

    Returns ``(turn, cfg)`` to serve: the settled turn and the configuration
    loaded on the fresh session. When no session can be used, the caller's
    ``turn`` is blocked in memory with its ``cfg`` and returned, so the
    response withholds the answer; ``None`` when those objects cannot be read
    either. A turn this process no longer owns (restart recovery or the
    judge-pending reaper closed it first) is served as stored and left
    unchanged. Never raises."""
    await _abandon_session(db)

    settled_intents: dict[str, _WebhookIntent] = {}
    committed = False
    try:
        # The refreshed result is handed to webhook dispatch. Close the
        # recovery session first, even when a different owner settled it.
        async with aclosing(get_tenant_db(tenant_id)) as sessions:
            async for fdb in sessions:
                if await _load_scoped_conversation(
                    fdb, project_id, conversation_id, owner=caller_owner
                ) is None:
                    return None
                try:
                    fresh = await lock_for_write(
                        fdb, AgentTurn.id == turn_id, AgentTurn.conversation_id == conversation_id
                    )
                except TurnClosed:
                    # Restart recovery or the judge-pending reaper finished it
                    # first: serve that outcome unchanged.
                    await fdb.rollback()
                    if await _load_scoped_conversation(
                        fdb, project_id, conversation_id, owner=caller_owner
                    ) is None:
                        return None
                    closed = await load_scoped_record(
                        fdb, AgentTurn, turn_id, conversation_id=conversation_id, populate_existing=True
                    )
                    if closed is None:
                        return None
                    if webhook_intents and closed.status == "error":
                        for intent in webhook_intents.values():
                            _report_webhook_aborted(intent.reference)
                        webhook_intents.clear()
                    return closed, await _block_presentation_config(fdb, project_id)
                if fresh is None:
                    return None
                was_pending = (
                    fresh.status == "judge_pending"
                    or (fresh.status == "ok" and fresh.judge_verdict is None)
                )
                fresh_cfg = await _block_pending_turn(fdb, project_id, fresh, cost_records)
                if was_pending:
                    if webhook_intents:
                        for intent in webhook_intents.values():
                            _report_webhook_aborted(intent.reference)
                        webhook_intents.clear()
                    settled_intents = _record_verdict_webhook_intents(
                        tenant_id=tenant_id,
                        project_id=project_id,
                        turn=fresh,
                    )
                    if webhook_intents is not None:
                        webhook_intents.update(settled_intents)
                await fdb.commit()
                committed = True
                await fdb.refresh(fresh)
                return fresh, fresh_cfg
    except Exception:
        logger.exception("Fail-closed judge block could not persist the block")
        if settled_intents and not committed:
            aborted = await _report_aborted_if_uncommitted(
                tenant_id,
                tuple(settled_intents.values()),
                lambda check_db: _turn_still_judge_pending(check_db, project_id, conversation_id, caller_owner, turn_id),
            )
            if aborted and webhook_intents is not None:
                for key, intent in list(webhook_intents.items()):
                    if intent in settled_intents.values():
                        webhook_intents.pop(key, None)
    except BaseException:
        if settled_intents and not committed:
            aborted = await _report_aborted_if_uncommitted(
                tenant_id,
                tuple(settled_intents.values()),
                lambda check_db: _turn_still_judge_pending(check_db, project_id, conversation_id, caller_owner, turn_id),
            )
            if aborted and webhook_intents is not None:
                for key, intent in list(webhook_intents.items()):
                    if intent in settled_intents.values():
                        webhook_intents.pop(key, None)
        raise

    # Last resort: the DB is unusable. The durable row is still
    # ``judge_pending`` (Bug-8290), which every reader withholds; the caller's
    # copy is put back to held and blocked so the immediate response withholds
    # the answer too.
    try:
        outcome = _blocked_unknown_outcome()
        turn.status = "judge_pending"
        turn.judge_verdict = outcome.verdict
        turn.judge_reasoning = outcome.reasoning
        turn.judge_metrics = outcome.metrics
        apply_judge_block(cfg, turn, outcome)
        return turn, cfg
    except Exception:
        logger.exception("Fail-closed in-memory judge block also failed")
    return None


_DEFAULT_JUDGE_HISTORY_LIMIT = 20


async def _prior_turns_for_judge(
    db,
    conversation_id: UUID,
    exclude_turn_id: UUID | None = None,
    *,
    project_id: UUID | None = None,
    caller_owner: tuple[str, str] | None = None,
    max_turns: int = _DEFAULT_JUDGE_HISTORY_LIMIT,
) -> list[dict[str, str]]:
    """Return prior turns as a flat list of {role, content} dicts.

    Bug-5957 -- previously the full conversation history was loaded and
    sent to the judge LLM without any bound.  A long-running
    conversation could exceed the model's context window or waste tokens.
    The ``max_turns`` parameter (default 20, aligned with
    ``session_history_depth``) applies a sliding window so only the most
    recent turns are included.

    Bug-6011 follow-up -- the window is also applied at the SQL level
    (``ORDER BY turn_index DESC LIMIT``) instead of fetching every row and
    slicing in Python, so an old, very long conversation no longer forces
    an unbounded DB fetch on every judge call."""
    if project_id is not None:
        conversation = await _load_scoped_conversation(
            db, project_id, conversation_id, owner=caller_owner
        )
        if conversation is None:
            raise _TurnRefused("conversation_not_found")
    else:
        conversation = await db.get(AgentConversation, conversation_id)
        if conversation is None or getattr(conversation, "deleted_at", None) is not None:
            raise ValueError("Conversation unavailable for judge history")
    history_floor = conversation.ai_history_start_turn_index or 0
    if max_turns > 0:
        # Fetch one extra row so that, if the excluded (just-persisted)
        # turn falls inside the window, we still end up with max_turns
        # rows after filtering it out below.
        q = await db.execute(
            select(AgentTurn)
            .where(AgentTurn.conversation_id == conversation_id, AgentTurn.turn_index >= history_floor)
            .order_by(AgentTurn.turn_index.desc())
            .limit(max_turns + 1)
        )
        turns = list(q.scalars().all())
        turns.reverse()  # back to chronological order
    else:
        q = await db.execute(
            select(AgentTurn)
            .where(AgentTurn.conversation_id == conversation_id, AgentTurn.turn_index >= history_floor)
            .order_by(AgentTurn.turn_index)
        )
        turns = list(q.scalars().all())
    if exclude_turn_id:
        turns = [t for t in turns if t.id != exclude_turn_id]
    if max_turns > 0 and len(turns) > max_turns:
        turns = turns[-max_turns:]
    # Bug-10453: earlier answers reach the judge only under the tags live now.
    from src.prompt.assembler import HISTORY_WITHHELD_ANSWER, eligible_history, withheld_history_turn_ids

    turns = eligible_history(turns)
    withheld_ids = await withheld_history_turn_ids(db, turns)
    history: list[dict[str, str]] = []
    for t in turns:
        if t.user_message:
            history.append({"role": "user", "content": t.user_message})
        if t.answer_text or getattr(t, "status", None) == "error":
            answer = (
                _safe_persisted_error_answer(t)
                if getattr(t, "status", None) == "error" else t.answer_text
            )
            history.append({
                "role": "assistant",
                "content": HISTORY_WITHHELD_ANSWER if t.id in withheld_ids else answer,
            })
    return history


def _report_review(tenant_id, project_id, turn_id, disposition):
    logger.info("Agent async judge %s tenant=%s project=%s turn=%s",
                disposition, tenant_id, project_id, turn_id)


async def _review_after_response(*args, owner, **kwargs):
    try:
        await _judge_turn_background(*args, owner=owner, **kwargs)
    finally:
        owner.release()


async def _lock_reviewed_turn(db, conversation_id: UUID, turn_id: UUID) -> AgentTurn | None:
    """Lock a turn under deferred review, after any writer that holds it."""
    return await load_scoped_record(
        db, AgentTurn, turn_id, conversation_id=conversation_id,
        with_for_update=True, populate_existing=True,
    )


def _review_open(turn: AgentTurn) -> bool:
    """Whether a deferred reviewer may still record its verdict on ``turn``."""
    return turn.judge_verdict is None and may_write(turn)


async def _judge_turn_background(
    tenant_id: str,
    project_id: UUID,
    turn_id: UUID,
    conversation_id: UUID,
    system_prompt: str,
    user_message: str,
    plan: Optional[dict],
    answer_text: str,
    sample_rows: Optional[list],
    result_row_count: int | None = None,
    system_sections: list[tuple[str, str]] | None = None,
    grounding_matches: str | None = None,
    date_anchor: str | None = None,
    shape_facts: dict | None = None,
    result_meta: dict[str, Any] | None = None,
    owner: _WebhookReservation | None = None,
    *,
    caller_owner: tuple[str, str] | None,
) -> None:
    """Background-task entry: open a fresh tenant DB session, run the
    judge LLM, write the verdict to the turn row.

    R2 (F2) — ``system_sections`` / ``grounding_matches`` are captured from the
    planner bundle at dispatch time and forwarded to run_judge so the async
    judge scores against the distilled evidence pack (and sees the retrieved
    glossary cards the planner used). Absent them, run_judge falls back to the
    verbatim ``system_prompt`` — never less evidence.

    Integration fix — ``date_anchor`` (the per-turn ``## DATE ANCHOR`` text Lane
    G moved into the user suffix) is likewise captured at dispatch and forwarded
    so the async judge anchors relative-date verification on the same current
    date the planner used.

    The judge call gets its ledger key as soon as it returns. When the verdict
    transaction fails, the recovery session keeps a verdict that did commit
    (or records ``unknown``) and adds the judge spend only when its ledger key
    is not stored, so the call is counted once whether the commit failed or
    only its acknowledgement was lost.
    """
    pending_costs: list[_ModelCallCost] = []
    committed = False
    judge_webhook_intent: _WebhookIntent | None = None
    db = None
    try:
        async with aclosing(get_tenant_db(tenant_id)) as sessions:
            async for db in sessions:
                cfg = await db.execute(
                    select(ProjectAgentConfig).where(
                        ProjectAgentConfig.project_id == project_id
                    )
                )
                cfg_row = cfg.scalar_one_or_none()
                if cfg_row is None:
                    _report_review(tenant_id, project_id, turn_id, "config_missing")
                    return
                conversation_history = await _prior_turns_for_judge(
                    db, conversation_id, exclude_turn_id=turn_id,
                    project_id=project_id, caller_owner=caller_owner,
                    max_turns=getattr(cfg_row, "session_history_depth", _DEFAULT_JUDGE_HISTORY_LIMIT) or _DEFAULT_JUDGE_HISTORY_LIMIT,
                )
                outcome = await run_judge(
                    db=db,
                    cfg=cfg_row,
                    system_prompt=system_prompt,
                    user_message=user_message,
                    plan=plan,
                    answer_text=answer_text,
                    sample_rows=sample_rows,
                    result_row_count=result_row_count,
                    conversation_history=conversation_history,
                    system_sections=system_sections,
                    grounding_matches=grounding_matches,
                    date_anchor=date_anchor,
                    shape_facts=shape_facts,
                    result_meta=result_meta,
                )
                if outcome.usage_input_tokens or outcome.usage_output_tokens:
                    pending_costs.append(_model_call_cost(
                        cfg_row.judge_llm_config_id or cfg_row.answer_llm_config_id,
                        outcome.provider or "unknown",
                        outcome.usage_input_tokens,
                        outcome.usage_output_tokens,
                        outcome.usage_cost_usd,
                        outcome.usage_shares,
                    ))
                turn = await _lock_reviewed_turn(db, conversation_id, turn_id)
                if turn is None:
                    _report_review(tenant_id, project_id, turn_id, "turn_missing")
                    return
                # Recovery or a settlement may have recorded the outcome first:
                # the verdict is written only while the review is still open.
                judged = _review_open(turn)
                if judged:
                    turn.judge_verdict = outcome.verdict
                    turn.judge_reasoning = outcome.reasoning
                    turn.judge_metrics = outcome.metrics
                    # D1.1 — async mode: block before commit if verdict=fail.
                    apply_judge_block(cfg_row, turn, outcome)
                await _add_model_call_costs(db, project_id, turn, pending_costs)
                if judged and turn.status == "judge_blocked":
                    judge_webhook_intent = _record_webhook_intent(
                        tenant_id=tenant_id,
                        project_id=project_id,
                        event_type="turn.judge_blocked",
                        conversation_id=turn.conversation_id,
                        turn_id=turn.id,
                    )
                await db.commit()
                committed = True
                _report_review(
                    tenant_id, project_id, turn_id, "committed" if judged else "already_settled",
                )
                if judged:
                    await _emit_judge_webhook(
                        tenant_id, project_id, turn, cfg_row,
                        owner=owner, intent=judge_webhook_intent,
                    )
                return
    except Exception:
        logger.exception("Background judge task failed")
        if committed:
            return
        if db is not None:
            await _abandon_session(db)
        try:
            async with aclosing(get_tenant_db(tenant_id)) as sessions:
                async for db in sessions:
                    turn = None if await _conversation_absent(
                        db, project_id, conversation_id, caller_owner
                    ) else await _lock_reviewed_turn(db, conversation_id, turn_id)
                    if turn is None:
                        _report_review(tenant_id, project_id, turn_id, "turn_missing")
                        return
                    aborted_verdict = _review_open(turn)
                    if aborted_verdict:
                        turn.judge_verdict = "unknown"
                        turn.judge_reasoning = "Judge task failed with an internal error"
                    await _add_model_call_costs(db, project_id, turn, pending_costs)
                    await db.commit()
                    _report_review(tenant_id, project_id, turn_id, "failure_settled")
                    if aborted_verdict and judge_webhook_intent is not None:
                        _report_webhook_aborted(judge_webhook_intent.reference)
                    break
        except Exception:
            _report_review(tenant_id, project_id, turn_id, "save_failed")
            logger.exception("Failed to persist unknown verdict after judge error")
    except BaseException:
        if not committed and judge_webhook_intent is not None:
            if db is not None:
                await _abandon_session(db)
            await _report_aborted_if_uncommitted(
                tenant_id,
                (judge_webhook_intent,),
                lambda fdb: _async_verdict_uncommitted(fdb, project_id, conversation_id, caller_owner, turn_id),
            )
        raise


def _shape_trace_from_outcome(outcome: TurnOutcome) -> dict[str, Any] | None:
    semantic = getattr(outcome, "semantic_query", None)
    if not isinstance(semantic, dict):
        return None
    shape = semantic.get("shape")
    return shape if isinstance(shape, dict) else None


def _shape_id_from_semantic_query(semantic: Any) -> str | None:
    if not isinstance(semantic, dict):
        return None
    shape = semantic.get("shape")
    if not isinstance(shape, dict):
        return None
    value = shape.get("shape_id")
    return value if isinstance(value, str) else None


@dataclass
class _NarrationRepairAttempt:
    repaired_answer: str
    judge_outcome: JudgeOutcome
    accepted: bool
    actions: list[dict[str, Any]]


async def _judge_bundle(outcome: TurnOutcome, *args, **kwargs):
    original = getattr(outcome, "judge_bundle", None)
    if original is not None:
        return original

    from src.prompt.assembler import assemble_prompt

    return await assemble_prompt(*args, **kwargs)


def _judge_plan(outcome: TurnOutcome) -> dict | None:
    # The original owner receipt is evidence only. Keep it out of public
    # traces and future conversation plans, even if the answer is blocked.
    receipt = getattr(outcome, "definition_evidence", None)
    if receipt:
        return {**(outcome.plan or {}), "definition_receipt": receipt}
    return outcome.plan


def _repair_system(bundle, plan: dict | None) -> str:
    from src.prompt.assembler import model_narration_system

    for tool in ("query", "evaluate_kpi", "preview_named_set", "describe_model"):
        body = (plan or {}).get(tool)
        if isinstance(body, dict) and body.get("model_id"):
            return model_narration_system(bundle, body["model_id"]) or ""
    return model_narration_system(bundle, (plan or {}).get("model_id")) or ""


async def _repair_narration_after_sync_judge_fail(
    *,
    db,
    cfg,
    system_prompt: str,
    narration_system_prompt: str,
    user_message: str,
    outcome: TurnOutcome,
    judge_outcome: JudgeOutcome,
    sample_rows: list[dict[str, Any]] | None,
    result_row_count: int | None,
    conversation_history: list[dict[str, str]] | None,
    system_sections: list[tuple[str, str]] | None = None,
    grounding_matches: str | None = None,
    date_anchor: str | None = None,
    cost_records: list[_ModelCallCost],
) -> _NarrationRepairAttempt | None:
    """One narration repair after a repairable sync-judge fail.

    Each model call's spend is appended to ``cost_records`` as soon as the
    call returns, so it is recorded even when a later step raises.
    """
    if (
        outcome.status != "ok"
        or "describe_model" in (outcome.plan or {})
        or judge_outcome.verdict != "fail"
        or not judge_outcome.repairable
        or judge_outcome.security_failure
    ):
        return None

    from src import pipeline
    from src.narrate.formatting import prepare_narration_evidence
    from src.narrate.narrate import _CONTROL_RECORD_INSTRUCTIONS, narration_sample
    from src.planning.control_record import REFUSE, split_narration

    # Bug-10116 (F06): reuse answer model + narrator framing; pass judge finding.
    llm_config = await resolve_agent_llm_config(cfg.project_id, "answer", db)
    adapter = build_adapter(llm_config)
    shape_trace = _shape_trace_from_outcome(outcome)
    shape_facts = judge_facts_from_shape_trace(shape_trace)
    rows = narration_sample(sample_rows or [], pipeline._MAX_NARRATE_ROWS)
    narration_rows, fixtures, display_facts = prepare_narration_evidence(
        rows, list(rows[0]) if rows else [], outcome.measure_formats,
        fixtures=(shape_facts or {}).get("fixtures"), shape_facts=shape_facts,
        currency_code=outcome.currency_code,
    )
    if fixtures is not None:
        repair_fixtures = {**fixtures, "rows_sent_to_narrator": len(narration_rows)}
        display_facts = {**(display_facts or {}), "fixtures": repair_fixtures}
    payload = {
        "user_question": user_message,
        "original_answer": outcome.answer_text,
        "result_row_count": result_row_count,
        "sample_rows": narration_rows,
        "shape_facts": display_facts,
        "accepted_presentation": {
            "chart_type": getattr(outcome, "chart_type", None),
            "shape": (shape_trace or {}).get("shape") if isinstance(shape_trace, dict) else None,
        },
        "judge_feedback": {
            "verdict": judge_outcome.verdict,
            "reasoning": judge_outcome.reasoning,
            "metrics": judge_outcome.metrics,
            "repairable": judge_outcome.repairable,
            "security_failure": judge_outcome.security_failure,
        },
        "conversation_history": conversation_history or [],
    }
    # Bug-10122: repair uses narrator policy, not planner system.
    repair_system = _REPAIR["system"].format(
        narration_system=narration_system_prompt, control_record=_CONTROL_RECORD_INSTRUCTIONS,
    )
    repair_prompt = _REPAIR["user"].format(
        feedback=data_block(payload["judge_feedback"]),
        inputs=data_block({k: v for k, v in payload.items() if k != "judge_feedback"}),
    )
    repaired_raw: str | None = None
    try:
        repaired_raw = (await adapter.complete(repair_system, repair_prompt)).strip()
    except Exception:
        # The original fail verdict stands, so the answer stays withheld.
        logger.exception("Narration repair LLM call failed; the judge verdict stands")
    finally:
        # Taken before the reply is interpreted: a refused or failed repair
        # call is still billed.
        usage = take_call_usage(adapter)
        if usage.input_tokens or usage.output_tokens:
            cost_records.append(_model_call_cost(
                cfg.answer_llm_config_id,
                getattr(llm_config, "provider", "unknown") or "unknown",
                usage.input_tokens,
                usage.output_tokens,
                usage.cost_usd,
                usage.shares,
            ))
    if repaired_raw is None:
        return None
    split = split_narration(repaired_raw)
    if split.control is not None and split.control.action == REFUSE:
        return None
    repaired = split.answer_text if split.control is not None else repaired_raw
    output = apply_output_guardrails(cfg, repaired)
    repaired = with_calculation_notice(output.text, getattr(outcome, "calculation_notice", None))

    repaired_judge = await run_judge(
        db=db,
        cfg=cfg,
        system_prompt=system_prompt,
        user_message=user_message,
        plan=_judge_plan(outcome),
        answer_text=repaired,
        sample_rows=sample_rows,
        result_row_count=result_row_count,
        conversation_history=conversation_history,
        system_sections=system_sections,
        grounding_matches=grounding_matches,
        date_anchor=date_anchor,
        shape_facts=shape_facts,
        result_meta=outcome.result_meta,
    )
    if repaired_judge.usage_input_tokens or repaired_judge.usage_output_tokens:
        cost_records.append(_model_call_cost(
            cfg.judge_llm_config_id or cfg.answer_llm_config_id,
            repaired_judge.provider or "unknown",
            repaired_judge.usage_input_tokens,
            repaired_judge.usage_output_tokens,
            repaired_judge.usage_cost_usd,
            repaired_judge.usage_shares,
        ))
    actions = list(output.actions)
    accepted = repaired_judge.verdict in {"pass", "warn"}
    if accepted:
        actions.append({
            "layer": "judge",
            "action": "repair",
            "reason": "judge_narration_repair",
            "original_verdict": judge_outcome.verdict,
        })
    return _NarrationRepairAttempt(
        repaired_answer=repaired,
        judge_outcome=repaired_judge,
        accepted=accepted,
        actions=actions,
    )


async def _apply_sync_judge_to_turn(
    *,
    db,
    cfg,
    project_id: UUID,
    turn,
    outcome: TurnOutcome,
    judge_outcome: JudgeOutcome,
    system_prompt: str,
    narration_system_prompt: str,
    user_message: str,
    sample_rows: list[dict[str, Any]] | None,
    conversation_history: list[dict[str, str]] | None,
    system_sections: list[tuple[str, str]] | None,
    grounding_matches: str | None,
    date_anchor: str | None,
    cost_records: list[_ModelCallCost],
    tenant_id: str | None = None,
    webhook_intents: dict[str, _WebhookIntent] | None = None,
) -> JudgeOutcome:
    """Shared D4–D7 path for `/messages` and `/messages/stream`.

    One narration repair when the verdict is fail and `repairable`, then
    block, cost, and commit. Callers emit the endpoint-specific webhook
    and stream events after this returns.

    ``cost_records`` is the caller's list of judge and repair spend, each
    call with its ledger key. When this raises, even after the commit
    reached the database, the caller hands the list to
    ``_fail_closed_judge_block``, which adds only the calls not stored.
    """
    if judge_outcome.usage_input_tokens or judge_outcome.usage_output_tokens:
        cost_records.append(_model_call_cost(
            cfg.judge_llm_config_id or cfg.answer_llm_config_id,
            judge_outcome.provider or "unknown",
            judge_outcome.usage_input_tokens,
            judge_outcome.usage_output_tokens,
            judge_outcome.usage_cost_usd,
            judge_outcome.usage_shares,
        ))

    repair = await _repair_narration_after_sync_judge_fail(
        db=db,
        cfg=cfg,
        system_prompt=system_prompt,
        narration_system_prompt=narration_system_prompt,
        user_message=user_message,
        outcome=outcome,
        judge_outcome=judge_outcome,
        sample_rows=sample_rows,
        result_row_count=outcome.result_row_count,
        conversation_history=conversation_history,
        system_sections=system_sections,
        grounding_matches=grounding_matches,
        date_anchor=date_anchor,
        cost_records=cost_records,
    )
    # The verdict applies only while this process still owns the pending
    # turn; the row stays locked until the commit below.
    if await lock_for_write(db, AgentTurn.id == turn.id, AgentTurn.status == "judge_pending") is None:
        raise TurnClosed(f"turn {turn.id} is no longer awaiting its verdict")
    if repair is not None:
        if repair.accepted:
            outcome.answer_text = repair.repaired_answer
            turn.answer_text = repair.repaired_answer
            turn.guardrail_actions = list(turn.guardrail_actions or []) + repair.actions
            judge_outcome = repair.judge_outcome
    turn.judge_verdict = judge_outcome.verdict
    turn.judge_reasoning = judge_outcome.reasoning
    turn.judge_metrics = judge_outcome.metrics
    apply_judge_block(cfg, turn, judge_outcome)
    if turn.status == "ok" and outcome.status in {"clarify", "refused"}:
        turn.status = outcome.status
    await _add_model_call_costs(db, project_id, turn, cost_records)
    if tenant_id is not None and webhook_intents is not None:
        webhook_intents.update(
            _record_verdict_webhook_intents(
                tenant_id=tenant_id,
                project_id=project_id,
                turn=turn,
            )
        )
    await db.commit()
    await db.refresh(turn)
    return judge_outcome


async def _serve_closed_turn(
    db,
    project_id: UUID,
    conversation_id: UUID,
    turn_id: UUID,
    *,
    owner: tuple[str, str] | None,
) -> TurnResponse:
    """Serve a turn another writer closed while this synchronous send ran.

    Called after the rollback that ended the refused write. A rollback expires
    every loaded row, the project's agent configuration included, so the
    configuration, the conversation and the turn are read again; one that has
    gone, or an agent switched off meanwhile, answers as a new request would.
    """
    cfg = await _require_agent_enabled(db, project_id)
    conv = await _load_scoped_conversation(
        db,
        project_id,
        conversation_id,
        owner=owner,
        populate_existing=True,
    )
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    closed = await load_scoped_record(
        db,
        AgentTurn,
        turn_id,
        populate_existing=True,
        conversation_id=conversation_id,
    )
    if closed is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    persona_name = await _resolve_persona_name(db, project_id, conv.persona_id)
    return _redact_trace(closed, cfg, persona_id=conv.persona_id, persona_name=persona_name)


@router.post("/{conversation_id}/messages", response_model=TurnResponse)
async def send_message(
    project_id: UUID,
    conversation_id: UUID,
    body: MessageSend,
    background_tasks: BackgroundTasks,
    current_user: CurrentUser = Depends(require_capability("chat")),
    idempotency_key: Optional[str] = Header(
        default=None, alias="Idempotency-Key", max_length=64
    ),
) -> TurnResponse:
    """Assemble three-layer prompt, call answer LLM, dispatch
    tool call (query/clarify/refuse), narrate query results, persist the
    full F2 turn row.

    Async judge (B4) wraps this pipeline; SSE streaming (C1) replaces
    the synchronous return.
    """
    _enforce_project_scope(project_id, current_user)
    started = time.monotonic()
    jwt_token = current_user.raw_token

    async with _notification_session(current_user.tenant_id) as (db, owner):
        cfg = await _require_project_access_and_agent(db, project_id, current_user)
        conv = await _require_scoped_conversation(
            db, project_id, conversation_id, current_user, lock=True
        )
        require_model_persona_conversation(conv, current_user)
        await validate_model_personas(project_id, conv.model_personas or {}, current_user.raw_token)
        working_scope = _turn_working_scope(body, conv)

        # F-023-10 — reserve-and-commit the turn index in its own short
        # transaction (the streaming path already does this). The previous
        # code held a SELECT ... FOR UPDATE row lock on the conversation
        # across the whole LLM pipeline (multiple model calls, potentially
        # minutes), causing idle-in-transaction connections and serialising
        # a user's concurrent requests for the duration of LLM latency.
        # F-023-11 — the reserved placeholder row also gives persist_turn a
        # real turn.id before record_turn_cost runs, so the answer-cost
        # ledger row is no longer written with turn_id=NULL.
        # Bug-6521 — reserve idempotently: a retried POST carrying the same
        # Idempotency-Key must not mint a second turn.
        reservation = await _reserve_turn(
            db, conversation_id, user_message=body.text, idempotency_key=idempotency_key,
            working_scope=working_scope, before_write=owner.require,
        )
        if reservation.is_duplicate and reservation.existing_turn_id is not None:
            # The key's turn exists (finished, or still run by the first
            # request). Return its persisted state instead of running again,
            # read from the database: the reservation may hold an older copy.
            existing_turn = (await db.execute(
                select(AgentTurn).where(
                    AgentTurn.id == reservation.existing_turn_id,
                    AgentTurn.conversation_id == conversation_id,
                ).execution_options(populate_existing=True)
            )).scalar_one_or_none()
            if existing_turn is None:
                raise HTTPException(status_code=404, detail="Turn not found")
            persona_name = await _resolve_persona_name(db, project_id, conv.persona_id)
            return _redact_trace(
                existing_turn, cfg,
                persona_id=conv.persona_id,
                persona_name=persona_name,
            )
        next_idx = reservation.turn_index

        # Bug-7366 -- pessimistic budget reservation (committed in its own
        # short transaction so concurrent sessions see it).
        budget_reservation_id = None
        if getattr(cfg, "daily_token_budget", 0) > 0 or getattr(cfg, "daily_cost_budget_usd", 0) > 0:
            budget_reservation_id = await reserve_budget(
                current_user.tenant_id, cfg.project_id,
                provider="unknown",
                max_output_tokens=4096,
            )

        turn_instant = datetime.now(timezone.utc)
        usage_totals = {"input": 0, "output": 0}
        dispatch = None
        turn_webhook_intent: _WebhookIntent | None = None
        try:
            outcome = await run_turn(
                db=db,
                cfg=cfg,
                conversation=conv,
                user_message=body.text,
                jwt_token=jwt_token,
                usage_totals=usage_totals,
                **({"model_fact_groups": working_scope["model_fact_groups"]} if working_scope else {}),
                reference_instant=turn_instant,
                # The reservation created the durable AgentTurn row before
                # the pipeline starts. Reuse that id in turn.started; never
                # mint a second lifecycle identity in the pipeline.
                turn_id=reservation.existing_turn_id,
                embed_model_ids=(
                    current_user.model_ids
                    if isinstance(current_user, CurrentEmbedUser)
                    else None
                ),
                budget_reservation_id=budget_reservation_id,
            )
            _stamp_turn_scope(outcome, working_scope)

            # Bug-7366 -- delete the reservation; record_turn_cost writes real cost.
            await reconcile_budget_reservation(current_user.tenant_id, budget_reservation_id)

            turn = await persist_turn(
                db=db,
                conversation=conv,
                turn_index=next_idx,
                user_message=body.text,
                outcome=outcome,
                started_monotonic=started,
                cfg=cfg,
                llm_provider=outcome.provider or "",
                budget_reservation_id=budget_reservation_id,
            )
            # F-023-01 (round 2) — in sync judge mode the turn.completed
            # webhook must not leave before the verdict: a turn the judge is
            # about to block would otherwise ship the unredacted original to
            # the webhook_url. Deferred to after apply_judge_block below.
            dispatch = judge_dispatch_mode(cfg, outcome.status, getattr(outcome, "diagnostics", None))
            sync_judge_pending = dispatch == "sync"
            # Bug-8290 — persist the answer turn in the NON-releasable
            # ``judge_pending`` state instead of ``ok`` BEFORE this commit, so the
            # durable row that becomes user-reachable (via list_turns or an
            # idempotency-key replay) during the judge window exposes no unvetted
            # answer. The sync judge path below flips it to ``ok`` (release) on
            # pass/warn or ``judge_blocked`` on block/unknown; any failure leaves it
            # ``judge_pending`` = withheld (durable fail-closed, closing the Bug-6587
            # total-DB-outage residual). Async mode is unchanged (stays ``ok``).
            # Judge mode ``off`` stays ``ok`` with a null verdict (D3).
            _mark_review(turn, dispatch)
            if dispatch == "async":
                _report_review(current_user.tenant_id, project_id, turn.id, "pending")
            if not sync_judge_pending:
                turn_webhook_intent = _record_webhook_intent(
                    tenant_id=current_user.tenant_id,
                    project_id=project_id,
                    event_type=_turn_webhook_event_type(turn),
                    conversation_id=conv.id,
                    turn_id=turn.id,
                )
            await db.commit()
            await db.refresh(turn)
            persona_id = conv.persona_id
        except TurnClosed:
            # Restart recovery closed the turn while it ran (``persist_turn``
            # refused the write after the budget reservation was reconciled):
            # serve its outcome.
            await db.rollback()
            await _settle_reserved_turn(
                current_user.tenant_id, project_id,
                caller_owner=_conversation_scope_owner(current_user), turn_id=reservation.existing_turn_id,
                conversation_id=conversation_id, turn_index=next_idx, started=started,
                usage_totals=usage_totals, status="cancelled", answer_text=public_error_message("cancelled"),
            )
            return await _serve_closed_turn(
                db,
                project_id,
                conversation_id,
                reservation.existing_turn_id,
                owner=_conversation_scope_owner(current_user),
            )
        except BaseException as exc:
            # F-023-10/11 -- every exit between the reservation and the
            # committed answer settles the reserved turn: still ``streaming``
            # records its interruption or failure and model spend, a committed
            # ``judge_pending`` row is blocked, a final row is left alone.
            interrupted = isinstance(exc, asyncio.CancelledError)
            if not interrupted:
                logger.exception("Sync pipeline failed: %s", type(exc).__name__)
            await reconcile_budget_reservation(current_user.tenant_id, budget_reservation_id)
            await _abandon_session(db)
            await _settle_reserved_turn(
                current_user.tenant_id,
                project_id,
                caller_owner=_conversation_scope_owner(current_user),
                turn_id=reservation.existing_turn_id,
                conversation_id=conversation_id,
                turn_index=next_idx,
                started=started,
                usage_totals=usage_totals,
                review_intended=dispatch == "async",
                webhook_intents=(
                    (turn_webhook_intent,) if turn_webhook_intent is not None else ()
                ),
                status="interrupted" if interrupted else "error",
                answer_text=public_error_message("interrupted") if interrupted else _INTERNAL_ERROR_ANSWER,
            )
            if interrupted:
                raise
            # Bug-6010 -- return 503 for LLM timeouts instead of a
            # generic 500 so callers can distinguish transient provider
            # issues from internal server errors.
            if _is_llm_timeout(exc):
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=(
                        "The language model provider did not respond in time. "
                        "The service may be temporarily overloaded -- "
                        "please try again shortly."
                    ),
                )
            raise HTTPException(status_code=500, detail="Pipeline error")

        # The review of an answer released first is handed over last: it is
        # settled here when anything before the hand-over fails.
        deferred_review = None
        try:
            if not sync_judge_pending:
                await release_read_only_transaction(db)
                await _emit_turn_webhook(
                    current_user.tenant_id, project_id, turn, cfg,
                    owner=owner, intent=turn_webhook_intent,
                )

            # Judge dispatch — only meaningful when the agent actually answered
            # and judge mode is not ``off``.
            if dispatch is not None:
                sample_rows = outcome.result_sample
                try:
                    # F-023-16 — exclude the just-persisted turn so the judge's
                    # copy of the agent system prompt does not carry the current
                    # question/answer as CONVERSATION HISTORY (which
                    # _prior_turns_for_judge already excludes).
                    bundle = await _judge_bundle(
                        outcome, db, cfg, conv, body.text,
                        model_personas=conv.model_personas or {},
                        **({"model_fact_groups": working_scope["model_fact_groups"]} if working_scope else {}),
                        pinned_model_id=conv.pinned_model_id,
                        exclude_turn_id=turn.id,
                        # Bug-6575 — the judge's rebuilt system prompt must reflect
                        # the same embed model-scope the planner saw, so restricted
                        # model metadata never reaches the judge LLM either.
                        embed_model_ids=(
                            current_user.model_ids
                            if isinstance(current_user, CurrentEmbedUser)
                            else None
                        ),
                        # Bug-9897: the judge's rebuilt prompt must be grounded on
                        # the same executor-resolved surface the planner saw.
                        jwt_token=jwt_token,
                        reference_instant=turn_instant,
                        reference_dates=getattr(outcome, "reference_dates", None),
                        include_selectable_catalogue=judge_requires_model_catalogue(outcome.plan),
                    )
                    system_prompt = bundle.system
                    narration_system_prompt = _repair_system(bundle, outcome.plan)
                    # R2 (F2) — carry the section breakdown + retrieved glossary
                    # cards so run_judge can distil the evidence pack and the judge
                    # sees the same grounding the planner did (intake fix).
                    judge_sections = bundle.system_sections
                    judge_grounding = bundle.grounding_matches
                    # Integration fix — carry the per-turn DATE ANCHOR so the judge
                    # anchors date-range verification on the planner's current date.
                    judge_date_anchor = bundle.date_anchor
                except Exception:
                    logger.exception("Could not rebuild prompt for judge")
                    system_prompt = ""
                    narration_system_prompt = ""
                    judge_sections = None
                    judge_grounding = None
                    judge_date_anchor = None

                if dispatch == "sync":
                  # Bug-6332 / Bug-8290 (fail CLOSED) — the turn is already committed
                  # as ``judge_pending`` (durable but NON-releasable) with the
                  # original answer; any exception in the sync-judge orchestration
                  # below — INCLUDING the judge-history prep — leaves the durable row
                  # ``judge_pending`` = withheld, and on failure we additionally force
                  # an explicit block instead of surfacing a 500 with a retrievable
                  # original. On the success path this branch flips the row to ``ok``
                  # (pass/warn, via apply_judge_block) or ``judge_blocked``
                  # (block/unknown). (The judge history is computed inside this guard;
                  # the async branch recomputes it in ``_judge_turn_background``.)
                  # The turn id is read now: a failed judge transaction expires
                  # the session's objects before recovery runs.
                  held_turn_id = turn.id
                  judge_costs: list[_ModelCallCost] = []
                  verdict_intents: dict[str, _WebhookIntent] = {}
                  try:
                    conversation_history = await _prior_turns_for_judge(
                        db, conv.id, exclude_turn_id=turn.id,
                        project_id=project_id, caller_owner=_conversation_scope_owner(current_user),
                        max_turns=getattr(cfg, "session_history_depth", _DEFAULT_JUDGE_HISTORY_LIMIT) or _DEFAULT_JUDGE_HISTORY_LIMIT,
                    )
                    judge_outcome = await run_judge(
                        db=db,
                        cfg=cfg,
                        system_prompt=system_prompt,
                        user_message=body.text,
                        plan=_judge_plan(outcome),
                        answer_text=outcome.answer_text,
                        sample_rows=sample_rows,
                        result_row_count=outcome.result_row_count,
                        conversation_history=conversation_history,
                        system_sections=judge_sections,
                        grounding_matches=judge_grounding,
                        date_anchor=judge_date_anchor,
                        shape_facts=judge_facts_from_shape_trace(_shape_trace_from_outcome(outcome)),
                        result_meta=outcome.result_meta,
                    )
                    judge_outcome = await _apply_sync_judge_to_turn(
                        db=db,
                        cfg=cfg,
                        project_id=project_id,
                        turn=turn,
                        outcome=outcome,
                        judge_outcome=judge_outcome,
                        system_prompt=system_prompt,
                        narration_system_prompt=narration_system_prompt,
                        user_message=body.text,
                        sample_rows=sample_rows,
                        conversation_history=conversation_history,
                        system_sections=judge_sections,
                        grounding_matches=judge_grounding,
                        date_anchor=judge_date_anchor,
                        cost_records=judge_costs,
                        tenant_id=current_user.tenant_id,
                        webhook_intents=verdict_intents,
                    )
                    await release_read_only_transaction(db)
                    await _emit_turn_webhook(
                        current_user.tenant_id, project_id, turn, cfg,
                        owner=owner, intent=verdict_intents.get("turn"),
                    )
                    await _emit_judge_webhook(
                        current_user.tenant_id, project_id, turn, cfg,
                        owner=owner, intent=verdict_intents.get("judge"),
                    )
                  except TurnClosed:
                    # Restart recovery or the judge-pending reaper finished the
                    # pending turn before the verdict landed: serve that outcome.
                    await db.rollback()
                    return await _serve_closed_turn(
                        db,
                        project_id,
                        conversation_id,
                        reservation.existing_turn_id,
                        owner=_conversation_scope_owner(current_user),
                    )
                  except Exception:
                    logger.exception(
                        "Sync judge orchestration failed — withholding answer (fail closed)"
                    )
                    settled = await _fail_closed_judge_block(
                        db, current_user.tenant_id, project_id, held_turn_id, judge_costs,
                        conversation_id=conversation_id, caller_owner=_conversation_scope_owner(current_user),
                        turn=turn, cfg=cfg, webhook_intents=verdict_intents,
                    )
                    if settled is None:
                        raise HTTPException(
                            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail=_JUDGE_PENDING_STATUS_MESSAGE,
                        )
                    turn, cfg = settled
                    await _emit_turn_webhook(
                        current_user.tenant_id, project_id, turn, cfg,
                        owner=owner, intent=verdict_intents.get("turn"),
                    )
                    await _emit_judge_webhook(
                        current_user.tenant_id, project_id, turn, cfg,
                        owner=owner, intent=verdict_intents.get("judge"),
                    )
                  except BaseException:
                    if verdict_intents:
                        await _abandon_session(db)
                        await _report_aborted_if_uncommitted(
                            current_user.tenant_id,
                            tuple(verdict_intents.values()),
                            lambda fdb: _turn_still_judge_pending(
                                fdb, project_id, conversation_id, _conversation_scope_owner(current_user), held_turn_id
                            ),
                        )
                    raise
                else:
                    deferred_review = partial(
                        _review_after_response,
                        current_user.tenant_id,
                        project_id,
                        turn.id,
                        conv.id,
                        system_prompt,
                        body.text,
                        _judge_plan(outcome),
                        outcome.answer_text,
                        sample_rows,
                        outcome.result_row_count,
                        judge_sections,
                        judge_grounding,
                        judge_date_anchor,
                        judge_facts_from_shape_trace(_shape_trace_from_outcome(outcome)),
                        result_meta=outcome.result_meta, owner=owner,
                        caller_owner=_conversation_scope_owner(current_user),
                    )

            persona_name = await _resolve_persona_name(db, project_id, persona_id)
            await release_read_only_transaction(db)
            response = _redact_trace(
                turn, cfg,
                persona_id=persona_id,
                persona_name=persona_name,
            )
        except BaseException:
            if dispatch == "async":
                # Background tasks run only after a response is sent: the
                # reviewer never received this answer, so its review ends now.
                await _abandon_session(db)
                await _settle_reserved_turn(
                    current_user.tenant_id, project_id,
                    caller_owner=_conversation_scope_owner(current_user),
                    turn_id=reservation.existing_turn_id, conversation_id=conversation_id,
                    turn_index=next_idx, started=started, usage_totals=usage_totals,
                )
            raise
        if deferred_review is not None:
            owner.retain()
            background_tasks.add_task(deferred_review)
        return response


@router.post(
    "/{conversation_id}/turns/{turn_id}/feedback",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def submit_feedback(
    project_id: UUID,
    conversation_id: UUID,
    turn_id: UUID,
    body: FeedbackBody,
    current_user: CurrentUser = Depends(require_capability("chat")),
) -> None:
    """Feedback lands on the same turn row, not a separate turn."""
    _enforce_project_scope(project_id, current_user)
    feedback_intent: _WebhookIntent | None = None
    previous_feedback: Any = None
    new_feedback: dict[str, Any] | None = None
    committed = False
    try:
        async with _notification_session(current_user.tenant_id) as (db, owner):
            cfg = await _require_project_access_and_agent(db, project_id, current_user)
            await _require_scoped_conversation(
                db, project_id, conversation_id, current_user, lock=True
            )
            if not cfg.feedback_enabled:
                raise HTTPException(status_code=409, detail="Feedback is disabled")
            turn = await load_scoped_record(
                db, AgentTurn, turn_id, conversation_id=conversation_id
            )
            if turn is None:
                raise HTTPException(status_code=404, detail="Turn not found")
            # F-023-23(a) — record the feedback timestamp per the F2 spec.
            owner.require()
            previous_feedback = (
                dict(turn.user_feedback)
                if isinstance(turn.user_feedback, dict)
                else turn.user_feedback
            )
            new_feedback = {
                "vote": body.vote,
                "comment": body.comment,
                "by": str(current_user.user_id),
                "at": datetime.now(timezone.utc).isoformat(),
            }
            turn.user_feedback = new_feedback
            feedback_intent = _record_webhook_intent(
                tenant_id=current_user.tenant_id,
                project_id=project_id,
                event_type="turn.feedback",
                conversation_id=conversation_id,
                turn_id=turn.id,
            )
            await db.commit()
            committed = True
            await _start_webhook(
                owner=owner,
                intent=feedback_intent,
                tenant_id=current_user.tenant_id,
                project_id=project_id,
                event_type="turn.feedback",
                payload={
                    "turn_id": str(turn.id),
                    "vote": body.vote,
                    "comment": body.comment,
                },
                conversation_id=conversation_id,
                turn_id=turn.id,
            )
    except BaseException:
        if (
            feedback_intent is not None
            and not committed
            and new_feedback != previous_feedback
        ):
            await _report_aborted_if_uncommitted(
                current_user.tenant_id,
                (feedback_intent,),
                lambda fdb: _feedback_unchanged(
                    fdb, project_id, conversation_id, _conversation_scope_owner(current_user), turn_id, previous_feedback
                ),
            )
        raise


# ---------------------------------------------------------------------------
# SSE streaming — Phase C1
# ---------------------------------------------------------------------------


_HEARTBEAT_INTERVAL_SEC = 15.0


async def _replay_turn_into_publisher(
    tenant_id: str,
    project_id: UUID,
    conversation_id: UUID,
    turn_id: UUID,
    publisher: EventPublisher,
    *,
    caller_owner: tuple[str, str] | None,
) -> None:
    """Bug-6521 — stream an already-completed turn's persisted result over a
    fresh SSE connection, WITHOUT re-running the pipeline.

    Used when a retried stream POST carries an Idempotency-Key whose turn ran to
    completion server-side (the client just missed the events). Emits the same
    redacted ``turn.completed`` shape the live path emits so the retry renders
    the identical answer; a persisted error turn is surfaced as ``turn.error``.
    Never re-executes and never mutates the turn — this is a pure replay."""
    try:
        async for db in get_tenant_db(tenant_id):
            cfg_row = await db.execute(
                select(ProjectAgentConfig).where(
                    ProjectAgentConfig.project_id == project_id,
                    ProjectAgentConfig.enabled.is_(True),
                    select(AgentConversation.id).where(
                        AgentConversation.id == conversation_id,
                        AgentConversation.project_id == project_id,
                        AgentConversation.deleted_at.is_(None),
                    ).exists(),
                )
            )
            cfg = cfg_row.scalar_one_or_none()
            conv = await _load_scoped_conversation(
                db, project_id, conversation_id, owner=caller_owner
            )
            if cfg is None or conv is None:
                await publisher.emit("turn.error", reason="turn_not_found")
                return
            turn = await load_scoped_record(
                db, AgentTurn, turn_id, conversation_id=conversation_id
            )
            if turn is None:
                await publisher.emit("turn.error", reason="turn_not_found")
                return
            if turn.status == "error":
                for action in getattr(turn, "guardrail_actions", None) or []:
                    if isinstance(action, dict) and action.get("action") == "turn_refused" and action.get("reason") in (
                        "agent_disabled", "conversation_not_found", "context_changed",
                    ):
                        await publisher.emit("turn.error", reason=action["reason"], turn_id=str(turn.id))
                        return
                # F4/F5: use the same safe diagnosis as REST, while preserving
                # the error terminal event that triggers client retry/prefill.
                # Typed metadata is sufficient even when answer_text is absent.
                await publisher.emit(
                    "turn.error",
                    reason="pipeline_error",
                    detail=_safe_persisted_error_answer(turn),
                    turn_id=str(turn.id),
                    turn_index=turn.turn_index,
                )
                return
            persona_id = conv.persona_id
            persona_name = await _resolve_persona_name(db, project_id, persona_id)
            redacted = _redact_trace(
                turn, cfg, persona_id=persona_id, persona_name=persona_name,
            )
            # Bug-8290 — a retried stream POST whose keyed turn is still
            # ``judge_pending`` (the in-flight original's sync-judge verdict has
            # not resolved) must NOT replay the unvetted answer. Emit the redacted
            # answer_text (replaced with a generic held-for-review message for
            # judge_pending) and surface the true pending state so the client
            # keeps waiting for the verdict rather than rendering the original.
            # The verdict is delivered by the in-flight original's own
            # post-judge events / a later fetch.
            await publisher.emit(
                "turn.completed",
                turn_id=str(turn.id),
                turn_index=turn.turn_index,
                status=redacted.status,
                answer_text=redacted.answer_text,
                latency_ms=turn.latency_ms,
                citations=redacted.citations,
                thought_summary=redacted.thought_summary,
                rendered_output=redacted.rendered_output,
                chart_type=redacted.chart_type,
                semantic_query=redacted.semantic_query,
                routed_sql=redacted.routed_sql,
                route=turn.route,
                judge_pending=redacted.judge_pending,
                result_sample=redacted.query_result_sample,
                query_result_rows=redacted.query_result_rows,
                result_meta=redacted.result_meta,
                provider=None,
                persona_id=str(persona_id) if persona_id else None,
                persona_name=persona_name,
                calculation_steps=redacted.calculation_steps,
            )
            return
    except Exception:
        logger.exception("Idempotent replay of turn %s failed", turn_id)
        try:
            await publisher.emit(
                "turn.error",
                reason="pipeline_error",
                detail=(
                    "An internal error occurred while processing "
                    "your question. Please try again."
                ),
            )
        except Exception:
            logger.warning("Failed to emit replay error event for turn %s", turn_id)
    finally:
        await publisher.close()


async def _run_turn_into_publisher(
    tenant_id: str,
    project_id: UUID,
    conversation_id: UUID,
    turn_index: int,
    user_message: str,
    jwt_token: str,
    started: float,
    publisher: EventPublisher,
    *,
    turn_id: UUID | None = None,
    caller_owner: tuple[str, str] | None,
    embed_model_ids: list[str] | None = None,
    working_scope: dict[str, Any] | None = None,
    owner: _WebhookReservation | None = None,
) -> None:
    """Open a fresh tenant DB session, run the pipeline against the
    publisher and persist the turn. Close after synchronous review or
    before asynchronous review.

    Bug-6575 — ``embed_model_ids`` carries the embed token's model_ids
    allow-list (captured on the request thread from ``current_user`` before
    this background task starts, since ``current_user`` is not available
    here) so prompt assembly can keep restricted model metadata out of the
    LLM prompt."""
    # Bug-7366 -- initialize before try so the error handler can always
    # reference it (Fable R2 finding 1: UnboundLocalError).
    _stream_budget_res_id = None
    cfg = None
    usage_totals = {"input": 0, "output": 0}
    dispatch = None
    answer_stream_closed = False
    turn_webhook_intent: _WebhookIntent | None = None
    verdict_intents: dict[str, _WebhookIntent] = {}
    # Judge and repair spend of the synchronous review, kept here so every
    # settlement path records what was not stored.
    judge_costs: list[_ModelCallCost] = []
    try:
        async for db in get_tenant_db(tenant_id):
            try:
                cfg_row = await db.execute(
                    select(ProjectAgentConfig).where(
                        ProjectAgentConfig.project_id == project_id
                    )
                )
                cfg = cfg_row.scalar_one_or_none()
                if cfg is None or not cfg.enabled:
                    raise _TurnRefused("agent_disabled")
                conv = await _load_scoped_conversation(
                    db, project_id, conversation_id, owner=caller_owner
                )
                if conv is None:
                    raise _TurnRefused("conversation_not_found")

                if working_scope and (
                    dict(conv.model_personas or {}) != working_scope["model_personas"]
                    or (str(conv.pinned_model_id) if conv.pinned_model_id else None) != working_scope["pinned_model_id"]
                ):
                    raise _TurnRefused("context_changed")

                # Bug-7366 -- pessimistic budget reservation (streaming).
                if getattr(cfg, "daily_token_budget", 0) > 0 or getattr(cfg, "daily_cost_budget_usd", 0) > 0:
                    _stream_budget_res_id = await reserve_budget(
                        tenant_id, cfg.project_id,
                        provider="unknown",
                        max_output_tokens=4096,
                    )

                turn_instant = datetime.now(timezone.utc)
                outcome = await run_turn(
                    db=db,
                    cfg=cfg,
                    conversation=conv,
                    user_message=user_message,
                    jwt_token=jwt_token,
                    **({"model_fact_groups": working_scope["model_fact_groups"]} if working_scope else {}),
                    reference_instant=turn_instant,
                    publisher=publisher,
                    turn_id=turn_id,
                    embed_model_ids=embed_model_ids,
                    budget_reservation_id=_stream_budget_res_id,
                    usage_totals=usage_totals,
                )

                _stamp_turn_scope(outcome, working_scope)
                await reconcile_budget_reservation(tenant_id, _stream_budget_res_id)

                try:
                    turn = await persist_turn(
                        db=db,
                        conversation=conv,
                        turn_index=turn_index,
                        user_message=user_message,
                        outcome=outcome,
                        started_monotonic=started,
                        cfg=cfg,
                        llm_provider=outcome.provider or "",
                        budget_reservation_id=_stream_budget_res_id,
                    )
                except TurnClosed:
                    # Restart recovery closed the turn while it ran: stream
                    # its stored outcome instead.
                    await db.rollback()
                    await _settle_reserved_turn(
                        tenant_id, project_id, caller_owner=caller_owner,
                        turn_id=turn_id, conversation_id=conversation_id,
                        turn_index=turn_index, started=started, usage_totals=usage_totals,
                        status="cancelled", answer_text=public_error_message("cancelled"),
                    )
                    await _replay_turn_into_publisher(
                        tenant_id,
                        project_id,
                        conversation_id,
                        turn_id,
                        publisher,
                        caller_owner=caller_owner,
                    )
                    return
                if turn_index == 0 and not conv.title:
                    conv.title = user_message[:200]

                # In sync judge mode we must run the judge BEFORE emitting
                # turn.completed — otherwise the streaming UI flashes the
                # original answer, then swaps it for the block message. In
                # async mode the judge runs after the stream closes, so we
                # emit completed immediately. Judge mode ``off`` emits
                # completed immediately and never dispatches a judge.
                dispatch = judge_dispatch_mode(cfg, outcome.status, getattr(outcome, "diagnostics", None))
                run_sync_judge = dispatch == "sync"
                # Bug-8290 — commit the answer turn in the NON-releasable
                # ``judge_pending`` state instead of ``ok`` so the durable row is
                # never user-reachable (list_turns / idempotency replay) with an
                # unvetted answer during the judge window. The sync-judge block
                # below flips it to ``ok`` (release) on pass/warn or
                # ``judge_blocked`` on block/unknown; any failure leaves it
                # ``judge_pending`` = withheld (durable fail-closed). The stream
                # itself still buffers the answer via _SyncVerdictGate, so this
                # only hardens the persisted row. Async and off are unchanged.
                _mark_review(turn, dispatch)
                if dispatch == "async":
                    _report_review(tenant_id, project_id, turn.id, "pending")
                if not run_sync_judge:
                    turn_webhook_intent = _record_webhook_intent(
                        tenant_id=tenant_id,
                        project_id=project_id,
                        event_type=_turn_webhook_event_type(turn),
                        conversation_id=conv.id,
                        turn_id=turn.id,
                    )
                await db.commit()
                await db.refresh(turn)

                # Bug-5952 -- resolve persona name once, used in both
                # sync and async judge branches below.
                persona_id = conv.persona_id
                _persona_name = await _resolve_persona_name(db, project_id, persona_id)

                if not run_sync_judge:
                    # F-023-01 (round 2) — in sync mode the turn.completed
                    # webhook must not leave before the verdict; it is
                    # deferred to after apply_judge_block in that branch.
                    await release_read_only_transaction(db)
                    await _emit_turn_webhook(
                        tenant_id, project_id, turn, cfg,
                        owner=owner, intent=turn_webhook_intent,
                    )
                    judge_pending = dispatch == "async"
                    redacted = _redact_trace(
                        turn, cfg,
                        persona_id=persona_id,
                        persona_name=_persona_name,
                    )
                    await publisher.emit(
                        "turn.completed",
                        turn_id=str(turn.id),
                        turn_index=turn.turn_index,
                        status=turn.status,
                        answer_text=redacted.answer_text,
                        latency_ms=turn.latency_ms,
                        citations=redacted.citations,
                        thought_summary=redacted.thought_summary,
                        rendered_output=turn.rendered_output,
                        chart_type=turn.chart_type,
                        semantic_query=redacted.semantic_query,
                        routed_sql=redacted.routed_sql,
                        route=turn.route,
                        judge_pending=judge_pending,
                        result_sample=outcome.result_sample,
                        query_result_rows=outcome.result_row_count,
                        result_meta=redacted.result_meta,
                        provider=outcome.provider,
                        persona_id=str(persona_id) if persona_id else None,
                        persona_name=_persona_name,
                        calculation_steps=outcome.calculation_steps,
                    )

                    if judge_pending:
                        # The pipeline may own the only slot and run review inline.
                        await publisher.close()
                        answer_stream_closed = True

                if dispatch is None:
                    return

                # Judge — sync over the same stream, async after stream close.
                sample_rows = outcome.result_sample
                try:
                    # F-023-16 — exclude the just-persisted turn from the
                    # judge's rebuilt system prompt (kept consistent with
                    # _prior_turns_for_judge below).
                    bundle = await _judge_bundle(
                        outcome, db, cfg, conv, user_message,
                        model_personas=conv.model_personas or {},
                        **({"model_fact_groups": working_scope["model_fact_groups"]} if working_scope else {}),
                        pinned_model_id=conv.pinned_model_id,
                        exclude_turn_id=turn.id,
                        # Bug-6575 — keep the streaming judge's system prompt on
                        # the same embed model-scope as the planner.
                        embed_model_ids=embed_model_ids,
                        # Bug-9897: same executor-resolved grounding surface.
                        jwt_token=jwt_token,
                        reference_instant=turn_instant,
                        reference_dates=getattr(outcome, "reference_dates", None),
                        include_selectable_catalogue=judge_requires_model_catalogue(outcome.plan),
                    )
                    system_prompt = bundle.system
                    narration_system_prompt = _repair_system(bundle, outcome.plan)
                    # R2 (F2) — section breakdown + retrieved cards for the
                    # distilled evidence pack (intake fix).
                    judge_sections = bundle.system_sections
                    judge_grounding = bundle.grounding_matches
                    # Integration fix — per-turn DATE ANCHOR for the judge.
                    judge_date_anchor = bundle.date_anchor
                except Exception:
                    logger.exception("Could not rebuild prompt for judge")
                    system_prompt = ""
                    narration_system_prompt = ""
                    judge_sections = None
                    judge_grounding = None
                    judge_date_anchor = None

                if run_sync_judge:
                  # Bug-6332 / Bug-8290 (fail CLOSED) — the turn is already
                  # committed as ``judge_pending`` (durable but NON-releasable);
                  # a sync-judge exception leaves that durable row withheld and
                  # must not surface the unvetted answer. The judge-history prep
                  # is computed INSIDE this guard so a history-load failure also
                  # fails closed. On success this flips the row to ``ok``
                  # (pass/warn) or ``judge_blocked``; on failure, force a block
                  # and emit only redacted/blocked events rather than surfacing
                  # the original. (The async branch
                  # recomputes history in ``_judge_turn_background``.)
                  # The turn id is read now: a failed judge transaction
                  # expires the session's objects before recovery runs.
                  held_turn_id = turn.id
                  try:
                    conversation_history = await _prior_turns_for_judge(
                        db, conv.id, exclude_turn_id=turn.id,
                        project_id=project_id, caller_owner=caller_owner,
                        max_turns=getattr(cfg, "session_history_depth", _DEFAULT_JUDGE_HISTORY_LIMIT) or _DEFAULT_JUDGE_HISTORY_LIMIT,
                    )
                    judge_outcome = await run_judge(
                        db=db,
                        cfg=cfg,
                        system_prompt=system_prompt,
                        user_message=user_message,
                        plan=_judge_plan(outcome),
                        answer_text=outcome.answer_text,
                        sample_rows=sample_rows,
                        result_row_count=outcome.result_row_count,
                        conversation_history=conversation_history,
                        system_sections=judge_sections,
                        grounding_matches=judge_grounding,
                        date_anchor=judge_date_anchor,
                        shape_facts=judge_facts_from_shape_trace(_shape_trace_from_outcome(outcome)),
                        result_meta=outcome.result_meta,
                    )
                    judge_outcome = await _apply_sync_judge_to_turn(
                        db=db,
                        cfg=cfg,
                        project_id=project_id,
                        turn=turn,
                        outcome=outcome,
                        judge_outcome=judge_outcome,
                        system_prompt=system_prompt,
                        narration_system_prompt=narration_system_prompt,
                        user_message=user_message,
                        sample_rows=sample_rows,
                        conversation_history=conversation_history,
                        system_sections=judge_sections,
                        grounding_matches=judge_grounding,
                        date_anchor=judge_date_anchor,
                        cost_records=judge_costs,
                        tenant_id=tenant_id,
                        webhook_intents=verdict_intents,
                    )
                    await release_read_only_transaction(db)
                    await _emit_turn_webhook(
                        tenant_id, project_id, turn, cfg,
                        owner=owner, intent=verdict_intents.get("turn"),
                    )
                    await _emit_judge_webhook(
                        tenant_id, project_id, turn, cfg,
                        owner=owner, intent=verdict_intents.get("judge"),
                    )
                    # F-023-01 — emit only redacted fields: on a fail
                    # verdict answer_text is already the block message
                    # (apply_judge_block), and the redacted response
                    # withholds the chart/sample/citations artefacts and
                    # the reasoning in opaque mode.
                    redacted = _redact_trace(
                        turn, cfg,
                        persona_id=persona_id,
                        persona_name=_persona_name,
                    )
                    await publisher.emit(
                        "turn.completed",
                        turn_id=str(turn.id),
                        turn_index=turn.turn_index,
                        status=turn.status,
                        answer_text=redacted.answer_text,
                        latency_ms=turn.latency_ms,
                        citations=redacted.citations,
                        thought_summary=redacted.thought_summary,
                        rendered_output=redacted.rendered_output,
                        chart_type=redacted.chart_type,
                        semantic_query=redacted.semantic_query,
                        routed_sql=redacted.routed_sql,
                        route=turn.route,
                        result_sample=redacted.query_result_sample,
                        query_result_rows=redacted.query_result_rows,
                        result_meta=redacted.result_meta,
                        calculation_steps=redacted.calculation_steps,
                        persona_id=str(persona_id) if persona_id else None,
                        persona_name=_persona_name,
                    )
                    await publisher.emit(
                        "turn.judged",
                        turn_id=str(turn.id),
                        verdict=judge_outcome.verdict,
                        reasoning=redacted.judge_reasoning,
                        metrics=judge_outcome.metrics,
                        status=turn.status,
                        answer_text=redacted.answer_text,
                    )
                  except TurnClosed:
                    # Restart recovery closed the pending turn before the
                    # verdict landed: stream the stored outcome.
                    await db.rollback()
                    await _replay_turn_into_publisher(
                        tenant_id,
                        project_id,
                        conversation_id,
                        turn_id,
                        publisher,
                        caller_owner=caller_owner,
                    )
                    return
                  except Exception:
                    # Bug-6332 / Bug-8290 (fail CLOSED) — withhold the original
                    # answer and emit a blocked turn.completed instead of a bare
                    # error. The durable row was committed ``judge_pending``, so
                    # a failure here leaves it withheld (never a retrievable
                    # unvetted answer); the block additionally hardens the stream.
                    logger.exception(
                        "Sync judge orchestration failed (stream) — "
                        "withholding answer (fail closed)"
                    )
                    settled = await _fail_closed_judge_block(
                        db, tenant_id, project_id, held_turn_id, judge_costs,
                        conversation_id=conversation_id, caller_owner=caller_owner,
                        turn=turn, cfg=cfg, webhook_intents=verdict_intents,
                    )
                    if settled is None:
                        await publisher.emit(
                            "turn.error",
                            reason="pipeline_error",
                            detail=_JUDGE_PENDING_STATUS_MESSAGE,
                        )
                        return
                    turn, cfg = settled
                    await _emit_turn_webhook(
                        tenant_id, project_id, turn, cfg,
                        owner=owner, intent=verdict_intents.get("turn"),
                    )
                    await _emit_judge_webhook(
                        tenant_id, project_id, turn, cfg,
                        owner=owner, intent=verdict_intents.get("judge"),
                    )
                    redacted = _redact_trace(
                        turn, cfg,
                        persona_id=persona_id,
                        persona_name=_persona_name,
                    )
                    await publisher.emit(
                        "turn.completed",
                        turn_id=str(turn.id),
                        turn_index=turn.turn_index,
                        status=turn.status,
                        answer_text=redacted.answer_text,
                        latency_ms=turn.latency_ms,
                        citations=redacted.citations,
                        thought_summary=redacted.thought_summary,
                        rendered_output=redacted.rendered_output,
                        chart_type=redacted.chart_type,
                        semantic_query=redacted.semantic_query,
                        routed_sql=redacted.routed_sql,
                        route=turn.route,
                        result_sample=redacted.query_result_sample,
                        query_result_rows=redacted.query_result_rows,
                        result_meta=redacted.result_meta,
                        calculation_steps=redacted.calculation_steps,
                        persona_id=str(persona_id) if persona_id else None,
                        persona_name=_persona_name,
                    )
                    await publisher.emit(
                        "turn.judged",
                        turn_id=str(turn.id),
                        verdict=turn.judge_verdict,
                        reasoning=redacted.judge_reasoning,
                        metrics=turn.judge_metrics or {},
                        status=turn.status,
                        answer_text=redacted.answer_text,
                    )
                    return
                else:
                    await release_read_only_transaction(db)
                    await _start_judge(
                        _judge_turn_background(
                            caller_owner=caller_owner,
                            tenant_id=tenant_id,
                            project_id=project_id,
                            turn_id=turn.id,
                            conversation_id=conv.id,
                            system_prompt=system_prompt,
                            user_message=user_message,
                            plan=_judge_plan(outcome),
                            answer_text=outcome.answer_text,
                            sample_rows=sample_rows,
                            result_row_count=outcome.result_row_count,
                            system_sections=judge_sections,
                            grounding_matches=judge_grounding,
                            date_anchor=judge_date_anchor,
                            shape_facts=judge_facts_from_shape_trace(_shape_trace_from_outcome(outcome)),
                            result_meta=outcome.result_meta, owner=owner,
                        ), owner,
                    )
                return
            except BaseException as exc:
                # A Stop already recorded itself on the turn before cancelling this
                # task. Any other cancellation is an interruption.
                cancelled = isinstance(exc, asyncio.CancelledError)
                if cancelled:
                    logger.info(
                        "Streaming turn interrupted (turn_index=%d)",
                        turn_index,
                    )
                else:
                    logger.exception("Streaming pipeline failed: %s", type(exc).__name__)
                # Bug-7366 -- reconcile the reservation on the error path.
                await reconcile_budget_reservation(tenant_id, _stream_budget_res_id)
                await _abandon_session(db)
                refused = isinstance(exc, _TurnRefused)
                if refused and exc.reason == "conversation_not_found":
                    await publisher.emit("turn.error", reason=exc.reason)
                    return
                if cancelled:
                    settled_status, settled_answer = "interrupted", public_error_message("interrupted")
                elif refused:
                    settled_status, settled_answer = "error", public_error_message(exc.reason)
                else:
                    settled_status, settled_answer = "error", _INTERNAL_ERROR_ANSWER
                pending_intents = (
                    tuple(verdict_intents.values())
                    if verdict_intents
                    else ((turn_webhook_intent,) if turn_webhook_intent is not None else ())
                )
                settled_id = await _settle_reserved_turn(
                    tenant_id,
                    project_id,
                    caller_owner=caller_owner,
                    turn_id=turn_id,
                    conversation_id=conversation_id,
                    turn_index=turn_index,
                    started=started,
                    usage_totals=usage_totals,
                    status=settled_status,
                    refusal_reason=exc.reason if refused else None,
                    answer_text=settled_answer,
                    cost_records=judge_costs,
                    review_intended=dispatch == "async",
                    webhook_intents=pending_intents,
                )
                if cancelled:
                    raise
                if answer_stream_closed:
                    return
                if refused:
                    identity = {"turn_id": str(settled_id)} if settled_id and exc.reason != "conversation_not_found" else {}
                    await publisher.emit("turn.error", reason=exc.reason, **identity)
                    return
                # Bug-6010 -- distinguish LLM provider timeouts from
                # other pipeline errors in SSE events.
                # Bug-5957 — do not expose raw exception strings or
                # class names in SSE events sent to end users.
                if _is_llm_timeout(exc):
                    await publisher.emit(
                        "turn.error",
                        reason="llm_timeout",
                        detail=(
                            "The language model provider did not respond "
                            "in time. Please try again shortly."
                        ),
                    )
                else:
                    logger.error(
                        "Streaming pipeline error detail (not sent to user): %s: %s",
                        type(exc).__name__, exc,
                    )
                    await publisher.emit(
                        "turn.error",
                        reason="pipeline_error",
                        detail=(
                            "An internal error occurred while processing "
                            "your question. Please try again."
                        ),
                    )
    finally:
        await publisher.close()


@router.post("/{conversation_id}/messages/stream")
async def send_message_stream(
    project_id: UUID,
    conversation_id: UUID,
    body: MessageSend,
    current_user: CurrentUser = Depends(require_capability("chat")),
    idempotency_key: Optional[str] = Header(
        default=None, alias="Idempotency-Key", max_length=64
    ),
) -> StreamingResponse:
    """SSE variant of POST /messages — emits per-phase events as they
    happen rather than waiting for the full turn to finish.

    Event names per spec §5.1: turn.started, plan.tool, recipe.step,
    query.rows, narration.delta, turn.completed, turn.judged,
    turn.blocked, turn.error.
    """
    _enforce_project_scope(project_id, current_user)
    started = time.monotonic()
    jwt_token = current_user.raw_token

    # Pre-flight: validate config + conversation, allocate next turn_index.
    # Bug-6521 — reserve idempotently so a retried stream POST (or the
    # conv-client sync fallback) carrying the same Idempotency-Key does not mint
    # a second turn. A completed turn for the key is replayed over a fresh
    # stream instead of re-running the pipeline.
    replay_turn_id: Optional[UUID] = None
    async with _notification_session(current_user.tenant_id) as (db, owner):
        await _require_project_access_and_agent(db, project_id, current_user)
        conv = await _require_scoped_conversation(
            db, project_id, conversation_id, current_user, lock=True
        )
        require_model_persona_conversation(conv, current_user)
        await validate_model_personas(project_id, conv.model_personas or {}, current_user.raw_token)
        working_scope = _turn_working_scope(body, conv)
        # Resolve read-only duplicates first. Hold both slots from the
        # first possible ownership change until handoff to the pipeline.
        with ExitStack() as slots:
            def admit():
                if not slots.enter_context(_admission.reserve()):
                    raise HTTPException(429, "Agent stream capacity reached")
                owner.require()

            reservation = await _reserve_turn(
                db, conversation_id, user_message=body.text, idempotency_key=idempotency_key,
                working_scope=working_scope, before_write=admit,
            )
            next_idx = reservation.turn_index
            reserved_turn_id = reservation.existing_turn_id
            if reservation.is_duplicate:
                replay_turn_id = reservation.existing_turn_id
            else:
                publisher = EventPublisher()
                pipeline_task = _spawn_background(
                    _run_turn_into_publisher(
                        tenant_id=current_user.tenant_id,
                        project_id=project_id,
                        conversation_id=conversation_id,
                        turn_index=next_idx,
                        turn_id=reserved_turn_id,
                        user_message=body.text,
                        jwt_token=jwt_token,
                        **({"working_scope": working_scope} if working_scope else {}),
                        started=started,
                        publisher=publisher,
                        owner=owner,
                        caller_owner=_conversation_scope_owner(current_user),
                        embed_model_ids=(
                            current_user.model_ids
                            if isinstance(current_user, CurrentEmbedUser)
                            else None
                        ),
                    )
                )
                owner.retain(pipeline_task)
                if reserved_turn_id is not None:
                    _track_running_turn((current_user.tenant_id, reserved_turn_id), pipeline_task)

    scope_owner = _conversation_scope_owner(current_user)
    if replay_turn_id is not None:
        # Duplicate of a completed turn: stream the persisted result without
        # re-running the pipeline.
        publisher = EventPublisher()
        replay_task = asyncio.create_task(
            _replay_turn_into_publisher(
                tenant_id=current_user.tenant_id,
                project_id=project_id,
                conversation_id=conversation_id,
                turn_id=replay_turn_id,
                publisher=publisher,
                caller_owner=scope_owner,
            )
        )

        async def _replay_stream():
            try:
                async for item in publisher.drain(
                    heartbeat_interval=_HEARTBEAT_INTERVAL_SEC
                ):
                    if item is _HEARTBEAT_SENTINEL:
                        yield format_heartbeat()
                        continue
                    yield format_sse(item)
            finally:
                if not replay_task.done():
                    replay_task.cancel()
                yield format_raw("turn.stream.closed")

        return StreamingResponse(
            _replay_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    async def _stream():
        try:
            # F-023-26(a) — consume through the public drain() generator
            # (which owns the heartbeat timeout) instead of reaching into
            # publisher._queue directly.
            async for item in publisher.drain(
                heartbeat_interval=_HEARTBEAT_INTERVAL_SEC
            ):
                if item is _HEARTBEAT_SENTINEL:
                    yield format_heartbeat()
                    continue
                yield format_sse(item)
        finally:
            # Closing the subscriber only discards future events. The reserved
            # turn owns execution through persistence and review.
            await publisher.close()
        yield format_raw("turn.stream.closed")

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
