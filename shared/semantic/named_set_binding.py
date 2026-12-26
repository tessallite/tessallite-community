"""Reference extraction and probe-query construction for named sets and lists.

SQL generation rule 4 (persona layering): a derivation is visible to a persona
if, and only if, it BINDS over that persona's model query. For a named set the
derivation is its MDX expression (or, for a Tessallite Named List, its builder
definition); the probe query built here is the model query that expression sits
on top of:

    SELECT <referenced dimensions>, <aggregated referenced measures>
    FROM   <model relation>
    GROUP BY <referenced dimensions>

The caller submits that probe to the query-router's own persona-scoped path
(``POST /api/v1/explain`` with the caller's ``persona_id``); a 2xx means the set
binds for that persona and may be advertised and executed, anything else means
it does not. This module deliberately holds NO policy: it only says which model
objects a set references and what query would exercise them, so model-service,
agent-service and any future consumer reach the same verdict from one primitive
instead of three private token scans (audit rows A18, A39, A46; Bug-9877).

Reference extraction fails CLOSED by construction: every candidate it returns
must be resolvable to a real model dimension or measure by the caller, and a
candidate that resolves to neither hides the set. That is the opposite of the
bracket-token scan this replaces, which left an unresolvable token VISIBLE and
never looked at the ranking measure inside ``TopCount(...)`` at all.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from sqlglot import exp

from shared.connector_qualify import identifier_node
from shared.schemas.measure_kinds import default_aggregation
from shared.semantic.sql_nodes import call, fragment, render

log = logging.getLogger(__name__)

__all__ = [
    "NamedSetReferences",
    "NamedSetSurface",
    "aggregate_expression",
    "build_probe_for_named_set",
    "extract_named_set_references",
    "build_binding_probe_sql",
    "mdx_reference_chains",
]


# Chain heads that are MDX grammar, not model objects. ``Measures`` is handled
# separately (it introduces a measure name); the rest can never name a
# dimension and must not be turned into a candidate.
_GRAMMAR_HEADS = {"model", "members", "all", "measures"}


@dataclass(frozen=True)
class NamedSetReferences:
    """What a named set's definition references, before persona resolution.

    ``dimension_names`` / ``measure_names`` are candidate names exactly as
    authored (case preserved). ``raw_sql`` is set only for a ``sql_query``
    Named List, whose free-hand SQL is itself the probe. ``undecidable`` is
    non-empty when the definition could not be decomposed at all — the caller
    must hide the set for any restricted persona rather than guess.
    """

    dimension_names: frozenset[str] = frozenset()
    measure_names: frozenset[str] = frozenset()
    raw_sql: str | None = None
    undecidable: tuple[str, ...] = field(default=())


def mdx_reference_chains(expression: str | None) -> list[list[str]]:
    """Split an MDX expression into its bracketed identifier CHAINS.

    ``TopCount([Customer].[Customer].[Name].Members, 5, [Measures].[Revenue])``
    yields ``[["Customer", "Customer", "Name"], ["Measures", "Revenue"]]``.

    A chain is a run of ``[...]`` segments joined by ``.``. Member keys
    (``&[...]``) are dropped — they carry arbitrary source values, never model
    object names. ``]]`` inside a segment is the MDX escape for a literal ``]``
    (see ``shared.named_list_compiler._escape_mdx_name``) and does not close the
    segment. String literals and comments are skipped so a caption or a
    commented-out fragment can never contribute a candidate.
    """
    if not expression:
        return []

    text = expression
    n = len(text)
    chains: list[list[str]] = []
    current: list[str] = []
    i = 0
    # True when the previous meaningful character was a '.' following a closing
    # bracket, i.e. the next '[' continues the same chain.
    continues = False
    quote = ""

    def _flush() -> None:
        nonlocal current
        if current:
            chains.append(current)
            current = []

    while i < n:
        ch = text[i]

        if quote:
            if ch == quote:
                quote = ""
            i += 1
            continue

        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue

        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue

        if text.startswith("//", i) or text.startswith("--", i):
            nl = text.find("\n", i + 2)
            i = n if nl < 0 else nl + 1
            continue

        if ch == "[":
            is_member_key = False
            j = i - 1
            while j >= 0 and text[j].isspace():
                j -= 1
            if j >= 0 and text[j] == "&":
                is_member_key = True

            i += 1
            buf: list[str] = []
            while i < n:
                if text[i] == "]":
                    if i + 1 < n and text[i + 1] == "]":
                        buf.append("]")
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(text[i])
                i += 1

            segment = "".join(buf).strip()
            if not continues:
                _flush()
            if not is_member_key and segment:
                current.append(segment)

            # Does a '.' follow (possibly after whitespace)? Then the chain
            # continues into the next segment or a bare function/property.
            k = i
            while k < n and text[k].isspace():
                k += 1
            continues = k < n and text[k] == "."
            if continues:
                i = k + 1
                while i < n and text[i].isspace():
                    i += 1
                if i < n and text[i] not in ("[", "&"):
                    # A bare identifier after the dot (``.Members``,
                    # ``.Children``) is MDX grammar, not a model object.
                    while i < n and (text[i].isalnum() or text[i] == "_"):
                        i += 1
                    k = i
                    while k < n and text[k].isspace():
                        k += 1
                    if k < n and text[k] == ".":
                        i = k + 1
                        continues = True
                    else:
                        continues = False
            continue

        if not ch.isspace():
            # Any other syntax ends the current chain.
            if not continues:
                _flush()
            continues = False
        i += 1

    _flush()
    return chains


def _add_name(target: set[str], value: object) -> None:
    if isinstance(value, str) and value.strip():
        target.add(value.strip())


def extract_named_set_references(
    *,
    expression: str | None,
    builder_definition: dict | None,
    persisted_dimensions: str | None = None,
    reference_chains: list[list[str]] | None = None,
) -> NamedSetReferences:
    """Return the model objects a named set / named list definition references.

    The builder definition is the AUTHORITATIVE source when present — it names
    the entity and the ranking/filter measure directly, so no MDX parsing is
    needed. Only a hand-authored MDX expression falls back to
    :func:`mdx_reference_chains`.

    ``persisted_dimensions`` is the named set's ``dimensions`` column (the
    comma/semicolon-separated names the builder recorded, Bug-6329). Those
    names are FOLDED INTO the probe rather than checked separately, so the one
    bind verdict still covers them.
    """
    dims: set[str] = set()
    measures: set[str] = set()
    undecidable: list[str] = []
    raw_sql: str | None = None

    if persisted_dimensions:
        for part in str(persisted_dimensions).replace(";", ",").split(","):
            _add_name(dims, part)

    bd = builder_definition if isinstance(builder_definition, dict) else None
    btype = str(bd.get("type", "")) if bd else ""

    if btype in ("fixedMembers", "fixed"):
        _add_name(dims, bd.get("dimension"))
    elif btype in ("topN", "dynamic_top_n"):
        _add_name(dims, bd.get("entity"))
        _add_name(measures, bd.get("measure"))
    elif btype in ("filter", "filtered"):
        _add_name(dims, bd.get("entity"))
        for cond in bd.get("conditions") or []:
            if isinstance(cond, dict):
                _add_name(measures, cond.get("field"))
    elif btype == "sql_query":
        query = str(bd.get("query") or "").strip()
        if query:
            raw_sql = query
        else:
            undecidable.append("sql_query definition has no query")
    else:
        # No builder definition (or an unknown type): decompose the MDX.
        chains = mdx_reference_chains(expression) if reference_chains is None else reference_chains
        if not chains and not dims:
            undecidable.append("expression references no resolvable model object")
        for chain in chains:
            head = chain[0]
            if head.lower() == "measures":
                if len(chain) >= 2:
                    measures.add(chain[1])
                else:
                    undecidable.append("[Measures] with no measure name")
                continue
            if reference_chains is None and head.lower() in _GRAMMAR_HEADS:
                continue
            dims.add(head)

    return NamedSetReferences(
        dimension_names=frozenset(dims),
        measure_names=frozenset(measures),
        raw_sql=raw_sql,
        undecidable=tuple(undecidable),
    )


def build_binding_probe_sql(
    *,
    model_relation: str,
    dimension_columns: list[str],
    measure_aggregates: list[str],
) -> str:
    """Build the model query a named set's definition layers on top of.

    ``measure_aggregates`` are complete aggregate expressions (e.g.
    ``SUM("total_sales")``) as produced by the caller from each measure's own
    default aggregation, so the probe asks for exactly the aggregation the set
    would compute. Identifiers are quoted through ``shared.connector_qualify``
    (SQL generation rule 2); the router transpiles to the source dialect (rule
    1) and executes nothing — the probe is submitted to ``/explain``.
    """
    relation = exp.Table(this=identifier_node(model_relation, strip_existing=False))
    dim_cols = [
        exp.Column(this=identifier_node(d, strip_existing=False))
        for d in sorted(dimension_columns)
    ]

    if measure_aggregates:
        select = exp.Select(expressions=dim_cols + [
            exp.alias_(fragment(agg), f"_bind_probe_{i}")
            for i, agg in enumerate(sorted(measure_aggregates))
        ]).from_(relation)
        if dim_cols:
            select = select.group_by(*[c.copy() for c in dim_cols])
        return render(select)

    if dim_cols:
        return render(exp.Select(expressions=dim_cols, distinct=exp.Distinct()).from_(relation))

    raise ValueError(
        "a binding probe needs at least one dimension or measure reference"
    )


# ---------------------------------------------------------------------------
# Probe construction from a model surface (Bug-9877; shared by Bug-9494).
# One implementation: model-service resolves against its model rows, the
# query-router's ``/named-objects`` catalogue against the deployed shape.
# ---------------------------------------------------------------------------

_AGG_FUNCS = {"sum", "count", "avg", "min", "max", "count_distinct"}


def aggregate_expression(column: str, default_agg: str | None) -> str:
    """The aggregate a probe asks for: the measure's own default aggregation."""
    agg = (default_agg or "sum").lower()
    if agg not in _AGG_FUNCS:
        agg = "sum"
    ident = exp.Column(this=identifier_node(column, strip_existing=False))
    if agg == "count_distinct":
        return render(exp.Count(this=exp.Distinct(expressions=[ident])))
    return render(call(agg.upper(), ident))


