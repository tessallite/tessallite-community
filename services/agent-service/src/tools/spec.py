"""Tool spec for the answer LLM (query / clarify / refuse and the named tools).

The LLM is required to emit a single JSON object whose top-level key is
the tool name. We use JSON tool calls (rather than provider-native
tool_use) because we run multiple providers behind a thin completion
shim — the JSON contract is the same shape across all of them.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

from shared.config.bootstrap import system_snapshot_get
from src.tools.expressions import (
    DimRef,
    ExpressionError,
    FUNCTIONS,
    OuterRef,
    PredRef,
    ProjRef,
    is_structured_predicate,
    normalize_dimension,
    normalize_dimensions,
    normalize_filter,
    normalize_outer,
    normalize_projection,
    overall_avg_fields,
    predicate_has_aggregate,
)

from src.prompt.content import prompt_text

logger = logging.getLogger(__name__)
_PARSER_FEEDBACK = json.loads(prompt_text("validation_feedback.json"))

_PLANNER_REFUSAL_REASONS = (
    "policy_denied_topic", "out_of_scope", "unsupported_metric", "no_valid_model",
    "invalid_request", "prompt_injection", "cross_query_calculation_unsupported", "other",
)

TOOL_SPEC_TEXT = "\n".join((
    prompt_text("spec_preamble.txt"),
    prompt_text("query_schema.txt"),
    prompt_text("other_schemas.txt").replace("{refusal_reasons}", "|".join(_PLANNER_REFUSAL_REASONS)),
    prompt_text("spec_rules.txt"),
    prompt_text("expression_dimension_rules.txt").replace(
        "{scalar_functions}",
        ", ".join(sorted(name for name, spec in FUNCTIONS.items() if "group_by" in spec.clauses)),
    ),
))


@dataclass
class QueryToolCall:
    model_id: str
    measures: list[str]
    dimensions: list[str]
    where: list[dict[str, Any]]
    having: list[dict[str, Any]]
    sort: list[dict[str, Any]]
    limit: int = 100
    # Parser-level candidate from the LLM plan. The turn pipeline reconciles
    # this with deterministic user intent before execution, so consumers can
    # treat True as a verified user-requested bound (H2-001/Bug-10171).
    limit_explicit: bool = False
    chart_type: Optional[str] = None
    # Bug-5349 / decision D1 — typed companion to `dimensions`. `dimensions`
    # carries the alias of each entry (bare name == alias for legacy strings);
    # `dimension_refs` carries the normalized expression AST that drives SQL
    # composition, persona scope, and trend detection. Defaults to bare refs
    # derived from `dimensions` so direct constructors (and existing tests)
    # keep working without supplying refs.
    dimension_refs: Optional[list[DimRef]] = None
    # Bug-5349 Phase 3 — computed SELECT projection columns
    # ({"expr": <node>, "alias": ..}). Bare measures/dimensions stay in their
    # own lists (byte-for-byte legacy SQL); these add derived columns.
    projection_refs: list[ProjRef] = None  # type: ignore[assignment]
    # Bug-5349 Phase 2/3 — typed companions to `where`/`having` carrying the
    # STRUCTURED predicate entries only (function-on-column, column-to-column,
    # OR/NOT, ratio-of-aggregates). Legacy flat {name/op/value} entries stay in
    # `where`/`having` and render through the legacy path unchanged.
    where_refs: list[PredRef] = None  # type: ignore[assignment]
    having_refs: list[PredRef] = None  # type: ignore[assignment]
    # Planner-declared term ambiguity: one entry per user term that matched
    # several fields ({"term", "chosen", "alternatives", "reason"}). Purely
    # informational and additive — it never changes execution; the narrator
    # discloses it and the judge checks that the disclosure happened.
    ambiguity: list[dict[str, Any]] = None  # type: ignore[assignment]
    # Planner-declared mixed-currency measures: one entry per money measure
    # summed across currencies because no single-currency measure exists
    # ({"measure", "currency_dimension", "reason"}). Informational like
    # ``ambiguity``: the narrator warns the user and the judge checks it did.
    currency_warnings: list[dict[str, Any]] = None  # type: ignore[assignment]
    # Requested period window. Informational, like ambiguity: the narrator
    # states it and it never changes the numbers or blocks the answer.
    period: dict[str, Any] | None = None
    # Optional semantic pattern chosen by the planner. It is relay metadata for
    # the owning services; the agent does not use it to decide answerability.
    question_pattern: dict[str, Any] | None = None
    # QT-B — second aggregation level over this query's own output columns
    # (average of monthly totals, cohort by first date). None = one level.
    outer: Optional[OuterRef] = None
    # QT-B — flat filters on final output columns, applied after windows are
    # computed (top N per group, Pareto cut, outliers): {"name","op","value"}.
    result_filter: list[dict[str, Any]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.result_filter is None:
            self.result_filter = []
        if self.dimension_refs is None:
            self.dimension_refs = normalize_dimensions(list(self.dimensions))
        if self.projection_refs is None:
            self.projection_refs = []
        if self.where_refs is None:
            self.where_refs = []
        if self.having_refs is None:
            self.having_refs = []
        if self.ambiguity is None:
            self.ambiguity = []
        if self.currency_warnings is None:
            self.currency_warnings = []


@dataclass
class ClarifyToolCall:
    question: str


@dataclass
class RefuseToolCall:
    reason: str
    message: str






@dataclass
class EvaluateKpiToolCall:
    model_id: str
    kpi_id: str
    question_pattern: dict[str, Any] | None = None


@dataclass
class PreviewNamedSetToolCall:
    model_id: str
    named_set_id: str


@dataclass
class SuggestAggregateToolCall:
    model_id: str
    measures: list[str]
    dimensions: list[str]
    description: str


@dataclass
class PresentResultToolCall:
    """Bug-10812: rerun the previous question under current permissions."""

    presentation: str = "auto"


@dataclass
class DescribeModelToolCall:
    model_id: str
    answer: str
    question_pattern: dict[str, Any] | None = None
    topic: str | None = None


ToolCall = QueryToolCall | EvaluateKpiToolCall | PreviewNamedSetToolCall | SuggestAggregateToolCall | DescribeModelToolCall | PresentResultToolCall | ClarifyToolCall | RefuseToolCall

def make_tool_spec(chart_type_selector: str = "none") -> str:
    """Return the planner tool-spec text.

    Presentation is narrator-owned (Bug-10119). ``chart_type_selector`` remains
    for call-site compatibility but no longer selects chart-aware planner
    schemas. Legacy ``chart_type`` fields are still parse-accepted when present.
    """
    del chart_type_selector  # retained for callers; ignored for schema choice
    return TOOL_SPEC_TEXT + "\n"


class ToolCallParseError(ValueError):
    """The LLM produced something we cannot interpret as a tool call."""

    def __init__(
        self,
        message: str,
        *,
        excerpt: str | None = None,
        diagnostic: str | None = None,
    ):
        super().__init__(message)
        self.excerpt = excerpt
        self.diagnostic = diagnostic


def _with_missing_wrapper_brace(raw: str) -> Any | None:
    """Recover only a missing final tool-call wrapper brace.

    Internal delimiters are ambiguous: inserting them can move filters, sort
    and limits into objects whose extra fields are ignored. Leave those plans
    malformed for the existing planner correction round. JSON parsing and the
    normal tool-call validation still apply to the appended-brace candidate.
    """
    start = raw.find("{")
    if start < 0:
        return None
    try:
        return json.loads(raw[start:] + "}")
    except json.JSONDecodeError:
        return None


def diagnostic_excerpt(raw: str) -> str:
    return raw[:system_snapshot_get("agent.tool_diagnostic_chars")]


def parse_error_diagnostic(exc: ToolCallParseError, raw: str) -> tuple[str, str]:
    """Return retention-safe ``(detail, raw_excerpt)`` for a parse failure.

    Static error classification stays intact while every provider-derived
    excerpt obeys ``agent.tool_diagnostic_chars``. Never falls back to
    unrestricted ``str(exc)``, which carries full parser explanations and
    provider values for the corrective model.
    """
    excerpt = exc.excerpt if exc.excerpt is not None else diagnostic_excerpt(raw)
    category = exc.diagnostic or "Invalid tool call"
    if excerpt:
        return f"{category}: {excerpt!r}", excerpt
    return category, excerpt


def parse_tool_call(raw: str) -> ToolCall:
    """Pull the first JSON object out of `raw` and validate it."""
    raw = raw.strip()
    # Strip optional ```json fences.
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE)
    try:
        return _parse_unwrapped_tool_call(raw)
    except ToolCallParseError as exc:
        if exc.excerpt is None:
            exc.excerpt = diagnostic_excerpt(raw)
        raise


def _parse_unwrapped_tool_call(raw: str) -> ToolCall:
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        # Try to find a JSON object inside larger text.
        match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
        error: json.JSONDecodeError | None = None
        obj = None
        if match:
            try:
                obj = json.loads(match.group(0))
            except json.JSONDecodeError as inner_exc:
                error = inner_exc
        if obj is None:
            obj = _with_missing_wrapper_brace(raw)
        excerpt = diagnostic_excerpt(raw)
        if obj is None and error is None:
            raise ToolCallParseError(
                f"LLM did not return JSON: {excerpt!r}",
                excerpt=excerpt,
                diagnostic="LLM did not return JSON",
            ) from exc
        if obj is None:
            raise ToolCallParseError(
                f"LLM returned malformed JSON object ({error}): {excerpt!r}",
                excerpt=excerpt,
                diagnostic="LLM returned malformed JSON object",
            ) from error

    if not isinstance(obj, dict) or len(obj) != 1:
        raise ToolCallParseError(
            "Tool call must be a JSON object with exactly one top-level key.",
            diagnostic="Tool call must be a single-key JSON object",
        )

    (name, body), = obj.items()
    if not isinstance(body, dict):
        raise ToolCallParseError(
            f"Tool call body for {name!r} must be an object.",
            diagnostic="Tool call body must be an object",
        )

    if name == "query":
        return _parse_query(body)
    if name == "clarify":
        return _parse_clarify(body)
    if name == "refuse":
        return _parse_refuse(body)
    if name == "compound_query":
        return RefuseToolCall(
            reason="cross_query_calculation_unsupported",
            message="I cannot calculate across queries. Ask for each figure separately, or use a modeller-defined composite measure.",
        )
    if name == "evaluate_kpi":
        return _parse_evaluate_kpi(body)
    if name == "preview_named_set":
        return _parse_preview_named_set(body)
    if name == "suggest_aggregate":
        return _parse_suggest_aggregate(body)
    if name == "describe_model":
        return _parse_describe_model(body)
    if name == "present_result":
        return _parse_present_result(body)
    raise ToolCallParseError(
        f"Unknown tool name: {name!r}",
        diagnostic="Unknown tool name",
    )


_RESULT_FILTER_OPS = frozenset({"eq", "neq", "gt", "gte", "lt", "lte", "between", "in"})
_VALID_FILTER_OPS = frozenset({
    *_RESULT_FILTER_OPS, "like", "is_null", "is_not_null",
})


def plan_field_name(entry: dict[str, Any], clause: str) -> str:
    name = entry.get("name") if isinstance(entry, dict) else None
    if not isinstance(name, str) or not name.strip():
        raise ToolCallParseError(
            f"{clause} entry requires a non-empty text 'name'.",
            diagnostic=f"Invalid {clause} field name",
        )
    return name


def validate_flat_filter(entry: dict[str, Any], clause: str) -> None:
    """Keep parsed and programmatically rewritten predicates equally strict."""
    name = plan_field_name(entry, clause)
    if set(entry) - {"name", "op", "value"}:
        raise ToolCallParseError(
            f"Unexpected fields in {clause} filter on {name!r}.",
            diagnostic=f"Unexpected fields in {clause} filter",
        )
    result = clause == "result_filter"
    operators = _RESULT_FILTER_OPS if result else _VALID_FILTER_OPS
    op, value = entry.get("op"), entry.get("value")
    if not isinstance(op, str) or op not in operators:
        raise ToolCallParseError(
            f"Invalid {clause} operator {op!r} for field {name!r}. "
            f"Valid operators: {', '.join(sorted(operators))}",
            diagnostic=f"Invalid {clause} operator",
        )
    if op in ("is_null", "is_not_null"):
        if value is not None:
            raise ToolCallParseError(
                f"{clause} {op} takes no value.",
                diagnostic=f"Invalid {clause} filter value",
            )
        return
    if op == "between":
        if not isinstance(value, list) or len(value) != 2:
            raise ToolCallParseError(
                f"{clause} 'between' requires a 2-element list.",
                diagnostic=f"Invalid {clause} filter value",
            )
        values = value
    elif op == "in":
        if not isinstance(value, list) or not value:
            raise ToolCallParseError(
                f"{clause} 'in' requires a non-empty list.",
                diagnostic=f"Invalid {clause} filter value",
            )
        values = value
    else:
        values = [value]
    for item in values:
        if result and (isinstance(item, bool) or not isinstance(item, (int, float, str))):
            raise ToolCallParseError(
                "result_filter values must be numbers or strings.",
                diagnostic="Invalid result_filter value",
            )
        if not isinstance(item, (int, float, str)):
            raise ToolCallParseError(
                _PARSER_FEEDBACK["parser_null_filter"].format(clause=clause, op=op),
                diagnostic=f"Invalid {clause} filter value",
            )


def _parse_filter_list(
    body: dict[str, Any], key: str, *, ctx: str = "query"
) -> tuple[list[dict[str, Any]], list[PredRef]]:
    """Split a where/having list into (legacy flat entries, structured refs).

    Flat entries require a text name and operator-specific values.
    Structured entries — boolean composition
    (``and``/``or``/``not``) or comparisons (``{left, op, right}``) — are
    normalized into the typed predicate AST (Bug-5349 Phase 2/3). A malformed
    structured predicate RAISES (fail-closed, R3) — it is never silently
    dropped, which would loosen a filter or leak a HAVING gate."""
    raw = body.get(key, [])
    if not isinstance(raw, list):
        raise ToolCallParseError(
            f"{ctx}.{key} must be a list.",
            diagnostic=f"Invalid {ctx}.{key}",
        )
    clause = "where" if key == "where" else "having"
    flat: list[dict[str, Any]] = []
    refs: list[PredRef] = []
    for f in raw:
        if not isinstance(f, dict):
            raise ToolCallParseError(
                f"Each {key} entry must be an object.",
                diagnostic=f"Invalid {ctx}.{key} entry",
            )
        if is_structured_predicate(f):
            try:
                ref = normalize_filter(f, clause=clause)
            except ExpressionError as exc:
                raise ToolCallParseError(
                    f"{ctx}.{key} invalid: {exc}",
                    diagnostic=f"Invalid {ctx}.{key} expression",
                )
            if key == "having" and not predicate_has_aggregate(ref.node):
                raise ToolCallParseError(
                    _PARSER_FEEDBACK["parser_having_requires_aggregate"].format(ctx=ctx),
                    diagnostic=f"Invalid {ctx}.having predicate",
                )
            refs.append(ref)
            continue
        validate_flat_filter(f, key)
        f.setdefault("value", None)
        flat.append(f)
    return flat, refs


def _parse_projections(raw: Any, *, ctx: str, taken: set[str]) -> list[ProjRef]:
    """Normalize the optional ``projections`` list (computed SELECT columns)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ToolCallParseError(
            f"{ctx}.projections must be a list.",
            diagnostic=f"Invalid {ctx}.projections",
        )
    refs: list[ProjRef] = []
    for p in raw:
        try:
            refs.append(normalize_projection(p, taken))
        except ExpressionError as exc:
            raise ToolCallParseError(
                f"{ctx}.projections invalid: {exc}",
                diagnostic=f"Invalid {ctx}.projections expression",
            )
    return refs


