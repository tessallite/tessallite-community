"""Citation chip data emission per spec §5 / B2.3.

After a query returns rows, we emit one citation per resolved measure /
dimension involved in the answer. Stable ids (per H5) come from the
Measure/Dimension UUIDs in tess; display name is the canonical name the
binder accepted. Each citation may carry a `value` (the measure value
from an unambiguous single-row result) so the chip can render the headline figure inline.

Bug-8181 (checkable citations) / Bug-8370 lane L3 — a citation chip that only
carries kind/id/name/value is a semantic label, not a *checkable* citation: the
external review (F-104-04) found a user "cannot use them to verify the metric
definition ... or the exact supporting slice." Each citation now also carries:

- ``definition``: the measure/dimension's published business description,
  as resolved by the model service for the calling persona,
  so the provenance dialog can answer "what does this field mean" without a
  second lookup.
- ``route_type``: the route (aggregate | pocket | source) that served the
  value, threaded through from ``QueryExecution.route_type`` by the caller.
- ``filter_grain``: a human-readable summary of the WHERE filters and GROUP
  BY grain that produced the value (``describe_filter_grain`` below), so the
  citation states the exact supporting slice rather than a bare number.

``filter_grain`` is generated, data-dependent prose describing THIS query
(e.g. "Filtered by country = US · Grouped by month") — the same class of
server-generated content as narration text or a refusal message, not static
UI chrome. It is intentionally plain English (generated text is English, see
architecture_conversational-agent.md, "Clients and operator screens") and is NOT an i18n
UI key; the surrounding dialog LABELS ("Definition", "Filters and grouping
applied", ...) are the i18n-governed strings, added to shared-chat.json.

Round-2 fix (F-L3-R1-02): the first cut only described the legacy flat
``{name, op, value}`` WHERE shape. Structured predicates
(``QueryToolCall.where_refs`` — function-on-column, column-to-column, OR/NOT,
ratio-of-aggregates) are an equally supported production input
(``tools/spec.py``); silently omitting them let a genuinely filtered query
render as "unfiltered" in the provenance dialog — a false statement about
the business, not merely an incomplete one. ``describe_filter_grain`` now
walks the SAME typed AST the query executes from (``tools/expressions.py``)
with a human-readable formatter (never raw SQL — ``render``/``render_predicate``
quote identifiers and emit SQL keywords, which is a technical detail, not a
consumer-facing summary), and both HAVING clauses now widen the described
slice for the same reason a WHERE clause does. The one invariant that must
never break: if a WHERE/HAVING entry EXISTS (flat or structured) but this
formatter cannot describe it, the result must say so explicitly rather than
silently reading as "no filter."
"""
from __future__ import annotations

from typing import Any
from uuid import UUID

import httpx

from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.middleware.internal_bypass import internal_request_headers
from src.tools.expressions import (
    Arith,
    BoolOp,
    Case,
    Comparison,
    ExprNode,
    FieldRef,
    FuncCall,
    Literal,
    NotPred,
    PredNode,
    PredRef,
)

# Symbols for the flat {name, op, value} WHERE shape built by exec/query.py's
# build_sql (op defaults to "eq"), and reused below for the structured
# Comparison.op vocabulary (both use the same op names). Kept local to this
# module rather than imported from exec/query.py: that module's
# `_filter_to_sql` renders SQL fragments (quoted identifiers, SQL literals);
# this renders a short English phrase for a human. Same vocabulary, different
# job — importing one into the other would couple a UI-facing formatter to a
# SQL-quoting internal.
_FILTER_OP_SYMBOLS: dict[str, str] = {
    "eq": "=",
    "neq": "≠",
    "gt": ">",
    "gte": "≥",
    "lt": "<",
    "lte": "≤",
    "like": "like",
}

_ARITH_SYMBOLS: dict[str, str] = {"add": "+", "sub": "-", "mul": "*", "div": "/"}

# Bug-8181 (F-L3-R1-02) — the safety net. Any WHERE/HAVING entry that exists
# but that this formatter cannot describe (a malformed flat entry, or,
# defensively, a future/unrecognised structured node shape) renders as this
# marker rather than being dropped, so the citation NEVER reads as
# "unfiltered" when a filter genuinely applies. "view trace" points the user
# at the routed SQL / semantic query, which always has the exact predicate.
UNDESCRIBED_FILTER_TEXT = "additional filters applied — view trace"

# Attribution evidence on a measure citation: its value was read from the one
# returned output that the router (or the direct projection) binds to that
# measure, in a complete one-row answer. ``public_citations`` requires it.
VALUE_SOURCE_OUTPUT = "bound_output"


def _describe_filter(f: dict[str, Any]) -> str | None:
    """Render one flat ``{name, op, value}`` WHERE/HAVING entry as a short
    phrase. Returns ``None`` for an entry with no usable field name (a
    malformed entry, not a describable filter)."""
    name = f.get("name")
    if not isinstance(name, str) or not name:
        return None
    op = str(f.get("op") or "eq").lower()
    value = f.get("value")
    if op == "is_null":
        return f"{name} is null"
    if op == "is_not_null":
        return f"{name} is not null"
    if op == "between" and isinstance(value, (list, tuple)) and len(value) == 2:
        return f"{name} between {value[0]} and {value[1]}"
    if op == "in" and isinstance(value, list) and value:
        return f"{name} in ({', '.join(str(v) for v in value)})"
    symbol = _FILTER_OP_SYMBOLS.get(op, op)
    return f"{name} {symbol} {value}"


