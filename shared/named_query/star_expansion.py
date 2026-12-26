"""Named Query star-definition expansion (Bug-9161 corrected Phase 1).

THE CORE GOTCHA (why ``force_route="source"`` alone is not enough):

``rewrite/source_sql.rewrite_for_source`` short-circuits a ``SELECT *`` whose
bound query has ``select_star=True`` and no persona-narrowed star: it returns
``_substitute_table_names(...)`` — ``SELECT * FROM <anchor_table>``, a SINGLE
physical table with NO joins and PHYSICAL column names (probe:
``SELECT * FROM "demo"."fact_sales"``). A Named Query defined as
``SELECT * FROM model`` therefore collapsed to the fact table only — wrong
columns, wrong rows (every declared dimension join and its INNER/LOSSY
semantics silently dropped).

THE FIX (guard-clean, no engine touch):

Expand a ``SELECT * FROM model`` definition (per the POPULATION predicate
``is_expandable_star_definition`` — wide: LIMIT/OFFSET/DISTINCT/functions
allowed) to an EXPLICIT column list of every exposed (non-hidden) model field
BEFORE compilation, in NQ-land. ``select_star`` is then False and the ordinary
source route falls through to ``_build_source_sql`` — the definition-scoped
closure built by the shared resolver over the model's DECLARED join types.
Plain measures bind as measure-as-dimension (raw columns at detail level, no
aggregation — probe-verified), exactly the star's detail semantics;
calculated/variant measures have no detail-level column (no source column /
aggregation-only), are never part of any existing star rendering, and are
therefore NOT expanded.

TWO PREDICATES, NEVER MERGED (NQ2C-F2/F6): the query-router consumes the existing
pocket RLS materialised-serving SECURITY proof (it must stay narrow — a DISTINCT/LIMIT
definition is materialised-INELIGIBLE under RLS); the wide
``is_expandable_star_definition`` is the POPULATION trigger. The expansion
itself never narrows: the live dispatch marks the expanded projection
``star_expanded`` and the persona/CLS gates narrow it as they narrow a literal
star (Bug-9899), so a restricted reader gets a narrowed live result instead of
the explicit-projection deny branch's 403.

The enumeration mirrors the binder's own ``SELECT *`` resolution for a deployed
model with ``include_hidden=False`` (``semantic/binder.py``): visible dimensions
+ visible measures from the deployed snapshot, hidden = source column id in the
snapshot's hidden-column set. Build and live both expand from the SAME deployed
snapshot, so the expanded definition — and everything derived from it — is
byte-identical on both sides.
"""
from __future__ import annotations

from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

from shared.schemas.measure_kinds import is_calculated, is_time_variant, is_uda_backed


def _projects_whole_relation(projection: exp.Expression, table: exp.Table) -> bool:
    """``*``, or ``<relation>.*`` whose qualifier names the FROM relation as
    PostgreSQL resolves it: the alias when there is one, otherwise a trailing
    part of the table name. The SQL parser treats both as ``select_star``, so
    both must expand, or the catalogue and execution see different columns."""
    if isinstance(projection, exp.Star):
        return True
    if not (isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star)):
        return False
    qualifier = [_identity(part) for part in projection.parts[:-1]]
    alias = table.args.get("alias")
    alias_name = alias.this if alias is not None else None
    relation = [_identity(alias_name)] if alias_name is not None else [_identity(part) for part in table.parts]
    return bool(qualifier) and relation[-len(qualifier):] == qualifier


def _identity(identifier: exp.Expression) -> str:
    """An identifier as PostgreSQL resolves it: unquoted folds to lowercase, quoted
    keeps its exact spelling (sqlglot's own normaliser, so the rule has one owner)."""
    return normalize_identifiers(identifier.copy(), dialect="postgres").name


def _definition_statement(definition_sql: str) -> exp.Expression | None:
    try:
        return sqlglot.parse_one(definition_sql)
    except Exception:
        return None


def is_expandable_star_definition(
    definition_sql: str, *, statement: exp.Expression | None = None,
) -> bool:
    """Population-side predicate: which star definitions the expansion expands.

    A single star projection (``*`` or ``<relation>.*``) over a single
    ``exp.Table`` with no joins,
    CTE, set operation, subquery, GROUP BY or HAVING. LIMIT / OFFSET / DISTINCT
    and function calls are ALLOWED — they are population-irrelevant: a
    ``SELECT * FROM model LIMIT n`` still means "the model's exposed fields",
    and the expansion preserves them because it only replaces
    ``ast.args["expressions"]`` (NQ2C-F2).

    CONSUMER: the population expansion ONLY (``expand_named_query_star_definition``).
    This is deliberately WIDER than the pocket RLS security proof, which
    the Named Query resolver consumes directly. The two must never be merged:
    widening the security predicate would silently admit DISTINCT/LIMIT
    definitions to the RLS materialised fast path (NQ2C-F2/F6).
    """
    ast = statement if statement is not None else _definition_statement(definition_sql)
    if not isinstance(ast, exp.Select):
        return False
    if ast.args.get("with_"):
        return False
    if ast.args.get("joins"):
        return False
    if ast.args.get("group"):
        return False
    if ast.args.get("having"):
        return False
    if ast.args.get("laterals"):
        return False
    from_clause = ast.args.get("from_")
    if from_clause is None or not isinstance(from_clause.this, exp.Table):
        return False
    if len(ast.expressions) != 1 or not _projects_whole_relation(
        ast.expressions[0], from_clause.this,
    ):
        return False
    # No subqueries anywhere (the WHERE may carry none). Function calls in the
    # WHERE / ORDER BY are allowed — unlike the security predicate, the
    # population question does not exclude them.
    for node in ast.walk():
        if isinstance(node, (exp.Subquery, exp.Union, exp.Intersect, exp.Except)):
            return False
    return True