def _parse_limit(raw: Any, field: str) -> tuple[int, bool]:
    """Return (limit, explicit). ``raw is None`` means the LLM omitted the limit
    (it was defaulted) — provenance the trend-floor logic relies on (H2-001).
    An explicit value is validated to 1..1000."""
    if raw is None:
        return 100, False
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < 1 or raw > 1000:
        raise ToolCallParseError(
            f"{field} must be an integer between 1 and 1000. Got: {raw!r}",
            diagnostic=f"Invalid {field}",
        )
    return raw, True


def _parse_sort_list(body: dict[str, Any]) -> list[dict[str, Any]]:
    raw = body.get("sort", [])
    if not isinstance(raw, list):
        raise ToolCallParseError(
            "query.sort must be a list.",
            diagnostic="Invalid query.sort",
        )
    result: list[dict[str, Any]] = []
    for s in raw:
        if not isinstance(s, dict):
            raise ToolCallParseError(
                "Each sort entry must be an object.",
                diagnostic="Invalid query.sort entry",
            )
        plan_field_name(s, "sort")
        direction = s.get("direction", "desc")
        if direction not in ("asc", "desc"):
            raise ToolCallParseError(
                f"Invalid sort direction {direction!r} for field {s['name']!r}. "
                f"Valid directions: asc, desc",
                diagnostic="Invalid query.sort direction",
            )
        result.append({"name": s["name"], "direction": direction})
    return result


