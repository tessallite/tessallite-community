"""Canonical filter-operator contract for the JSON query APIs.

This module is the SINGLE source of truth for the filter vocabulary
accepted by every JSON query surface (``/api/v1/plugin/execute``,
``/api/v1/headless/query``) and emitted by every JSON client (Excel
add-in Report Builder — batch B11 adopts this contract client-side).

Wire shape (one filter object)::

    {
      "dimension": "<semantic dimension name>",   # required
      "operator":  "<operator>",                  # default "eq"
      "value":     <scalar>,                      # scalar operators
      "values":    [<v1>, <v2>, ...]              # list operators
    }

Canonical operators match the rewriter vocabulary in
``src/rewrite/conditions.py::_render_condition`` and the shared schema's
``PERSONA_FILTER_OPERATORS``.

    ==============  =======  ===========================================
    operator        payload  semantics
    ==============  =======  ===========================================
    eq              scalar   equal
    neq             scalar   not equal
    gt gte lt lte   scalar   numeric / lexicographic comparison
    like            scalar   SQL LIKE — caller supplies the pattern
                             (wildcards ``%`` / ``_`` are NOT escaped)
    not_like        scalar   SQL NOT LIKE — caller supplies the pattern
    in              list     member of (>= 1 value required)
    not_in          list     not member of (>= 1 value required)
    between         list     inclusive range (exactly 2 values required)
    is_null         none     IS NULL
    is_not_null     none     IS NOT NULL
    ==============  =======  ===========================================

Accepted aliases, normalized server-side (Cube-style vocabulary used by
the Excel add-in Report Builder):

    ne          -> neq
    equals      -> eq
    notEquals   -> neq
    set         -> in
    inDateRange -> between
    contains    -> like, value wrapped as ``%<value>%``; any percent,
                   underscore or backslash INSIDE the user's value is
                   backslash-escaped so literal text matches literally, and the
                   filter carries ``like_escape='\\'`` so the renderer emits an
                   explicit ``ESCAPE '\'`` clause that is portable across
                   dialects (Bug-6383). (``like`` is the raw pattern-passthrough
                   operator for callers who want wildcards — no ESCAPE clause.)
    notContains -> not_like, value wrapped as ``%<value>%`` with the same
                   wildcard escaping and ``ESCAPE`` clause as ``contains``
                   ("Not Contains").

Scalar operators accept exactly one operand in either ``value`` or a
single-element ``values`` list (the add-in only sends ``values``).
Use ``is_null`` / ``is_not_null`` for null checks.
For null checks, omit the operand or send the unused-field defaults
(``value: null`` and ``values: []``).
"""
from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from typing import Any

from fastapi import HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from shared.filter_member_limit import FilterMemberLimitError, require_filter_member_limit

from src.api.error_detail import client_bind_error_detail
from src.ir.logical_query import (
    InvalidBetweenBoundsError, LogicalFilter, LogicalMeasurePredicate, SemanticBindingError,
)


class StrictModel(BaseModel):
    """Base for every PUBLIC JSON request-contract object.

    Bug-7997 / F-027-01 [CRITICAL]: the headless and plugin request models
    inherited Pydantic's default ``extra="ignore"``, so a misspelled optional
    field (``dimentions``, ``filterz``, ``persona``, ``order_bye`` ...) was
    silently DROPPED and the query ran with the field's default — a customer
    asking for a filtered / grouped result silently received an unfiltered
    grand total, then presented it as the requested answer.

    ``extra="forbid"`` makes an unknown field a 422 that names the field, so a
    client's intent can never be silently reinterpreted. Applied to every wire
    contract object (filter, order-by, request body) so no surface can drift.
    """

    model_config = ConfigDict(extra="forbid")


