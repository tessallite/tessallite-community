"""Deploy-time proof that two paths inside a FactGroup give the same rows (Lane 3a).

For each :class:`~shared.semantic.fact_group_assistant.PathPair` (the path the single
planner takes and the path a left-out join opens), one aggregate statement compares,
per target key, the anchor fact's row count and, when the fact has a SUM measure,
its total. The proof is recorded and rechecked at every deploy. Differences are
reported to the modeller. Queries that need an unchosen path are refused at serving.

Same mechanics as ``join_population_validator.probe_edge``:
- identifiers are quoted through ``connector_qualify``;
- the statement is transpiled once by sqlglot;
- it runs through ``source_executor.execute_source_sql`` under the model-wide probe
  budget.

An unmeasured pair (budget spent, timeout, error, missing metadata) is recorded
honestly and never blocks.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional
from shared.semantic.join_predicate import JoinOperand, JoinPredicateGraph, join_predicate

from sqlglot import exp
from sqlglot.dialects.postgres import Postgres

from shared.connector_qualify import identifier_node, registered_relation
from shared.semantic.fact_group_assistant import (
    KIND_SEVERAL_PATHS,
    AssistantItem,
    PathPair,
)
from shared.semantic.join_population_validator import _transpile

logger = logging.getLogger(__name__)

REASON_MEASURED = "measured"
REASON_NOT_MEASURED = "not_measured"
REASON_BUDGET_EXHAUSTED = "measurement_budget_exhausted"
REASON_TIMEOUT = "measurement_timeout"
REASON_FAILED = "measurement_failed"
REASON_MISSING_METADATA = "missing_metadata"
# The fact has no declared key, so row membership cannot be compared: unproved.
REASON_NO_ROW_IDENTITY = "anchor_has_no_key"

#: Result columns, quoted like every identifier (Bug-8670) and read back
#: case-insensitively.
COL_DIFFERING = "n_differing"
COL_MEMBERS_PLANNED = "n_members_planned"
COL_MEMBERS_ALTERNATIVE = "n_members_alternative"
COL_ROWS_PLANNED = "n_rows_planned"
COL_ROWS_ALTERNATIVE = "n_rows_alternative"
COL_TOTAL_PLANNED = "total_planned"
COL_TOTAL_ALTERNATIVE = "total_alternative"
_RESULT_COLUMNS = (
    COL_DIFFERING, COL_MEMBERS_PLANNED, COL_MEMBERS_ALTERNATIVE,
    COL_ROWS_PLANNED, COL_ROWS_ALTERNATIVE, COL_TOTAL_PLANNED, COL_TOTAL_ALTERNATIVE,
)


@dataclass(frozen=True)
class PathGraph:
    """The physical names the proof needs, keyed by string ids."""

    tables: dict[str, Any]    # id -> .physical_name
    columns: dict[str, Any]   # id -> .column_name, .model_table_id, .is_primary_key
    joins: dict[str, Any]     # id -> .left_table_id, .right_table_id, .left_column_id, .right_column_id
    sum_columns: dict[str, str]  # fact table id -> physical column of one SUM measure
    attributes: list[Any] = field(default_factory=list)


@dataclass(frozen=True)
class PathVerdict:
    pair: PathPair
    item_key: str
    group_id: Optional[str]
    measured: bool
    equivalent: Optional[bool]
    metrics: dict[str, Any]
    reason: str


def path_graph_from_snapshot(snapshot: dict[str, Any]) -> PathGraph:
    """Adapt one immutable version snapshot; ids become strings."""
    def rows(key: str) -> list[dict]:
        return [r for r in (snapshot.get(key) or []) if isinstance(r, dict) and r.get("id") is not None]

    tables = {str(r["id"]): r for r in rows("tables")}
    columns = {str(r["id"]): r for r in rows("columns")}
    joins = {str(r["id"]): r for r in rows("joins")}
    sum_columns: dict[str, str] = {}
    for measure in sorted(rows("measures"), key=lambda r: str(r["id"])):
        if str(measure.get("default_agg") or "").lower() != "sum":
            continue
        column = columns.get(str(measure.get("source_column_id")))
        if column is None:
            continue
        sum_columns.setdefault(str(column.get("model_table_id")), column.get("column_name"))
    return PathGraph(tables=tables, columns=columns, joins=joins, sum_columns=sum_columns,
                     attributes=rows("user_defined_attributes"))


def _get(row: Any, name: str) -> Any:
    return row.get(name) if isinstance(row, dict) else getattr(row, name, None)


def _target_key_columns(graph: PathGraph, pair: PathPair) -> list[JoinOperand]:
    """The target's declared key, else the target-side column of the planned join."""
    keys = sorted(
        _get(c, "column_name") for c in graph.columns.values()
        if str(_get(c, "model_table_id")) == pair.target_table_id and _get(c, "is_primary_key")
    )
    if keys:
        return [JoinOperand(None, key, None) for key in keys]
    last = graph.joins[pair.planned[-1]]
    side = "left" if str(_get(last, "left_table_id")) == pair.target_table_id else "right"
    if _get(last, "key_pairs") is not None:
        predicates = JoinPredicateGraph(graph.tables.values(), graph.columns.values(), graph.attributes)
        return [pair[0 if side == "left" else 1] for pair in predicates.resolve(last)]
    name = _get(graph.columns[str(_get(last, f"{side}_column_id"))], "column_name")
    return [JoinOperand(None, name, None)]


