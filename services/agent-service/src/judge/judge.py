"""Judge LLM call — evaluates agent answers against a rubric.

The judge runs after the answer is produced. It receives the planner's
full payload (system prompt + conversation history + question) and the
narration output (plan, data, answer). It returns:
  {"verdict": "pass|warn|fail", "reasoning": "...", "metrics": {...}}

If the judge LLM call fails or returns malformed JSON, its verdict is `unknown`.
The configured delivery mode decides whether the answer is withheld.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlglot import exp

from shared.config.bootstrap import system_snapshot_get
from src.prompt.data import data_block
from shared.db.models import AgentJudgeRubric, ProjectAgentConfig
from shared.llm.adapter import build_adapter, RetryingAdapter
from shared.llm.config_resolution import resolve_agent_llm_config
from shared.type_family import parse_scalar_type
from src.guardrails.llm_pricing import UsageShare, take_call_usage
from src.prompt.injection_directions import load_injection_directions

from src.prompt.content import prompt_text

logger = logging.getLogger(__name__)

_PROMPT = json.loads(prompt_text("judge.json"))


# R2 (F2) — distillation is a STRIP-list, not a keep-list (review R1 finding 1).
# Only the headings below — non-evidential planner instructions the judge never
# scores against (task examples, trust-hierarchy meta-rules, output schemas) —
# are removed from the judge's evidence pack. EVERYTHING ELSE IS KEPT, so a
# renamed or newly added planner section degrades to extra distractor tokens,
# never to lost evidence (fail-safe in the correctness direction). The
# evidential set below documents the sections we expect to keep; a
# producer-derived parity test asserts the assembler's headings are exactly the
# union of the two sets, so any assembler heading change breaks a test instead
# of silently changing what the judge sees.
_JUDGE_NON_EVIDENTIAL_HEADINGS: frozenset[str] = frozenset(
    {
        "## TASK",
        "## RUNTIME INPUT ROBUSTNESS",
        "## OUTPUT FORMAT",
    }
)

_JUDGE_EVIDENTIAL_HEADINGS: frozenset[str] = frozenset(
    {
        "## PROJECT CONTEXT",
        "## AVAILABLE MODELS",
        "## SELECTABLE MODEL CATALOGUE",
        "## GROUNDING",
        "## QUERY SHAPES",
    }
)


def build_judge_evidence(
    system_prompt: str,
    system_sections: list[tuple[str, str]] | None,
    grounding_matches: str | None,
    mode: str,
) -> str:
    """Assemble the judge's view of what the planner saw (R2/F2 + intake fix).

    ``mode == "full"`` returns the planner system prompt verbatim (the pre-R2
    behaviour, kept as the project-level escape hatch).

    ``mode == "distilled"`` strips ONLY the known non-evidential boilerplate
    sections (``_JUDGE_NON_EVIDENTIAL_HEADINGS``) and keeps every other
    section — including any heading it does not recognise, so planner-prompt
    drift can only ADD distractor tokens, never remove evidence. It ALWAYS
    appends the per-turn GROUNDING MATCHES block so the judge sees the
    retrieved glossary cards the planner used for term resolution in
    two-tier / retrieval-only glossary modes (intake fix — those cards live in
    the planner's user suffix, not the system prompt).

    Correctness guards — the judge must never score on LESS evidence than the
    planner had:
      * ``system_sections`` missing/empty (an older caller that only passed the
        joined string) → fall back to the full ``system_prompt``.
      * distillation that would keep NO section at all (every heading in the
        strip-list — degenerate input) → fall back to full + warn, rather than
        hand the judge an empty evidence view.
    """
    grounding_block = (grounding_matches or "").strip()

    def _with_grounding(body: str) -> str:
        if grounding_block.startswith("## AVAILABLE MODELS\n"):
            return f"{body}\n\n{grounding_block}"
        if grounding_block:
            return f"{body}\n\n## GROUNDING MATCHES\n{data_block(grounding_block)}"
        return body

    if mode == "full":
        # Full mode still surfaces the retrieved cards — they are evidence the
        # planner acted on, and in full-glossary mode they are already inside
        # the verbatim system prompt so grounding_block is empty (no dup).
        return _with_grounding(system_prompt)

    if not system_sections:
        # No section breakdown available — never distil blindly; use the full
        # prompt so the judge keeps every piece of evidence.
        logger.warning(
            "Judge evidence: distilled mode requested but no system_sections "
            "provided; falling back to the full planner system prompt."
        )
        return _with_grounding(system_prompt)

    kept: list[str] = []
    for heading, body in system_sections:
        if heading in _JUDGE_NON_EVIDENTIAL_HEADINGS:
            continue  # known boilerplate — the only thing distillation removes
        if heading not in _JUDGE_EVIDENTIAL_HEADINGS:
            # Unknown heading — keep it (fail-safe: cost tokens, never
            # evidence) and warn so the drift is noticed and classified.
            logger.warning(
                "Judge evidence: unrecognised planner section %r kept in the "
                "distilled pack (fail-safe). Classify it in judge.py's "
                "strip/keep sets.",
                heading,
            )
        kept.append(f"{heading}\n{body}")

    if not kept:
        # Every section was in the strip-list (degenerate input) — fail loud
        # and fall back to the full prompt (never judge on nothing).
        logger.warning(
            "Judge evidence: distilled mode kept no sections at all; falling "
            "back to the full planner system prompt so no evidence is lost."
        )
        return _with_grounding(system_prompt)

    return _with_grounding("\n\n".join(kept))


JUDGE_INSTRUCTIONS = prompt_text("judge_instructions.txt") + load_injection_directions("judge")



_ABBREV_EXPONENTS = {"k": 3, "m": 6, "b": 9, "bn": 9, "t": 12, "tn": 12}

_NUM_TOKEN = (
    r"(?:[£$€¥₹]\s*)?"
    r"(?P<number>[+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:e[+-]?\d+)?)"
    r"(?:\s*(?P<scale>k|m|bn?|tn?|%))?"
    r"(?:\s*(?:GBP|USD|EUR|JPY|INR|AUD|CAD|CNY|CHF)\b)?"
)
_WIRE_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_ANSWER_NUMBER = re.compile(r"(?<![\w.,+\-])" + _NUM_TOKEN + r"(?![\w%]|[.,+\-]\d)", re.IGNORECASE)


def _exact_number(match: re.Match[str]) -> tuple[Decimal, bool] | None:
    try:
        value = Decimal(match["number"].replace(",", ""))
        scale = (match["scale"] or "").lower()
        if scale in _ABBREV_EXPONENTS:
            sign, digits, exponent = value.as_tuple()
            value = Decimal((sign, digits, exponent + _ABBREV_EXPONENTS[scale]))
        return value, scale == "%"
    except InvalidOperation:
        return None


def _find_format_equivalents(
    answer_text: str,
    sample_rows: list[dict[str, Any]],
    *,
    column_types: dict[str, str] | None = None,
    decimal_columns: list[str] | None = None,
) -> list[str]:
    """Find numbers in the answer that are format-equivalent to data values.

    Returns a list of answer substrings (as they appear in the answer)
    that correspond to format-equivalent values in the data source.
    The judge must still verify the row, field and unit.
    """
    column_types = column_types or {}
    numeric_columns = {
        column for column, declaration in column_types.items()
        if (parsed := parse_scalar_type(declaration)) is not None
        and parsed.this in exp.DataType.NUMERIC_TYPES
    }
    wire_columns = numeric_columns | set(decimal_columns or ())
    source_nums: set[Decimal] = set()
    for row in sample_rows:
        for column, cell in row.items():
            if column in column_types and column not in numeric_columns:
                continue
            if isinstance(cell, str):
                if column not in wire_columns or not _WIRE_NUMBER.fullmatch(cell):
                    continue
            elif isinstance(cell, bool) or not isinstance(cell, (Decimal, int, float)):
                continue
            try:
                value = Decimal(str(cell))
            except InvalidOperation:
                continue
            if value.is_finite():
                source_nums.add(value)

    verified: list[str] = []
    for match in _ANSWER_NUMBER.finditer(answer_text):
        parsed = _exact_number(match)
        if parsed is not None and not parsed[1] and parsed[0] in source_nums:
            verified.append(match.group())
    return verified


@dataclass
class JudgeOutcome:
    verdict: str
    reasoning: str
    metrics: dict[str, Any]
    # Debug-only diagnostic (Bug-6336): truncated raw LLM text captured when
    # the judge response could not be parsed. Never persisted to a
    # user-visible column and never copied into ``reasoning`` — callers must
    # surface it only to logs or an admin-only trace, never to end users.
    raw_output: str | None = None
    usage_input_tokens: int = 0
    usage_output_tokens: int = 0
    usage_cost_usd: float | None = None
    # The usage split by the provider config that incurred it (cost ledger).
    usage_shares: tuple[UsageShare, ...] = ()
    provider: str = ""
    repairable: bool = False
    security_failure: bool = False


def _format_rubric(rubric: AgentJudgeRubric | None) -> str:
    if rubric is None or not rubric.sections:
        return _PROMPT["default_rubric"]
    lines: list[str] = []
    for s in rubric.sections:
        if not isinstance(s, dict):
            continue
        title = (s.get("title") or s.get("name") or "Section").strip()
        body = (s.get("body") or s.get("text") or "").strip()
        bullets = s.get("bullets") or []
        lines.append(f"### {title}")
        if body:
            lines.append(body)
        if isinstance(bullets, list):
            for b in bullets:
                if isinstance(b, str) and b.strip():
                    lines.append(f"- {b.strip()}")
    return "\n".join(lines) if lines else "(rubric is empty)"


def _format_conversation_history(
    history: list[dict[str, str]] | None,
) -> str:
    if not history:
        return "(first turn — no prior context)"
    lines: list[str] = []
    for entry in history:
        role = entry.get("role", "")
        content = entry.get("content", "")
        if role == "user":
            lines.append(f"User: {content}")
        elif role == "assistant":
            lines.append(f"Assistant: {content}")
    return "\n".join(lines) if lines else "(first turn — no prior context)"


def _build_judge_user_prompt(
    rubric: AgentJudgeRubric | None,
    user_message: str,
    conversation_history: list[dict[str, str]] | None,
    evidence: str,
    plan: dict[str, Any] | None,
    sample_rows: list[dict[str, Any]],
    total_rows: int,
    answer_text: str,
    verified_matches: list[str] | None = None,
    date_anchor: str | None = None,
    shape_facts: dict[str, Any] | None = None,
    column_types: dict[str, str] | None = None,
    decimal_columns: list[str] | None = None,
    currency_columns: dict[str, str] | None = None,
) -> str:
    # ``evidence`` is the judge's view of what the planner saw (R2/F2): either
    # the distilled evidence pack (model layer + grounding + retrieved cards,
    # boilerplate stripped) or, in full mode / on a fallback, the verbatim
    # planner system prompt. Either way it is the SAME evidence the planner
    # acted on — the judge never sees less.
    #
    # ``date_anchor`` (integration fix) is the per-turn ``## DATE ANCHOR`` block
    # Lane G moved OUT of the cacheable planner system prefix and into the
    # planner's user suffix. It is NOT part of ``evidence`` (built only from the
    # system sections / grounding cards), so without threading it here the judge
    # would run with no CURRENT_DATE and JUDGE_INSTRUCTIONS step 2 (date-range
    # verification) would be unanchored. It renders in the per-turn user prompt
    # (never in JUDGE_INSTRUCTIONS, which is cache_system_prefix=True — a daily
    # date there would break that cache) so the judge anchors on the SAME date
    # the planner did, in both judge_context_mode values.
    anchor_block = (date_anchor or "").strip()
    description = plan.get("describe_model") if isinstance(plan, dict) else None
    metadata = isinstance(description, dict)
    parts: list[str] = [
        "## 1. RUBRIC\n",
        _PROMPT["rubric"].format(
            rubric=_format_rubric(rubric),
        ),
        "\n\n## 2. AGENT INPUT\n",
        f"### A) Current question\n\n{data_block(user_message)}",
        _PROMPT["history"].format(
            history=data_block(_format_conversation_history(conversation_history)),
        ),
        _PROMPT["context"].format(
            evidence=evidence,
        ),
    ]
    if anchor_block:
        parts.append(
            _PROMPT["anchor"].format(
                anchor_block=anchor_block,
            )
        )
    parts += [
        "\n\n## 3. AGENT OUTPUT\n",
        f"### A) Query plan\n\n{data_block(plan or {})}",
    ]
    if metadata:
        parts.append(
            _PROMPT["orientation"]
        )
    elif isinstance(plan, dict) and ("clarify" in plan or "refuse" in plan):
        parts.append(_PROMPT["no_query"])
    else:
        parts.append(
            _PROMPT["data"].format(
                total_rows=total_rows,
                count=len(sample_rows),
                rows=data_block(sample_rows),
            )
            + _PROMPT["cardinality"]
            + (_PROMPT["sample"].format(
                count=len(sample_rows),
                total_rows=total_rows,
            )
               if total_rows > len(sample_rows) else "")
        )
        if column_types:
            parts.append(f"\n\nGoverned column types: {data_block(column_types)}")
        if decimal_columns:
            parts.append(_PROMPT["decimals"].format(
                columns=data_block(decimal_columns),
            ))
        if currency_columns:
            parts.append(_PROMPT["display_currency"].format(columns=data_block(currency_columns)))
    if shape_facts:
        # Bug-10067: the narrator writes from deterministic facts the platform
        # computes over the FULL result (extrema per series,
        # date range, output decision). The judge used to see only a
        # 50-row sample of the raw rows, so every fact drawn from an unseen
        # row read as a fabrication and the
        # answer was blocked. Both sides now see the same evidence.
        parts.append(
            _PROMPT["facts"].format(
                total_rows=total_rows,
                facts=data_block(shape_facts),
            )
        )
    if verified_matches:
        parts.append(
            _PROMPT["confirmed"].format(
                matches=', '.join(verified_matches),
            )
        )
    parts.append(f"\n\n### C) Assistant answer\n\n{data_block(answer_text)}")
    return "".join(parts)


def judge_facts_from_shape_trace(shape_trace: dict[str, Any] | None) -> dict[str, Any] | None:
    """Reduce a shape trace to the evidence the judge may rely on.

    Keeps the deterministic narration facts, result fixtures, and the output
    decision; drops the row sample (the judge already receives rows) and
    registry notes. Bug-10112 (F02): fixtures must travel with the same
    evidence payload the narrator used, not only legacy narration_facts.
    """
    if not isinstance(shape_trace, dict):
        return None
    facts: dict[str, Any] = {}
    for key in ("shape", "chart_type", "output_mode"):
        if shape_trace.get(key) is not None:
            facts[key] = shape_trace[key]
    narration_facts = shape_trace.get("narration_facts")
    if isinstance(narration_facts, dict):
        facts["narration_facts"] = {
            k: v for k, v in narration_facts.items()
            if v not in (None, [], {}) and k not in ("unsupported_notes", "chart_notes")
        }
    fixtures = shape_trace.get("fixtures")
    if isinstance(fixtures, dict) and fixtures:
        # Numerical evidence only — drop template/eligible presentation lists
        # and other instruction-shaped fields if present under the same key.
        numerical = {
            k: v for k, v in fixtures.items()
            if k not in ("eligible_shapes", "chart_setting", "instructions")
            and v not in (None, [], {})
        }
        if numerical:
            facts["fixtures"] = numerical
    return facts or None


def _parse_judge_json(raw: str) -> JudgeOutcome:
    text = raw.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if not match:
            raise
        obj = json.loads(match.group(0))
    if not isinstance(obj, dict):
        raise ValueError("Judge did not return a JSON object")
    verdict = str(obj.get("verdict") or "unknown").lower()
    if verdict not in ("pass", "warn", "fail"):
        verdict = "unknown"
    reasoning = str(obj.get("reasoning") or "")
    metrics = obj.get("metrics") or {}
    if not isinstance(metrics, dict):
        metrics = {}
    # Rubric scores are governance records; the typed verdict decides delivery.
    scores = [
        v for v in metrics.values()
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    ]
    # Bug-10495: a score off the 0-1 scale (e.g. 7 on a 0-10 scale, or NaN)
    # is malformed governance data; do not silently clamp it to a valid score.
    # Reject like a wrongly typed flag (raise -> run_judge -> unknown).
    if any(not 0.0 <= v <= 1.0 for v in scores):
        raise ValueError("metric scores must be between 0 and 1")
    # Bug-10117 (F07): omitted flags default to false; present-but-wrong-type
    # must not coerce into a releasable pass (raise → run_judge → unknown).
    if "repairable" in obj:
        repairable = obj["repairable"]
        if not isinstance(repairable, bool):
            raise ValueError("repairable must be a boolean")
    else:
        repairable = False
    if "security_failure" in obj:
        security_failure = obj["security_failure"]
        if not isinstance(security_failure, bool):
            raise ValueError("security_failure must be a boolean")
    else:
        security_failure = False
    if security_failure:
        verdict = "fail"
        repairable = False
    return JudgeOutcome(
        verdict=verdict,
        reasoning=reasoning,
        metrics=metrics,
        repairable=repairable,
        security_failure=security_failure,
    )


async def _resolve_judge_context_mode(db: AsyncSession, project_id) -> str:
    """R2 (F2) PER-PROJECT escape hatch — 'distilled' (default) or 'full'.

    Resolved through the project-level setting ``agent.judge_context_mode``
    (spec section 7: a judge-quality regression observed in one project's
    judge-block-rate KPI must be revertible for THAT project without a deploy
    and without touching other projects). Falls back to the registry default
    ('distilled') when unset. Any resolver failure or unknown value resolves
    to 'distilled' — the accuracy-neutral-to-positive default — with a
    warning, never an exception (the judge must still run).
    """
    try:
        from shared.config.resolver import get_setting

        # Review R2 finding 1 / R3 finding 1 — run the settings SELECT under a
        # SAVEPOINT. A DB-level failure would otherwise leave the shared
        # AsyncSession in an aborted-transaction state (later commit/get →
        # PendingRollbackError, verdict discarded). A full ``db.rollback()``
        # is NOT the answer: rollback expires every loaded ORM instance
        # (rubric/cfg/turn), and the next lazy attribute read raises
        # MissingGreenlet under AsyncSession — same discarded verdict, plus a
        # regression for non-DB resolver failures on a healthy session. The
        # savepoint confines the failure: on error only the savepoint rolls
        # back, the outer transaction and all loaded instances stay intact.
        async with db.begin_nested():
            mode = await get_setting(
                "agent.judge_context_mode",
                tenant_session=db,
                project_id=project_id,
            )
    except Exception:
        logger.warning(
            "Judge context mode could not be resolved for project %s; "
            "defaulting to 'distilled'.",
            project_id,
            exc_info=True,
        )
        return "distilled"
    return "full" if mode == "full" else "distilled"


def judge_requires_model_catalogue(plan: dict[str, Any] | None) -> bool:
    """The typed model-list operation needs the full governed catalogue.

    Bug-10677: rebuilding selected-only planner context would make the other
    authorised model names in the tool's answer unverifiable to the judge.
    Ordinary queries and other orientation topics keep their selected scope.
    """
    description = (plan or {}).get("describe_model")
    return isinstance(description, dict) and description.get("topic") == "models"


async def run_judge(
    db: AsyncSession,
    cfg: ProjectAgentConfig,
    system_prompt: str,
    user_message: str,
    plan: dict[str, Any] | None,
    answer_text: str,
    sample_rows: list[dict[str, Any]] | None,
    result_row_count: int | None = None,
    conversation_history: list[dict[str, str]] | None = None,
    system_sections: list[tuple[str, str]] | None = None,
    grounding_matches: str | None = None,
    date_anchor: str | None = None,
    shape_facts: dict[str, Any] | None = None,
    result_meta: dict[str, Any] | None = None,
) -> JudgeOutcome:
    """Run the judge LLM. Caller decides sync vs background dispatch.

    Bug-10067: ``shape_facts`` (see ``judge_facts_from_shape_trace``) is the
    platform-computed evidence the narrator wrote from; without it the judge
    scores full-result facts against a partial row sample and blocks correct
    answers as fabricated.

    R2 (F2): ``system_sections`` (the planner prompt's ordered (heading, body)
    list) and ``grounding_matches`` (the per-turn retrieved glossary cards) let
    the judge receive a DISTILLED evidence pack — all evidential context, none
    of the non-evidential planner boilerplate. ``system_prompt`` remains the
    full-mode value and the fallback whenever distillation cannot run, so the
    judge never scores on less evidence than the planner had. Callers that do
    not pass ``system_sections`` get the full prompt (back-compatible).

    Integration fix: ``date_anchor`` is the per-turn ``## DATE ANCHOR`` block
    Lane G moved out of the cacheable system prefix into the planner user
    suffix. It is threaded through here (not part of ``system_sections`` /
    ``grounding_matches``) and rendered in the judge user prompt so the judge
    anchors relative-date verification on the SAME current date the planner
    used. Callers that do not pass it simply omit the anchor block.
    """

    # Model facts live in the framed grounding, not the planner instructions.
    # A definition can also carry independent evidence from its owner.
    if (isinstance((plan or {}).get("describe_model"), dict)
            and not (grounding_matches or "").strip()
            and not (plan.get("definition_receipt") or {}).get("definition_text")):
        return JudgeOutcome(
            verdict="unknown", reasoning="Model evidence was unavailable for review.", metrics={},
        )

    # Scoped to the project that owns this config. PUT/PATCH /agent/config
    # prove a SUBMITTED judge_rubric_id belongs to the path project, but a
    # ``project_agent_configs`` row bound to another project's rubric before
    # that guard existed still resolved through a bare ``db.get``, and the
    # rubric's ``sections`` are rendered into the judge prompt — another
    # project's rubric TEXT deciding how this project's answers are judged.
    # A rubric this project does not own resolves to nothing, which is exactly
    # what an unset judge_rubric_id already means: no rubric configured.
    rubric: AgentJudgeRubric | None = None
    if cfg.judge_rubric_id is not None:
        rubric = (
            await db.execute(
                select(AgentJudgeRubric)
                .where(AgentJudgeRubric.project_id == cfg.project_id)
                .where(AgentJudgeRubric.id == cfg.judge_rubric_id)
            )
        ).scalars().one_or_none()

    try:
        llm_config = await resolve_agent_llm_config(cfg.project_id, "judge", db)
    except ValueError as exc:
        logger.warning("Judge LLM not resolvable: %s", exc)
        return JudgeOutcome(
            verdict="unknown",
            # Bug-5957 — do not expose raw exception in reasoning; it
            # can reach end users via TurnResponse.judge_reasoning.
            reasoning="Judge could not run: LLM configuration issue.",
            metrics={},
        )

    provider = llm_config.provider or ""

    try:
        adapter = RetryingAdapter(build_adapter(llm_config))
    except ValueError as exc:
        logger.warning("Judge adapter build failed: %s", exc)
        return JudgeOutcome(
            verdict="unknown",
            # Bug-5957 — do not expose raw exception in reasoning.
            reasoning="Judge could not run: LLM configuration issue.",
            metrics={},
            provider=provider,
        )

    sample_cap = system_snapshot_get("agent.judge_sample_rows")
    rows_sample = (sample_rows or [])[:sample_cap]
    total_rows = (
        result_row_count
        if result_row_count is not None
        else len(sample_rows or [])
    )

    # Exact numerical equivalence is supporting evidence for the judge.
    result_meta = result_meta or {}
    column_types = result_meta.get("column_types")
    decimal_columns = result_meta.get("decimal_columns")
    verified_matches = (
        _find_format_equivalents(
            answer_text, rows_sample, column_types=column_types, decimal_columns=decimal_columns,
        )
        if answer_text and rows_sample
        else []
    )

    # R2 (F2) — build the judge's evidence view (distilled by default; verbatim
    # in 'full' mode / on any distillation fallback) and thread in the retrieved
    # glossary cards the planner saw (intake fix).
    evidence = build_judge_evidence(
        system_prompt=system_prompt,
        system_sections=system_sections,
        grounding_matches=grounding_matches,
        mode=await _resolve_judge_context_mode(db, cfg.project_id),
    )

    judge_user = _build_judge_user_prompt(
        rubric=rubric,
        user_message=user_message,
        conversation_history=conversation_history,
        evidence=evidence,
        plan=plan,
        sample_rows=rows_sample,
        total_rows=total_rows,
        answer_text=answer_text,
        verified_matches=verified_matches or None,
        date_anchor=date_anchor,
        shape_facts=shape_facts,
        column_types=column_types,
        decimal_columns=decimal_columns,
        currency_columns=result_meta.get("currency_columns"),
    )

    try:
        # R1 (F1) — JUDGE_INSTRUCTIONS is a fixed ~2k-token block identical on
        # every judge call; mark it cacheable so repeated judge invocations
        # (async every-turn default) serve it from the provider cache. The
        # marker never changes the rendered text.
        raw = await adapter.complete(
            JUDGE_INSTRUCTIONS,
            judge_user,
            response_json=True,
            cache_system_prefix=True,
        )
    except Exception:
        logger.exception("Judge LLM call failed")
        # A failed call the provider billed (a refusal, an empty answer, a
        # retried attempt) is still spend: its usage goes with the outcome.
        usage = take_call_usage(adapter)
        return JudgeOutcome(
            verdict="unknown",
            # Bug-5957 — do not expose raw exception in reasoning.
            reasoning="Judge could not run: evaluation service error.",
            metrics={},
            usage_input_tokens=usage.input_tokens,
            usage_output_tokens=usage.output_tokens,
            usage_cost_usd=usage.cost_usd,
            usage_shares=usage.shares,
            provider=provider,
        )

    usage = take_call_usage(adapter)
    in_tok = usage.input_tokens
    out_tok = usage.output_tokens
    cost = usage.cost_usd

    try:
        outcome = _parse_judge_json(raw)
    except (ValueError, json.JSONDecodeError) as exc:
        excerpt = raw[:system_snapshot_get("agent.judge_diagnostic_chars")]
        logger.warning(
            "Judge produced malformed JSON: %s — raw output: %s",
            exc, excerpt,
        )
        return JudgeOutcome(
            verdict="unknown",
            reasoning="Judge evaluation could not be completed: the judge "
                      "output was not in the expected format.",
            metrics={},
            raw_output=excerpt,
            usage_input_tokens=in_tok,
            usage_output_tokens=out_tok,
            usage_cost_usd=cost,
            usage_shares=usage.shares,
            provider=provider,
        )
    outcome.usage_input_tokens = in_tok
    outcome.usage_output_tokens = out_tok
    outcome.usage_cost_usd = cost
    outcome.usage_shares = usage.shares
    outcome.provider = provider
    return outcome
