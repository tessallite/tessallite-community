"""Turn orchestration — the single entry point used by the messages
endpoint.

Phase B1 flow (single-model only):
  1. assemble three-layer prompt + history + tool spec
  2. call answer LLM -> JSON tool call
  3. dispatch:
       query   -> SQL build -> query-router -> narration LLM call -> answer
       clarify / refuse -> filter planner text for review
  4. write the full F2 turn row.

Async judge (B4) wraps this
pipeline at the api layer.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import httpx

from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy import func, select as sa_select

from shared.agent.turn_ownership import TurnClosed, lock_conversation, lock_for_write
from shared.db.models import (
    AgentConversation,
    AgentTurn,
    Model,
    ProjectAgentConfig,
)
from shared.result_members import (
    ResultMembers, combined_members, member_label_overrides, wire_column_members,
)
from src.chart_config import effective_chart_selector
from src.prompt.data import data_block
from src.citations.builder import build_citations, describe_filter_grain
from shared.semantic.ai_disclosure import result_values_may_reach_ai
from src.charts.coordinates import restore_declared_decimals
from src.charts.renderer import (
    governed_table,
    governed_table_display_rows,
    render_chart,
    render_table,
    render_visual_artifact,
)
from src.exec.model_surface import ExecutorSurfaceUnavailable, RequestedGroupUnavailable
from src.exec.query import (
    MEASURES_NOT_AVAILABLE,
    ROW_SECURITY_DENIED_MESSAGE,
    UNGROUPED_COLUMN_MESSAGE,
    ModelNotAllowListedError,
    QueryExecutionError,
    RouterPlanRefusalError,
    RouterWaitTimeoutError,
    RouterQueryTimeoutError,
    SourceCancelledError,
    SourceConfigurationError,
    SourceUnavailableError,
    RouterRefusalError,
    execute_query,
    query_output_fields,
)
from src.result_meta import execution_result_meta, measure_format_annotation
from src.exec.result_reuse import (
    PresentationReuse,
    bind_presentation_reuse,
    limitation_plan,
    stamp_presentation_reuse,
)
from src.guardrails.budget import (
    check_budget,
    check_budget_post_turn,
    check_query_complexity,
    record_turn_cost,
)
from src.guardrails.llm_pricing import UsageShare, merge_shares, take_call_usage
from src.guardrails.input import scan_input_message
from src.guardrails.output import apply_output_guardrails, has_banned_phrases
from src.guardrails.block import effective_judge_mode
from src.guardrails.errors import public_error_message, safe_persisted_error_answer
from src.guardrails.refuse import render_refusal
from shared.config.settings import get_settings
from shared.config.query_wait import source_query_wait_seconds
from shared.config.resolver import get_setting
from shared.error_sanitizer import reports_query_timeout
from shared.metrics import AGENT_SHAPE_REGISTRY_INVALID
from shared.llm.adapter import IncompleteResponse, build_adapter, classify_provider_error, RetryingAdapter
from shared.middleware.internal_bypass import internal_request_headers
from shared.llm.config_resolution import resolve_agent_llm_failover_configs
from src.prompt.content import prompt_text
from src.prompt.injection_directions import load_injection_directions
from src.narrate.narrate import (
    DEFAULT_NARRATE_ROWS,
    calculation_fallback_instruction,
    computed_column_formats,
    computed_columns_of,
    narrate_answer,
    narrate_answer_stream,
)
from src.planning.validation import (
    apply_pre_validation_repairs,
    invalid_plan_message,
    drops_a_named_identifier,
    router_refusal_feedback_for_correction,
    validate_tool_call_against_bundle,
    validation_feedback_for_correction,
    validation_trace,
)
from src.planning.calculation_fallback import notice_with_reason, parts_plan, with_calculation_notice
from src.planning.shared_fields import unshared_field_feedback
from src.planning.contracts import ShapeLimits
from src.planning.enums import AxisRole
from src.planning.control_record import REFUSE, split_narration
from src.planning.result_finisher import prepare_result_finishing
from src.planning.matcher import (
    effective_question_patterns,
    effective_shape_registry,
    load_shape_registry,
    contract_for_presentation,
    project_shape_document,
)
from src.planning.presentation import (
    CHARTS_OFF,
    EMPTY_RESULT,
    NARRATION_DUMP,
    NONE,
    TABLE,
    resolve_choice,
)

from src.planning.roles import infer_field_roles
from src.planning.shape import grouped_temporal_filter_ranges, normalize_result_shape
from src.prompt.assembler import (
    PromptBundle,
    _format_model_catalogue_layer,
    _truncate_description,
    assemble_prompt,
    load_selectable_models,
    model_narration_system,
    model_reference,
)
from src.sse.events import EventPublisher
from src.tools.spec import (
    ClarifyToolCall,
    SuggestAggregateToolCall,
    DescribeModelToolCall,
    EvaluateKpiToolCall,
    PresentResultToolCall,
    PreviewNamedSetToolCall,
    QueryToolCall,
    RefuseToolCall,
    ToolCallParseError,
    make_tool_spec,
    parse_error_diagnostic,
    parse_tool_call,
)

SENSITIVE_RESULT_NOTICE = (
    "This answer contains sensitive data. Tessallite never sends sensitive data "
    "to the AI, so the results are shown exactly as the query returned them, "
    "without an AI summary."
)


async def _emit(publisher: EventPublisher | None, name: str, **data) -> None:
    if publisher is not None:
        await publisher.emit(name, **data)


def _narration_publisher(
    cfg: "ProjectAgentConfig", publisher: EventPublisher | None
) -> EventPublisher | None:
    """F-023-01/F-023-03 — in sync ("gateway") judge mode no answer token
    may reach the client before the verdict, so narration is buffered:
    the non-streaming narrate path runs and the (possibly blocked)
    answer is delivered only via the post-judge ``turn.completed`` event.
    Phase events (plan.tool, query.rows, ...) still stream.

    ``off`` streams like ``async``: there is no verdict to wait for.
    Unknown values prevent execution.
    """
    if effective_judge_mode(cfg) == "sync":
        return None
    if has_banned_phrases(cfg):
        return None
    return publisher


# F-023-03 (round 2) — pre-verdict event allowlist for sync judge mode.
# Key = event name; value = the payload fields that may stream before the
# verdict (None = the whole payload is safe). Safe fields are counts,
# identifiers, and plan-derived labels — NEVER result values: step
# ``first_row`` and the computed combine ``value`` are answer-derived and
# stay withheld until the post-verdict ``turn.completed``/``turn.judged``.
# Events NOT listed here (``narration.delta``, ``thought.delta``, and any
# event added in the future) are dropped entirely pre-verdict — the gate
# fails closed so a new emission cannot silently reopen the leak.
_SYNC_PREVERDICT_SAFE_EVENTS: dict[str, frozenset[str] | None] = {
    "turn.started": None,        # echoes the user's own message
    "plan.tool": None,           # plan spec derived from the question
    "turn.plan": None,           # suggest_aggregate plan spec
    "query.rows": None,          # row count + route label only
    "turn.blocked": None,        # deterministic blocks only
    "turn.error": None,
}


class _HiddenPlanPublisher:
    """Keep entire plan events, including validation details, off the wire."""

    def __init__(self, inner: EventPublisher) -> None:
        self._inner = inner

    async def emit(self, name: str, **data: Any) -> None:
        if name.startswith("plan.") or name == "turn.plan" or "plan" in data:
            return
        await self._inner.emit(name, **data)

    async def close(self) -> None:
        await self._inner.close()


class _SyncVerdictGate:
    """F-023-03 (round 2) — wraps the SSE publisher while ``run_turn``
    executes in sync judge mode so no answer-derived data reaches the
    wire before the verdict.

    Applied once at ``run_turn`` entry; the API layer keeps the raw
    publisher and emits the fully redacted ``turn.completed`` /
    ``turn.judged`` events after the judge has ruled. Planner replies are delivered only in the completion event."""

    def __init__(self, inner: EventPublisher) -> None:
        self._inner = inner

    async def emit(self, name: str, **data: Any) -> None:
        if name not in _SYNC_PREVERDICT_SAFE_EVENTS:
            return
        allowed = _SYNC_PREVERDICT_SAFE_EVENTS[name]
        if allowed is not None:
            data = {k: v for k, v in data.items() if k in allowed}
        await self._inner.emit(name, **data)

    async def close(self) -> None:
        await self._inner.close()

logger = logging.getLogger(__name__)
_CORRECTION = json.loads(prompt_text("correction.json"))

def judge_dispatch_mode(
    cfg: Any, outcome_status: str, diagnostics: dict[str, Any] | None = None,
) -> str | None:
    """Review answers and planner prose, excluding deterministic refusals."""
    if (diagnostics or {}).get("ai_disclosure") == "result_values_withheld":
        return None
    if outcome_status != "ok" and not (diagnostics or {}).get("planner_reply"):
        return None
    mode = effective_judge_mode(cfg)
    if mode == "off":
        return None
    return mode


def stamp_judge_skipped_if_off(cfg: Any, outcome: TurnOutcome) -> None:
    """Record a null verdict and diagnostic when judge mode is ``off``."""
    if cfg is not None and effective_judge_mode(cfg) == "off" and (
        outcome.status == "ok" or (getattr(outcome, "diagnostics", None) or {}).get("planner_reply")
    ):
        diagnostics = dict(getattr(outcome, "diagnostics", None) or {})
        diagnostics["judge"] = "skipped (disabled)"
        outcome.diagnostics = diagnostics
        outcome.judge_verdict = None


def _int_env(name: str, default: int, *, minimum: int = 1) -> int:
    """Read a positive-integer tuning knob from the environment.

    CLAUDE.md forbids hard-coding config values in source. These narration /
    correction limits are operational tuning knobs, so they are read from the
    environment (with the historical value as the default) rather than baked in.
    A missing, blank, non-numeric, or below-``minimum`` value falls back to the
    default so a misconfiguration can never silently zero out a limit.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except (TypeError, ValueError):
        logger.warning("Ignoring non-integer %s=%r; using default %d", name, raw, default)
        return default
    if value < minimum:
        logger.warning("Ignoring %s=%d below minimum %d; using default %d", name, value, minimum, default)
        return default
    return value


# Bug-7354 — the number of sample rows handed to the narration LLM was a
# hard-coded 25, so on a wide result the intermediate rows between row 25 and the
# end were invisible to the narrator. It is now an environment-tunable knob
# (default 25 preserves prior behaviour). Raising it lets the narrator see more
# of the result set; the effective upper bound is the query's own SQL LIMIT
# (rows already fetched), so a large value cannot pull more rows than the query
# returned. This knob only affects the narration prompt sample, not the persisted
# result_sample (capped independently by _RESULT_SAMPLE_CAP).
_MAX_NARRATE_ROWS = _int_env("AGENT_MAX_NARRATE_ROWS", DEFAULT_NARRATE_ROWS)
_RESULT_SAMPLE_CAP = _int_env("AGENT_RESULT_SAMPLE_CAP", 50)

# Bug-7353 — the malformed-tool-call correction prompt fed only the last 2
# conversation turns, which can be too little context when a follow-up
# correction depends on an earlier turn. The window is now env-tunable (default
# 4, up from the previous hard-coded 2) so operators can widen it without a code
# change, and follow-up corrections carry more of the recent dialogue.
_TOOL_CORRECTION_CONTEXT_TURNS = _int_env("AGENT_TOOL_CORRECTION_CONTEXT_TURNS", 4)

# Bug-3587: a router-side security denial (persona gate rejection, column-level
# security, row security, restricted column) comes back to the agent as a generic
# QueryExecutionError. Without a dedicated pattern it would fall through to
# _QUERY_ERROR_FALLBACK ("try rephrasing — name a specific metric…"), which
# misleads the user into thinking it is a phrasing problem rather than an access
# restriction. These keyword patterns (matched before the generic ones) convert a
# gateway/router security error into clear conversational language, per the
# agent's documented contract: enforcement happens at the router chokepoint, and
# the narrator surfaces the refusal conversationally.
_SECURITY_DENIAL_MESSAGE = (
    "That request needs data your current access level or persona is not "
    "permitted to see. This is a security restriction, not a phrasing problem — "
    "ask your administrator if you believe you should have access, or try a "
    "question that uses the data available to you."
)

_QUERY_ERROR_PATTERNS: list[tuple[str, str]] = [
    # Full-phrase keys only: a bare "restricted" substring would mislabel a
    # benign field error (e.g. "column restricted_sales does not exist") as a
    # security denial (Phase 7 review F-P7-01). The genuine router security
    # details — "COLUMN_RESTRICTED", "restricted column", "is not included in
    # persona", "not permitted", "row security" — are all still caught by these
    # specific phrases. Bug-10497: a bare "persona" also matched configuration
    # errors ("Persona ... not found", "model_persona must be ..."), so only the
    # router's persona denial wording counts; any HTTP 403 is a denial anyway.
    ("(http 403)", _SECURITY_DENIAL_MESSAGE),
    ("included in persona", _SECURITY_DENIAL_MESSAGE),
    ("included in effective persona", _SECURITY_DENIAL_MESSAGE),
    ("column_restricted", _SECURITY_DENIAL_MESSAGE),
    ("restricted column", _SECURITY_DENIAL_MESSAGE),
    ("is restricted", _SECURITY_DENIAL_MESSAGE),
    ("not permitted", _SECURITY_DENIAL_MESSAGE),
    ("access denied", _SECURITY_DENIAL_MESSAGE),
    ("row security", _SECURITY_DENIAL_MESSAGE),
    # Bug-11400: the router raises this for any column used before it is
    # totalled (a filter, a window or a calculation), not only a threshold.
    ("neither grouped nor aggregated", UNGROUPED_COLUMN_MESSAGE),
    ("does not exist",
     "One of the fields in my query plan does not exist in the model. "
     "Please rephrase your question."),
    ("syntax error",
     "I generated a query the system could not process. "
     "Please try rephrasing your question."),
    ("ambiguous column",
     "The query references a field that exists in multiple places. "
     "Please be more specific about which metric you mean."),
]

_QUERY_ERROR_FALLBACK = (
    "I could not run that query against the data model. "
    "Please try rephrasing — name a specific metric and time window."
)

# Bug-5356: a missing source RELATION (table) is a data-availability /
# provisioning fault, NOT a model-field error. PostgreSQL reports it as
# 'relation "<schema.table>" does not exist' (asyncpg UndefinedTableError),
# whereas a genuine missing FIELD is 'column "<name>" does not exist'. The
# generic "does not exist" pattern below conflated the two, so when a model's
# underlying source tables were absent the agent told users "one of the fields
# in my query plan does not exist — please rephrase", sending them in circles
# (rephrasing can never fix unprovisioned source data). This message names the
# real cause so the user escalates instead of rephrasing.
_SOURCE_TABLE_MISSING_MESSAGE = (
    "The data behind this model is currently unavailable — one of its source "
    "tables could not be found. This is a data-availability problem, not a "
    "phrasing problem, so rephrasing the question will not help. Please ask "
    "your administrator to check the model's source connection and confirm its "
    "tables have been loaded."
)