class _ProofPostgres(Postgres):
    """PostgreSQL that writes a table alias without ``AS`` (``"t" "t0"``), as
    the proof statements have always been written."""

    class Generator(Postgres.Generator):
        def table_sql(self, expression: exp.Table, sep: str = " ") -> str:
            return super().table_sql(expression, sep)

        def subquery_sql(self, expression: exp.Subquery, sep: str = " ") -> str:
            return super().subquery_sql(expression, sep)


def _render(statement: exp.Expression, connector: str) -> str:
    """Render the canonical PostgreSQL proof statement once for ``connector``."""
    return _transpile(_ProofPostgres().generate(statement), connector)


def _ident(name: str) -> exp.Identifier:
    """A stored column name or a generated alias, kept exactly as written."""
    return identifier_node(name, strip_existing=False)


def _col(name: str, table: str | None = None) -> exp.Column:
    return exp.Column(this=_ident(name), table=_ident(table) if table else None)


def _aliased(value: exp.Expression, name: str) -> exp.Alias:
    return exp.Alias(this=value, alias=_ident(name))


def _relation(source: exp.Expression, alias: str) -> exp.Expression:
    """A table or subquery under a quoted alias."""
    if isinstance(source, exp.Table):
        source.set("alias", exp.TableAlias(this=_ident(alias)))
        return source
    return exp.Subquery(this=source, alias=exp.TableAlias(this=_ident(alias)))


def _count_rows() -> exp.Count:
    return exp.Count(this=exp.Star())


