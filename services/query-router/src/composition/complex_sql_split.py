"""Answer complex SQL in governed parts (Bug-11575, owner ruling 2026-10-17).

A complex statement is split into its model reads (the parts) and the rest of
the statement (the outer step). Each part is answered by the ordinary governed
path as a query of its own, so a working table, aggregate, pocket or the source
serves it and the persona, CLS and RLS apply to it (constitution 3.4). The
parts are staged in request-scoped working tables and the outer step runs over
them in the working area. When a statement cannot be split, a part is larger
than its share, or the working area cannot take the parts, the caller answers
the statement at the source as one statement, as before.

Spec: ``work/issue-group-16-complex-sql-split-spec.md``.
"""
from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import sqlglot
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlglot import Dialect, exp
from sqlglot.dialects.dialect import NormalizationStrategy
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.qualify import qualify

from shared.config.bootstrap import system_snapshot_get
from shared.semantic.calculated_expression import guard_query_divisions
from shared.semantic.sql_nodes import number, render as render_sql
from shared.db.runtime import RuntimeDatabaseUnavailable
from shared.db.runtime_workarea import (
    WORKAREA_SCHEMA,
    WorkareaColumn,
    WorkareaError,
    WorkareaLimits,
    build_operand_relation,
    request_operand_share,
    reserve_workarea_generation,
    retire_workarea_generation,
    workarea_limits,
)
from shared.db.runtime_workarea_contracts import session_factory_or_default
from shared.result_column_names import disambiguate_column_names
from shared.source_executor import SourceResultTooLargeError, _ResultBudget
from src.execution.dispatcher import effective_max_bytes, source_byte_limit
from src.ir.logical_query import ResultTooLargeError
from src.rewrite.model_scope import model_table_ids, physical_table_nodes
from src.rewrite.dialects import is_bare_session_keyword, outer_node_preserves_runtime_semantics

logger = logging.getLogger(__name__)

# Positions a part may hold: a CTE body, a derived table in FROM/JOIN, or a
# set-operation branch of either. A part anywhere else (a WHERE or SELECT-list
# subquery, a LATERAL) may be correlated and is not split.
_PART_CONTAINERS = (exp.CTE, exp.With, exp.From, exp.Join, exp.SetOperation)
_BIGINT_MIN, _BIGINT_MAX = -(2**63), 2**63 - 1
# Parts execute as separate statements, possibly on different connections.
# Neither parts nor the outer step may read the session, clock or randomness:
# even statement-stable values need the original single-statement context.
# Unknown functions cannot establish that guarantee (and may execute SQL).
# Writes, locks and external reads likewise keep the one-statement path.
_SPLIT_FORBIDDEN = tuple(
    node for node in (
        exp.Anonymous, exp.Command, exp.Into, exp.Lock, exp.DML, exp.TableFromRows,
        exp.ReadCSV, exp.ReadParquet, exp.Rand, exp.Randn, exp.Uuid, exp.SessionUser,
        exp.Localtime, exp.Localtimestamp,
        *(getattr(exp, name) for name in dir(exp) if name.startswith("Current")),
    )
    if isinstance(node, type)
)
# Operations whose text result depends on the collation or character class of
# the database that runs them (constitution 1.17, 1.18). Over text, the
# working area could order, compare or case-map differently from the source,
# so such an outer step is answered at the source as one statement.
_RANKING = (exp.Rank, exp.DenseRank, exp.RowNumber, exp.Ntile, exp.PercentRank, exp.CumeDist)
_COLLATION_SENSITIVE = (
    exp.Ordered, exp.Min, exp.Max, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between,
    exp.Greatest, exp.Least, exp.Lower, exp.Upper, exp.Initcap, exp.ILike,
    exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ, exp.In, exp.Like,
    exp.Case, exp.Nullif,
    exp.Group, exp.Rollup, exp.Cube, exp.GroupingSets, exp.Distinct, exp.SetOperation, exp.Window,
)


@dataclass(frozen=True, slots=True)
class SplitPart:
    """One model read, answered as a query of its own."""

    sql: str
    output_names: tuple[str, ...]
    # Lower-cased aggregate function of each projection, or None.
    aggregates: tuple[str | None, ...]