def _parse_planner_limit(body: dict[str, Any], context: str) -> tuple[int, bool]:
    """Validate structured provenance; legacy numeric caps remain system caps."""
    limit, present = _parse_limit(body.get("limit"), f"{context}.limit")
    explicit = body.get("limit_explicit", False)
    if not isinstance(explicit, bool):
        raise ToolCallParseError(f"{context}.limit_explicit must be a boolean.")
    if explicit and not present:
        raise ToolCallParseError(f"{context}.limit_explicit requires a limit.")
    return limit, explicit


def _parse_dimensions(
    raw: Any, *, ctx: str, allow_expr: bool, taken: set[str] | None = None
) -> tuple[list[str], list[DimRef]]:
    """Normalize a dimensions list into (aliases, typed refs). Accepts bare
    name strings always; grain shorthand and expression objects only when
    ``allow_expr`` (the single ``query`` path, decision D4/D5). Returns aliases
    for the legacy ``dimensions`` field and typed refs for SQL composition.
    ``taken`` (when given) shares the alias-collision namespace with computed
    projections so a derived column cannot reuse a dimension alias OR a selected
    measure's output alias (R4); the caller seeds the measure names into
    ``taken`` before parsing projections."""
    if not isinstance(raw, list):
        raise ToolCallParseError(f"{ctx}.dimensions must be a list.")
    if taken is None:
        taken = set()
    refs: list[DimRef] = []
    for d in raw:
        if not allow_expr and not isinstance(d, str):
            raise ToolCallParseError(
                f"{ctx}.dimensions accepts bare dimension names only; "
                f"expression objects are not supported here."
            )
        try:
            refs.append(normalize_dimension(d, taken))
        except ExpressionError as exc:
            raise ToolCallParseError(
                f"{ctx}.dimensions invalid: {exc}",
                diagnostic=f"Invalid {ctx}.dimensions expression",
            )
    return [r.alias for r in refs], refs