# Bug-10520 / Bug-7355 / G21-DR-02: HTTP 502 and 503 do not identify the
# underlying cause: 502 also covers an unclassified fault and 503 can mean an
# unavailable deployed snapshot. Keep the explanation actionable but neutral
# about provenance and retryability; never relay the router/source's text.
_SOURCE_FAULT_ANSWERS = {
    SourceUnavailableError: (public_error_message("query_service_error"), "query_service_error"),
    SourceConfigurationError: (public_error_message("query_service_error"), "query_service_error"),
    SourceCancelledError: (public_error_message("source_cancelled"), "source_cancelled"),
    RouterWaitTimeoutError: (public_error_message("router_wait_timeout"), "router_wait_timeout"),
    RouterQueryTimeoutError: (public_error_message("router_query_timeout"), "router_query_timeout"),
}

_OPTIMIZER_CONFIGURATION_MESSAGE = public_error_message("optimizer_configuration")

def _shape_limits_from_config(cfg: ProjectAgentConfig) -> ShapeLimits:
    raw = getattr(cfg, "chart_max_rows", 500) or 500
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < 1:
        raw = 500
    return ShapeLimits(max_chart_rows=raw)


def _registry_from_bundle(bundle: Any):
    registry = getattr(bundle, "shape_registry", None)
    return registry if isinstance(registry, list) and registry else None


def _fallback_table_required(shaped: Any) -> bool:
    """True only when a chart was intended and then refused.

    A refused chart leaves the answer with nothing to show, so the data table
    is forced regardless of ``include_data_table``. Charts merely being off, or
    an entry that is a table by design, are ordinary no-chart cases: there the
    project's ``include_data_table`` setting decides, as it did before.
    """
    if getattr(shaped, "chart_type", None) is not None:
        return False
    return any(
        note == "chart_blocked_by_quality" or note.startswith("chart_request_rejected=")
        for note in getattr(shaped, "notes", []) or []
    )








_ROUTER_REJECTION_PREFIX = re.compile(r"^Query rejected by router \(HTTP \d+\): ")


def _humanize_query_error(detail: str) -> str:
    lower = detail.lower()
    if "aggregation path" in lower and _ROUTER_REJECTION_PREFIX.match(detail):
        # The router's field-compatibility message is written for the user;
        # relay only that message, never the transport wrapper (Bug-10497).
        return _ROUTER_REJECTION_PREFIX.sub("", detail, count=1)
    # Bug-5356: discriminate a missing source TABLE from a missing model FIELD
    # before the generic "does not exist" pattern. A relation/table-not-found is
    # an infrastructure fault (source data not provisioned); only a missing
    # column is an actual field error the user could rephrase around.
    if "does not exist" in lower and (
        "relation" in lower or "undefinedtable" in lower
    ):
        return _SOURCE_TABLE_MISSING_MESSAGE
    for pattern, message in _QUERY_ERROR_PATTERNS:
        if pattern in lower:
            return message
    return _QUERY_ERROR_FALLBACK


def _json_object(resp: httpx.Response) -> dict | None:
    """The response body as a JSON object, or None when it is not one."""
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _owner_refusal_message(resp: httpx.Response, fallback: str) -> str:
    """Use the governed service's public refusal detail when it supplies one."""
    try:
        detail = resp.json().get("detail")
    except (ValueError, AttributeError):
        return fallback
    if isinstance(detail, dict):
        detail = detail.get("message") or detail.get("detail")
    return detail.strip() if isinstance(detail, str) and detail.strip() else fallback


def _chart_renderer(cfg: ProjectAgentConfig) -> str:
    renderer = getattr(cfg, "chart_renderer", "echarts") or "echarts"
    return renderer if renderer in {"echarts", "html"} else "echarts"


def _chart_palette(cfg: ProjectAgentConfig) -> str:
    palette = getattr(cfg, "chart_color_palette", None)
    return palette if isinstance(palette, str) and palette else "default"


def _render_shaped_output(
    cfg: ProjectAgentConfig,
    chart_type: str | None,
    columns: list[str],
    rows: list[list[Any]],
    *,
    include_table: bool | None = None,
    legacy_html: str | None = None,
    binding: dict[str, str] | None = None,
    measure_formats: dict[str, str | None] | None = None,
    currency_code: str = "",
    chart_members: ResultMembers | None = None,
    decimal_columns: list[str] | None = None,
) -> str | None:
    from src.charts.binding import project_for_chart
    rows = restore_declared_decimals(columns, rows, decimal_columns)
    chart_columns, chart_rows, binding_note = project_for_chart(
        chart_type, binding, columns, rows, dimension_columns=set(chart_members or ()),
    )
    if binding_note:
        logger.info("chart binding not applied (%s); canonical column order used", binding_note)
    should_include_table = (
        getattr(cfg, "include_data_table", True)
        if include_table is None else include_table
    )
    palette = _chart_palette(cfg)
    size = getattr(cfg, "chart_size", "md")
    if not isinstance(size, str) or not size:
        size = "md"
    if _chart_renderer(cfg) == "html":
        if chart_type:
            return render_chart(
                chart_type,
                chart_columns,
                chart_rows,
                palette=palette,
                size=size,
                include_table=False,
                measure_formats=measure_formats,
                currency_code=currency_code,
                binding=binding,
                chart_members=chart_members,
                table_columns=columns,
                table_rows=rows,
            ) or None
        if should_include_table:
            return render_table(
                columns, rows, measure_formats=measure_formats, currency_code=currency_code,
                chart_members=chart_members,
            ) or None
        return None
    result = render_visual_artifact(
        chart_type,
        chart_columns,
        chart_rows,
        palette=palette,
        size=size,
        include_table=should_include_table,
        legacy_html=legacy_html,
        binding=binding,
        table_columns=columns,
        table_rows=rows,
        chart_members=chart_members,
        measure_formats=measure_formats,
        currency_code=currency_code,
    )
    # Bug-7350 -- log when a chart was requested but the renderer returned None.
    if result is None and chart_type is not None:
        logger.debug(
            "render_visual_artifact returned None for chart_type=%s "
            "(columns=%d, rows=%d, renderer=echarts)",
            chart_type, len(columns), len(rows),
        )
    return result or None


# The (timezone, date) each model was dated with on the current turn. Set once
# the prompt is built; every outcome of that turn carries it to the judge.
_TURN_REFERENCE_DATES: ContextVar[dict | None] = ContextVar(
    "turn_reference_dates", default=None,
)


@dataclass
class TurnOutcome:
    answer_text: str
    status: str
    plan: dict[str, Any] | None
    semantic_query: dict[str, Any] | None
    routed_sql: str | None
    route: str | None
    rows_returned: int
    guardrail_actions: list[dict[str, Any]]
    answer_output_format: str = "plain"
    citations: list[dict[str, Any]] | None = None
    thought_summary: str | None = None
    usage_input_tokens: int = 0
    usage_output_tokens: int = 0
    # USD spend of the turn's model calls, each priced at its own model.
    usage_cost_usd: float | None = None
    # The same usage split by the provider config that incurred it, for the
    # cost ledger; ``provider`` stays the provider that answered.
    usage_shares: tuple[UsageShare, ...] = ()
    prompt_messages: dict[str, Any] | None = None
    llm_raw_response: str | None = None
    rendered_output: str | None = None
    chart_type: str | None = None
    result_sample: list[dict[str, Any]] | None = None
    result_row_count: int | None = None
    result_meta: dict[str, Any] | None = None
    provider: str | None = None
    calculation_steps: list[dict[str, Any]] | None = None
    # F-023-24 — recipe turns populate the dedicated schema columns.
    recipe_id: UUID | None = None
    recipe_steps_executed: list[dict[str, Any]] | None = None
    diagnostics: dict[str, Any] | None = None
    judge_verdict: str | None = None
    reference_dates: dict[str, Any] | None = None
    # Request-local presentation context for synchronous narration repair.
    measure_formats: dict[str, str | None] | None = None
    currency_code: str = ""
    calculation_notice: str | None = None
    definition_evidence: dict[str, str] | None = None
    # Request-local only. Metadata must be checked against the very surface
    # that produced it, even if the catalogue changes before judgement.
    judge_bundle: PromptBundle | None = None

    def __post_init__(self) -> None:
        if self.reference_dates is None:
            self.reference_dates = _TURN_REFERENCE_DATES.get()


def _accumulate_usage(adapter: Any, totals: dict[str, Any]) -> None:
    """Add the usage of every billed call ``adapter`` made since the last take.

    Called once the model call has ended, however it ended (answered,
    refused, failed), so every billed call is counted exactly once.
    """
    usage = take_call_usage(adapter)
    totals["input"] += usage.input_tokens
    totals["output"] += usage.output_tokens
    totals["cost"] = totals.get("cost", 0.0) + usage.cost_usd
    totals["shares"] = merge_shares(totals.get("shares", ()), usage.shares)


def _calculation_parts_plan(
    call: QueryToolCall, bundle: Any, user_message: str, cfg: Any,
) -> tuple[QueryToolCall, str] | None:
    """The declined plan with each calculated column replaced by its measures.

    Accepted on the same checks as any corrected plan. None: the calculation
    decides which rows are shown, or the parts are not a valid plan.
    """
    profile = next((p for p in getattr(bundle, "model_profiles", None) or []
                    if str(p.id) == str(call.model_id)), None)
    plan = parts_plan(_plan_dict(call), getattr(profile, "measure_names", None) or [])
    if plan is None:
        return None
    raw = json.dumps(plan)
    try:
        corrected = parse_tool_call(raw)
    except ToolCallParseError:
        return None
    if not isinstance(corrected, QueryToolCall):
        return None
    apply_pre_validation_repairs(corrected, bundle)
    if validate_tool_call_against_bundle(corrected, bundle, user_message) or check_query_complexity(cfg, corrected):
        return None
    return corrected, raw


async def _replan_after_router_refusal(
    adapter: Any,
    call: QueryToolCall,
    declined: RouterPlanRefusalError | None,
    bundle: Any,
    user_message: str,
    cfg: Any,
    db: AsyncSession,
    conversation: AgentConversation,
    usage_totals: dict[str, float],
    publisher: Any,
    *,
    advice: str | None = None,
) -> tuple[QueryToolCall, str] | None:
    """One corrected plan after the query router declined ``call`` with a reason.

    The planner is given the router's reason unchanged. The corrected plan is
    accepted only if it is a query on the same model, passes the same checks
    as a first plan, and differs from the declined one. None: no usable
    correction; the router's reason then stands as the answer.

    With ``advice`` (and no refusal) the same one corrected plan is asked for
    before the query is sent; None then means the plan is sent as it is.
    """
    declined_plan = _plan_dict(call)
    after = "router_declined_plan" if declined is not None else "fields_not_shared_by_lines"
    error_type = declined.error_type if declined is not None else None
    corrected = await _attempt_tool_call_correction(
        adapter,
        json.dumps(declined_plan, separators=(",", ":")),
        (advice or router_refusal_feedback_for_correction(declined.planner_reason, bundle))
        + "\nCurrent question: " + json.dumps(user_message),
        db,
        conversation,
        usage_totals,
    )
    outcome, detail = "no_correction", None
    if corrected is not None:
        try:
            corrected_call = parse_tool_call(corrected)
        except ToolCallParseError as exc:
            detail, _ = parse_error_diagnostic(exc, corrected)
            outcome = "parse_error"
        else:
            if not isinstance(corrected_call, QueryToolCall) or corrected_call.model_id != call.model_id:
                outcome = "not_a_query_on_the_same_model"
            elif _plan_dict(corrected_call) == declined_plan:
                outcome = "unchanged"
            elif drops_a_named_identifier(user_message, declined_plan, _plan_dict(corrected_call)):
                outcome = "named_field_replaced"
            else:
                apply_pre_validation_repairs(corrected_call, bundle)
                if validate_tool_call_against_bundle(corrected_call, bundle, user_message):
                    outcome = "invalid"
                elif check_query_complexity(cfg, corrected_call):
                    outcome = "too_complex"
                else:
                    await _emit(
                        publisher, "plan.repaired",
                        plan=_plan_dict(corrected_call),
                        validation={"status": "valid", "after": after, "error_type": error_type},
                    )
                    return corrected_call, corrected
    await _emit(
        publisher, "plan.repair_failed",
        plan=declined_plan,
        validation={"status": "invalid", "after": after, "error_type": error_type, "outcome": outcome,
                    **({"detail": detail} if detail else {})},
    )
    return None


async def _attempt_tool_call_correction(
    adapter: Any,
    failing_output: str,
    error_message: str,
    db: AsyncSession,
    conversation: AgentConversation,
    usage_totals: dict[str, float],
) -> str | None:
    """Single-shot LLM correction for a malformed tool call.

    Sends the tool schema, failing output, error, and the most recent
    conversation turns to the LLM for one correction attempt.  Returns the
    corrected raw response or ``None`` if the correction call itself fails.

    Bug-7353 — the context window is ``_TOOL_CORRECTION_CONTEXT_TURNS``
    (env-tunable, default 4) rather than a hard-coded 2, so a follow-up
    correction that depends on an earlier turn keeps that context.
    """
    q = await db.execute(
        sa_select(AgentTurn)
        .where(
            AgentTurn.conversation_id == conversation.id,
            AgentTurn.turn_index >= (conversation.ai_history_start_turn_index or 0),
        )
        .order_by(AgentTurn.turn_index.desc())
        .limit(_TOOL_CORRECTION_CONTEXT_TURNS)
    )
    recent = list(reversed(q.scalars().all()))
    # Bug-10453: earlier answers reach the AI only under the tags live now.
    from src.prompt.assembler import HISTORY_WITHHELD_ANSWER, eligible_history, withheld_history_turn_ids
    recent = eligible_history(recent)
    withheld = await withheld_history_turn_ids(db, recent)
    context_lines: list[str] = []
    for row in recent:
        context_lines.append(f"User: {row.user_message}")
        if row.answer_text:
            answer = (
                HISTORY_WITHHELD_ANSWER if row.id in withheld else
                safe_persisted_error_answer(row) if getattr(row, "status", None) == "error" else
                row.answer_text[:300]
            )
            context_lines.append(f"Assistant: {answer}")
    context_block = "\n".join(context_lines) if context_lines else "(first turn)"

    tool_spec = make_tool_spec()

    system = _CORRECTION["system"].format(
        directions=load_injection_directions("planner"), tool_spec=tool_spec,
    )
    # Keep the complete provider-bounded plan: slicing a JSON object can remove
    # the actual syntax error and prevents faithful correction.
    user = _CORRECTION["user"].format(
        failing_output=data_block(failing_output), error_message=data_block(error_message),
        context_block=data_block(context_block),
    )

    try:
        # R5 (F6) — the correction step also produces a tool-call JSON object;
        # request native JSON-output mode so a second malformed (non-JSON)
        # response is prevented at source where the provider supports it.
        return await adapter.complete(system, user, response_json=True)
    except Exception:
        logger.warning("Tool-call correction LLM call failed", exc_info=True)
        return None
    finally:
        _accumulate_usage(adapter, usage_totals)