def _path_from(graph: PathGraph, pair: PathPair, path: tuple[str, ...]) -> tuple[exp.Select, str]:
    """``FROM`` clause walking ``path`` from the anchor, and the target's alias.

    Every step is a LEFT JOIN from the side nearer the fact, so the anchor fact's
    rows are all kept and each is counted against the target key it reaches.
    The FROM is returned on an empty SELECT for the caller to complete.
    """
    current = pair.anchor_table_id
    statement = exp.Select().from_(_relation(registered_relation(_get(graph.tables[current], "physical_name")), "t0"))
    joins: list[exp.Join] = []
    for index, join_id in enumerate(path, start=1):
        join = graph.joins[join_id]
        left, right = str(_get(join, "left_table_id")), str(_get(join, "right_table_id"))
        near_side, far_side = ("left", "right") if left == current else ("right", "left")
        far = right if near_side == "left" else left
        near_alias, far_alias = f"t{index - 1}", f"t{index}"
        if _get(join, "key_pairs") is None:
            near_col = _get(graph.columns[str(_get(join, f"{near_side}_column_id"))], "column_name")
            far_col = _get(graph.columns[str(_get(join, f"{far_side}_column_id"))], "column_name")
            predicate = exp.EQ(this=_col(near_col, near_alias), expression=_col(far_col, far_alias))
        else:
            predicates = JoinPredicateGraph(graph.tables.values(), graph.columns.values(), graph.attributes)
            left_alias, right_alias = (near_alias, far_alias) if near_side == "left" else (far_alias, near_alias)
            predicate = join_predicate(predicates.resolve(join), left_alias, right_alias)
        joins.append(exp.Join(
            this=_relation(registered_relation(_get(graph.tables[far], "physical_name")), f"t{index}"),
            side="LEFT",
            on=predicate,
        ))
        current = far
    statement.set("joins", joins)
    return statement, f"t{len(path)}"


class AnchorWithoutKeyError(LookupError):
    """The anchor fact has no declared key: equivalence cannot be proved."""


def _anchor_key_columns(graph: PathGraph, pair: PathPair) -> list[str]:
    keys = sorted(
        _get(c, "column_name") for c in graph.columns.values()
        if str(_get(c, "model_table_id")) == pair.anchor_table_id and _get(c, "is_primary_key")
    )
    if not keys:
        raise AnchorWithoutKeyError(pair.anchor_table_id)
    return keys


def build_path_proof_sql(*, connector: str, graph: PathGraph, pair: PathPair) -> str:
    """One statement: which target key each fact row reaches through both paths.

    The two paths are equivalent only when they map every fact row (by its declared
    key) to the same target keys the same number of times. Equal counts or totals
    per target key are not enough: two paths that swap rows between keys keep both
    (T20-DEEP-AUDIT F01). ``n_differing`` counts (fact row, target key, multiplicity)
    groups present through one path only; grouping is NULL-safe on every dialect,
    so a fact row reaching no member compares equal only to another such row.
    Counts and totals stay as diagnostics. Raises ``AnchorWithoutKeyError`` when
    the fact has no declared key.
    """
    anchor_keys = _anchor_key_columns(graph, pair)
    keys = _target_key_columns(graph, pair)
    sum_column = graph.sum_columns.get(pair.anchor_table_id)
    key_names = [f"k{i}" for i in range(len(keys))]
    anchor_names = [f"a{i}" for i in range(len(anchor_keys))]

    def side(path: tuple[str, ...]) -> exp.Select:
        statement, target = _path_from(graph, pair, path)
        columns = [_col(col, "t0") for col in anchor_keys] + [key.node(target) for key in keys]
        total = exp.Sum(this=_col(sum_column, "t0")) if sum_column else exp.Literal.number(0)
        statement.set("expressions", [
            *(_aliased(col, name) for col, name in zip(columns, anchor_names + key_names)),
            _aliased(_count_rows(), "n"), _aliased(total, "s"),
        ])
        return statement.group_by(*(col.copy() for col in columns), copy=False)

    def grouped() -> list[exp.Column]:
        return [_col(name) for name in [*anchor_names, *key_names, "n"]]

    def scalar(value: exp.Expression, source: exp.Expression) -> exp.Subquery:
        return exp.Subquery(this=exp.Select(expressions=[value]).from_(source))

    def distinct_members(cte: str, alias: str) -> exp.Expression:
        members = exp.Select(expressions=[_col(name) for name in key_names], distinct=exp.Distinct())
        return _relation(members.from_(exp.Table(this=_ident(cte))), alias)

    def cte_total(value: exp.Expression, cte: str) -> exp.Subquery:
        return scalar(value, exp.Table(this=_ident(cte)))

    both = exp.Union(
        this=exp.Select(expressions=grouped()).from_(exp.Table(this=_ident("p1"))),
        expression=exp.Select(expressions=grouped()).from_(exp.Table(this=_ident("p2"))),
        distinct=False,
    )
    differing = (
        exp.Select(expressions=grouped()).from_(_relation(both, "u"))
        .group_by(*grouped(), copy=False)
        .having(exp.EQ(this=_count_rows(), expression=exp.Literal.number(1)), copy=False)
    )
    statement = exp.Select(expressions=[
        _aliased(scalar(_count_rows(), _relation(differing, "d")), COL_DIFFERING),
        _aliased(scalar(_count_rows(), distinct_members("p1", "m1")), COL_MEMBERS_PLANNED),
        _aliased(scalar(_count_rows(), distinct_members("p2", "m2")), COL_MEMBERS_ALTERNATIVE),
        _aliased(cte_total(exp.Sum(this=_col("n")), "p1"), COL_ROWS_PLANNED),
        _aliased(cte_total(exp.Sum(this=_col("n")), "p2"), COL_ROWS_ALTERNATIVE),
        _aliased(cte_total(_round6(exp.Sum(this=_col("s"))), "p1"), COL_TOTAL_PLANNED),
        _aliased(cte_total(_round6(exp.Sum(this=_col("s"))), "p2"), COL_TOTAL_ALTERNATIVE),
    ])
    statement.set("with_", exp.With(expressions=[
        exp.CTE(this=side(pair.planned), alias=exp.TableAlias(this=_ident("p1"))),
        exp.CTE(this=side(pair.alternative), alias=exp.TableAlias(this=_ident("p2"))),
    ]))
    return _render(statement, connector)