class NamedSetSurface:
    """A model's dimension and measure names, resolved once per request.

    ``dimensions``: lowercase name -> name. ``measures``: lowercase name ->
    (name, default aggregation).
    """

    __slots__ = ("dimensions", "measures", "levels")

    def __init__(self, dimensions: dict[str, str], measures: dict[str, tuple[str, str]], levels=()):
        self.dimensions = dimensions
        self.measures = measures
        self.levels: dict[str, dict[str, str]] = {}
        for level in levels:
            if level.name != level.bare_name:
                self.levels.setdefault(level.hierarchy_name.casefold(), {})[level.bare_name.casefold()] = level.name

    @classmethod
    def from_objects(cls, dimensions: Any, measures: Any, hierarchies: Any = None) -> "NamedSetSurface":
        """Build from field objects or their deployed snapshot rows."""
        from shared.semantic.hierarchy_resolver import hierarchy_level_dimensions_from_snapshot

        dims = {
            str(name).lower(): str(name)
            for d in dimensions or () if (name := _field(d, "name"))
        }
        meas = {
            str(name).lower(): (str(name), default_aggregation(m))
            for m in measures or () if (name := _field(m, "name"))
        }
        return cls(dims, meas, hierarchy_level_dimensions_from_snapshot(hierarchies or []))

    def resolve_dimension(self, candidate: str) -> str | None:
        """Resolve a dimension candidate to its real model dimension name.

        A qualified level stays a logical level column in the SQL probe.
        """
        token = candidate.strip()
        if not token:
            return None
        hit = self.dimensions.get(token.lower())
        if hit is not None:
            return hit
        for levels in self.levels.values():
            for qualified in levels.values():
                if qualified.casefold() == token.casefold():
                    return qualified
        return None

    def resolve_measure(self, candidate: str) -> tuple[str, str] | None:
        token = candidate.strip()
        if not token:
            return None
        return self.measures.get(token.lower())