def _parse_chart_type(raw: Any, tool: str) -> str | None:
    if raw is not None and not isinstance(raw, str):
        raise ToolCallParseError(f"{tool}.chart_type must be a string.")
    return raw


def _validate_specialized_metadata(body: dict[str, Any], tool: str) -> None:
    # These informational fields are accepted for compatibility but discarded
    # by specialized calls, so reject malformed containers that could hide scope
    # during missing-wrapper-brace recovery.
    _parse_chart_type(body.get("chart_type"), tool)
    try:
        parse_ambiguity(body.get("ambiguity"))
        parse_currency_warnings(body.get("currency_warnings"))
    except ToolCallParseError as exc:
        raise ToolCallParseError(
            f"{tool}: {exc}",
            diagnostic=exc.diagnostic or f"Invalid {tool} metadata",
        ) from exc


def _parse_query(body: dict[str, Any]) -> QueryToolCall:
    # Keep the entire executable query body closed over the parser contract.
    # Otherwise brace recovery can move later clauses under an unknown object
    # (for example `metadata`) and silently drop those restrictions. Include
    # supported legacy and persisted replay fields as well as current schema.
    allowed_keys = {
        "model_id", "measures", "dimensions", "dimension_exprs",
        "projections", "where", "filters", "having", "sort",
        "limit", "limit_explicit", "chart_type", "ambiguity",
        "currency_warnings", "period", "question_pattern", "outer",
        "result_filter",
    }
    unexpected = set(body) - allowed_keys
    if unexpected:
        names = ", ".join(sorted(str(key) for key in unexpected))
        raise ToolCallParseError(
            f"query contains unexpected field(s): {names}.",
            diagnostic="Unexpected query fields",
        )

    model_id = body.get("model_id")
    if not isinstance(model_id, str) or not model_id:
        raise ToolCallParseError("query.model_id missing or not a string.")
    measures = body.get("measures") or []
    if not isinstance(measures, list) or not all(isinstance(m, str) for m in measures):
        raise ToolCallParseError("query.measures must be list[str].")
    # DR-B5349-P1-02 — when a follow-up replays a previous plan, the persisted
    # `dimension_exprs` (the original bare/grain/expression entries) is
    # authoritative over `dimensions` (which carries display aliases). Consuming
    # it here reconstructs the expression refs so the grain is preserved
    # round-trip (e.g. DATE_TRUNC survives) instead of degrading to a bare alias.
    raw_dims = body.get("dimension_exprs")
    if raw_dims is not None and not isinstance(raw_dims, list):
        raise ToolCallParseError("query.dimension_exprs must be a list when provided.")
    if raw_dims is None:
        raw_dims = body.get("dimensions") or []
    taken: set[str] = set()
    dim_aliases, dim_refs = _parse_dimensions(
        raw_dims, ctx="query", allow_expr=True, taken=taken
    )
    # Bug-5349 Phase 3 / R4 — computed projection columns share the dimension AND
    # measure alias namespace so a derived column can never collide with a
    # grouping alias OR a selected measure's output column (a duplicate output
    # alias would silently drop one column in the name-keyed result rows).
    taken |= {str(m) for m in measures}
    projection_refs = _parse_projections(
        body.get("projections"), ctx="query", taken=taken
    )
    if not measures and not dim_aliases and not projection_refs:
        raise ToolCallParseError("query needs at least one measure, dimension, or projection.")
    # F2: never accept two representations and silently discard predicates.
    # Legacy filters remain supported on their own; conflicting plans must
    # pass through the planner's existing correction round.
    if "filters" in body:
        if "where" in body:
            raise ToolCallParseError("query cannot contain both 'where' and legacy 'filters'.")
        body = {**body, "where": body["filters"]}
    where, where_refs = _parse_filter_list(body, "where")
    having, having_refs = _parse_filter_list(body, "having")
    if (having or having_refs) and any(overall_avg_fields(p.node) for p in projection_refs):
        # HAVING removes groups before a window is computed, so the figure
        # would no longer be the average over all rows (Bug-19626).
        raise ToolCallParseError(
            _PARSER_FEEDBACK["parser_overall_avg_having"],
            diagnostic="overall_avg with having",
        )
    sort = _parse_sort_list(body)
    limit, limit_explicit = _parse_planner_limit(body, "query")
    chart_type = _parse_chart_type(body.get("chart_type"), "query")
    inner_columns = [*dim_aliases, *[str(m) for m in measures],
                     *[p.alias for p in projection_refs]]
    outer = None
    if body.get("outer") not in (None, {}):
        try:
            outer = normalize_outer(body.get("outer"), inner_columns)
        except ExpressionError as exc:
            raise ToolCallParseError(
                f"query.outer invalid: {exc}",
                diagnostic="Invalid query.outer expression",
            )
    final_columns = outer.aliases if outer is not None else inner_columns
    result_filter = _parse_result_filter(body.get("result_filter", []), final_columns)
    if outer is not None or result_filter:
        for s in sort:
            if s["name"] not in final_columns:
                raise ToolCallParseError(
                    f"query.sort {s['name']!r} must be an output column when outer or "
                    f"result_filter is used; available: {', '.join(final_columns)}",
                    diagnostic="Invalid query.sort output column",
                )
    return QueryToolCall(
        model_id=model_id,
        measures=[str(m) for m in measures],
        dimensions=dim_aliases,
        where=where,
        having=having,
        sort=sort,
        limit=limit,
        limit_explicit=limit_explicit,
        chart_type=chart_type,
        dimension_refs=dim_refs,
        projection_refs=projection_refs,
        where_refs=where_refs,
        having_refs=having_refs,
        ambiguity=parse_ambiguity(body.get("ambiguity")),
        currency_warnings=parse_currency_warnings(body.get("currency_warnings")),
        period=parse_period(body.get("period")),
        question_pattern=_parse_question_pattern(body.get("question_pattern")),
        outer=outer,
        result_filter=result_filter,
    )