def _plan_dict(call: Any) -> dict[str, Any]:
    if isinstance(call, QueryToolCall):
        # Bug-5349 Phase 2/3 — structured predicates live in *_refs, not the
        # flat where/having lists. Re-merge their raw forms so a follow-up plan
        # replay reconstructs them (otherwise the structured filter would be
        # silently lost on the next turn).
        where_out = list(call.where) + [r.raw for r in (call.where_refs or [])]
        having_out = list(call.having) + [r.raw for r in (call.having_refs or [])]
        inner_q: dict[str, Any] = {
            "model_id": call.model_id,
            "measures": call.measures,
            "dimensions": call.dimensions,
            "where": where_out,
            "having": having_out,
            "sort": call.sort,
            "limit": call.limit,
            # Whether the user asked for this limit: a follow-up that runs the
            # plan again must keep the same row scope (Bug-11347).
            "limit_explicit": bool(getattr(call, "limit_explicit", False)),
        }
        # Bug-5349 / decision D2 — when any dimension is grained/expression,
        # carry the original entries so follow-ups can reuse the user-facing
        # grain. The key is OMITTED for plain bare-dimension queries, keeping
        # legacy plan dicts byte-for-byte identical.
        refs = call.dimension_refs or []
        if any(not r.is_bare for r in refs):
            inner_q["dimension_exprs"] = [r.raw for r in refs]
        # Phase 3 — preserve computed projection columns for follow-up replay.
        if call.projection_refs:
            inner_q["projections"] = [p.raw for p in call.projection_refs]
        # Planner-declared term ambiguity (additive; omitted when empty so
        # legacy plan dicts are unchanged). Persisted so follow-ups reuse the
        # same field for the same term and the judge sees the disclosure.
        if getattr(call, "ambiguity", None):
            inner_q["ambiguity"] = list(call.ambiguity)
        # Planner-declared mixed-currency measures (same contract as
        # ambiguity): persisted so the judge can check the narrator warned.
        if getattr(call, "currency_warnings", None):
            inner_q["currency_warnings"] = list(call.currency_warnings)
        if getattr(call, "period", None):
            inner_q["period"] = dict(call.period)
        if getattr(call, "question_pattern", None):
            inner_q["question_pattern"] = dict(call.question_pattern)
        # QT-B derived levels: replayed with the plan so a follow-up keeps them.
        if getattr(call, "outer", None) is not None:
            inner_q["outer"] = call.outer.raw
        if getattr(call, "result_filter", None):
            inner_q["result_filter"] = list(call.result_filter)
        return {"query": inner_q}
    if isinstance(call, EvaluateKpiToolCall):
        body = {"model_id": call.model_id, "kpi_id": call.kpi_id}
        if getattr(call, "question_pattern", None):
            body["question_pattern"] = dict(call.question_pattern)
        return {"evaluate_kpi": body}
    if isinstance(call, PreviewNamedSetToolCall):
        return {"preview_named_set": {"model_id": call.model_id, "named_set_id": call.named_set_id}}
    if isinstance(call, DescribeModelToolCall):
        body = {"model_id": call.model_id}
        if call.topic is not None:
            body["topic"] = call.topic
        if getattr(call, "question_pattern", None):
            body["question_pattern"] = dict(call.question_pattern)
        return {"describe_model": body}
    if isinstance(call, PresentResultToolCall):
        return {"present_result": {"presentation": call.presentation}}
    if isinstance(call, ClarifyToolCall):
        return {"clarify": {"question": call.question}}
    if isinstance(call, RefuseToolCall):
        return {"refuse": {"reason": call.reason, "message": call.message}}
    return {"tool": "unknown"}












def _field_roles_for_query_call(
    call: QueryToolCall,
    bundle: Any,
    *,
    result_columns: list[str] | None = None,
    result_rows: list[dict[str, Any]] | None = None,
    deployment_identity: tuple[str, int] | None = None,
) -> list[Any]:
    from src.planning.model_first import profile_for_model, time_hierarchies_for_dimension

    profile = profile_for_model(bundle, call.model_id)
    measure_metadata = dict(getattr(profile, "measure_metadata", {}) or {}) if profile else {}
    outer = getattr(call, "outer", None)
    dimension_refs = call.dimension_refs or [] if outer is None else list(outer.dimension_refs)
    dimension_sources = {
        alias: name for alias, (kind, name) in query_output_fields(call, result_columns).items()
        if kind == "dimension"
    }
    # QT-B: with a second aggregation level the result columns are the outer
    # ones; the inner measures and dimensions are not in the returned rows.
    roles = infer_field_roles(
        selected_measures=call.measures if outer is None else [],
        selected_dimensions=(
            call.dimensions if outer is None
            else [ref.alias for ref in outer.dimension_refs]
        ),
        dimension_refs=dimension_refs,
        projection_refs=(
            call.projection_refs or [] if outer is None else list(outer.projection_refs)
        ),
        result_columns=result_columns,
        result_rows=result_rows,
        model_profiles=profile,
        measure_metadata=measure_metadata,
        dimension_sources=dimension_sources,
    )
    if outer is not None:
        inner_fields = query_output_fields(replace(call, outer=None), None)
        for role in roles:
            if role.temporal_source:
                source = inner_fields.get(role.temporal_source)
                role.temporal_source = source[1] if source and source[0] == "dimension" else None
    if (
        deployment_identity is not None
        and deployment_identity == getattr(profile, "deployment_identity", None)
    ):
        for role in roles:
            dimension = dimension_sources.get(role.name)
            if role.role != AxisRole.TEMPORAL or not dimension:
                continue
            hierarchies = time_hierarchies_for_dimension(profile, dimension)
            sources = {entry.get("date_dimension") for entry in hierarchies}
            if len(sources) == 1 and (source := next(iter(sources))) and source != dimension:
                role.temporal_source = source
        _mark_temporal_part_source(roles, profile, dimension_sources)
    return roles


def _mark_temporal_part_source(
    roles: list[Any], profile: Any, dimension_sources: dict[str, str],
) -> None:
    """Prove one year/part pair against the deployed time hierarchy."""
    from src.planning.model_first import year_dimension_for_part

    year_roles = [r for r in roles if r.role == AxisRole.TEMPORAL and "year" in r.notes]
    part_roles = [
        r for r in roles
        if r.role == AxisRole.TEMPORAL
        and any(n in r.notes for n in ("month_part", "month_name", "quarter_part", "week_part"))
    ]
    if len(year_roles) != 1 or len(part_roles) != 1:
        return
    year, part = year_roles[0], part_roles[0]
    year_dimension = dimension_sources.get(year.name)
    part_dimension = dimension_sources.get(part.name)
    if year_dimension and part_dimension and year_dimension_for_part(part_dimension, profile) == year_dimension:
        part.notes.append("part_source_confirmed")




async def _allow_list_refusal_outcome(
    call: Any,
    bundle: Any,
    prompt_messages: dict[str, Any] | None,
    llm_raw_response: str | None,
) -> "TurnOutcome | None":
    """Keep tool calls within the project's agent model allow-list.

    KPI and named-set field visibility is decided by their governed owner
    endpoints. Aggregate suggestion retains its existing explicit field gate.
    """
    try:
        model_uuid = UUID(call.model_id)
    except (ValueError, TypeError):
        model_uuid = None
    if model_uuid is None or model_uuid not in bundle.allow_list_model_ids:
        if isinstance(call, SuggestAggregateToolCall):
            plan = {"tool": "suggest_aggregate", "model_id": call.model_id}
        else:
            plan = _plan_dict(call)
        return TurnOutcome(
            answer_text="The requested model is not allow-listed for this project.",
            status="refused",
            plan=plan,
            semantic_query=None, routed_sql=None, route=None, rows_returned=0,
            guardrail_actions=[{"layer": "tool", "action": "refuse", "reason": "model_not_allow_listed"}],
            prompt_messages=prompt_messages, llm_raw_response=llm_raw_response,
        )

    return None









def _has_calculated_output(call: Any) -> bool:
    """Excel's ordinary execute endpoint replays flat measures and dimensions
    only; projections, derived grains and QT-B derived levels cannot be."""
    return bool(
        getattr(call, "projection_refs", None)
        or getattr(call, "outer", None) is not None
        or getattr(call, "result_filter", None)
        or any(not ref.is_bare for ref in (getattr(call, "dimension_refs", None) or []))
    )


def _question_pattern_id(call: Any) -> str | None:
    pattern = getattr(call, "question_pattern", None)
    pattern_id = pattern.get("id") if isinstance(pattern, dict) else None
    return pattern_id if isinstance(pattern_id, str) and pattern_id.strip() else None


def _question_pattern_recipe(call: Any) -> str | None:
    pattern = getattr(call, "question_pattern", None)
    recipe_kind = pattern.get("recipe_kind") if isinstance(pattern, dict) else None
    return recipe_kind if isinstance(recipe_kind, str) and recipe_kind.strip() else None


def _question_pattern_slots(call: Any) -> dict[str, Any]:
    pattern = getattr(call, "question_pattern", None)
    slots = pattern.get("slots") if isinstance(pattern, dict) else None
    return dict(slots) if isinstance(slots, dict) else {}


def _registered_question_patterns(cfg: ProjectAgentConfig) -> dict[str, dict[str, Any]]:
    patterns = effective_question_patterns(project_shape_document(cfg))
    return {
        pattern["id"]: pattern for pattern in patterns
        if isinstance(pattern.get("id"), str)
    }


def _question_pattern_is_registered(cfg: ProjectAgentConfig, call: Any) -> bool:
    pattern_id = _question_pattern_id(call)
    return bool(pattern_id and pattern_id in _registered_question_patterns(cfg))


def _drop_unregistered_question_pattern(cfg: ProjectAgentConfig, call: Any) -> None:
    if not getattr(call, "question_pattern", None):
        return
    if _question_pattern_is_registered(cfg, call):
        return
    logger.info(
        "Ignoring unregistered question_pattern id=%r; registered question_patterns own this metadata.",
        _question_pattern_id(call),
    )
    call.question_pattern = None


def _bind_registered_question_pattern(cfg: ProjectAgentConfig, call: Any) -> None:
    """Bind planner metadata to the effective project registry contract.

    The planner chooses the pattern and fills its semantic slots. It cannot
    choose a weaker owner recipe than the modeller-configured pattern uses.
    Model service still decides whether the requested owner fact exists.
    """
    if not getattr(call, "question_pattern", None):
        return
    patterns = _registered_question_patterns(cfg)
    pattern_id = _question_pattern_id(call)
    registered = patterns.get(pattern_id) if pattern_id else None
    if registered is None:
        _drop_unregistered_question_pattern(cfg, call)
        return

    configured_recipe = registered.get("recipe_kind")
    if not isinstance(configured_recipe, str) or not configured_recipe:
        # Registry validation should make this unreachable. Fail closed if a
        # future loader violates that contract instead of trusting the LLM.
        logger.error(
            "Registered question_pattern id=%r has no configured recipe_kind.",
            pattern_id,
        )
        call.question_pattern = None
        return

    planner_recipe = _question_pattern_recipe(call)
    if planner_recipe != configured_recipe:
        logger.info(
            "Binding question_pattern id=%r to configured recipe_kind=%r; "
            "ignoring planner recipe_kind=%r.",
            pattern_id,
            configured_recipe,
            planner_recipe,
        )
    bound = dict(call.question_pattern)
    bound["recipe_kind"] = configured_recipe
    call.question_pattern = bound


def _orientation_answer(
    cfg: ProjectAgentConfig, call: DescribeModelToolCall, bundle: Any,
    *, catalogue: list | None = None,
) -> str:
    """Render configured, already-governed facts for a planner-selected topic.

    No wording classification, metadata reload, permission decision or data
    execution occurs here. The prompt assembler supplied the caller's surface.
    """
    model_id = UUID(call.model_id)
    profile = next((p for p in bundle.model_profiles if p.id == model_id), None)
    if profile is None:
        raise ValueError("The selected model context is unavailable. Please try again.")
    name = profile.display_name or profile.slug
    if call.topic == "identity":
        role = (cfg.agent_role or "data analyst").strip()
        return (
            f"I'm Tessallite's {role}, a governed data assistant for this project. "
            f"Your current model is {name}. I answer questions using the semantic "
            "models and access permissions configured for you."
        )
    if call.topic == "model":
        missing = (
            "Model overview and analytical capabilities are unavailable for your current access."
            if profile.surface_restricted else
            "A model overview is not configured."
        )
        lines = [f"Current model: {name}.", profile.overview or missing]
        if profile.analytical_capabilities:
            lines += ["Analytical capabilities:", profile.analytical_capabilities]
        elif not profile.surface_restricted:
            lines.append("Analytical capabilities are not configured.")
        return "\n\n".join(lines)
    if call.topic == "models":
        lines = ["Models available to you in this project:"]
        models = catalogue if catalogue is not None else bundle.selectable_model_profiles
        for model in models:
            current = " (current model)" if model.id == profile.id else ""
            purpose = _truncate_description(model.overview)
            if not purpose:
                purpose = (
                    "Purpose unavailable for your current access."
                    if model.surface_restricted else "Purpose is not configured."
                )
            lines.append(f"- {model.display_name or model.slug}{current}: {purpose}")
        lines.append("Select another model before asking about its data.")
        return "\n".join(lines)
    lines = [
        f"Ask a question in plain language about {name}. Name a measure, a time "
        "period and any filters or breakdowns you need. You can ask for totals, "
        "trends, comparisons or ranked lists, then ask a follow-up to refine the result.",
        "Your selected model and persona determine which fields and rows you can "
        "use. Select another model before asking about its data. You can also ask "
        "what this model represents or what its fields mean.",
    ]
    if profile.kpis:
        lines.append("You can ask to evaluate the KPIs configured on this model.")
    if profile.named_sets:
        lines.append("You can ask to preview the named sets configured on this model.")
    examples = profile.suggested_questions[:3]
    if examples:
        lines.append("Configured examples:\n" + "\n".join(f"- {q}" for q in examples))
    lines.append(
        "For Excel or Power BI connection instructions, open the model in Model "
        "Builder and use the Endpoints panel."
    )
    return "\n\n".join(lines)


def _model_scope_params(model_id, persona_id, model_personas=None, model_fact_groups=None):
    """Transport current choices to existing owners; not a visibility verdict."""
    params = [("deployed_only", "true")]
    if persona_id:
        params.append(("persona_id", str(persona_id)))
    if (model_fact_groups or {}).get(str(model_id)):
        params.append(("fact_group_id", model_fact_groups[str(model_id)]))
    params.extend(("model_persona", f"{mid}:{pid}") for mid, pid in sorted((model_personas or {}).items())
                  if pid and str(mid) != str(model_id))
    params.extend(("model_fact_group", f"{mid}:{gid}") for mid, gid in sorted((model_fact_groups or {}).items())
                  if gid and str(mid) != str(model_id))
    return params