def _describe_literal(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class _UndescribableNode(Exception):
    """Internal signal only — never escapes this module. Raised when a
    structured expression/predicate node is a shape ``_describe_expr``/
    ``_describe_predicate`` does not recognise (Python's ``Union`` alias
    for ``ExprNode``/``PredNode`` is not enforced at runtime, so a future
    node type or a construction bug could reach here). ``_describe_clause``
    catches this and falls the WHOLE clause back to
    ``UNDESCRIBED_FILTER_TEXT`` — never a partial description that silently
    drops the one predicate it could not name, and never ``None`` (which
    would read as "no filter" for a clause that demonstrably has one)."""


def _describe_expr(node: ExprNode) -> str:
    """Render a structured scalar expression node as human-readable text —
    NEVER SQL (no quoted identifiers, no SQL keywords): this is a
    consumer-facing citation summary, not a technical trace."""
    if isinstance(node, FieldRef):
        return node.name
    if isinstance(node, Literal):
        return _describe_literal(node.value)
    if isinstance(node, FuncCall):
        args = ", ".join(_describe_expr(a) for a in node.args)
        return f"{node.fn}({args})"
    if isinstance(node, Arith):
        symbol = _ARITH_SYMBOLS.get(node.op, node.op)
        return f"({_describe_expr(node.left)} {symbol} {_describe_expr(node.right)})"
    if isinstance(node, Case):
        return "a computed expression"
    raise _UndescribableNode(f"unrecognised expression node: {node!r}")


def _describe_predicate(node: PredNode) -> str:
    """Render a structured WHERE/HAVING predicate node as human-readable
    text. Same contract as ``_describe_expr`` — raises ``_UndescribableNode``
    rather than guessing at an unrecognised shape."""
    if isinstance(node, BoolOp):
        joiner = " and " if node.op == "and" else " or "
        return "(" + joiner.join(_describe_predicate(a) for a in node.args) + ")"
    if isinstance(node, NotPred):
        return f"not ({_describe_predicate(node.arg)})"
    if isinstance(node, Comparison):
        left = _describe_expr(node.left)
        op = node.op
        if op == "is_null":
            return f"{left} is null"
        if op == "is_not_null":
            return f"{left} is not null"
        if op == "in":
            items = ", ".join(_describe_expr(v) for v in (node.right or ()))
            return f"{left} in ({items})"
        if op == "between":
            lo, hi = node.right
            return f"{left} between {_describe_expr(lo)} and {_describe_expr(hi)}"
        symbol = _FILTER_OP_SYMBOLS.get(op, op)
        return f"{left} {symbol} {_describe_expr(node.right)}"
    raise _UndescribableNode(f"unrecognised predicate node: {node!r}")


def _describe_clause(
    flat: list[dict[str, Any]] | None,
    structured: list[PredRef] | None,
) -> str | None:
    """Describe one clause (WHERE or HAVING): every flat entry plus every
    structured predicate, joined with "; ". Returns ``None`` only when the
    clause has NO entries at all (flat or structured) — never when entries
    exist but some could not be described (see ``UNDESCRIBED_FILTER_TEXT``).
    If ANY structured predicate cannot be described, the WHOLE clause falls
    back to the explicit marker rather than a partial description that
    silently drops the one it could not name."""
    had_entry = bool(flat) or bool(structured)
    phrases: list[str] = []

    for f in flat or []:
        d = _describe_filter(f)
        if d:
            phrases.append(d)

    for ref in structured or []:
        try:
            phrases.append(_describe_predicate(ref.node))
        except _UndescribableNode:
            return UNDESCRIBED_FILTER_TEXT

    if phrases:
        return "; ".join(phrases)
    if had_entry:
        return UNDESCRIBED_FILTER_TEXT
    return None


def describe_filter_grain(
    where: list[dict[str, Any]] | None,
    dimensions: list[str] | None,
    *,
    where_refs: list[PredRef] | None = None,
    having: list[dict[str, Any]] | None = None,
    having_refs: list[PredRef] | None = None,
) -> str | None:
    """Human-readable summary of the WHERE/HAVING filters and the GROUP BY
    grain that produced a citation's value (Bug-8181 — "the exact supporting
    slice"). Returns ``None`` only when the query had no filter, no HAVING,
    and no grain at all (a genuinely unfiltered, ungrouped total) — a query
    that WAS filtered always says so, even via the ``UNDESCRIBED_FILTER_TEXT``
    fallback for a shape this formatter cannot fully describe.

    Both the legacy flat ``{name, op, value}`` shape and the structured
    predicate AST (``where_refs``/``having_refs`` — function-on-column,
    column-to-column, OR/NOT, ratio-of-aggregates) are described. HAVING is
    included because it narrows the same result rows a WHERE clause narrows
    (e.g. ``HAVING SUM(amount) > 1000`` is as much "the exact supporting
    slice" as a WHERE predicate)."""
    parts: list[str] = []

    where_desc = _describe_clause(where, where_refs)
    if where_desc:
        parts.append("Filtered by " + where_desc)

    having_desc = _describe_clause(having, having_refs)
    if having_desc:
        parts.append("Having " + having_desc)

    if dimensions:
        parts.append("Grouped by " + ", ".join(dimensions))

    return " · ".join(parts) if parts else None


def public_citations(
    citations: list, *, query_result_rows: int | None, result_meta: dict | None = None,
) -> list:
    """Release only what a saved answer establishes about each citation.

    Older definitions can contain authoring formulas, so only published
    descriptions are replayed. A measure value is the citation's headline only
    when three things are established: the answer returned one row, its
    result metadata records it as complete (missing or unknown completeness
    establishes nothing), and the value carries ``VALUE_SOURCE_OUTPUT``, which
    ``build_citations`` sets only when it read the value from the one returned
    output bound to that measure. Older turns cited the first group of a
    grouped answer or read a value by output alias, so an unmarked value may
    belong to another measure. A saved sample does not establish the row
    count. The saved result rows are not changed.
    """
    meta = result_meta if isinstance(result_meta, dict) else {}
    rows = query_result_rows if query_result_rows is not None else meta.get("rows_returned")
    single_row = type(rows) is int and rows == 1 and meta.get("completeness") == "complete"
    public = []
    for item in citations:
        if isinstance(item, dict):
            if item.get("definition") and item.get("definition_source") != "description":
                item = {**item, "definition": None}
            if (
                item.get("kind") == "measure"
                and item.get("value") is not None
                and not (single_row and item.get("value_source") == VALUE_SOURCE_OUTPUT)
            ):
                item = {**item, "value": None}
        public.append(item)
    return public


async def build_citations(
    project_id: UUID,
    model_id: UUID,
    measure_names: list[str],
    dimension_names: list[str],
    rows: list[dict[str, Any]],
    *,
    jwt_token: str,
    scope_params: list[tuple[str, str]],
    route_type: str | None = None,
    filter_grain: str | None = None,
    output_measure_ids: dict[str, str] | None = None,
    direct_measure_names: dict[str, str] | None = None,
    cache_status: str | None = None,
    cached_parts: bool = False,
    freshness: dict[str, Any] | None = None,
    narrowed_by_row_security: bool = False,
    persona_defaults_applied: bool = False,
) -> list[dict[str, Any]]:
    """Use the same scoped lists as definitions/resolve, once per family.

    Measure outputs are attributed only through the router's measure ids or
    the agent's own direct projection, never by matching column names.
    """
    if not jwt_token:
        return []
    base = f"{get_settings().MODEL_SERVICE_URL}/api/v1/projects/{project_id}/models/{model_id}"
    headers = {"Authorization": f"Bearer {jwt_token}", **internal_request_headers()}
    provenance = {
        "definition_source": "description",
        "route_type": route_type,
        "filter_grain": filter_grain,
        "cache_status": cache_status,
        "cached_parts": cached_parts,
        "freshness": freshness,
        "narrowed_by_row_security": narrowed_by_row_security,
        "persona_defaults_applied": persona_defaults_applied,
    }
    row = rows[0] if len(rows) == 1 else {}
    by_id = output_measure_ids is not None
    projections = output_measure_ids if by_id else (direct_measure_names or {})
    projected_ids = set(projections.values()) if by_id else set()
    citations: list[dict[str, Any]] = []
    timeout = system_snapshot_get("metadata.field_surface_timeout_seconds")
    async with httpx.AsyncClient(timeout=timeout) as client:
        for kind, names in (("measure", measure_names), ("dimension", dimension_names)):
            wanted_ids = projected_ids if kind == "measure" else set()
            if not names and not wanted_ids:
                continue
            try:
                response = await client.get(f"{base}/{kind}s", headers=headers, params=scope_params)
                response.raise_for_status()
                fields = response.json()
            except (httpx.HTTPError, ValueError):
                # Optional provenance must never fall back to an unscoped snapshot.
                continue
            if not isinstance(fields, list):
                continue
            for field in fields:
                if (not isinstance(field, dict) or not field.get("id") or not field.get("name")
                        or field.get("is_invalid")):
                    continue
                name, field_id = field["name"], str(field["id"])
                if name not in names and field_id not in wanted_ids:
                    continue
                definition = field.get("effective_description")
                citation = {
                    "kind": kind,
                    "id": field_id,
                    "name": name,
                    "display_name": field.get("display_name") or name,
                    "value": None,
                    "definition": (definition.strip() or None) if isinstance(definition, str) else None,
                    **provenance,
                }
                if kind == "measure":
                    identity = field_id if by_id else name
                    outputs = [key for key, bound in projections.items() if bound == identity and key in row]
                    attributed = len(outputs) == 1
                    citation["value"] = row[outputs[0]] if attributed else None
                    citation["value_source"] = VALUE_SOURCE_OUTPUT if attributed else None
                citations.append(citation)
    return citations