def _parse_result_filter(raw: Any, columns: list[str]) -> list[dict[str, Any]]:
    """Validate ``result_filter``: flat filters on the query's output columns
    (a window rank, a running share, a z-score), applied in an outer SELECT
    after the governed query has computed them."""
    if not isinstance(raw, list):
        raise ToolCallParseError("query.result_filter must be a list.")
    for f in raw:
        validate_flat_filter(f, "result_filter")
        name = f["name"]
        if name not in columns:
            raise ToolCallParseError(
                f"result_filter name {name!r} is not an output column; "
                f"available: {', '.join(columns)}",
                diagnostic="Invalid result_filter output column",
            )
    return raw


def _check_metadata_fields(raw: dict, allowed: set[str], context: str) -> None:
    # Bracket repair cannot identify which nested closer was lost. Reject
    # misplaced fields before any descriptive metadata is normalized away.
    unexpected = raw.keys() - allowed
    if unexpected:
        raise ToolCallParseError(
            f"{context} contains unsupported fields: {', '.join(sorted(unexpected))}.",
            diagnostic=f"Unsupported {context} fields",
        )


def _check_metadata_text_values(
    raw: dict, context: str, *, text_lists: tuple[str, ...] = (),
) -> None:
    """Reject hidden query structure before descriptive cleanup or truncation."""
    for key, value in raw.items():
        values = value if key in text_lists and isinstance(value, list) else [value]
        if any(isinstance(item, (dict, list)) for item in values):
            raise ToolCallParseError(
                f"{context}.{key} cannot contain structured values.",
                diagnostic=f"Invalid {context} value",
            )