def _field(ns: Any, name: str) -> Any:
    if isinstance(ns, dict):
        return ns.get(name)
    return getattr(ns, name, None)


def build_probe_for_named_set(
    ns: Any, surface: NamedSetSurface, model_slug: str,
    *, reference_chains: list[list[str]] | None = None,
) -> str | None:
    """The model query this named set layers on top of, or ``None``.

    ``ns`` is a named-set row or its deployed snapshot dict. ``None`` means
    the definition could not be resolved to model objects at all; the caller
    must then treat the set as NOT bindable (fail closed).
    """
    set_id = _field(ns, "id") or _field(ns, "name") or "?"
    refs = extract_named_set_references(
        expression=_field(ns, "expression"),
        builder_definition=_field(ns, "builder_definition"),
        persisted_dimensions=_field(ns, "dimensions"),
        reference_chains=reference_chains,
    )
    if refs.undecidable:
        log.info(
            "Named set %s cannot be decomposed for a bind test (%s); hiding it "
            "from restricted personas (Bug-9877).",
            set_id, "; ".join(refs.undecidable),
        )
        return None

    if refs.raw_sql:
        # A sql_query Named List IS a model query; probe it verbatim.
        return refs.raw_sql

    dimension_columns: list[str] = []
    for candidate in refs.dimension_names:
        resolved = surface.resolve_dimension(candidate)
        if resolved is None:
            log.info(
                "Named set %s references '%s', which resolves to no model "
                "dimension; hiding it from restricted personas (Bug-9877).",
                set_id, candidate,
            )
            return None
        dimension_columns.append(resolved)

    measure_aggregates: list[str] = []
    for candidate in refs.measure_names:
        resolved_measure = surface.resolve_measure(candidate)
        if resolved_measure is None:
            log.info(
                "Named set %s references measure '%s', which resolves to no "
                "model measure; hiding it from restricted personas (Bug-9877).",
                set_id, candidate,
            )
            return None
        measure_aggregates.append(aggregate_expression(*resolved_measure))

    try:
        return build_binding_probe_sql(
            model_relation=model_slug,
            dimension_columns=dimension_columns,
            measure_aggregates=measure_aggregates,
        )
    except ValueError:
        return None