async def _run_describe_model_branch(
    cfg: ProjectAgentConfig,
    call: DescribeModelToolCall,
    jwt_token: str,
    publisher: EventPublisher | None,
    *,
    prompt_messages: dict[str, Any] | None,
    llm_raw_response: str | None,
    model_persona_id: str | None,
    bundle: Any = None,
    model_personas: dict[str, str] | None = None,
    model_fact_groups: dict[str, str] | None = None,
    db: AsyncSession | None = None,
) -> TurnOutcome:
    """Render orientation or relay the existing governed definition receipt."""
    _bind_registered_question_pattern(cfg, call)
    plan = _plan_dict(call)
    semantic_query: dict[str, Any] = {
        "tool": "describe_model", "model_id": call.model_id,
    }
    if call.topic is not None:
        semantic_query["topic"] = call.topic
        try:
            catalogue = None
            if call.topic == "models" and getattr(bundle, "model_catalogue_deferred", False):
                if db is None:
                    raise ValueError("Model catalogue context unavailable")
                choices = dict(getattr(bundle, "model_personas", {}) or model_personas or {})
                if model_persona_id:
                    choices[str(UUID(call.model_id))] = model_persona_id
                catalogue = await load_selectable_models(
                    db, cfg.project_id, bundle.catalogue_model_ids,
                    jwt_token=jwt_token, model_personas=choices,
                    raise_on_transient=True,
                )
            answer = _orientation_answer(cfg, call, bundle, catalogue=catalogue)
            if catalogue is not None:
                # Discovery loaded these entries after the pinned planner ran.
                # Keep the additional evidence out of the persisted planner trace.
                listing = _format_model_catalogue_layer(catalogue, UUID(call.model_id))
                bundle = replace(
                    bundle,
                    grounding_matches=(
                        f"{bundle.grounding_matches}\n\n## SELECTABLE MODEL CATALOGUE\n{data_block(listing)}"
                    ),
                )
        except (ExecutorSurfaceUnavailable, AttributeError, ValueError):
            logger.warning("The model context of an orientation answer is unavailable", exc_info=True)
            return TurnOutcome(
                answer_text=public_error_message("model_catalogue_unavailable"),
                status="error", plan=plan, semantic_query=semantic_query,
                routed_sql=None, route=None, rows_returned=0,
                guardrail_actions=[{"layer": "tool", "action": "error",
                                    "reason": "model_catalogue_unavailable"}],
                prompt_messages=prompt_messages, llm_raw_response=llm_raw_response,
            )
        output = apply_output_guardrails(cfg, answer)
        await _emit(publisher, "narration.delta", text=output.text)
        return TurnOutcome(
            answer_text=output.text, status="ok", plan=plan, judge_bundle=bundle,
            semantic_query=semantic_query, routed_sql=None, route=None,
            rows_returned=0, guardrail_actions=output.actions,
            prompt_messages=prompt_messages, llm_raw_response=llm_raw_response,
        )
    if _question_pattern_recipe(call) != "definition":
        if not call.answer.strip():
            return TurnOutcome(
                answer_text="The model description could not be produced. Please try again.",
                status="error", plan=plan, semantic_query=semantic_query,
                routed_sql=None, route=None, rows_returned=0,
                guardrail_actions=[
                    {
                        "layer": "tool",
                        "action": "error",
                        "reason": "missing_model_description",
                    }
                ],
                prompt_messages=prompt_messages, llm_raw_response=llm_raw_response,
            )
        output = apply_output_guardrails(cfg, call.answer)
        await _emit(publisher, "narration.delta", text=output.text)
        return TurnOutcome(
            answer_text=output.text, status="ok", plan=plan, judge_bundle=bundle,
            semantic_query=semantic_query, routed_sql=None, route=None,
            rows_returned=0, guardrail_actions=output.actions,
            prompt_messages=prompt_messages, llm_raw_response=llm_raw_response,
        )

    url = (
        f"{get_settings().MODEL_SERVICE_URL}/api/v1/projects/{cfg.project_id}/"
        f"models/{call.model_id}/definitions/resolve"
    )
    headers = (
        {"Authorization": f"Bearer {jwt_token}", **internal_request_headers()}
        if jwt_token else dict(internal_request_headers())
    )
    body = {
        "term": _question_pattern_slots(call).get("definition_id"),
        "persona_id": model_persona_id,
        **({"fact_group_id": model_fact_groups[str(call.model_id)]}
           if (model_fact_groups or {}).get(str(call.model_id)) else {}),
        **({"model_personas": model_personas} if model_personas else {}),
        **({"model_fact_groups": model_fact_groups} if model_fact_groups else {}),
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(url, json=body, headers=headers)
    except httpx.HTTPError:
        return TurnOutcome(
            answer_text=public_error_message("model_definition_unavailable"),
            status="error", plan=plan, semantic_query=semantic_query,
            routed_sql=None, route=None, rows_returned=0,
            guardrail_actions=[{"layer": "owner", "action": "error", "reason": "model_definition_unavailable"}],
            prompt_messages=prompt_messages, llm_raw_response=llm_raw_response,
        )
    if response.status_code != 200:
        refused = response.status_code in {403, 404} or (bool(model_fact_groups) and response.status_code in {400, 409, 422})
        return TurnOutcome(
            answer_text=(
                _owner_refusal_message(
                    response,
                    "The model service could not provide this definition for the selected model.",
                )
                if refused else
                public_error_message("model_definition_failed")
            ),
            status="refused" if refused else "error", plan=plan,
            semantic_query=semantic_query, routed_sql=None, route=None,
            rows_returned=0,
            guardrail_actions=(
                [{"layer": "owner", "action": "refuse", "reason": "owner_refused"}]
                if refused else [{"layer": "owner", "action": "error", "reason": "model_definition_failed"}]
            ),
            prompt_messages=prompt_messages, llm_raw_response=llm_raw_response,
        )
    try:
        receipt = response.json()
    except ValueError:
        receipt = None
    if not isinstance(receipt, dict):
        return TurnOutcome(
            answer_text=public_error_message("model_definition_failed"),
            status="error", plan=plan, semantic_query=semantic_query,
            routed_sql=None, route=None, rows_returned=0,
            guardrail_actions=[{"layer": "owner", "action": "error", "reason": "model_definition_failed"}],
            prompt_messages=prompt_messages, llm_raw_response=llm_raw_response,
        )
    if receipt.get("decision") == "unavailable":
        reason = receipt.get("reason")
        return TurnOutcome(
            answer_text=(
                reason if isinstance(reason, str) and reason.strip()
                else "The deployed model has no governed definition for that term."
            ),
            status="refused", plan=plan, semantic_query=semantic_query,
            routed_sql=None, route=None, rows_returned=0,
            guardrail_actions=[
                {"layer": "owner", "action": "refuse", "reason": "owner_unavailable"}
            ],
            prompt_messages=prompt_messages, llm_raw_response=llm_raw_response,
        )
    definition_name = receipt.get("definition_name")
    definition_kind = receipt.get("definition_kind")
    definition_text = receipt.get("definition_text")
    definition_id = receipt.get("definition_id")
    if (
        receipt.get("decision") != "execute"
        or not isinstance(definition_name, str) or not definition_name.strip()
        or definition_kind not in {"measure", "dimension", "kpi"}
        or not isinstance(definition_text, str) or not definition_text.strip()
        or not isinstance(definition_id, str) or not definition_id.strip()
    ):
        return TurnOutcome(
            answer_text=public_error_message("model_definition_failed"),
            status="error", plan=plan, semantic_query=semantic_query,
            routed_sql=None, route=None, rows_returned=0,
            guardrail_actions=[{"layer": "owner", "action": "error", "reason": "model_definition_failed"}],
            prompt_messages=prompt_messages, llm_raw_response=llm_raw_response,
        )
    semantic_query.update({
        "definition_id": definition_id,
        "definition_kind": definition_kind,
        "definition_name": definition_name,
    })
    answer = f"{definition_name}: {definition_text.strip()}"
    output = apply_output_guardrails(cfg, answer)
    await _emit(publisher, "narration.delta", text=output.text)
    return TurnOutcome(
        answer_text=output.text, status="ok", plan=plan, judge_bundle=bundle,
        semantic_query=semantic_query, routed_sql=None, route=None,
        rows_returned=0,
        definition_evidence={**semantic_query, "definition_text": definition_text.strip()},
        guardrail_actions=[
            {"layer": "owner", "action": "relay", "reason": "governed_definition"},
            *output.actions,
        ],
        prompt_messages=prompt_messages, llm_raw_response=llm_raw_response,
    )


async def run_turn(
    *args: Any, usage_totals: dict[str, Any] | None = None, **kwargs: Any,
) -> TurnOutcome:
    """Run one turn and attach the usage of every model call it made.

    The usage is counted once, here, for every way a turn can end after a
    model call (answer, clarification, refusal, error outcome): what was
    spent is recorded whether or not the turn answered. A turn that ends
    before any model call has no usage.

    A caller that records the spend of a turn stopped or failed before it
    returns passes its own ``usage_totals``; each model call's usage is
    added to it as soon as the call returns.
    """
    if usage_totals is None:
        usage_totals = {"input": 0, "output": 0}
    usage_totals.setdefault("cost", 0.0)
    usage_totals.setdefault("shares", ())
    outcome = await _run_turn(*args, _usage_totals=usage_totals, **kwargs)
    if usage_totals["input"] or usage_totals["output"]:
        outcome.usage_input_tokens = usage_totals["input"]
        outcome.usage_output_tokens = usage_totals["output"]
        outcome.usage_cost_usd = usage_totals["cost"]
        outcome.usage_shares = usage_totals["shares"]
    return outcome


async def _run_turn(
    db: AsyncSession,
    cfg: ProjectAgentConfig,
    conversation: AgentConversation,
    user_message: str,
    jwt_token: str,
    publisher: EventPublisher | None = None,
    persona_id: UUID | None = None,
    embed_model_ids: list[str] | None = None,
    budget_reservation_id: UUID | None = None,
    turn_id: UUID | None = None,
    reference_instant: datetime | None = None,
    model_fact_groups: dict[str, str] | None = None,
    *,
    _usage_totals: dict[str, float],
) -> TurnOutcome:
    # Bug-10718 — the turn's one reference instant; the caller passes the same
    # value to the judge rebuild so both derive the same dates.
    reference_instant = reference_instant or datetime.now(timezone.utc)
    _TURN_REFERENCE_DATES.set(None)
    # Apply query visibility to every planner and repair path, independently
    # of the synchronous judge's stricter pre-verdict allow-list.
    mode = effective_judge_mode(cfg)
    if publisher is not None and not getattr(cfg, "show_semantic_query", True):
        publisher = _HiddenPlanPublisher(publisher)
    if publisher is not None and mode == "sync":
        publisher = _SyncVerdictGate(publisher)

    from src.api.model_personas import require_model_persona_conversation
    require_model_persona_conversation(conversation)
    model_personas = dict(getattr(conversation, "model_personas", None) or {})
    if persona_id is not None:
        selected_model = getattr(conversation, "pinned_model_id", None)
        if selected_model is None:
            raise ValueError("A model persona requires a selected model")
        model_personas[str(selected_model)] = str(persona_id)
    started_payload = {
        "conversation_id": str(conversation.id),
        "user_message": user_message,
    }
    if turn_id is not None:
        started_payload["turn_id"] = str(turn_id)
    await _emit(
        publisher,
        "turn.started",
        **started_payload,
    )

    # D2.1 — input guardrails (cheap, pre-LLM).
    scan = scan_input_message(cfg, user_message)
    if not scan.ok:
        refusal = render_refusal(
            scan.reason or "internal_error", detail=scan.matched_topic
        )
        await _emit(
            publisher, "turn.blocked", reason=refusal.reason, message=refusal.message
        )
        return TurnOutcome(
            answer_text=refusal.message,
            status="refused",
            plan={"tool": "refuse", "reason": refusal.reason},
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[
                {"layer": "input", "action": "refuse", "reason": refusal.reason}
            ],
        )

    try:
        shape_registry = effective_shape_registry(project_shape_document(cfg))
    except ValueError as exc:
        logger.error("Project %s has an invalid query shape registry: %s", cfg.project_id, exc)
        AGENT_SHAPE_REGISTRY_INVALID.labels(source="read").inc()
        return TurnOutcome(
            answer_text=(
                "This project's query shape configuration is invalid and must be "
                "corrected by a modeller before the agent can answer."
            ),
            status="refused",
            plan=None,
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[
                {"layer": "config", "action": "refuse", "reason": "shape_registry_invalid", "detail": str(exc)}
            ],
        )

    try:
        bundle = await assemble_prompt(
            db, cfg, conversation, user_message,
            model_personas=model_personas,
            **({"model_fact_groups": model_fact_groups} if model_fact_groups else {}),
            pinned_model_id=getattr(conversation, "pinned_model_id", None),
            # Bug-9972 — both sync and streaming callers reserve the current
            # AgentTurn placeholder before entering the pipeline. Exclude that
            # row from planner history so the current question cannot be relabeled
            # as a completed prior question or selected as the previous plan.
            exclude_turn_id=turn_id,
            embed_model_ids=embed_model_ids,
            # Bug-9897: the grounding catalogue is resolved from the query-router
            # under the CALLER'S OWN bearer, so it is the surface the executor
            # will accept for this identity and nothing wider.
            jwt_token=jwt_token,
            shape_registry=shape_registry,
            reference_instant=reference_instant,
        )
    except RequestedGroupUnavailable:
        return TurnOutcome(
            answer_text="The selected model/fact-group context is unavailable. Choose a valid selection before sending again.",
            status="refused", plan={"tool": "refuse", "reason": "working_scope_unavailable"},
            semantic_query=None, routed_sql=None, route=None, rows_returned=0,
            guardrail_actions=[{"layer": "owner", "action": "refuse", "reason": "working_scope_unavailable"}],
        )
    except ExecutorSurfaceUnavailable as exc:
        # Bug-10277: the router could not answer for these models right now
        # (rate limit, overload). That is not an empty allow-list.
        logger.warning("Bug-10277: grounding unavailable, turn refused as busy: %s", exc)
        refusal = render_refusal("service_busy")
        return TurnOutcome(
            answer_text=refusal.message,
            status="refused",
            plan={"tool": "refuse", "reason": refusal.reason},
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[
                {"layer": "input", "action": "refuse", "reason": refusal.reason,
                 "detail": str(exc)[:300]}
            ],
        )
    _TURN_REFERENCE_DATES.set(dict(getattr(bundle, "reference_dates", None) or {}) or None)
    _prompt_msgs = {"system": bundle.system, "user": bundle.user}

    # Bug-10077 — a conversation pinned to a model the agent cannot use (not
    # enabled for the agent in this project, or outside the persona / embed
    # scope) is refused with the reason, never answered from another model.
    # The add-in pins the model shown in its selector, so a silent fallback
    # would show one model and answer from a different one. Checked before the
    # empty allow-list, whose message would name the wrong cause (Bug-19737).
    pinned_model_id = getattr(conversation, "pinned_model_id", None)
    if (
        isinstance(pinned_model_id, UUID)
        and pinned_model_id not in bundle.allow_list_model_ids
    ):
        return TurnOutcome(
            answer_text=public_error_message("pin_unavailable"),
            status="refused",
            plan={"tool": "refuse", "reason": "pinned_model_not_enabled"},
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[
                {"layer": "input", "action": "refuse", "reason": "pinned_model_not_enabled"}
            ],
            prompt_messages=_prompt_msgs,
        )

    if not bundle.allow_list_model_ids:
        return TurnOutcome(
            answer_text=(
                "This project's agent has no allow-listed models. Ask a "
                "tenant admin or modeller to allow-list at least one "
                "published model in the Project Agent settings."
            ),
            status="refused",
            plan={"tool": "refuse", "reason": "no_allow_list"},
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[
                {"layer": "input", "action": "refuse", "reason": "no_allow_list"}
            ],
            prompt_messages=_prompt_msgs,
        )

    try:
        llm_configs = await resolve_agent_llm_failover_configs(cfg.project_id, "answer", db)
    except ValueError:
        return TurnOutcome(
            answer_text=render_refusal("no_llm_config").message,
            status="error",
            plan={"tool": "refuse", "reason": "no_llm_config"},
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[
                {"layer": "config", "action": "refuse", "reason": "no_llm_config"}
            ],
            prompt_messages=_prompt_msgs,
        )

    llm_config = llm_configs[0]

    # Budget check — before spending tokens.
    # Bug-7777 — exclude the pessimistic reservation written by reserve_budget
    # so it does not count against its own turn's budget check.  Without this,
    # projects with daily_token_budget <= 8096 refuse every turn because the
    # reservation's estimated tokens already fill or exceed the budget.
    budget_reason = await check_budget(
        db, cfg, exclude_reservation_id=budget_reservation_id,
    )
    if budget_reason:
        budget_messages = {
            "daily_token_budget_exceeded": (
                "The project's daily token budget has been reached. "
                "Ask your administrator to raise the limit or wait until tomorrow."
            ),
            "daily_cost_budget_exceeded": (
                "The project's daily cost budget has been reached. "
                "Ask your administrator to raise the limit or wait until tomorrow."
            ),
            # Bug-5754 — fail-closed: DB error during budget verification.
            "budget_check_unavailable": (
                "Unable to verify budget status at the moment. "
                "Please try again shortly. If the issue persists, "
                "contact your tenant administrator."
            ),
        }
        msg = budget_messages.get(budget_reason, "Budget exceeded.")
        await _emit(publisher, "turn.blocked", reason=budget_reason, message=msg)
        return TurnOutcome(
            answer_text=msg,
            status="refused",
            plan={"tool": "refuse", "reason": budget_reason},
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[
                {"layer": "budget", "action": "refuse", "reason": budget_reason}
            ],
            prompt_messages=_prompt_msgs,
        )

    usage_totals = _usage_totals
    thinking_parts: list[str] = []

    async def _on_thinking(token: str) -> None:
        thinking_parts.append(token)
        # Bug-7376 / Bug-7545 — gate streaming thought tokens on
        # show_thought_process.  Persisted turns already strip the field
        # in _redact_trace, but the live SSE path was an unguarded
        # parallel channel.  Suppressing here prevents the tokens from
        # ever crossing the API boundary.
        if publisher is not None and getattr(cfg, "show_thought_process", True):
            await publisher.emit("thought.delta", text=token)

    raw = None
    last_exc: Exception | None = None
    for i, llm_config in enumerate(llm_configs):
        try:
            adapter = RetryingAdapter(build_adapter(llm_config))
        except ValueError as exc:
            last_exc = exc
            break
        try:
            # R5 (F6) — the planner emits exactly one JSON tool-call object.
            # Request native JSON-output mode (response_json) so providers that
            # support it (OpenAI-family json_object, Gemini application/json)
            # guarantee valid JSON, eliminating the markdown-fence / prose parse
            # failure that otherwise burns the single correction round. Anthropic
            # ignores the flag and relies on the JSON-in-text parser (documented
            # fallback).
            raw = await adapter.complete(
                bundle.system, bundle.user, on_thinking=_on_thinking,
                response_json=True,
                # R1 (F1) — mark the stable planner prefix cacheable. Lane B
                # kept per-turn content out of bundle.system and R1 moved the
                # daily CURRENT_DATE into bundle.user, so bundle.system is now
                # byte-stable across turns AND day boundaries — the big cache
                # win. The marker never changes the rendered prompt text.
                cache_system_prefix=True,
            )
            if i > 0:
                logger.warning(
                    "[AGENT] provider %s/%s failed, fell back to %s/%s",
                    llm_configs[0].provider, llm_configs[0].model_name,
                    llm_config.provider, llm_config.model_name,
                )
            break
        except Exception as exc:
            last_exc = exc
            if classify_provider_error(exc)[1] and i < len(llm_configs) - 1:
                logger.warning(
                    "[AGENT] provider %s failed (%s), falling back to %s",
                    llm_config.provider, exc, llm_configs[i + 1].provider,
                )
                thinking_parts.clear()
                continue
            break
        finally:
            _accumulate_usage(adapter, usage_totals)

    if raw is None:
        exc = last_exc or ValueError("No LLM provider available")
        logger.exception("Answer LLM call failed")
        detail = str(exc)
        # Bug-5957 — user-facing messages must NOT expose provider names,
        # model names, API key hints, timeout configs, or raw exception
        # strings.  Log the full detail server-side and return a safe,
        # generic message that guides the user without leaking internals.
        error_type, _ = classify_provider_error(exc)
        user_msg = public_error_message("llm_unavailable", error_type)
        logger.error(
            "[AGENT] LLM error detail (not sent to user): %s/%s — %s",
            llm_config.provider, llm_config.model_name, detail,
        )
        return TurnOutcome(
            answer_text=user_msg,
            status="error",
            plan={"tool": "refuse", "reason": "llm_unavailable", "detail": detail},
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[
                {"layer": "answer_llm", "action": "error", "reason": "llm_unavailable",
                 "error_type": error_type}
            ],
            prompt_messages=_prompt_msgs,
        )

    try:
        call = parse_tool_call(raw)
    except ToolCallParseError as exc:
        corrected = await _attempt_tool_call_correction(
            adapter, raw, str(exc), db, conversation, usage_totals,
        )
        if corrected is not None:
            try:
                call = parse_tool_call(corrected)
                raw = corrected
                logger.info("Tool-call correction succeeded on retry")
            except ToolCallParseError:
                logger.info("Tool-call correction also failed")
                corrected = None
        if corrected is None:
            detail, raw_excerpt = parse_error_diagnostic(exc, raw)
            return TurnOutcome(
                answer_text=(
                    "I could not produce a structured plan for that question. "
                    "Please rephrase, ideally naming a metric and a time window."
                ),
                status="refused",
                plan={
                    "tool": "refuse", "reason": "tool_call_parse_error", "detail": detail,
                    "raw": raw_excerpt,
                },
                semantic_query=None,
                routed_sql=None,
                route=None,
                rows_returned=0,
                guardrail_actions=[
                    {"layer": "answer_llm", "action": "refuse", "reason": "tool_call_parse_error"}
                ],
                prompt_messages=_prompt_msgs,
                llm_raw_response=raw,
            )

    if isinstance(call, QueryToolCall):
        if apply_pre_validation_repairs(call, bundle):
            await _emit(
                publisher,
                "plan.pre_validation_repaired",
                plan=_plan_dict(call),
            )

    _bind_registered_question_pattern(cfg, call)

    validation_issues = validate_tool_call_against_bundle(
        call, bundle, user_message,
    )
    if validation_issues:
        raw_plan = _plan_dict(call)
        raw_validation = validation_trace(validation_issues)
        await _emit(
            publisher,
            "plan.raw",
            plan=raw_plan,
            validation=raw_validation,
        )
        corrected = None
        if any(issue.repairable for issue in validation_issues):
            corrected = await _attempt_tool_call_correction(
                adapter,
                json.dumps(raw_plan, indent=2),
                validation_feedback_for_correction(validation_issues, bundle),
                db,
                conversation,
                usage_totals,
            )
        if corrected is not None:
            try:
                corrected_call = parse_tool_call(corrected)
                if not isinstance(corrected_call, type(call)):
                    raise ToolCallParseError(
                        "A model correction must keep the same tool.",
                        diagnostic="A model correction must keep the same tool",
                    )
                if isinstance(corrected_call, QueryToolCall):
                    apply_pre_validation_repairs(corrected_call, bundle)
                corrected_issues = validate_tool_call_against_bundle(
                    corrected_call, bundle, user_message,
                )
                if not corrected_issues:
                    call = corrected_call
                    _bind_registered_question_pattern(cfg, call)
                    raw = corrected
                    validation_issues = []
                    await _emit(
                        publisher,
                        "plan.repaired",
                        plan={} if isinstance(call, (ClarifyToolCall, RefuseToolCall)) else _plan_dict(call),
                        validation=validation_trace([]),
                    )
                else:
                    validation_issues = corrected_issues
                    await _emit(
                        publisher,
                        "plan.repair_failed",
                        plan=_plan_dict(corrected_call),
                        validation=validation_trace(corrected_issues),
                    )
            except ToolCallParseError as exc:
                repair_detail, _ = parse_error_diagnostic(exc, corrected)
                await _emit(
                    publisher,
                    "plan.repair_failed",
                    plan=raw_plan,
                    validation={
                        "status": "invalid",
                        "issues": raw_validation["issues"],
                        "repair_parse_error": repair_detail,
                    },
                )
        if validation_issues:
            msg = invalid_plan_message(validation_issues)
            await _emit(
                publisher,
                "turn.blocked",
                reason="tool_validation_failed",
                message=msg,
            )
            plan = _plan_dict(call)
            plan["validation"] = validation_trace(validation_issues)
            return TurnOutcome(
                answer_text=msg,
                status="refused",
                plan=plan,
                semantic_query=None,
                routed_sql=None,
                route=None,
                rows_returned=0,
                guardrail_actions=[
                    {
                        "layer": "tool",
                        "action": "refuse",
                        "reason": "tool_validation_failed",
                        "issues": [
                            issue.as_trace() for issue in validation_issues
                        ],
                    }
                ],
                prompt_messages=_prompt_msgs,
                llm_raw_response=raw,
                provider=llm_config.provider,
            )

    # A planner reply is itself the answer. Never stream it as a plan or
    # a deterministic block before output filtering and synchronous review.
    if isinstance(call, (ClarifyToolCall, RefuseToolCall)):
        actions = []
        if isinstance(call, ClarifyToolCall):
            reply_status, text = "clarify", call.question
        else:
            reply_status, text = "refused", call.message
            actions.append({"layer": "answer_llm", "action": "refuse", "reason": call.reason})
        output = apply_output_guardrails(cfg, text)
        plan = _plan_dict(call)
        if isinstance(call, ClarifyToolCall):
            plan["clarify"]["question"] = output.text
        else:
            plan["refuse"]["message"] = output.text
        return TurnOutcome(
            answer_text=output.text, status=reply_status, plan=plan,
            semantic_query=None, routed_sql=None, route=None, rows_returned=0,
            guardrail_actions=actions + output.actions, diagnostics={"planner_reply": True},
            prompt_messages=_prompt_msgs, llm_raw_response=raw, provider=llm_config.provider,
        )

    await _emit(publisher, "plan.tool", plan=_plan_dict(call))

    if isinstance(call, DescribeModelToolCall):
        refusal = await _allow_list_refusal_outcome(call, bundle, _prompt_msgs, raw)
        if refusal is not None:
            return refusal
        outcome = await _run_describe_model_branch(
            cfg, call, jwt_token, publisher,
            prompt_messages=_prompt_msgs, llm_raw_response=raw,
            model_persona_id=model_personas.get(str(call.model_id)),
            **({"model_personas": model_personas, "model_fact_groups": model_fact_groups} if model_fact_groups else {}),
            bundle=bundle,
            db=db,
        )
        outcome.provider = llm_config.provider
        return outcome

    if isinstance(call, EvaluateKpiToolCall):
        # F-023-07 — the read tools must honour the agent allow-list too.
        refusal = await _allow_list_refusal_outcome(call, bundle, _prompt_msgs, raw)
        if refusal is not None:
            return refusal
        outcome = await _run_evaluate_kpi_branch(
            cfg, call, jwt_token, publisher, usage_totals,
            prompt_messages=_prompt_msgs, llm_raw_response=raw,
            project_id=cfg.project_id,
            model_persona_id=model_personas.get(str(call.model_id)),
            **({"model_personas": model_personas, "model_fact_groups": model_fact_groups} if model_fact_groups else {}),
            db=db,
        )
        outcome.thought_summary = "".join(thinking_parts) or None
        # F-023-04 — stamp the answer-LLM provider so persist_turn can cost the turn.
        outcome.provider = outcome.provider or llm_config.provider
        return outcome

    if isinstance(call, PreviewNamedSetToolCall):
        # F-023-07 — the read tools must honour the agent allow-list too.
        refusal = await _allow_list_refusal_outcome(call, bundle, _prompt_msgs, raw)
        if refusal is not None:
            return refusal
        outcome = await _run_preview_named_set_branch(
            cfg, call, jwt_token, publisher, usage_totals,
            prompt_messages=_prompt_msgs, llm_raw_response=raw,
            project_id=cfg.project_id,
            model_persona_id=model_personas.get(str(call.model_id)),
            **({"model_personas": model_personas, "model_fact_groups": model_fact_groups} if model_fact_groups else {}),
            db=db,
        )
        outcome.thought_summary = "".join(thinking_parts) or None
        # F-023-04 — stamp the answer-LLM provider so persist_turn can cost the turn.
        outcome.provider = outcome.provider or llm_config.provider
        return outcome

    if isinstance(call, SuggestAggregateToolCall):
        refusal = await _allow_list_refusal_outcome(call, bundle, _prompt_msgs, raw)
        if refusal is not None:
            return refusal
        outcome = await _run_suggest_aggregate_branch(
            cfg, call, jwt_token, publisher, usage_totals,
            prompt_messages=_prompt_msgs, llm_raw_response=raw,
        )
        outcome.thought_summary = "".join(thinking_parts) or None
        # F-023-04 — stamp the answer-LLM provider so persist_turn can cost the turn.
        outcome.provider = outcome.provider or llm_config.provider
        return outcome

    # A presentation-only follow-up asks the earlier question again: its query
    # plan runs through the governed query below, under the caller's current
    # access, and is shown the way the user asked. No receipt is looked up
    # (Bug-11321: the receipt is an internal log).
    reuse: PresentationReuse | None = None
    if isinstance(call, PresentResultToolCall):
        bound_reuse = await bind_presentation_reuse(
            db,
            conversation_id=conversation.id,
            request=call,
            allowed_model_ids=bundle.allow_list_model_ids,
            exclude_turn_id=turn_id,
        )
        if not isinstance(bound_reuse, PresentationReuse):
            await _emit(
                publisher, "turn.blocked",
                reason=f"presentation_reuse_{bound_reuse.reason}",
                message=bound_reuse.message,
            )
            return TurnOutcome(
                answer_text=bound_reuse.message,
                status="refused",
                plan=limitation_plan(call, bound_reuse),
                semantic_query=None,
                routed_sql=None,
                route=None,
                rows_returned=0,
                guardrail_actions=[
                    {"layer": "presentation_reuse", "action": "refuse",
                     "reason": bound_reuse.reason}
                ],
                prompt_messages=_prompt_msgs,
                llm_raw_response=raw,
                provider=llm_config.provider,
            )
        reuse = bound_reuse
        call = reuse.call

    # query tool call
    assert isinstance(call, QueryToolCall)

    try:
        _model_uuid = UUID(call.model_id)
    except ValueError:
        return TurnOutcome(
            answer_text=(
                "I produced an invalid model reference. "
                "Please rephrase your question."
            ),
            status="refused",
            plan=_plan_dict(call),
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[
                {"layer": "tool", "action": "refuse", "reason": "invalid_model_id"}
            ],
            prompt_messages=_prompt_msgs,
            llm_raw_response=raw,
        )

    complexity_reason = check_query_complexity(cfg, call)
    if complexity_reason:
        msg = (
            "That query is too complex for this project's configuration. "
            "Try asking for fewer measures or dimensions at once."
        )
        await _emit(publisher, "turn.blocked", reason=complexity_reason, message=msg)
        return TurnOutcome(
            answer_text=msg,
            status="refused",
            plan=_plan_dict(call),
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[
                {"layer": "budget", "action": "refuse", "reason": complexity_reason}
            ],
            prompt_messages=_prompt_msgs,
            llm_raw_response=raw,
        )

    try:
        replanned = False
        calculation_notice = None
        # Figures of several lines by a field only some of them reach: one
        # corrected plan is asked for before the query is sent. The router
        # still answers whatever plan results.
        advice = unshared_field_feedback(call, getattr(next(
            (p for p in getattr(bundle, "model_profiles", None) or [] if str(p.id) == str(call.model_id)),
            None), "field_grouping", None))
        if advice:
            corrected = await _replan_after_router_refusal(
                adapter, call, None, bundle, user_message, cfg,
                db, conversation, usage_totals, publisher,
                advice=advice,
            )
            if corrected is not None:
                replanned = True
                call, raw = corrected
                _bind_registered_question_pattern(cfg, call)
        while True:
            try:
                execution = await execute_query(
                    db, call, jwt_token,
                    allowed_model_ids=bundle.allow_list_model_ids,
                    model_personas=getattr(bundle, "model_personas", {}),
                    **({"model_fact_groups": model_fact_groups} if model_fact_groups else {}),
                    # This path RENDERS a row-security denial (narrate.py branches on
                    # execution.row_security_denied and tells the user their access is
                    # restricted), so it opts out of the chokepoint's refusal. The
                    # compound and recipe paths deliberately do NOT opt out.
                    allow_row_security_denial=True,
                )
                break
            except RouterPlanRefusalError as declined:
                # The router said why it declined the plan. Give the planner
                # that reason for one corrected plan; a second refusal stands.
                # Measures that are not available by the asked dimensions are
                # final: the sentence is shown as it is, with no corrected plan.
                if replanned or declined.error_type == MEASURES_NOT_AVAILABLE:
                    raise
                if declined.error_type == "composed_query_unsupported" and call.projection_refs:
                    # A declined calculation: the one corrected plan asks for the
                    # figures it is made of, or the refusal stands.
                    corrected = _calculation_parts_plan(call, bundle, user_message, cfg)
                    if corrected is None:
                        raise
                    calculation_notice = notice_with_reason(declined.public_message)
                    await _emit(
                        publisher, "plan.repaired", plan=_plan_dict(corrected[0]),
                        validation={"status": "valid", "after": "router_declined_calculation",
                                    "error_type": declined.error_type},
                    )
                else:
                    corrected = await _replan_after_router_refusal(
                        adapter, call, declined, bundle, user_message, cfg,
                        db, conversation, usage_totals, publisher,
                    )
                if corrected is None:
                    raise
                replanned = True
                call, raw = corrected
                _bind_registered_question_pattern(cfg, call)
        await _emit(
            publisher,
            "query.rows",
            model_id=call.model_id,
            rows_returned=execution.rows_returned,
            route=execution.route_type,
        )
    except ModelNotAllowListedError as exc:
        return TurnOutcome(
            answer_text=(
                "I tried to query a model that is not allow-listed for this "
                "project. Please rephrase, or ask a modeller to allow-list "
                "the right model."
            ),
            status="refused",
            plan=_plan_dict(call),
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[
                {"layer": "tool", "action": "refuse",
                 "reason": "model_not_allow_listed", "detail": str(exc)}
            ],
            prompt_messages=_prompt_msgs,
            llm_raw_response=raw,
        )
    except RouterRefusalError as exc:
        return TurnOutcome(
            answer_text=str(exc) or "The query router refused that request.",
            status="refused",
            plan=_plan_dict(call),
            semantic_query=None, routed_sql=None, route=None, rows_returned=0,
            guardrail_actions=[
                {"layer": "owner", "action": "refuse", "reason": "owner_refused"}
            ],
            prompt_messages=_prompt_msgs,
            llm_raw_response=raw,
        )
    except RouterPlanRefusalError as exc:
        # The router's reason is written for the caller; it is the answer.
        return TurnOutcome(
            answer_text=exc.public_message,
            status="refused",
            plan=_plan_dict(call),
            semantic_query=None, routed_sql=None, route=None, rows_returned=0,
            guardrail_actions=[
                {"layer": "owner", "action": "refuse", "reason": "owner_declined_plan",
                 "error_type": exc.error_type, "detail": str(exc)}
            ],
            prompt_messages=_prompt_msgs,
            llm_raw_response=raw,
        )
    except SourceUnavailableError as exc:
        message, reason = _SOURCE_FAULT_ANSWERS.get(
            type(exc), _SOURCE_FAULT_ANSWERS[SourceUnavailableError])
        return TurnOutcome(
            answer_text=message,
            status="error",
            plan=_plan_dict(call),
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[
                {"layer": "exec", "action": "refuse", "reason": reason, "detail": str(exc)}
            ],
            prompt_messages=_prompt_msgs,
            llm_raw_response=raw,
        )
    except QueryExecutionError as exc:
        return TurnOutcome(
            answer_text=_humanize_query_error(str(exc)),
            status="refused",
            plan=_plan_dict(call),
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[
                {"layer": "exec", "action": "refuse", "reason": "query_rejected", "detail": str(exc)}
            ],
            prompt_messages=_prompt_msgs,
            llm_raw_response=raw,
        )

    plan = _plan_dict(call)

    # The disclosure owner decides from the router's bound IDs, including
    # aliases and calculated projections. A missing/invalid contract or tag
    # lookup failure cannot authorize a provider call with result values.
    try:
        ai_result_allowed = await result_values_may_reach_ai(
            db, execution.bound_source_columns,
        )
    except Exception:
        logger.exception("Could not prove result disclosure for agent query")
        ai_result_allowed = False

    measure_formats = {**computed_column_formats(call), **(execution.measure_formats or {})}
    needs_currency = "currency" in measure_formats.values()
    queried_model = await db.get(Model, _model_uuid) if ai_result_allowed or needs_currency else None
    currency_code = ""
    if queried_model and needs_currency:
        currency_code = await get_setting(
            "locale.currency", tenant_session=db,
            model_id=_model_uuid, project_id=queried_model.project_id,
        )

    result_meta = execution_result_meta(
        execution, limit_explicit=bool(getattr(call, "limit_explicit", False)),
    )
    result_meta["chart_color_palette"] = _chart_palette(cfg)
    if measure_formats:
        result_meta["annotation"] = measure_format_annotation(execution.columns, measure_formats)
    if currency_code:
        # These figures are shown with the model's currency, which the raw rows
        # do not carry; the answer review needs to know it.
        result_meta["currency_columns"] = {
            column: currency_code for column in execution.columns
            if measure_formats.get(column) == "currency"
        }
    field_roles = _field_roles_for_query_call(
        call,
        bundle,
        result_columns=execution.columns,
        result_rows=execution.rows,
        deployment_identity=execution.deployment_identity,
    ) if ai_result_allowed and execution.columns and execution.rows is not None else []
    client_rows = (execution.rows or []) if ai_result_allowed else execution.governed_rows
    # A row-security deny-all is told as a restriction; its rows (a COUNT of 0,
    # an empty grid) are never presented as data in any table, chart or sample.
    denied = bool(getattr(execution, "row_security_denied", False))
    result_sample = [] if denied else client_rows[:_RESULT_SAMPLE_CAP]
    roles = result_meta.get("column_roles", {})
    dimensions = [column for column in execution.columns if roles.get(column) == "dimension"]
    presentation_dimensions = set(dimensions)
    presentation_dimensions.update(role.name for role in field_roles if isinstance(role.role, AxisRole))
    result_members = execution.chart_members if ai_result_allowed else execution.governed_members
    chart_members = {
        column: entries for column, entries in result_members.items()
        if not ai_result_allowed or column in presentation_dimensions
    }
    chart_members.update(wire_column_members(
        (column for column in execution.columns
         if column in presentation_dimensions and column not in chart_members),
        client_rows,
        column_types=execution.column_types,
    ))
    if result_sample:
        # Client pop-outs can use the original result sample for any presentation.
        result_meta["sample_display_rows"] = governed_table_display_rows(
            execution.columns,
            restore_declared_decimals(
                execution.columns,
                [[row.get(column) for column in execution.columns] for row in result_sample],
                getattr(execution, "decimal_columns", None),
            ),
            measure_formats,
            currency_code,
        )
        if labels := member_label_overrides(result_sample, chart_members, for_table=True):
            result_meta["sample_member_labels"] = labels
        if dimensions and all(roles.get(column) in {"dimension", "measure"} for column in execution.columns):
            result_meta["sample_members"] = combined_members(dimensions, chart_members)[:len(result_sample)]

    # Bug-8181 (L3) — thread the route that served this answer and a
    # human-readable filter/grain summary of THIS call onto every citation, so
    # a citation chip is checkable (definition + route + exact slice), not
    # just a semantic label. See citations/builder.py for the field contract.
    # F-L3-R1-02 (round 2): where_refs/having/having_refs are threaded too —
    # a structured predicate (function-on-column, OR/NOT) is an equally
    # supported call shape as the flat `where` list, and omitting it here
    # made a genuinely filtered query render as "unfiltered" in the citation
    # dialog.
    citation_model_id = UUID(call.model_id)
    citations = await build_citations(
        cfg.project_id,
        citation_model_id,
        call.measures,
        call.dimensions,
        # Only a complete result can supply a headline value; result_meta
        # already classifies truncation and a ranking tie cap as partial. A
        # withheld answer names its measures (Bug-19617) and cites no value.
        execution.rows
        if ai_result_allowed and not execution.row_security_denied and result_meta["completeness"] == "complete"
        else [],
        output_measure_ids=execution.output_measure_ids,
        direct_measure_names={
            alias: name for alias, (kind, name) in query_output_fields(call, execution.columns).items()
            if kind == "measure"
        } if execution.output_measure_ids is None else None,
        jwt_token=jwt_token,
        scope_params=_model_scope_params(
            citation_model_id, model_personas.get(str(citation_model_id)), model_personas, model_fact_groups,
        ),
        route_type=execution.route_type or None,
        cache_status=execution.cache_status,
        cached_parts=execution.cached_parts,
        freshness=execution.freshness,
        narrowed_by_row_security=result_meta["narrowed_by_row_security"],
        persona_defaults_applied=execution.persona_defaults_applied,
        filter_grain=describe_filter_grain(
            call.where,
            call.dimensions,
            where_refs=call.where_refs,
            having=call.having,
            having_refs=call.having_refs,
        ),
    )

    if not ai_result_allowed:
        governed_rows = execution.governed_rows
        columns = execution.columns
        table_rows = restore_declared_decimals(
            columns, [[row.get(col) for col in columns] for row in governed_rows],
            getattr(execution, "decimal_columns", None),
        )
        # No narrator explains a withheld answer, so a deny-all is a fixed notice.
        notice = ROW_SECURITY_DENIED_MESSAGE if denied else SENSITIVE_RESULT_NOTICE
        withheld = TurnOutcome(
            # The fixed notice of a declined calculation is the product's own, so it is shown here too.
            answer_text=(f"{calculation_notice}\n\n{notice}"
                         if calculation_notice else notice),
            status="ok",
            plan=plan,
            semantic_query={
                "model_id": call.model_id, "executed_sql": execution.sql,
                "receipt_id": execution.receipt_id,
                "result_columns": list(execution.columns or []),
                "retained_rows_returned": execution.rows_returned,
                "router_rows_returned": execution.router_rows_returned,
            },
            routed_sql=execution.routed_sql,
            route=execution.route_type,
            rows_returned=execution.rows_returned,
            guardrail_actions=[{"layer": "ai_disclosure", "action": "skip_provider",
                                "reason": "tagged_or_unproven_result"}],
            diagnostics={
                "ai_disclosure": "result_values_withheld",
                "judge": "skipped (sensitive result)",
            },
            citations=citations,
            rendered_output=None if denied else render_visual_artifact(
                None, columns, table_rows, table_columns=columns, table_rows=table_rows,
                chart_members=chart_members, measure_formats=measure_formats, currency_code=currency_code,
            ) or None,
            result_sample=result_sample,
            result_row_count=execution.rows_returned,
            result_meta=result_meta,
            prompt_messages=_prompt_msgs,
            llm_raw_response=raw,
            usage_input_tokens=usage_totals["input"],
            usage_output_tokens=usage_totals["output"],
            provider=llm_config.provider,
        )
        if reuse is not None:
            stamp_presentation_reuse(withheld, reuse)
        return withheld

    execution.chart_members = chart_members
    currency_warnings = getattr(call, "currency_warnings", None) or []

    chart_type_selector = effective_chart_selector(cfg)
    if reuse is not None and reuse.request.presentation == TABLE:
        # Bug-10812: the user asked for the same result as a table.
        chart_type_selector = "none"
    rendered_output: str | None = None
    chart_type: str | None = None
    shape_trace: dict[str, Any] | None = None
    dump = False
    dump_cause: str | None = None
    presentation_plan = None
    fixtures_payload: dict[str, Any] | None = None
    fixed_presentation_payload: dict[str, Any] | None = None
    eligible_payload: list[dict[str, Any]] | None = None
    shape_limits = _shape_limits_from_config(cfg)
    registry = _registry_from_bundle(bundle) or load_shape_registry()
    dict_rows: list[dict[str, Any]] = []
    locked_presentation: str | None = None
    chosen_shape_id: str | None = None
    presentation_disclosures = list(execution.presentation_disclosures)

    if execution.columns and execution.rows is not None and not denied:
        prep = prepare_result_finishing(
            columns=execution.columns,
            rows=execution.rows,
            roles=field_roles,
            plan=call,
            truncated=bool(getattr(execution, "truncated", False)),
            rows_available=execution.rows_returned,
            rows_sent_to_narrator=min(_MAX_NARRATE_ROWS, len(execution.rows or [])),
            chart_setting=chart_type_selector,
            measure_formats=measure_formats,
            registry=registry,
            limits=shape_limits,
            ranking_boundary=getattr(execution, "ranking_boundary", None),
            chart_members=chart_members,
            decimal_columns=getattr(execution, "decimal_columns", None),
        )
        dict_rows = prep.dict_rows
        fixtures_payload = prep.fixtures_payload
        presentation_plan = prep.presentation_plan
        eligible_payload = prep.eligible_payload
        fixed_presentation_payload = prep.fixed_presentation_payload
        dump = prep.dump
        dump_cause = prep.dump_cause
        if (
            reuse is not None and presentation_plan is not None
            and presentation_plan.fixed_reason == CHARTS_OFF
            and reuse.request.presentation == TABLE
        ):
            presentation_plan.fixed_reason = "requested_table"
            if fixed_presentation_payload is not None:
                fixed_presentation_payload["reason"] = "requested_table"

    output_fmt = getattr(cfg, "agent_output_format", None) or "plain"
    prior_qs = getattr(bundle, "prior_questions", [])
    narr_publisher = _narration_publisher(cfg, publisher)
    grouped_ranges = grouped_temporal_filter_ranges(field_roles, dict_rows, call)
    narrate_kwargs = dict(
        max_rows=_MAX_NARRATE_ROWS,
        measure_formats=measure_formats,
        currency_code=currency_code,
        output_format=output_fmt,
        prior_questions=prior_qs,
        shape_trace={"narration_facts": {"date_range": grouped_ranges}} if grouped_ranges else None,
        ambiguity=getattr(call, "ambiguity", None),
        currency_warnings=currency_warnings,
        period=getattr(call, "period", None),
        question_template=_registered_question_patterns(cfg).get(_question_pattern_id(call) or ""),
        on_thinking=_on_thinking,
        fixtures=fixtures_payload,
        eligible_shapes=None if dump or fixed_presentation_payload else eligible_payload,
        fixed_presentation=fixed_presentation_payload,
        dump=dump,
        # Bug-10646: only declared time fields feed the narration date range.
        temporal_columns={
            r.name for r in field_roles if getattr(r, "role", None) == AxisRole.TEMPORAL
        },
        computed_columns=computed_columns_of(call),
    )
    # Bug-10718: the narrator reads the date of the model that answered.
    narration_system = model_narration_system(bundle, call.model_id)
    if calculation_notice:
        narration_system += calculation_fallback_instruction(calculation_notice)
    _, turn_reference = model_reference(bundle, call.model_id)
    try:
        if narr_publisher is not None:
            narration = await narrate_answer_stream(
                adapter, narration_system, user_message, execution,
                narr_publisher, **narrate_kwargs,
            )
        else:
            narration = await narrate_answer(
                adapter, narration_system, user_message, execution,
                **narrate_kwargs,
            )
    except IncompleteResponse:
        narration = None
    except Exception:
        logger.exception(
            "Narration LLM call failed (route=%s, rows=%d)",
            execution.route_type, execution.rows_returned,
        )
        narration = (
            "The query executed successfully but the result could not be summarised. "
            "Please try again."
        )
    finally:
        _accumulate_usage(adapter, usage_totals)

    if narration is None:
        return TurnOutcome(
            answer_text=public_error_message("llm_unavailable", "incomplete"),
            status="error", plan={"tool": "refuse", "reason": "incomplete"},
            semantic_query=None, routed_sql=None, route=None, rows_returned=0,
            guardrail_actions=[{"layer": "narrator", "action": "error", "reason": "llm_unavailable",
                                "error_type": "incomplete"}],
            usage_input_tokens=usage_totals["input"], usage_output_tokens=usage_totals["output"],
            prompt_messages=_prompt_msgs, provider=llm_config.provider,
        )
    split = split_narration(narration)
    if split.control is not None and split.control.action == REFUSE:
        refusal = render_refusal("prompt_injection")
        await _emit(
            publisher, "turn.blocked", reason=refusal.reason, message=refusal.message
        )
        return TurnOutcome(
            answer_text=refusal.message,
            status="refused",
            plan={"tool": "refuse", "reason": "prompt_injection", "source_tool": plan},
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[
                {"layer": "narrator", "action": "refuse", "reason": "prompt_injection"}
            ],
            thought_summary="".join(thinking_parts) or None,
            usage_input_tokens=usage_totals["input"],
            usage_output_tokens=usage_totals["output"],
            prompt_messages=_prompt_msgs,
            llm_raw_response=raw,
            provider=llm_config.provider,
        )

    answer_text = split.answer_text if split.control is not None else split.raw
    if dump:
        chart_type = None
        shape_trace = {
            "presentation_fallback": NARRATION_DUMP,
            "dump_cause": dump_cause,
            "fixtures": fixtures_payload,
        }
    elif execution.columns and execution.rows is not None and presentation_plan is not None:
        chosen_shape_id, locked_presentation = resolve_choice(
            split.control, presentation_plan,
        )
        if locked_presentation == NONE:
            chart_type = None
            rendered_output = None
            shape_trace = {
                "presentation_reason": EMPTY_RESULT,
                "chart_type": None,
                "fixtures": fixtures_payload,
            }
        else:
            entry = next((item for item in registry if item.id == chosen_shape_id), None)
            if entry is None:
                dump = True
                shape_trace = {
                    "presentation_fallback": NARRATION_DUMP,
                    "dump_cause": "unknown_shape",
                    "fixtures": fixtures_payload,
                }
            else:
                contract = contract_for_presentation(
                    entry, field_roles, locked_presentation, shape_limits,
                )
                shaped = normalize_result_shape(
                    execution.columns,
                    execution.rows,
                    field_roles,
                    contract,
                    shape_limits,
                    filter_where=call.where,
                    truncated=execution.truncated,
                    rows_available=execution.rows_returned,
                    plan=call,
                    locked_presentation=locked_presentation,
                    ranking_boundary=getattr(execution, "ranking_boundary", None),
                    chart_members=chart_members,
                    decimal_columns=getattr(execution, "decimal_columns", None),
                )
                for note in shaped.presentation_disclosures:
                    if note not in presentation_disclosures:
                        presentation_disclosures.append(note)
                shape_trace = shaped.as_trace()
                shape_trace["fixtures"] = fixtures_payload
                if presentation_plan.fixed_reason:
                    shape_trace["presentation_reason"] = presentation_plan.fixed_reason
                chart_type = None if locked_presentation in {TABLE, NONE} else shaped.chart_type
                fallback_table_required = _fallback_table_required(shaped) or locked_presentation == TABLE
                include_table = fallback_table_required or getattr(cfg, "include_data_table", True)
                if _chart_renderer(cfg) == "html":
                    result_meta["table"] = (
                        governed_table(
                            shaped.columns,
                            restore_declared_decimals(shaped.columns, shaped.rows, getattr(execution, "decimal_columns", None)),
                            measure_formats, currency_code,
                            chart_members=shaped.chart_members,
                        )
                        if include_table else None
                    )
                if chart_type or include_table:
                    rendered_output = _render_shaped_output(
                        cfg,
                        chart_type,
                        shaped.columns,
                        shaped.rows,
                        binding=shaped.contract.renderer_binding,
                        include_table=True if fallback_table_required else None,
                        measure_formats=measure_formats,
                        currency_code=currency_code,
                        chart_members=shaped.chart_members,
                        decimal_columns=getattr(execution, "decimal_columns", None),
                    )

    if dump and execution.columns and dict_rows:
        dump_rows = restore_declared_decimals(
            execution.columns, [[row.get(col) for col in execution.columns] for row in dict_rows],
            getattr(execution, "decimal_columns", None),
        )
        rendered_output = render_table(
            execution.columns, dump_rows, measure_formats=measure_formats, currency_code=currency_code,
            chart_members=chart_members,
        )
        result_meta["table"] = governed_table(
            execution.columns, dump_rows, measure_formats, currency_code, chart_members=chart_members,
        )

    output = apply_output_guardrails(cfg, answer_text)
    narration = with_calculation_notice(output.text, calculation_notice)

    outcome = TurnOutcome(
        answer_text=narration,
        status="ok",
        plan=plan,
        answer_output_format=output_fmt,
        semantic_query={
            "model_id": call.model_id,
            "measures": call.measures,
            "dimensions": call.dimensions,
            "where": call.where,
            "having": call.having,
            "sort": call.sort,
            "limit": execution.applied_limit,
            "limit_explicit": bool(getattr(call, "limit_explicit", False)),
            # Excel's ordinary execute endpoint cannot reconstruct projections
            # or expression grain from flat measure/dimension names. Preserve
            # an explicit refusal before serialization loses that information.
            "replayable": not _has_calculated_output(call),
            "replay_unavailable_reason": (
                "calculated_output_or_derived_grain"
                if _has_calculated_output(call) else None
            ),
            "where_refs": [r.raw for r in call.where_refs] if getattr(call, "where_refs", None) else None,
            "having_refs": [r.raw for r in call.having_refs] if getattr(call, "having_refs", None) else None,
            "truncated": execution.truncated,
            "executed_sql": execution.sql,
            # Bug-10812: owner-side identity of this result and its column
            # order (JSONB does not keep row-key order) so a presentation-only
            # follow-up can re-present exactly this result.
            "receipt_id": execution.receipt_id,
            "result_columns": list(execution.columns or []),
            "retained_rows_returned": execution.rows_returned,
            "router_rows_returned": execution.router_rows_returned,
            "shape": shape_trace,
            # Bug-10453: the executed physical lineage, so later prompts can
            # re-check this answer's values against the tags live at that time.
            "bound_source_columns": execution.bound_source_columns,
            # Bug-10718: the instant and model-local date the plan's relative
            # dates were counted from.
            "reference": {
                "instant": reference_instant.isoformat(),
                "timezone": turn_reference[0],
                "date": turn_reference[1].isoformat(),
            } if turn_reference is not None else None,
        },
        routed_sql=execution.routed_sql,
        route=execution.route_type,
        rows_returned=execution.rows_returned,
        guardrail_actions=output.actions,
        diagnostics={"presentation_labels": presentation_disclosures} if presentation_disclosures else None,
        citations=citations,
        thought_summary="".join(thinking_parts) or None,
        usage_input_tokens=usage_totals["input"],
        usage_output_tokens=usage_totals["output"],
        prompt_messages=_prompt_msgs,
        llm_raw_response=raw,
        rendered_output=rendered_output,
        chart_type=chart_type,
        result_sample=result_sample,
        result_row_count=execution.rows_returned,
        result_meta=result_meta,
        measure_formats=measure_formats,
        currency_code=currency_code,
        calculation_notice=calculation_notice,
        provider=llm_config.provider,
    )
    if reuse is not None:
        stamp_presentation_reuse(outcome, reuse)
    return outcome




def _persisted_result_row_count(outcome: TurnOutcome) -> int | None:
    """Keep an authoritative zero; only None means the count is unavailable."""
    return outcome.result_row_count if outcome.result_row_count is not None else outcome.rows_returned


async def persist_turn(
    db: AsyncSession,
    conversation: AgentConversation,
    turn_index: int,
    user_message: str,
    outcome: TurnOutcome,
    started_monotonic: float,
    cfg: ProjectAgentConfig | None = None,
    llm_provider: str = "",
    budget_reservation_id: UUID | None = None,
) -> AgentTurn:
    latency_ms = int((time.monotonic() - started_monotonic) * 1000)

    # Take the conversation lock only after generation. The route commits
    # both rows together before any synchronous judge call.
    await lock_conversation(db, conversation.id)

    # The reserved turn is written only while this process is one of its
    # owners; ``TurnClosed`` when restart recovery has closed it meanwhile.
    existing = await lock_for_write(
        db,
        AgentTurn.conversation_id == conversation.id,
        AgentTurn.turn_index == turn_index,
    )
    conversation.last_active_at = func.clock_timestamp()

    if existing is not None:
        if existing.status == "cancelled":
            raise TurnClosed(f"turn {existing.id} was stopped")
        existing.user_message = user_message
        existing.answer_text = outcome.answer_text
        existing.llm_plan = outcome.plan
        existing.thought_summary = outcome.thought_summary
        existing.semantic_query = outcome.semantic_query
        existing.routed_sql = outcome.routed_sql
        existing.route = outcome.route
        existing.query_result_rows = _persisted_result_row_count(outcome)
        existing.query_result_sample = outcome.result_sample or None
        existing.result_meta = outcome.result_meta
        existing.citations = outcome.citations
        existing.guardrail_actions = outcome.guardrail_actions
        existing.status = outcome.status
        existing.latency_ms = latency_ms
        existing.usage_input_tokens = outcome.usage_input_tokens
        existing.usage_output_tokens = outcome.usage_output_tokens
        existing.prompt_messages = outcome.prompt_messages
        existing.llm_raw_response = outcome.llm_raw_response
        existing.rendered_output = outcome.rendered_output
        existing.chart_type = outcome.chart_type
        existing.answer_output_format = outcome.answer_output_format
        existing.calculation_steps = outcome.calculation_steps
        existing.recipe_id = outcome.recipe_id
        existing.recipe_steps_executed = outcome.recipe_steps_executed
        turn = existing
    else:
        turn = AgentTurn(
            conversation_id=conversation.id,
            turn_index=turn_index,
            user_message=user_message,
            answer_text=outcome.answer_text,
            llm_plan=outcome.plan,
            thought_summary=outcome.thought_summary,
            semantic_query=outcome.semantic_query,
            routed_sql=outcome.routed_sql,
            route=outcome.route,
            query_result_rows=_persisted_result_row_count(outcome),
            query_result_sample=outcome.result_sample or None,
            result_meta=outcome.result_meta,
            citations=outcome.citations,
            guardrail_actions=outcome.guardrail_actions,
            status=outcome.status,
            latency_ms=latency_ms,
            usage_input_tokens=outcome.usage_input_tokens,
            usage_output_tokens=outcome.usage_output_tokens,
            prompt_messages=outcome.prompt_messages,
            llm_raw_response=outcome.llm_raw_response,
            rendered_output=outcome.rendered_output,
            chart_type=outcome.chart_type,
            answer_output_format=outcome.answer_output_format,
            calculation_steps=outcome.calculation_steps,
            recipe_id=outcome.recipe_id,
            recipe_steps_executed=outcome.recipe_steps_executed,
        )
        db.add(turn)
    if cfg is not None and (outcome.usage_input_tokens > 0 or outcome.usage_output_tokens > 0):
        # Bug-5283 — post-turn budget enforcement. Check BEFORE writing the
        # ledger row to avoid double-counting via SQLAlchemy auto-flush
        # (review R1 5283-F1). The pre-turn check gates new turns; the
        # post-turn check detects when one expensive request pushes spend
        # past the budget within a single turn.
        # Bug-7777 — exclude this turn's pessimistic reservation row. On the
        # happy path the callers reconciled it away before persist_turn, so
        # this is a no-op; when reconcile failed (swallowed warning) it stops
        # the stale reservation from being counted on top of real spend.
        budget_breach = await check_budget_post_turn(
            db, cfg,
            turn_input_tokens=outcome.usage_input_tokens,
            turn_output_tokens=outcome.usage_output_tokens,
            provider=llm_provider,
            exclude_reservation_id=budget_reservation_id,
            turn_cost_usd=outcome.usage_cost_usd,
        )
        await record_turn_cost(
            db=db,
            project_id=cfg.project_id,
            turn_id=turn.id,
            llm_config_id=cfg.answer_llm_config_id,
            provider=llm_provider,
            input_tokens=outcome.usage_input_tokens,
            output_tokens=outcome.usage_output_tokens,
            cost_usd=outcome.usage_cost_usd,
            shares=outcome.usage_shares,
        )
        if budget_breach:
            actions = list(turn.guardrail_actions or [])
            actions.append({
                "layer": "budget",
                "action": "warning",
                "reason": budget_breach,
                "detail": "budget exceeded after this turn completed",
            })
            turn.guardrail_actions = actions
    stamp_judge_skipped_if_off(cfg, outcome)
    if getattr(outcome, "diagnostics", None):
        plan = dict(turn.llm_plan or {})
        merged = dict(plan.get("diagnostics") or {})
        merged.update(outcome.diagnostics)
        plan["diagnostics"] = merged
        turn.llm_plan = plan
    return turn


async def _special_result_may_reach_ai(
    db: AsyncSession | None, model_id: str, payload: dict[str, Any],
) -> bool:
    """Use the same owner verdict as query results; absent lineage withholds AI."""
    if db is None:
        return False
    try:
        return await result_values_may_reach_ai(
            db, payload.get("bound_source_columns"),
        )
    except Exception:
        logger.exception("Could not prove special result disclosure for agent")
        return False


async def _run_evaluate_kpi_branch(
    cfg: ProjectAgentConfig,
    call: EvaluateKpiToolCall,
    jwt_token: str,
    publisher: EventPublisher | None,
    usage_totals: dict[str, float] | None = None,
    prompt_messages: dict[str, Any] | None = None,
    llm_raw_response: str | None = None,
    project_id: UUID | None = None,
    model_persona_id: str | None = None,
    db: AsyncSession | None = None,
    model_personas: dict[str, str] | None = None,
    model_fact_groups: dict[str, str] | None = None,
) -> TurnOutcome:
    # Bug-10107 exemption: specialised KPI value/goal/status surface — not C2–C12.
    if usage_totals is None:
        usage_totals = {"input": 0, "output": 0, "cost": 0.0}
    plan = _plan_dict(call)
    settings = get_settings()
    # F-023-09 — thread the real project id; model-service validates the
    # path segment as a UUID, so the old literal `_` always 422'd.
    project_seg = str(project_id) if project_id is not None else str(cfg.project_id)
    # Bug-9881: the agent quotes a SERVED number, so KPI evaluation is pinned
    # to the deployed snapshot — never a modeller's unsaved draft definition.
    # Same authority as the named-set preview below (F-013-01).
    url = (
        f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_seg}/models/"
        f"{call.model_id}/kpis/{call.kpi_id}/evaluate"
        f"?deployed_only=true"
    )
    # internal_request_headers: agent -> model-service metadata reads are
    # internal pipeline traffic — exempt from the per-tenant rate limiter.
    headers = (
        {"Authorization": f"Bearer {jwt_token}", **internal_request_headers()}
        if jwt_token
        else dict(internal_request_headers())
    )
    try:
        async with httpx.AsyncClient(timeout=source_query_wait_seconds(hops=2)) as client:
            resp = await client.post(url, headers=headers, **(
                {"params": _model_scope_params(call.model_id, model_persona_id, model_personas, model_fact_groups)}
                if model_fact_groups else ({"params": {"persona_id": model_persona_id, "deployed_only": "true"}} if model_persona_id else {})
            ))
    except httpx.HTTPError as exc:
        # Bug-5957 — do not expose raw httpx exception to the user.
        reason = "router_wait_timeout" if isinstance(exc, httpx.ReadTimeout) else "kpi_unavailable"
        logger.warning("KPI evaluation HTTP error (%s): %s", reason, exc)
        return TurnOutcome(
            answer_text=public_error_message(reason),
            status="error",
            plan=plan,
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[{"layer": "owner", "action": "error", "reason": reason}],
            prompt_messages=prompt_messages,
            llm_raw_response=llm_raw_response,
            usage_input_tokens=usage_totals["input"],
            usage_output_tokens=usage_totals["output"],
        )

    # Bug-10497: an unreadable success body is an error turn, not a crash.
    data = _json_object(resp) if resp.status_code < 400 else None
    if data is None or data.get("evaluation_failed") is True:
        refused = resp.status_code in (403, 404) or (bool(model_fact_groups) and resp.status_code in (400, 409, 422))
        reason = (
            "router_query_timeout" if data and reports_query_timeout(data.get("evaluation_failure_reason"))
            else "kpi_evaluation_failed"
        )
        logger.warning(
            "KPI evaluation failed (HTTP %d): %s",
            resp.status_code, resp.text[:500] if data is None else "owner reported a calculation failure",
        )
        return TurnOutcome(
            answer_text=(
                _owner_refusal_message(resp, "The KPI is not available for this persona.")
                if refused else
                public_error_message(reason)
            ),
            status="refused" if refused else "error",
            plan=plan,
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[{"layer": "owner", "action": "refuse", "reason": "owner_refused"}] if refused else [
                {"layer": "owner", "action": "error", "reason": reason}
            ],
            prompt_messages=prompt_messages,
            llm_raw_response=llm_raw_response,
            usage_input_tokens=usage_totals["input"],
            usage_output_tokens=usage_totals["output"],
        )

    disclosure_allowed = await _special_result_may_reach_ai(db, call.model_id, data)
    parts: list[str] = []
    if data.get("formatted_value") is not None:
        parts.append(f"Value: {data['formatted_value']}")
    if data.get("formatted_goal") is not None:
        parts.append(f"Goal: {data['formatted_goal']}")
    if data.get("status_label"):
        parts.append(f"Status: {data['status_label']}")
    if data.get("trend_label"):
        parts.append(f"Trend: {data['trend_label']}")

    narration = " | ".join(parts) if parts else "KPI evaluation returned no data."
    if not disclosure_allowed:
        narration += "\n\n" + SENSITIVE_RESULT_NOTICE
    output = apply_output_guardrails(cfg, narration)
    narration = output.text
    await _emit(_narration_publisher(cfg, publisher), "narration.delta", text=narration)

    return TurnOutcome(
        answer_text=narration,
        status="ok",
        plan=plan,
        semantic_query={"tool": "evaluate_kpi", "model_id": call.model_id, "kpi_id": call.kpi_id,
                        "bound_source_columns": data.get("bound_source_columns"),
                        **({"result": data} if disclosure_allowed else {})},
        routed_sql=None,
        route=None,
        rows_returned=1,
        guardrail_actions=output.actions + ([{"layer": "ai_disclosure", "action": "skip_provider",
                                             "reason": "tagged_or_unproven_result"}] if not disclosure_allowed else []),
        diagnostics={"ai_disclosure": "result_values_withheld", "judge": "skipped (sensitive result)"} if not disclosure_allowed else None,
        prompt_messages=prompt_messages,
        llm_raw_response=llm_raw_response,
        usage_input_tokens=usage_totals["input"],
        usage_output_tokens=usage_totals["output"],
        result_sample=[{
            "value": data.get("formatted_value"),
            "goal": data.get("formatted_goal"),
            "status": data.get("status_label"),
            "trend": data.get("trend_label"),
        }],
        result_row_count=1,
    )