@dataclass(frozen=True, slots=True)
class ComplexSplitPlan:
    statement: exp.Expression
    part_nodes: tuple[exp.Select, ...]
    parts: tuple[SplitPart, ...]
    dialect: str
    output_names: tuple[str, ...] | None = None

    @property
    def has_single_model_read(self) -> bool:
        """One part: its output metadata carries through the outer step."""
        return len(self.parts) == 1


@dataclass(frozen=True, slots=True)
class SplitAnswer:
    rows: list[dict[str, Any]]
    columns: list[str]
    part_responses: tuple[Any, ...]
    outer_sql: str
    truncated: bool
    elapsed_ms: int


def _projection_name(node: exp.Expression) -> exp.Identifier | None:
    if isinstance(node, exp.Alias):
        identifier = node.args.get("alias")
        return identifier if isinstance(identifier, exp.Identifier) else None
    if isinstance(node, exp.Column) and isinstance(node.this, exp.Identifier):
        return node.this
    return None


def _aggregate_of(node: exp.Expression) -> str | None:
    inner = node.this if isinstance(node, exp.Alias) else node
    if isinstance(inner, exp.AggFunc):
        return inner.key.lower()
    return None


def _in_part_position(select: exp.Select) -> bool:
    node: exp.Expression = select
    while node.parent is not None:
        parent = node.parent
        if isinstance(parent, exp.Subquery):
            if not isinstance(parent.parent, (exp.From, exp.Join, exp.SetOperation)):
                return False
        elif isinstance(parent, exp.Select):
            if node.arg_key not in ("from_", "joins", "with_"):
                return False
        elif not isinstance(parent, _PART_CONTAINERS):
            return False
        node = parent
    return True


def _eligible_part(select: exp.Select, table: exp.Table, dialect: str) -> SplitPart | None:
    """The part ``select`` answers on its own, or ``None`` when it is not one."""
    if select.parent is None or not _in_part_position(select):
        return None
    source = select.args.get("from_")
    if source is None or source.this is not table:
        return None
    if select.args.get("joins") or select.args.get("laterals") or select.args.get("distinct"):
        return None
    if select.args.get("with_"):
        return None
    for nested in select.find_all(exp.Select, exp.Window, exp.Rollup, exp.Cube, exp.GroupingSets):
        if nested is not select:
            return None
    names: list[str] = []
    aggregates: list[str | None] = []
    for projection in select.expressions:
        if isinstance(projection, exp.Star) or (
            isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star)
        ):
            return None
        identifier = _projection_name(projection)
        if identifier is None:
            return None
        names.append(identifier.name)
        aggregates.append(_aggregate_of(projection))
    if len({name.casefold() for name in names}) != len(names):
        return None
    if select.args.get("group") is None and not any(
        projection.find(exp.AggFunc) for projection in select.expressions
    ):
        return None
    own = {table.alias_or_name.casefold(), table.name.casefold()}
    for column in select.find_all(exp.Column):
        if column.table and column.table.casefold() not in own:
            return None
    # The part is asked as a query of its own over the model, by its slug.
    part = select.copy()
    part_table = part.args["from_"].this
    part_table.set("db", None)
    part_table.set("catalog", None)
    return SplitPart(
        sql=part.sql(dialect=dialect), output_names=tuple(names), aggregates=tuple(aggregates),
    )