def _parse_question_pattern(raw: Any) -> dict[str, Any] | None:
    """Normalise optional question-shape metadata from the planner.

    The metadata is only forwarded to the model service. It never grants field
    visibility, calculations, or answer authority inside the agent.
    """
    if raw in (None, {}, []):
        return None
    if not isinstance(raw, dict):
        raise ToolCallParseError("question_pattern must be an object.")
    _check_metadata_fields(raw, {"id", "slots", "recipe_kind"}, "question_pattern")
    pattern_id = raw.get("id")
    if not isinstance(pattern_id, str) or not pattern_id.strip():
        raise ToolCallParseError("question_pattern.id must be a non-empty string.")
    slots = raw.get("slots") or {}
    if not isinstance(slots, dict):
        raise ToolCallParseError("question_pattern.slots must be an object.")
    # Slots are descriptive semantic strings, not a second query body. Closing
    # a recovered wrapper cannot prove that executable clauses stayed at query
    # scope, so reject those names and any structured slot value fail-closed.
    executable_fields = {"where", "filters", "having", "sort", "limit", "limit_explicit"}
    misplaced = sorted(
        key for key in slots
        if isinstance(key, str) and key.casefold() in executable_fields
    )
    if misplaced:
        raise ToolCallParseError(
            "question_pattern.slots cannot contain executable query field(s): "
            f"{', '.join(misplaced)}.",
            diagnostic="Unsupported question_pattern.slots fields",
        )
    if any(
        not isinstance(key, str) or not key.strip() or not isinstance(value, str)
        for key, value in slots.items()
    ):
        raise ToolCallParseError(
            "question_pattern.slots must map semantic slot names to strings."
        )
    parsed: dict[str, Any] = {"id": pattern_id.strip(), "slots": dict(slots)}
    recipe_kind = raw.get("recipe_kind")
    if recipe_kind is not None:
        if not isinstance(recipe_kind, str) or not recipe_kind.strip():
            raise ToolCallParseError("question_pattern.recipe_kind must be a string.")
        parsed["recipe_kind"] = recipe_kind.strip()
    return parsed


# Planner wire contract for period, ambiguity and mixed-currency disclosures.
# Bound untrusted structured output before it is stored or passed to narration.
_AMBIGUITY_MAX_ENTRIES = 8
_AMBIGUITY_MAX_ALTERNATIVES = 8
_AMBIGUITY_MAX_TEXT = 200


_PERIOD_KINDS = frozenset({
    "whole_period", "to_date", "up_to_now", "partial", "completed",
})