def project_ids_match(a: Any, b: Any) -> bool:
    """True when two project identifiers denote the SAME project.

    Bug-6382 [SECURITY/correctness]: the JSON query surfaces
    (``/headless/query``, ``/plugin/execute``) compared ``model.project_id``
    against the request ``project_id`` with a raw, case-SENSITIVE string
    equality. Project ids are UUIDs, whose canonical hex is case-insensitive, so
    a client sending an upper-case (or braced) variant of the CORRECT project id
    was wrongly rejected with a 403 (the contract's project scoping is otherwise
    redundant with ``load_authorized_model``, so this false reject was its only
    live effect). Compare as UUIDs when both parse; fall back to a
    case-insensitive, stripped string compare otherwise. A missing/empty id on
    either side never matches (fail closed).
    """
    if a is None or b is None:
        return False
    sa, sb = str(a).strip(), str(b).strip()
    if not sa or not sb:
        return False
    try:
        return uuid.UUID(sa) == uuid.UUID(sb)
    except (ValueError, AttributeError, TypeError):
        return sa.casefold() == sb.casefold()


def validate_uuid_id(value: Any, *, field_name: str) -> str:
    """Return ``value`` as a string if it is a well-formed UUID, else raise 400.

    Bug-6381: a malformed (non-UUID) ``project_id`` / ``model_id`` on the JSON
    query surfaces (``/headless/query``, ``/plugin/execute``) flowed unchecked
    into ``shared.auth.project_access._as_uuid`` (``UUID(str(value))``), whose
    uncaught ``ValueError`` surfaced as an opaque HTTP 500 (and, downstream, an
    asyncpg ``InvalidTextRepresentation`` on ``db.get(Model, ...)``). Guarding
    the parse at the request boundary turns bad client input into a clean 400
    with no server-error / stack-trace leak. The id is validated but returned
    unchanged so existing case/format handling downstream is untouched.
    """
    try:
        uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid {field_name}: must be a UUID.",
        )
    return str(value)


# Canonical vocabulary — mirrors src/rewrite/conditions.py::_render_condition.
CANONICAL_OPERATORS: frozenset[str] = frozenset({
    "eq", "neq", "gt", "gte", "lt", "lte",
    "in", "not_in", "between", "like", "not_like",
    "is_null", "is_not_null",
})

# Aliases accepted on the wire and normalized before binding.
# "contains"/"notContains" additionally wrap the value in %...% (see
# _scalar_value).
OPERATOR_ALIASES: dict[str, str] = {
    "ne": "neq",
    "equals": "eq",
    "notEquals": "neq",
    "set": "in",
    "inDateRange": "between",
    "contains": "like",
    "notContains": "not_like",
}

ACCEPTED_OPERATORS: list[str] = sorted(CANONICAL_OPERATORS | set(OPERATOR_ALIASES))

_SCALAR_OPERATORS = frozenset({"eq", "neq", "gt", "gte", "lt", "lte", "like", "not_like"})
_LIST_OPERATORS = frozenset({"in", "not_in"})
_NULL_OPERATORS = frozenset({"is_null", "is_not_null"})


class SemanticFilter(StrictModel):
    """One filter predicate in the canonical JSON query contract.

    Strict (F-027-01): an unknown filter property (``dimensio``, ``op``,
    ``vals`` ...) is a 422, never silently dropped into a weaker predicate."""

    dimension: str = Field(description="Semantic dimension name to filter on.")
    operator: str = Field(
        default="eq",
        description=(
            "Filter operator. Canonical: "
            + ", ".join(sorted(CANONICAL_OPERATORS))
            + ". Accepted aliases (normalized server-side): "
            + ", ".join(sorted(OPERATOR_ALIASES))
            + "."
        ),
        json_schema_extra={"enum": ACCEPTED_OPERATORS},
    )
    value: Any = Field(
        default=None,
        description="Scalar payload for eq/neq/gt/gte/lt/lte/like.",
    )
    values: list[Any] = Field(
        default_factory=list,
        description=(
            "List payload for in/not_in (>= 1 value) and between "
            "(exactly 2 values). For scalar operators send exactly one "
            "element and omit value."
        ),
    )