def plan_complex_split(
    raw_query: str, dialect: str, model_slug: str, *, statement: exp.Expression | None = None,
    admitted_relations: tuple[tuple[str, ...], ...] | None = None,
) -> ComplexSplitPlan | None:
    """Split a complex statement into model-read parts, or ``None``.

    ``admitted_relations`` are the relation identities the binder admitted for
    this statement (``bind_model_relations``). A part drops its relation's
    qualifiers, so only an admitted identity may become a part; without them
    only the unqualified model name is a model read.
    """
    slug = (model_slug or "").casefold()
    if not slug or not raw_query.strip():
        return None
    try:
        if statement is None:
            statement = sqlglot.parse_one(raw_query, read=dialect)
        model_ids = model_table_ids(
            statement, ((slug,),) if admitted_relations is None else admitted_relations,
        )
        physical = physical_table_nodes(statement)
    except Exception:  # noqa: BLE001 - an unreadable statement keeps its one-statement path
        return None
    if not isinstance(statement, exp.Query) or not model_ids:
        return None
    identifiers = [_projection_name(projection) for projection in statement.selects]
    output_names = None
    if all(identifier is not None for identifier in identifiers):
        source_dialect = Dialect.get_or_raise(dialect)
        preserve_case = source_dialect.NORMALIZATION_STRATEGY in {
            NormalizationStrategy.CASE_INSENSITIVE, NormalizationStrategy.CASE_SENSITIVE,
        }
        output_names = tuple(
            identifier.name if preserve_case else source_dialect.normalize_identifier(identifier.copy()).name
            for identifier in identifiers
        )
    elif dialect not in {"postgres", "postgresql"}:
        # Stars and unaliased expressions have source-generated labels. The
        # runtime's schema cannot establish those foreign-dialect names.
        return None
    if any(id(table) not in model_ids for table in physical):
        return None  # the outer step would read another physical table
    nodes: list[exp.Select] = []
    parts: list[SplitPart] = []
    for table in statement.find_all(exp.Table):
        if id(table) not in model_ids:
            continue
        select = table.find_ancestor(exp.Select)
        if select is None:
            return None
        part = _eligible_part(select, table, dialect)
        if part is None:
            return None
        nodes.append(select)
        parts.append(part)
    if not nodes or not _outer_limit_is_literal(statement) or not _outer_step_is_safe(
        statement, nodes, model_ids, dialect,
    ):
        return None
    return ComplexSplitPlan(
        statement=statement, part_nodes=tuple(nodes), parts=tuple(parts), dialect=dialect,
        output_names=output_names,
    )


def _literal_limit(statement: exp.Expression) -> int | None:
    """The statement's own row count limit; ``None`` when it has none."""
    clause = statement.args.get("limit")
    if clause is None:
        return None
    count = clause.args.get("count") if isinstance(clause, exp.Fetch) else clause.expression
    return int(count.this) if isinstance(count, exp.Literal) and count.is_int else -1


def _outer_limit_is_literal(statement: exp.Expression) -> bool:
    """The outer step can be bounded only when its own limit is a plain count."""
    clause = statement.args.get("limit")
    options = clause.args.get("limit_options") if clause is not None else None
    if options is not None and (options.args.get("percent") or options.args.get("with_ties")):
        return False
    limit = _literal_limit(statement)
    return limit is None or limit >= 0


def _outer_step_is_safe(statement: exp.Expression, parts: Sequence[exp.Select],
                        model_ids: set[int], dialect: str) -> bool:
    inside_parts = {id(node) for part in parts for node in part.walk()}
    cte_names = {cte.alias_or_name.casefold() for cte in statement.find_all(exp.CTE)}
    for node in statement.walk():
        if isinstance(node, _SPLIT_FORBIDDEN):
            return False
        if is_bare_session_keyword(node):
            # SQLGlot represents these bare session keywords as columns.
            # Quoted and qualified names remain ordinary staged columns.
            return False
        if id(node) in inside_parts:
            continue
        if not outer_node_preserves_runtime_semantics(node, dialect):
            return False
        if isinstance(node, exp.Table) and id(node) not in model_ids and (
            node.args.get("db") or node.args.get("catalog")
            or not isinstance(node.this, exp.Identifier)
            or node.name.casefold() not in cte_names
        ):
            return False
    return True


def staging_columns(part: SplitPart, rows: Sequence[Mapping[str, Any]],
                    response_columns: Sequence[str]) -> tuple[WorkareaColumn, ...] | None:
    """Exact working-table columns ``c0..cn`` for a part's rows, or ``None``.

    The part's answer must name its columns as the part projects them, in the
    same order; otherwise positions cannot be trusted and nothing is staged.
    """
    if [name.casefold() for name in response_columns] != [
        name.casefold() for name in part.output_names
    ]:
        return None
    columns: list[WorkareaColumn] = []
    for index, name in enumerate(response_columns):
        kinds: set[str] = set()
        for row in rows:
            kind = _value_kind(row.get(name))
            if kind is None:
                return None
            if kind != "NULL":
                kinds.add(kind)
        sql_type = _column_type(kinds, part.aggregates[index])
        if sql_type is None:
            return None
        columns.append(WorkareaColumn(f"c{index}", sql_type))
    return tuple(columns)