async def _run_preview_named_set_branch(
    cfg: ProjectAgentConfig,
    call: PreviewNamedSetToolCall,
    jwt_token: str,
    publisher: EventPublisher | None,
    usage_totals: dict[str, float] | None = None,
    prompt_messages: dict[str, Any] | None = None,
    llm_raw_response: str | None = None,
    project_id: UUID | None = None,
    model_persona_id: str | None = None,
    db: AsyncSession | None = None,
    model_personas: dict[str, str] | None = None,
    model_fact_groups: dict[str, str] | None = None,
) -> TurnOutcome:
    # Bug-10107 exemption: specialised named-set list/table preview — not C2–C12.
    if usage_totals is None:
        usage_totals = {"input": 0, "output": 0, "cost": 0.0}
    plan = _plan_dict(call)
    settings = get_settings()
    # F-023-09 — thread the real project id; the literal `_` segment failed
    # model-service UUID path validation (HTTP 422) before any handler ran.
    project_seg = str(project_id) if project_id is not None else str(cfg.project_id)
    # Bug-8712: the conversational agent is a CONSUMPTION surface, so it previews
    # the DEPLOYED definition. Without the flag a modeller's unsaved expression
    # edit changed the members the agent quoted back to every user, with no
    # Deploy — the same leak as TESSALLITE.LISTBYID, on a different transport.
    # Root contract: the deployed snapshot is the contract, the live state is
    # editor-only (F-013-01).
    url = (
        f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_seg}/models/"
        f"{call.model_id}/named-sets/{call.named_set_id}/preview"
    )
    # internal_request_headers: agent -> model-service metadata reads are
    # internal pipeline traffic — exempt from the per-tenant rate limiter.
    headers = (
        {"Authorization": f"Bearer {jwt_token}", **internal_request_headers()}
        if jwt_token
        else dict(internal_request_headers())
    )
    params = _model_scope_params(call.model_id, model_persona_id, model_personas, model_fact_groups)
    params.append(("client_kind", "agent"))
    try:
        async with httpx.AsyncClient(timeout=source_query_wait_seconds(hops=2)) as client:
            resp = await client.post(url, headers=headers, params=params)
    except httpx.HTTPError as exc:
        # Bug-5957 — do not expose raw httpx exception to the user.
        reason = "router_wait_timeout" if isinstance(exc, httpx.ReadTimeout) else "named_set_unavailable"
        logger.warning("Named set preview HTTP error (%s): %s", reason, exc)
        return TurnOutcome(
            answer_text=public_error_message(reason),
            status="error",
            plan=plan,
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[{"layer": "owner", "action": "error", "reason": reason}],
            prompt_messages=prompt_messages,
            llm_raw_response=llm_raw_response,
            usage_input_tokens=usage_totals["input"],
            usage_output_tokens=usage_totals["output"],
        )

    # Bug-10497: an unreadable success body is an error turn, not a crash.
    data = _json_object(resp) if resp.status_code < 400 else None
    timed_out = data is not None and any(map(reports_query_timeout, data.get("warnings") or []))
    if data is None or timed_out:
        reason = "router_query_timeout" if timed_out else "named_set_preview_failed"
        refused = resp.status_code in (403, 404) or (bool(model_fact_groups) and resp.status_code in (400, 409, 422))
        logger.warning(
            "Named set preview failed (HTTP %d, %s): %s",
            resp.status_code, reason, resp.text[:500],
        )
        return TurnOutcome(
            answer_text=(
                _owner_refusal_message(resp, "The named set is not available for this persona.")
                if refused else
                public_error_message(reason)
            ),
            status="refused" if refused else "error",
            plan=plan,
            semantic_query=None,
            routed_sql=None,
            route=None,
            rows_returned=0,
            guardrail_actions=[{"layer": "owner", "action": "refuse", "reason": "owner_refused"}] if refused else [
                {"layer": "owner", "action": "error", "reason": reason}
            ],
            prompt_messages=prompt_messages,
            llm_raw_response=llm_raw_response,
            usage_input_tokens=usage_totals["input"],
            usage_output_tokens=usage_totals["output"],
        )

    disclosure_allowed = await _special_result_may_reach_ai(db, call.model_id, data)
    items = data.get("items", [])
    total = data.get("total_count", len(items))
    truncated = data.get("truncated", False)

    if not items:
        narration = "The named set is empty or could not be resolved."
    else:
        captions = [item.get("caption", str(item)) for item in items[:20]]
        narration = f"Named set contains {total} member{'s' if total != 1 else ''}"
        if truncated:
            narration += f" (showing first {len(captions)})"
        narration += ": " + ", ".join(captions)

    if not disclosure_allowed:
        narration += "\n\n" + SENSITIVE_RESULT_NOTICE
    output = apply_output_guardrails(cfg, narration)
    narration = output.text
    await _emit(_narration_publisher(cfg, publisher), "narration.delta", text=narration)

    return TurnOutcome(
        answer_text=narration,
        status="ok",
        plan=plan,
        semantic_query={"tool": "preview_named_set", "model_id": call.model_id, "named_set_id": call.named_set_id, "total_count": total,
                        "bound_source_columns": data.get("bound_source_columns")},
        routed_sql=None,
        route=None,
        rows_returned=total,
        guardrail_actions=output.actions + ([{"layer": "ai_disclosure", "action": "skip_provider",
                                             "reason": "tagged_or_unproven_result"}] if not disclosure_allowed else []),
        diagnostics={"ai_disclosure": "result_values_withheld", "judge": "skipped (sensitive result)"} if not disclosure_allowed else None,
        prompt_messages=prompt_messages,
        llm_raw_response=llm_raw_response,
        usage_input_tokens=usage_totals["input"],
        usage_output_tokens=usage_totals["output"],
        result_sample=[
            {"caption": item.get("caption", str(item))}
            for item in items[:_RESULT_SAMPLE_CAP]
        ],
        result_row_count=total,
    )