def parse_period(raw: Any) -> dict[str, Any] | None:
    """Normalise the optional planner ``period`` object.

    Invalid descriptive values are dropped. Unexpected fields fail the plan
    rather than hiding misplaced query clauses. ``kind``, ``window`` and
    ``reference_date`` are required.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ToolCallParseError("period must be an object.")
    _check_metadata_fields(raw, {
        "kind", "window", "reference_date", "date_field", "calendar", "timezone",
    }, "period")
    _check_metadata_text_values(raw, "period")
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind.strip() not in _PERIOD_KINDS:
        return None

    def _text(key: str) -> str:
        value = raw.get(key)
        if not isinstance(value, str) or not value.strip():
            return ""
        return value.strip()[:_AMBIGUITY_MAX_TEXT]

    window = _text("window")
    reference_date = _text("reference_date")
    if not window or not reference_date:
        return None
    return {
        "kind": kind.strip(),
        "window": window,
        "reference_date": reference_date,
        "date_field": _text("date_field"),
        "calendar": _text("calendar"),
        "timezone": _text("timezone"),
    }


def parse_ambiguity(raw: Any) -> list[dict[str, Any]]:
    """Normalise the optional planner ``ambiguity`` list.

    A present value must be a list: accepting another container after bracket
    repair could discard query clauses nested inside it. Structured text values
    and nested list entries fail before cleanup; malformed scalar entries are
    dropped. Every kept entry has string
    ``term``/``chosen``/``reason`` and a list of string ``alternatives``, bounded
    in size so a runaway response cannot bloat the persisted plan or the
    narrator/judge prompts.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ToolCallParseError("ambiguity must be a list.")
    for entry in raw:
        if isinstance(entry, list):
            raise ToolCallParseError("ambiguity entries cannot be lists.")
        if isinstance(entry, dict):
            _check_metadata_fields(
                entry, {"term", "chosen", "alternatives", "reason"}, "ambiguity",
            )
            _check_metadata_text_values(entry, "ambiguity", text_lists=("alternatives",))
    out: list[dict[str, Any]] = []
    for entry in raw[:_AMBIGUITY_MAX_ENTRIES]:
        if not isinstance(entry, dict):
            continue
        term = entry.get("term")
        chosen = entry.get("chosen")
        if not isinstance(term, str) or not term.strip():
            continue
        if not isinstance(chosen, str) or not chosen.strip():
            continue
        alternatives_raw = entry.get("alternatives")
        alternatives = [
            a.strip() for a in (alternatives_raw if isinstance(alternatives_raw, list) else [])
            if isinstance(a, str) and a.strip() and a.strip() != chosen.strip()
        ][:_AMBIGUITY_MAX_ALTERNATIVES]
        reason = entry.get("reason")
        out.append({
            "term": term.strip()[:_AMBIGUITY_MAX_TEXT],
            "chosen": chosen.strip()[:_AMBIGUITY_MAX_TEXT],
            "alternatives": alternatives,
            "reason": (reason.strip()[:_AMBIGUITY_MAX_TEXT] if isinstance(reason, str) else ""),
        })
    return out