def _round6(value: exp.Expression) -> exp.Round:
    return exp.Round(this=value, decimals=exp.Literal.number(6))


def build_path_preview_sql(
    *, connector: str, graph: PathGraph, pair: PathPair, limit: int = 20,
) -> str:
    """The modeller's preview: per target key, count and total through each path.

    Only keys where the two paths disagree, largest row difference first, at most
    ``limit`` rows. Runs through the query router's ``/introspect`` (modeller-only,
    audited modelling surface).
    """
    keys = _target_key_columns(graph, pair)
    sum_column = graph.sum_columns.get(pair.anchor_table_id)
    key_names = [f"k{i}" for i in range(len(keys))]

    def side(path: tuple[str, ...], tag: int) -> exp.Select:
        statement, target = _path_from(graph, pair, path)
        total = exp.Sum(this=_col(sum_column, "t0")) if sum_column else exp.Literal.number(0)
        statement.set("expressions", [
            *(_aliased(key.node(target), name) for key, name in zip(keys, key_names)),
            _aliased(_count_rows(), "n"), _aliased(total, "s"),
            _aliased(exp.Literal.number(tag), "side"),
        ])
        return statement.group_by(*(key.node(target) for key in keys), copy=False)

    def per_side(column: str, tag: int) -> exp.Coalesce:
        case = exp.Case(ifs=[exp.If(
            this=exp.EQ(this=_col("side"), expression=exp.Literal.number(tag)), true=_col(column),
        )])
        return exp.Coalesce(this=exp.Sum(this=case), expressions=[exp.Literal.number(0)])

    both = exp.Union(this=side(pair.planned, 1), expression=side(pair.alternative, 2), distinct=False)
    largest_first = exp.Ordered(
        this=exp.Abs(this=exp.Sub(this=per_side("n", 1), expression=per_side("n", 2))),
        desc=True,
    )
    statement = (
        exp.Select(expressions=[
            *(_col(name) for name in key_names),
            _aliased(per_side("n", 1), "rows_planned"), _aliased(per_side("n", 2), "rows_alternative"),
            _aliased(per_side("s", 1), "total_planned"), _aliased(per_side("s", 2), "total_alternative"),
        ])
        .from_(_relation(both, "u"))
        .group_by(*(_col(name) for name in key_names), copy=False)
        .having(exp.Or(
            this=exp.NEQ(this=per_side("n", 1), expression=per_side("n", 2)),
            expression=exp.NEQ(this=per_side("s", 1), expression=per_side("s", 2)),
        ), copy=False)
        .order_by(largest_first, copy=False)
        .limit(int(limit), copy=False)
    )
    return _render(statement, connector)