async def _run_suggest_aggregate_branch(
    cfg: ProjectAgentConfig,
    call: SuggestAggregateToolCall,
    jwt_token: str,
    publisher: EventPublisher | None,
    usage_totals: dict[str, float],
    *,
    prompt_messages: list | None = None,
    llm_raw_response: str | None = None,
) -> TurnOutcome:
    """Send demand to the optimizer; only its normal sweep may build later."""
    optimizer_url = f"{get_settings().OPTIMIZER_URL}/api/v1/optimize/suggest"
    plan = {
        "tool": "suggest_aggregate",
        "model_id": call.model_id,
        "measures": call.measures,
        "dimensions": call.dimensions,
        "description": call.description,
    }
    await _emit(publisher, "turn.plan", plan=plan)
    turn_status = "ok"
    fault_actions = []
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                optimizer_url,
                json={
                    "model_id": call.model_id,
                    "requested_grain": call.dimensions,
                    "requested_measures": call.measures,
                },
                headers={"Authorization": f"Bearer {jwt_token}"},
            )
        # Bug-10498: the user reads names, not the model's internal id; the
        # body is parsed once and may be unreadable.
        details = (
            "Request submitted to the optimizer for evaluation. "
            f"Measures: {', '.join(call.measures)}; "
            f"grain: {', '.join(call.dimensions)}. "
        )
        body = _json_object(resp) or {}
        if resp.status_code == 200 and body.get("status") == "recorded":
            weight = body.get("weight")
            narration = details + f"Weight: {weight}. Optimizer validation: accepted."
        elif resp.status_code == 422:
            turn_status = "refused"
            detail = body.get("detail")
            reason = detail if isinstance(detail, str) and detail else "The request was rejected."
            narration = details + f"Weight: not applied. Optimizer validation: rejected. {reason}"
        else:
            logger.warning("suggest_aggregate failed (HTTP %d)", resp.status_code)
            turn_status = "error" if resp.status_code >= 500 else "refused"
            narration = "The aggregate suggestion could not be recorded at this time."
    except (httpx.InvalidURL, httpx.UnsupportedProtocol):
        # Bug-7352: a misconfigured optimizer address is not an outage, and
        # retrying will not fix it; say so and log it as a configuration fault.
        logger.error("suggest_aggregate: optimizer address is misconfigured (OPTIMIZER_URL)")
        turn_status = "error"
        narration = _OPTIMIZER_CONFIGURATION_MESSAGE
        fault_actions.append({
            "layer": "exec", "action": "refuse", "reason": "optimizer_configuration",
        })
    except Exception:
        logger.exception("suggest_aggregate branch failed")
        turn_status = "error"
        narration = "The aggregate suggestion service is temporarily unavailable."

    output = apply_output_guardrails(cfg, narration)
    narration = output.text
    await _emit(_narration_publisher(cfg, publisher), "narration.delta", text=narration)
    return TurnOutcome(
        answer_text=narration,
        status=turn_status,
        plan=plan,
        semantic_query=plan,
        routed_sql=None,
        route=None,
        rows_returned=0,
        guardrail_actions=[*fault_actions, *output.actions],
        prompt_messages=prompt_messages,
        llm_raw_response=llm_raw_response,
        usage_input_tokens=usage_totals["input"],
        usage_output_tokens=usage_totals["output"],
    )