def _value_kind(value: Any) -> str | None:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "BOOLEAN"
    if isinstance(value, int):
        return "BIGINT" if _BIGINT_MIN <= value <= _BIGINT_MAX else "NUMERIC"
    # Floating-point operations can differ from NUMERIC (for example ROUND
    # at a tie). The working area is numeric-only; keep the source's type by
    # answering the whole statement there rather than converting the part.
    if isinstance(value, float):
        return None
    if isinstance(value, Decimal):
        return "NUMERIC"
    if isinstance(value, str):
        return "TEXT"
    if isinstance(value, datetime):
        # A zoned value would be read in the runtime session's time zone, not
        # the source's: it is not staged.
        return None if value.utcoffset() is not None else "TIMESTAMP"
    if isinstance(value, date):
        return "DATE"
    if isinstance(value, uuid.UUID):
        return "UUID"
    return None


def _column_type(kinds: set[str], aggregate: str | None) -> str | None:
    if not kinds:
        # COUNT has a known numeric result; an empty SUM/AVG (or any other
        # all-NULL projection) does not prove its source type. Guessing
        # NUMERIC can change floating COALESCE/ROUND semantics (Bug-11846).
        return "NUMERIC" if aggregate == "count" else None
    if kinds <= {"BIGINT", "NUMERIC"}:
        return "NUMERIC" if "NUMERIC" in kinds else "BIGINT"
    if len(kinds) == 1:
        return next(iter(kinds))
    return None


def render_outer_step(plan: ComplexSplitPlan, relations: Sequence[str],
                      row_bound: int | None = None) -> str:
    """The outer step in PostgreSQL, each part replaced by its working table.

    ``row_bound`` limits the rows the working area returns (the smaller of it
    and the statement's own limit), so the result is bounded while it is read
    (constitution 1.16).
    """
    return _outer_statement(plan, relations, row_bound).sql(dialect="postgres")


def _outer_statement(plan: ComplexSplitPlan, relations: Sequence[str],
                     row_bound: int | None) -> exp.Expression:
    statement = plan.statement.copy()
    originals = {id(node): index for index, node in enumerate(plan.part_nodes)}
    copies: dict[int, exp.Select] = {}
    for original, copied in zip(plan.statement.walk(), statement.walk()):
        if id(original) in originals:
            copies[originals[id(original)]] = copied
    for index, node in copies.items():
        projections = []
        for position, projection in enumerate(plan.part_nodes[index].expressions):
            identifier = _projection_name(projection)
            projections.append(exp.Alias(
                this=exp.column(f"c{position}", quoted=True),
                alias=identifier.copy(),
            ))
        node.replace(
            exp.select(*projections).from_(
                exp.table_(relations[index], db=WORKAREA_SCHEMA, quoted=True)
            )
        )
    if row_bound is not None:
        own = _literal_limit(statement)
        statement = statement.limit(row_bound if own is None else min(own, row_bound), copy=False)
    # The query's division rule, as on the one-statement path: every division
    # is numeric and a zero divisor gives an empty value.
    # Resolve identifiers under the caller's rules before PostgreSQL sees
    # them. External output names are carried separately by position, so its
    # folding never changes a response label (or loses a duplicate position).
    return normalize_identifiers(guard_query_divisions(statement), dialect=plan.dialect)