class SemanticMeasureFilter(StrictModel):
    """A grouped-value predicate in the plugin semantic-query contract.

    Measure predicates use the stable deployed measure id rather than a UI
    caption. ``effective_aggregation`` is carried by the producer for
    observability; binding remains authoritative and derives the effective
    value from the deployed measure definition.
    """

    measure_id: str = Field(
        min_length=1,
        description="Stable semantic measure id to filter after grouping.",
    )
    operator: str = Field(default="eq")
    value: Any = Field(
        default=None,
        description="Scalar payload for comparison and LIKE operators.",
    )
    values: list[Any] = Field(
        default_factory=list,
        description=(
            "List payload for in/not_in and between. For scalar operators "
            "send exactly one element and omit value."
        ),
    )
    effective_aggregation: str = Field(
        min_length=1,
        description="Producer-carried aggregation identity; deployed metadata wins.",
    )


def _reject(detail: str | SemanticBindingError | FilterMemberLimitError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=detail if isinstance(detail, str) else client_bind_error_detail(detail),
    )


def _scalar_value(f: SemanticFilter, op: str, raw_op: str) -> Any:
    """Resolve the single operand of a scalar filter."""
    if len(f.values) > 1:
        raise _reject(
            f"Filter operator {raw_op!r} on {f.dimension!r} requires exactly one "
            "value (use 'in' / 'not_in' for multiple values)."
        )
    value = f.values[0] if f.values else f.value
    if value is None:
        raise _reject(
            f"Filter operator {raw_op!r} on {f.dimension!r} requires a value "
            "(use 'is_null' / 'is_not_null' for null checks)."
        )
    # Bug-6048: scalar operators require a scalar payload. A list/dict value
    # (e.g. {"operator":"eq","value":["US"]}) would otherwise pass through and
    # render as one stringified, never-matching literal on text columns — the
    # same silently-degenerate class as Bug-5971 / FILTER_FINDING_01. Reject it
    # loudly rather than return wrong (empty) results.
    if isinstance(value, (list, tuple, dict, set)):
        raise _reject(
            f"Filter operator {raw_op!r} on {f.dimension!r} requires a scalar "
            "value — lists or objects are not accepted (use 'in' / 'not_in' "
            "for multiple values)."
        )
    if raw_op in ("contains", "notContains"):
        # "contains"/"notContains" carry end-user TEXT (not a pattern): escape
        # LIKE wildcards inside the value so e.g. "100%" matches the literal
        # string "100%" instead of any string starting with "100".
        # Backslash is PostgreSQL's default LIKE escape character (the
        # primary execution dialect of this stack); callers who want raw
        # wildcard patterns use the "like" / raw-pattern operators instead.
        # Escape LIKE wildcards so end-user text is treated as a literal
        # pattern. Backslash is PostgreSQL's default LIKE escape character
        # (the primary execution dialect of this stack). Per SQL rule 1,
        # only standard LIKE metacharacters (%, _) are escaped here in the
        # connector-agnostic producer. Dialect-specific metacharacters
        # (e.g. SQL Server's ``[`` character class) are handled at the
        # dialect render boundary.
        escaped = (
            str(value)
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        return f"%{escaped}%"
    return value


def build_logical_filters(filters: list[SemanticFilter]) -> list[LogicalFilter]:
    """Translate a request's member filters and apply the member limit per field."""
    result = _translate_filters(filters)
    selected: dict[str, set[Any]] = {}
    for item in result:
        if item.operator in _LIST_OPERATORS:
            selected.setdefault(item.dimension_name, set()).update(item.value)
    for field, members in selected.items():
        try:
            require_filter_member_limit(field, members)
        except FilterMemberLimitError as exc:
            raise _reject(exc) from exc
    return result


def _translate_filters(filters: list[SemanticFilter]) -> list[LogicalFilter]:
    """Validate and translate wire filters into ``LogicalFilter`` objects.

    Fail-loud contract: unknown operators, missing scalar values, empty
    in/not_in lists, null or non-scalar members inside in/not_in lists or
    between bounds, conflicting operand fields, operands for null checks, and
    non-2-element between ranges are all 422.
    """
    result: list[LogicalFilter] = []
    for f in filters:
        raw_op = f.operator
        op = OPERATOR_ALIASES.get(raw_op, raw_op)
        if op not in CANONICAL_OPERATORS:
            raise _reject(
                f"Unsupported filter operator: {raw_op!r}. "
                f"Accepted operators: {', '.join(ACCEPTED_OPERATORS)}."
            )
        value: Any
        if op in _NULL_OPERATORS:
            # The plugin query echo includes defaults for the unused fields.
            if f.value is not None or f.values:
                raise _reject(
                    f"Filter operator {raw_op!r} on {f.dimension!r} does not accept an operand."
                )
            value = None
        elif f.value is not None and f.values:
            raise _reject(
                f"Filter operator {raw_op!r} on {f.dimension!r} accepts one operand field. "
                "Send either 'value' or 'values'."
            )
        elif op in _LIST_OPERATORS:
            # Normalize list-in-value symmetrically with the between branch:
            # a list payload sent through the scalar ``value`` field is the
            # member list itself, never wrapped into a nested single-member
            # list (Bug-6047 — the nested list bypassed the null-member guard
            # below and rendered as one stringified, never-matching literal).
            if f.values:
                value = f.values
            elif isinstance(f.value, (list, tuple)):
                value = list(f.value)
            elif f.value is not None:
                value = [f.value]
            else:
                value = []
            if not value:
                raise _reject(
                    f"Filter operator {raw_op!r} requires at least one value"
                )
            # A list containing None is truthy and would slip through to SQL as
            # ``IN (NULL)`` / ``NOT IN (NULL)`` — a predicate that never matches
            # under SQL three-valued NULL comparison semantics, silently
            # returning wrong results (Bug-5971). Reject it loudly.
            if any(v is None for v in value):
                raise _reject(
                    f"Filter operator {raw_op!r} on {f.dimension!r} does not accept "
                    "null members (a null in an IN/NOT IN list never matches under "
                    "SQL NULL comparison semantics) — use 'is_null' / 'is_not_null' "
                    "for null checks."
                )
            # FILTER_FINDING_01: non-scalar members (nested lists / objects)
            # would reach the renderer as one stringified literal — on text
            # columns a syntactically valid, silently never-matching predicate
            # (the same degenerate class as Bug-5971). Members must be scalars.
            if any(isinstance(v, (list, tuple, dict, set)) for v in value):
                raise _reject(
                    f"Filter operator {raw_op!r} on {f.dimension!r} requires "
                    "scalar members — nested lists or objects are not accepted "
                    "(send one flat list of values; use 'is_null' / "
                    "'is_not_null' for null checks)."
                )
        elif op == "between":
            bounds = f.values if f.values else (
                list(f.value) if isinstance(f.value, (list, tuple)) else []
            )
            if len(bounds) != 2:
                raise _reject(InvalidBetweenBoundsError())
            # A null bound renders as ``BETWEEN NULL AND x`` — an all-NULL,
            # never-matching range (Bug-5971). Reject it loudly.
            if any(v is None for v in bounds):
                raise _reject(
                    f"Filter operator 'between' on {f.dimension!r} does not accept "
                    "null bounds (a null range bound never matches under SQL NULL "
                    "comparison semantics) — use 'is_null' / 'is_not_null' for null "
                    "checks."
                )
            # FILTER_FINDING_01: bounds must be scalars for the same reason as
            # in/not_in members — a nested list renders as one stringified,
            # never-matching literal on text columns.
            if any(isinstance(v, (list, tuple, dict, set)) for v in bounds):
                raise _reject(
                    f"Filter operator 'between' on {f.dimension!r} requires "
                    "scalar bounds — nested lists or objects are not accepted."
                )
            value = tuple(bounds)
        else:  # scalar
            value = _scalar_value(f, op, raw_op)
        # Bug-6383: contains/notContains backslash-escape wildcards inside the
        # user's text (see _scalar_value). Tag the filter so the renderer emits
        # an explicit ``ESCAPE '\'`` clause — otherwise the backslash escaping
        # is silently honoured only on PostgreSQL (its default LIKE escape) and
        # matches wrong rows on BigQuery/Spark/SQL Server. Raw ``like`` keeps
        # its wildcard passthrough (like_escape stays None).
        like_escape = "\\" if raw_op in ("contains", "notContains") else None
        result.append(LogicalFilter(
            dimension_name=f.dimension,
            operator=op,
            value=value,
            like_escape=like_escape,
        ))
    return result


def build_logical_measure_filters(
    filters: list[SemanticMeasureFilter],
) -> list[LogicalMeasurePredicate]:
    """Validate plugin measure predicates with the canonical filter rules.

    Reusing the filter translation keeps scalar/list/null/operator behavior
    identical while changing only the semantic identity carried by the IR.
    """
    result: list[LogicalMeasurePredicate] = []
    for measure_filter in filters:
        validated = _translate_filters([
            SemanticFilter(
                dimension=measure_filter.measure_id,
                operator=measure_filter.operator,
                value=measure_filter.value,
                values=measure_filter.values,
            )
        ])[0]
        result.append(
            LogicalMeasurePredicate(
                measure_id=measure_filter.measure_id,
                operator=validated.operator,
                value=validated.value,
                effective_aggregation=measure_filter.effective_aggregation,
                like_escape=validated.like_escape,
            )
        )
    return result


# QueryLog.raw_query is a preview surface (query history in the frontend
# and the MCP get_query_history tool) — cap the canonical representation
# so a pathological filter list cannot bloat the log row.
_RAW_QUERY_MAX_CHARS = 2000

_VALID_ORDER_DIRECTIONS = frozenset({"asc", "desc"})


def normalize_order_by(order_by: list[Any]) -> list[tuple[str, str]]:
    """Validate and normalize semantic JSON ``order_by`` entries.

    F-027-17: both the headless and plugin JSON query surfaces accept the
    same small wire object (``field`` + ``direction``). Keeping direction
    validation here is the single source of truth so one surface cannot
    accept an unsafe or misspelled direction the other rejects (the drift
    that produced F-027-04 / F-027-10). An invalid direction is a 422 —
    only ``asc`` / ``desc`` (case-insensitive) are allowed, so a SQL
    fragment in the direction slot can never reach the rewriter.
    """
    normalized: list[tuple[str, str]] = []
    for item in order_by:
        field = getattr(item, "field", None)
        direction = str(getattr(item, "direction", "asc")).lower()
        if direction not in _VALID_ORDER_DIRECTIONS:
            raise _reject(
                f"Invalid order_by direction: {getattr(item, 'direction', None)!r}. "
                "Must be 'asc' or 'desc'."
            )
        normalized.append((field, direction))
    return normalized


def paging_order(
    order_by: list[tuple[str, str]], dimensions: Sequence[str], offset: int | None,
) -> list[tuple[str, str]]:
    """The order that makes every page of a grouped answer repeatable.

    Without an order a source may return the groups in a different sequence on
    each call, so offset pages can repeat some groups and skip others. A page
    after the first therefore needs ``order_by``. A given order is completed
    with the requested dimensions not already in it, ascending: one answer row
    per dimension combination makes that order total, so equal sort values
    always fall in the same sequence on every page.
    """
    if offset and not order_by:
        raise _reject(
            "offset needs order_by: without an order the source may return rows in a "
            "different sequence on each call, so pages could repeat or skip rows. "
            "Send the same order_by on every page, starting with the first."
        )
    if not order_by:
        return order_by
    ordered = {field for field, _direction in order_by}
    return [*order_by, *((name, "asc") for name in dict.fromkeys(dimensions) if name not in ordered)]


def _canonical_predicate(entry: dict[str, Any], operator: str, value: Any, like_escape: str | None) -> dict[str, Any]:
    """Hash form of one validated predicate: operator, operand and LIKE escape."""
    entry["op"] = operator
    if operator in _SCALAR_OPERATORS:
        entry["v"] = value
        if like_escape is not None:
            entry["like_escape"] = like_escape
    elif operator in _LIST_OPERATORS:
        entry["vs"] = sorted(str(x) for x in value)
    elif operator == "between":
        entry["vs"] = [str(x) for x in value]
    return entry


def semantic_fingerprint(
    *,
    model_id: str,
    measures: list[str],
    dimensions: list[str],
    filters: Sequence[SemanticFilter | LogicalFilter],
    measure_filters: Sequence[SemanticMeasureFilter | LogicalMeasurePredicate] | None = None,
    order_by: list[tuple[str, str]] | None = None,
    limit: Any = None,
    offset: Any = None,
) -> str:
    """Stable semantic-query fingerprint shared by the JSON query APIs.

    F-027-17: headless and plugin previously each hand-rolled an identical
    SHA-256 over ``{model_id, measures, dimensions, filters}``. Centralising
    it here removes the duplication that let the two surfaces drift.

    Paging / sort controls (``order_by`` / ``limit`` / ``offset``) are
    OPTIONAL and omitted by default: the QueryLog / miss-log dedup
    fingerprint must stay page-INDEPENDENT so pages of one query group
    together (F-027-15). Headless result pages use the validated executable
    filters and paging controls to identify the returned rows.
    """
    # Reuse the canonical filter validators so the fingerprint hashes the
    # executable logical predicate (operator, escaped pattern, like_escape)
    # rather than re-implementing wire normalization.
    logical_filters = [
        f if isinstance(f, LogicalFilter) else _translate_filters([f])[0]
        for f in filters
    ]
    payload: dict[str, Any] = {
        "model_id": model_id,
        "measures": sorted(measures),
        "dimensions": sorted(dimensions),
        "filters": [
            _canonical_predicate({"d": f.dimension_name}, f.operator, f.value, f.like_escape)
            for f in logical_filters
        ],
    }
    if measure_filters:
        logical_measure_filters = [
            f if isinstance(f, LogicalMeasurePredicate) else build_logical_measure_filters([f])[0]
            for f in measure_filters
        ]
        payload["measure_filters"] = [
            _canonical_predicate(
                {"m": f.measure_id, "agg": f.effective_aggregation},
                f.operator, f.value, f.like_escape,
            )
            for f in logical_measure_filters
        ]
    if order_by:
        payload["order_by"] = order_by
    if limit is not None:
        payload["limit"] = limit
    if offset:
        payload["offset"] = offset
    text = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def canonical_raw_query(
    *,
    measures: list[str],
    dimensions: list[str],
    filters: list[SemanticFilter],
    measure_filters: list[SemanticMeasureFilter] | None = None,
    order_by: list[tuple[str, str]] | None = None,
    limit: Any = None,
    offset: Any = None,
) -> str:
    """Compact canonical representation of a JSON semantic query.

    B10 round-1 finding 3: headless/plugin queries logged
    ``raw_query=""`` so query history showed blank previews — an admin
    could not see WHAT was asked. This renders the request's semantic
    payload as one compact JSON object (truncated to a sane size; filter
    values are user data of the same sensitivity class as the SQL text
    JDBC queries already log).
    """
    payload = {
        "measures": measures,
        "dimensions": dimensions,
        "filters": [
            {"dimension": f.dimension, "operator": f.operator,
             **({"value": f.value} if f.value is not None else {}),
             **({"values": f.values} if f.values else {})}
            for f in filters
        ],
    }
    if measure_filters:
        payload["measure_filters"] = [
            {
                "measure_id": f.measure_id,
                "operator": f.operator,
                **({"value": f.value} if f.value is not None else {}),
                **({"values": f.values} if f.values else {}),
                "effective_aggregation": f.effective_aggregation,
            }
            for f in measure_filters
        ]
    if order_by:
        payload["order_by"] = [list(o) for o in order_by]
    if limit is not None:
        payload["limit"] = limit
    if offset:
        payload["offset"] = offset
    text = json.dumps(payload, default=str, separators=(",", ":"))
    if len(text) > _RAW_QUERY_MAX_CHARS:
        text = text[:_RAW_QUERY_MAX_CHARS - 3] + "..."
    return text


__all__ = [
    "ACCEPTED_OPERATORS",
    "CANONICAL_OPERATORS",
    "OPERATOR_ALIASES",
    "StrictModel",
    "SemanticFilter",
    "SemanticMeasureFilter",
    "build_logical_filters",
    "build_logical_measure_filters",
    "canonical_raw_query",
    "normalize_order_by",
    "paging_order",
    "project_ids_match",
    "semantic_fingerprint",
]