def _snapshot_hidden_column_ids(snapshot: dict[str, Any]) -> set[str]:
    """Ids of hidden model columns from the deployed snapshot's ``columns``
    family (the same authority the binder's ``hidden_column_ids`` uses)."""
    out: set[str] = set()
    for col in snapshot.get("columns") or []:
        if not isinstance(col, dict):
            continue
        if col.get("is_hidden") and col.get("id"):
            out.add(str(col["id"]))
    return out


def _is_hidden(obj: dict[str, Any], hidden_ids: set[str]) -> bool:
    """Mirror ``binder._is_semantic_object_hidden``: hidden when the object is
    hidden itself or its source column id is in the hidden-column set."""
    if obj.get("is_hidden") is True:
        return True
    source_column_id = obj.get("source_column_id")
    if source_column_id is None:
        return False
    return str(source_column_id) in hidden_ids


def exposed_star_fields_by_kind(
    snapshot: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The exposed (non-hidden) star fields as ``(dimensions, measures)``.

    The same enumeration ``exposed_star_fields`` returns, split by snapshot
    family so persona allow-list narrowing (NQ2C-F1) can apply the
    measure/dimension rules to exactly the rows the expansion would emit.
    """
    hidden_ids = _snapshot_hidden_column_ids(snapshot)
    dim_fields: list[dict[str, Any]] = []
    meas_fields: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _admit(rows: list, out: list) -> None:
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = row.get("name")
            if not name or _is_hidden(row, hidden_ids):
                continue
            key = str(name).lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(row)

    _admit(snapshot.get("dimensions") or [], dim_fields)
    for meas in snapshot.get("measures") or []:
        if not isinstance(meas, dict):
            continue
        name = meas.get("name")
        if not name or _is_hidden(meas, hidden_ids):
            continue
        if is_calculated(meas) or is_time_variant(meas):
            continue
        if meas.get("source_column_id") is None and not is_uda_backed(meas):
            continue
        key = str(name).lower()
        if key in seen:
            continue
        seen.add(key)
        meas_fields.append(meas)
    return dim_fields, meas_fields


def exposed_star_fields(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """The exposed (non-hidden) field ROWS of the deployed model's star.

    The same enumeration ``_exposed_star_columns`` names: snapshot dimensions
    first, then snapshot measures, minus anything whose source column is
    hidden. Measures that cannot render at detail level (calculated / variant /
    no physical source column or UDA) are excluded — no existing star
    rendering emits them, and including them would push the compile onto the
    AGGREGATED measure path (probe-verified), changing the star's row
    population.

    Public so callers that need the same enumeration read it here rather than
    building a parallel one.
    """
    dim_fields, meas_fields = exposed_star_fields_by_kind(snapshot)
    return [*dim_fields, *meas_fields]


def _exposed_star_columns(snapshot: dict[str, Any]) -> list[str]:
    """The exposed (non-hidden) semantic field names of the deployed model."""
    return [str(f["name"]) for f in exposed_star_fields(snapshot)]


def expand_named_query_star_definition(
    definition_sql: str,
    deployed_snapshot: dict[str, Any],
    *,
    statement: exp.Expression | None = None,
) -> str:
    """Expand a star definition to an explicit projection of the model's
    exposed (non-hidden) fields.

    Triggers on the POPULATION predicate ``is_expandable_star_definition``
    (wide: LIMIT / OFFSET / DISTINCT / function calls allowed — NQ2C-F2), NOT
    the narrow RLS security predicate. Non-star definitions pass through
    unchanged. Expansion preserves the definition's other clauses (LIMIT /
    OFFSET / DISTINCT / WHERE / ORDER BY) because it only replaces
    ``ast.args["expressions"]``.

    The expansion NEVER narrows (Bug-9899). It used to accept an
    ``allowed_fields`` subset the Named Query serve handler had pre-computed
    from its own copy of the persona allow-list and column-level-security star
    narrowing, because expanding a star erased ``select_star`` and the two
    gates would then DENY the expanded projection instead of narrowing it. The
    expansion is now marked ``star_expanded`` on the logical query and the
    gates narrow it themselves, so there is one narrowing implementation and
    the build and the live compile expand identically again.

    Both the refresh build and the live serve path call this with the SAME
    deployed snapshot, so the expanded definition — the input to the canonical
    compile AND the population fingerprint — is deterministic and identical on
    both sides.

    Raises ``ValueError`` when the definition IS the star shape but the
    deployed model exposes no field to project.
    """
    if not isinstance(deployed_snapshot, dict):
        return definition_sql
    ast = statement if statement is not None else _definition_statement(definition_sql)
    if ast is None or not is_expandable_star_definition(definition_sql, statement=ast):
        return definition_sql
    names = _exposed_star_columns(deployed_snapshot)
    if not names:
        raise ValueError(
            "The Named Query definition is a SELECT * but the deployed model "
            "exposes no non-hidden field to project; the star cannot be "
            "compiled to its canonical closure. Deploy a model with visible "
            "dimensions/measures or change the definition to an explicit "
            "projection."
        )
    ast = ast.copy()
    ast.set("expressions", [
        exp.column(name, quoted=True) for name in names
    ])
    return ast.sql(dialect="postgres")