def outer_step_is_type_safe(plan: ComplexSplitPlan,
                            staged: Sequence[Sequence[WorkareaColumn]]) -> bool:
    """Prove outer operations over the parts' transported type families.

    WorkareaColumn describes storage, not the source SQL type. A Python int
    cannot prove SMALLINT/INTEGER/BIGINT, and str cannot prove CHAR/TEXT. Carry
    that uncertainty through the same SQLGlot typing pass used for collation.
    Projection and COUNT need only the values; operations on an unproven type
    keep the source answer. Decimal values transport exactly, but their source
    precision, scale and arithmetic range are unknown. Decimal calculations
    therefore also keep the source answer, regardless of the input dialect
    (PostgreSQL-authored SQL can target BigQuery). Comparisons and other
    value-only operations can still use the transported decimals.
    """
    relations = [f"operand_{index}" for index in range(len(staged))]
    schema = {WORKAREA_SCHEMA: {
        relation: {
            column.name: (
                "UNKNOWN" if column.sql_type in {"TEXT", "BIGINT"}
                or part.aggregates[index] == "count" else column.sql_type
            )
            for index, column in enumerate(columns)
        }
        for relation, columns, part in zip(relations, staged, plan.parts)
    }}
    try:
        statement = qualify(
            _outer_statement(plan, relations, None), schema=schema, dialect="postgres",
            validate_qualify_columns=False,
        )
        statement = annotate_types(statement, schema=schema, dialect="postgres")
    except Exception:  # noqa: BLE001 - a statement that cannot be typed is not shown safe
        return False
    if any(not outer_node_preserves_runtime_semantics(node, plan.dialect, typed=True)
           for node in statement.walk()):
        return False
    if any(str(join.args.get("method") or "").upper() == "NATURAL" for join in statement.find_all(exp.Join)):
        # No explicit key predicates remain to prove the comparison types.
        return False
    for node in statement.walk():
        if isinstance(node, (exp.Func, exp.Binary, exp.Unary)) and not isinstance(
            node, (exp.Count, exp.Is),
        ):
            # NUMERIC staging proves the values, not the source's arithmetic
            # contract. Even NUMERIC(p,s) storage would not constrain PostgreSQL
            # intermediates like BigQuery NUMERIC. Keep calculations, casts and
            # constructors at the source; selecting/comparing existing values
            # and ranking them does not calculate a new decimal. Check result
            # types too, including casts/literals that introduce decimals.
            if not isinstance(node, (*_COLLATION_SENSITIVE, *_RANKING, exp.If)) and any(
                _is_decimal_type(value)
                for value in (node, *node.iter_expressions())
            ):
                return False
            # Inspect every scalar operation, including implicit comparisons,
            # casts and width-sensitive operators, rather than a symptom list.
            for operand in node.iter_expressions():
                if operand.find(exp.Column) is not None and _unproven_type(operand):
                    return False
    for node in statement.find_all(*_COLLATION_SENSITIVE):
        if isinstance(node, exp.Case):
            # Simple CASE compares its input with every WHEN value. Searched
            # CASE has explicit predicates, already inspected by this walk.
            operands = ([node.this] + [branch.this for branch in node.args.get("ifs") or []]
                        if node.this is not None else [])
        elif isinstance(node, exp.SetOperation):
            # Even UNION ALL resolves a common SQL type; CHAR -> TEXT can
            # strip padding at the source. Unknown types cannot prove parity.
            operands = list(node.this.selects) + list(node.expression.selects)
        elif isinstance(node, exp.Window):
            operands = node.args.get("partition_by") or []
        elif isinstance(node, exp.Distinct) and not node.expressions and not node.args.get("on"):
            operands = list(node.parent.selects)
        else:
            operands = [node.this] + [
                value for key, value in node.args.items()
                if key in ("expression", "expressions", "low", "high", "on", "query") and value is not None
            ]
        for operand in operands:
            for value in operand if isinstance(operand, list) else [operand]:
                if not isinstance(value, exp.Expression):
                    continue
                # Grouping sets and row comparisons contain several operands.
                values = list(value.flatten()) if isinstance(
                    value, (exp.Tuple, exp.Rollup, exp.Cube, exp.GroupingSets),
                ) else [value]
                for item in values:
                    kind = _operand_type(item)
                    if kind is None or any(
                        t.is_type(*exp.DataType.TEXT_TYPES, exp.DataType.Type.UNKNOWN)
                        for t in kind.find_all(exp.DataType)
                    ):
                        return False
    return True


def _is_decimal_type(value: exp.Expression) -> bool:
    kind = _operand_type(value)
    return kind is not None and any(
        item.is_type(exp.DataType.Type.DECIMAL, exp.DataType.Type.BIGDECIMAL)
        for item in kind.find_all(exp.DataType)
    )


def _unproven_type(value: exp.Expression) -> bool:
    kind = _operand_type(value)
    return kind is None or any(
        t.is_type(exp.DataType.Type.UNKNOWN) for t in kind.find_all(exp.DataType)
    )


def _operand_type(value: exp.Expression) -> exp.DataType | None:
    """The operand's type; an ``ORDER BY`` name of a select-list alias, which
    ``qualify`` leaves unqualified, takes the type of the projection it names.
    A ranking function, which sqlglot leaves untyped, is always a number."""
    if isinstance(value, exp.Column) and not value.table:
        query = value.find_ancestor(exp.Query)
        for projection in getattr(query, "selects", None) or ():
            if isinstance(projection, exp.Alias) and projection.alias == value.name:
                value = projection.this
                break
    inner = value.this if isinstance(value, exp.Window) else value
    if isinstance(inner, _RANKING):
        return exp.DataType.build("DOUBLE PRECISION" if isinstance(
            inner, (exp.PercentRank, exp.CumeDist)) else "BIGINT")
    return value.type