def _number(value: Any) -> Any:
    if value is None:
        return None
    try:
        as_float = float(value)
    except (TypeError, ValueError):
        return str(value)
    return int(as_float) if as_float.is_integer() else as_float


async def prove_path_pairs(
    *,
    items: Iterable[AssistantItem],
    graph: PathGraph,
    conn_obj: Any,
    connector: str,
    measure: bool = True,
    budget_seconds: float = 60.0,
    tenant_session: Any = None,
) -> list[PathVerdict]:
    """Measure every path pair of every several-paths item. Never raises."""
    from shared.source_executor import QueryTimeoutError, execute_source_sql

    deadline = time.monotonic() + budget_seconds if budget_seconds > 0 else None
    verdicts: list[PathVerdict] = []
    for item in items:
        if item.kind != KIND_SEVERAL_PATHS:
            continue
        for pair in item.path_pairs:
            def verdict(measured: bool, equivalent: Optional[bool], metrics: dict, reason: str) -> PathVerdict:
                return PathVerdict(pair, item.key, item.group_id, measured, equivalent, metrics, reason)

            if not measure or conn_obj is None:
                verdicts.append(verdict(False, None, {}, REASON_NOT_MEASURED))
                continue
            if deadline is not None and time.monotonic() >= deadline:
                verdicts.append(verdict(False, None, {}, REASON_BUDGET_EXHAUSTED))
                continue
            try:
                sql = build_path_proof_sql(connector=connector, graph=graph, pair=pair)
            except AnchorWithoutKeyError:
                verdicts.append(verdict(False, None, {}, REASON_NO_ROW_IDENTITY))
                continue
            except (KeyError, IndexError, TypeError, ValueError):
                verdicts.append(verdict(False, None, {}, REASON_MISSING_METADATA))
                continue
            try:
                rows, _cols = await execute_source_sql(
                    conn_obj, sql, tenant_session=tenant_session,
                    purpose="join_path_validation",
                    read_only=True,
                    max_rows=1,
                )
                row = {str(k).lower(): v for k, v in (rows[0] if rows else {}).items()}
                if row.get(COL_DIFFERING) is None:
                    raise ValueError("path proof returned no result")
                metrics = {name: _number(row.get(name)) for name in _RESULT_COLUMNS}
                verdicts.append(verdict(True, metrics[COL_DIFFERING] == 0, metrics, REASON_MEASURED))
            except QueryTimeoutError:
                verdicts.append(verdict(False, None, {}, REASON_TIMEOUT))
            except Exception:
                logger.warning("join path proof failed for pair %s", pair.key, exc_info=True)
                verdicts.append(verdict(False, None, {}, REASON_FAILED))
    return verdicts


def proven_pair_keys(verdicts: Iterable[Any]) -> set[str]:
    """Pair keys with a measured equivalence proof (``PathVerdict`` or ``JoinPathCheck``)."""
    out = set()
    for v in verdicts:
        key = v.pair.key if isinstance(v, PathVerdict) else getattr(v, "pair_key", None)
        if v.measured and v.equivalent is True and key:
            out.add(key)
    return out


def unmeasured_pair_keys(verdicts: Iterable[Any]) -> set[str]:
    """Pair keys the last deploy could not measure; they never block (G5 rule)."""
    out = set()
    for v in verdicts:
        key = v.pair.key if isinstance(v, PathVerdict) else getattr(v, "pair_key", None)
        if not v.measured and key:
            out.add(key)
    return out