def parse_currency_warnings(raw: Any) -> list[dict[str, Any]]:
    """Normalise the optional planner ``currency_warnings`` list.

    A present value must be a list for the same query-clause preservation rule
    as :func:`parse_ambiguity`. Structured text values and nested list entries
    fail before cleanup; malformed scalar entries are dropped.
    Every kept entry has a non-empty string ``measure`` and string
    ``currency_dimension``/``reason``, bounded in count and length.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ToolCallParseError("currency_warnings must be a list.")
    for entry in raw:
        if isinstance(entry, list):
            raise ToolCallParseError("currency_warnings entries cannot be lists.")
        if isinstance(entry, dict):
            _check_metadata_fields(
                entry, {"measure", "currency_dimension", "reason"}, "currency_warnings",
            )
            _check_metadata_text_values(entry, "currency_warnings")
    out: list[dict[str, Any]] = []
    for entry in raw[:_AMBIGUITY_MAX_ENTRIES]:
        if not isinstance(entry, dict):
            continue
        measure = entry.get("measure")
        if not isinstance(measure, str) or not measure.strip():
            continue
        dimension = entry.get("currency_dimension")
        reason = entry.get("reason")
        out.append({
            "measure": measure.strip()[:_AMBIGUITY_MAX_TEXT],
            "currency_dimension": (
                dimension.strip()[:_AMBIGUITY_MAX_TEXT] if isinstance(dimension, str) else ""
            ),
            "reason": (reason.strip()[:_AMBIGUITY_MAX_TEXT] if isinstance(reason, str) else ""),
        })
    return out


def _parse_describe_model(body: dict[str, Any]) -> DescribeModelToolCall:
    _reject_unsupported_catalogue_scope(
        body, "describe_model", "model_id", extra_allowed={"answer", "question_pattern", "topic"},
    )
    model_id = body.get("model_id")
    if not isinstance(model_id, str) or not model_id:
        raise ToolCallParseError("describe_model.model_id missing or not a string.")
    question_pattern = _parse_question_pattern(body.get("question_pattern"))
    topic = body.get("topic")
    if topic is not None and (
        not isinstance(topic, str) or topic not in {"identity", "usage", "model", "models"}
    ):
        raise ToolCallParseError("describe_model.topic must be identity, usage, model or models.")
    if topic is not None and question_pattern is not None:
        raise ToolCallParseError("describe_model orientation must omit question_pattern.")
    answer = body.get("answer")
    if (
        (not isinstance(answer, str) or not answer.strip())
        and question_pattern is None and topic is None
    ):
        raise ToolCallParseError("describe_model.answer missing or empty.")
    return DescribeModelToolCall(
        model_id=model_id,
        answer=answer.strip() if isinstance(answer, str) else "",
        question_pattern=question_pattern,
        topic=topic,
    )


_PRESENT_RESULT_PRESENTATIONS = frozenset({"table", "chart", "auto"})


def _parse_present_result(body: dict[str, Any]) -> PresentResultToolCall:
    """A presentation-only follow-up cannot carry analytical scope.

    Any scope key means the user changed what the answer means; that is a
    semantic follow-up and must be planned as a new ``query``.
    """
    unsupported = [
        key for key, value in body.items()
        if key != "presentation" and value not in (None, [], {}, "")
    ]
    if unsupported:
        raise ToolCallParseError(
            _PARSER_FEEDBACK["parser_present_result_scope"].format(
                fields=", ".join(sorted(unsupported)),
            ),
            diagnostic="Unsupported present_result scope",
        )
    presentation = body.get("presentation") or "auto"
    if not isinstance(presentation, str) or presentation not in _PRESENT_RESULT_PRESENTATIONS:
        raise ToolCallParseError("present_result.presentation must be table, chart or auto.")
    return PresentResultToolCall(presentation=presentation)


def _parse_clarify(body: dict[str, Any]) -> ClarifyToolCall:
    q = body.get("question")
    if not isinstance(q, str) or not q.strip():
        raise ToolCallParseError("clarify.question must be a non-empty string.")
    return ClarifyToolCall(question=q.strip())


def _parse_refuse(body: dict[str, Any]) -> RefuseToolCall:
    reason = body.get("reason")
    if reason not in _PLANNER_REFUSAL_REASONS:
        reason = "other"
    message = body.get("message")
    if not isinstance(message, str) or not message.strip():
        raise ToolCallParseError("refuse.message must be a non-empty string.")
    return RefuseToolCall(reason=reason, message=message.strip())


_STEP_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,29}$")




def _reject_unsupported_catalogue_scope(
    body: dict[str, Any],
    tool: str,
    identity_key: str,
    *,
    extra_allowed: set[str] | None = None,
) -> None:
    """A specialized tool must not silently discard structured analytical scope."""
    # Validate informational metadata for every specialized consumer here,
    # rather than relying on each individual parser to remember it. During
    # missing-wrapper recovery malformed metadata can absorb real query scope.
    _validate_specialized_metadata(body, tool)
    allowed = {
        "model_id", identity_key, "chart_type", "ambiguity",
        "currency_warnings", *(extra_allowed or set()),
    }
    unsupported = [key for key, value in body.items() if key not in allowed and value not in (None, [], {}, "")]
    if unsupported:
        raise ToolCallParseError(
            _PARSER_FEEDBACK["parser_specialized_tool_scope"].format(
                tool=tool,
                fields=", ".join(sorted(unsupported)),
            ),
            diagnostic=f"Unsupported {tool} scope",
        )


def _parse_evaluate_kpi(body: dict[str, Any]) -> EvaluateKpiToolCall:
    _reject_unsupported_catalogue_scope(
        body, "evaluate_kpi", "kpi_id", extra_allowed={"question_pattern"},
    )
    model_id = body.get("model_id")
    if not isinstance(model_id, str) or not model_id:
        raise ToolCallParseError("evaluate_kpi.model_id missing or not a string.")
    kpi_id = body.get("kpi_id")
    if not isinstance(kpi_id, str) or not kpi_id:
        raise ToolCallParseError("evaluate_kpi.kpi_id missing or not a string.")
    return EvaluateKpiToolCall(
        model_id=model_id,
        kpi_id=kpi_id,
        question_pattern=_parse_question_pattern(body.get("question_pattern")),
    )


def _parse_preview_named_set(body: dict[str, Any]) -> PreviewNamedSetToolCall:
    _reject_unsupported_catalogue_scope(body, "preview_named_set", "named_set_id")
    model_id = body.get("model_id")
    if not isinstance(model_id, str) or not model_id:
        raise ToolCallParseError("preview_named_set.model_id missing or not a string.")
    named_set_id = body.get("named_set_id")
    if not isinstance(named_set_id, str) or not named_set_id:
        raise ToolCallParseError("preview_named_set.named_set_id missing or not a string.")
    return PreviewNamedSetToolCall(model_id=model_id, named_set_id=named_set_id)


def _parse_suggest_aggregate(body: dict[str, Any]) -> SuggestAggregateToolCall:
    _reject_unsupported_catalogue_scope(
        body, "suggest_aggregate", "measures",
        extra_allowed={"dimensions", "description"},
    )
    model_id = body.get("model_id")
    if not isinstance(model_id, str) or not model_id:
        raise ToolCallParseError("suggest_aggregate.model_id missing or not a string.")
    measures = body.get("measures") or []
    dimensions = body.get("dimensions") or []
    if not isinstance(measures, list) or not all(isinstance(m, str) for m in measures):
        raise ToolCallParseError("suggest_aggregate.measures must be list[str].")
    if not isinstance(dimensions, list) or not all(isinstance(d, str) for d in dimensions):
        raise ToolCallParseError("suggest_aggregate.dimensions must be list[str].")
    if not measures:
        raise ToolCallParseError("suggest_aggregate needs at least one measure.")
    if not dimensions:
        raise ToolCallParseError("suggest_aggregate needs at least one dimension.")
    description = body.get("description", "")
    return SuggestAggregateToolCall(
        model_id=model_id,
        measures=[str(m) for m in measures],
        dimensions=[str(d) for d in dimensions],
        description=str(description),
    )


def fallback_refuse(message: str) -> RefuseToolCall:
    return RefuseToolCall(reason="internal_error", message=message)


def is_query(call: Optional[ToolCall]) -> bool:
    return isinstance(call, QueryToolCall)