def _result_max_rows() -> int:
    value = int(system_snapshot_get("result.max_rows"))
    if value <= 0:
        raise ValueError("the result.max_rows setting must be positive")
    return value


RunPart = Callable[[str, int], Awaitable[Any]]
# The outer statement over the parts' working tables, given their relation
# names and the number of rows the working area may return.
RenderOuter = Callable[[Sequence[str], int], str]
# Whether the outer step computes the source's result over the staged types.
ProveOuter = Callable[[Sequence[Sequence[WorkareaColumn]]], bool]


async def answer_in_parts(
    plan: ComplexSplitPlan,
    run_part: RunPart,
    *,
    tenant_id: str,
    project_id: Any,
    model_id: Any,
    row_limit: int | None,
    statement_timeout_seconds: int,
    max_result_rows: int | None = None,
    limits: WorkareaLimits | None = None,
    session_factory: Any = None,
) -> SplitAnswer | None:
    """Answer the plan from governed parts, or ``None`` to answer at the source.

    ``run_part(sql, part_row_limit)`` answers one part through the governed
    path and returns its ``ExecuteResponse``; a refusal it raises refuses the
    statement. The outer step reads at most one row more than the caller may
    receive, within the source path's byte cap, and runs under
    ``statement_timeout_seconds``, the parts' own query time limit. Working tables are retired on every exit.
    """
    # Constitution 4.12 (Bug-13654): every model read is answered as its own
    # governed part, whatever their number. Parts may reflect different refresh
    # times; the answer reports each part's route and last refresh time.
    return await answer_parts(
        plan.parts, run_part,
        lambda relations, fetch: render_outer_step(plan, relations, row_bound=fetch),
        prove=lambda staged: outer_step_is_type_safe(plan, staged),
        output_names=plan.output_names,
        tenant_id=tenant_id, project_id=project_id, model_id=model_id,
        row_limit=row_limit, statement_timeout_seconds=statement_timeout_seconds,
        max_result_rows=max_result_rows,
        limits=limits, session_factory=session_factory,
    )


def operand_limits(
    selected: WorkareaLimits, count: int, max_result_rows: int | None = None,
) -> tuple[int, int, int]:
    """One allocation for planning capped children and admitting their results."""
    share_bytes, share_rows = request_operand_share(selected, count)
    max_rows = max_result_rows if max_result_rows is not None else _result_max_rows()
    return share_bytes, share_rows, max_rows


async def answer_parts(
    parts: Sequence[SplitPart],
    run_part: RunPart,
    render: RenderOuter,
    *,
    prove: ProveOuter,
    output_names: Sequence[str] | None,
    tenant_id: str,
    project_id: Any,
    model_id: Any,
    row_limit: int | None,
    statement_timeout_seconds: int,
    max_result_rows: int | None = None,
    limits: WorkareaLimits | None = None,
    session_factory: Any = None,
) -> SplitAnswer | None:
    """Answer an outer statement over governed parts, or ``None`` for the source.

    The one staging and read loop of every program answered from parts: the
    complex-SQL program (``answer_in_parts``) and the time-comparison program
    (``composition.period_parts``). Each part is answered by ``run_part`` and
    typed exactly (``staging_columns``); ``prove`` decides from the staged
    types whether the outer step gives the source's result; ``render`` writes
    the outer step over the working tables.
    """
    from src.composition.row_aligned_runtime import assert_workarea_admits_cold_operands

    started = time.monotonic()
    count = len(parts)
    try:
        selected = limits or workarea_limits()
        factory = await session_factory_or_default(session_factory)
        cold_read_limit = await assert_workarea_admits_cold_operands(
            count, count, session_factory=factory, limits=selected,
        )
    except (RuntimeDatabaseUnavailable, WorkareaError, SQLAlchemyError, OSError) as exc:
        logger.info("answered at the source: working area unavailable (%s)", exc)
        return None
    share_bytes, share_rows, max_rows = operand_limits(selected, count, max_result_rows)
    part_cap = min(share_rows, max_rows)

    staged: list[tuple[tuple[WorkareaColumn, ...], Any]] = []
    for part in parts:
        try:
            with source_byte_limit(cold_read_limit):
                response = await run_part(part.sql, part_cap)
                # Cached/buffered answers may not have gone through a source
                # reader in this context. Check them before retaining a part
                # or starting the next one, with the same byte counter.
                budget = _ResultBudget(None, effective_max_bytes())
                for row in response.rows:
                    budget.add(row.values())
        except (SourceResultTooLargeError, ResultTooLargeError):
            logger.info("answered at the source: a part exceeds its byte allowance")
            return None
        except HTTPException as exc:
            # The governed child maps a bounded source read to HTTP 413.
            # Security and every other refusal remain the child's refusal.
            if exc.status_code != 413:
                raise
            logger.info("answered at the source: a part exceeds its result allowance")
            return None
        if response.truncated:
            logger.info("answered at the source: a part exceeds its share")
            return None
        columns = staging_columns(part, response.rows, response.columns)
        if columns is None:
            logger.info("answered at the source: a part has no exact staging type")
            return None
        staged.append((columns, response))
    if not prove([columns for columns, _response in staged]):
        logger.info("answered at the source: outer type semantics are unproven")
        return None

    request_id = uuid.uuid4()
    reservations = []
    try:
        relations = []
        for columns, response in staged:
            reservation = await reserve_workarea_generation(
                tenant_id=tenant_id, project_id=project_id, model_id=model_id,
                request_id=request_id, origin_step_id=uuid.uuid4(),
                reserved_bytes=share_bytes, row_limit=share_rows,
                limits=selected, session_factory=factory,
            )
            reservations.append(reservation)
            names = response.columns
            await build_operand_relation(
                reservation, columns,
                ({f"c{i}": row.get(name) for i, name in enumerate(names)} for row in response.rows),
                session_factory=factory,
            )
            relations.append(reservation.relation_name)
        fetch = max_rows + 1 if row_limit is None else min(max_rows, row_limit) + 1
        outer_sql = render(relations, fetch)
        # The source path's byte cap, applied while the rows are read (1.16).
        budget = _ResultBudget(None, effective_max_bytes())
        try:
            async with factory() as session:
                await session.execute(text("SET TRANSACTION READ ONLY"))
                # A literal: SET does not take bind parameters.
                await session.execute(text(render_sql(exp.Set(expressions=[exp.SetItem(
                    this=exp.EQ(
                        this=exp.column("statement_timeout"),
                        expression=number(max(0, int(statement_timeout_seconds)) * 1000),
                    ),
                    kind="LOCAL",
                )]))))
                result = await session.stream(text(outer_sql))
                names = list(result.keys())
                if output_names is not None:
                    if len(output_names) != len(names):
                        return None
                    names = list(output_names)
                columns_out = disambiguate_column_names(names)
                fetched = []
                async for row in result:
                    budget.add(row)
                    fetched.append(dict(zip(columns_out, row)))
        except SourceResultTooLargeError as exc:
            raise ResultTooLargeError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - the source reports the statement's own error
            logger.info("answered at the source: outer step failed (%s)", exc)
            return None
    except (WorkareaError, RuntimeDatabaseUnavailable, SQLAlchemyError, TypeError, ValueError) as exc:
        logger.info("answered at the source: staging refused (%s)", exc)
        return None
    finally:
        for reservation in reversed(reservations):
            try:
                await retire_workarea_generation(
                    reservation.generation_id, drop_relation=True,
                    session_factory=factory, limits=selected,
                )
            except Exception:  # noqa: BLE001 - the cleanup sweep retires what remains
                logger.warning("working table retirement failed", exc_info=True)

    truncated = False
    if row_limit is not None and row_limit <= max_rows:
        truncated = len(fetched) > row_limit
        fetched = fetched[:row_limit]
    elif len(fetched) > max_rows:
        raise ResultTooLargeError(
            f"Result exceeds {max_rows} rows. Add filters or raise the result.max_rows setting."
        )
    return SplitAnswer(
        rows=fetched, columns=columns_out, part_responses=tuple(response for _columns, response in staged),
        outer_sql=outer_sql, truncated=truncated,
        elapsed_ms=max(0, int((time.monotonic() - started) * 1000)),
    )


__all__ = [
    "ComplexSplitPlan",
    "SplitAnswer",
    "SplitPart",
    "answer_in_parts",
    "answer_parts",
    "outer_step_is_type_safe",
    "plan_complex_split",
    "render_outer_step",
    "staging_columns",
]
