"""Preserve physical measure rows over an already governed join population.

This is a source SQL construction, not a join planner. The input SELECT must
already contain the chosen joins and all row/security predicates. Each measure
scan contributes a physical row once when that row occurs in that population.
Identical physical rows remain separate rows; no DISTINCT repairs an aggregate.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

import sqlglot
from sqlglot import exp

from shared.semantic.graph_order import is_fact_table
from src.ir.logical_query import BoundQuery, RouteDecision, SemanticBindingError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession



# Physical column types that cannot participate in NullSafeEQ full-row
# membership. Exact fact-grain compares complete deployed rows; these families
# are not ordinary scalar keys across claimed dialects. Refuse before SQL.
_UNSUPPORTED_FACT_GRAIN_PHYSICAL_TYPES = frozenset({
    "json",
    "jsonb",
    "xml",
    "bytea",
    "blob",
    "geography",
    "geometry",
    "vector",
    "hstore",
    "tsvector",
    "tsquery",
    "userdata",
    "user-defined",
})


def _null_safe_eq(left: exp.Expression, right: exp.Expression, dialect: str) -> exp.Expression:
    """``left`` equals ``right``, with NULL matching NULL.

    Native ``IS NOT DISTINCT FROM`` (or the dialect's own spelling) where the
    dialect has it; otherwise ``(a = b OR (a IS NULL AND b IS NULL))``. The two
    differ only when exactly one side is NULL (FALSE versus NULL), which a
    positive ``WHERE`` conjunction treats the same: the row is not a member.
    """
    from src.rewrite.dialects import NULL_SAFE_EQUALITY, dialect_capability

    if dialect_capability(dialect, NULL_SAFE_EQUALITY):
        return exp.NullSafeEQ(this=left, expression=right)
    both_null = exp.and_(
        exp.Is(this=left.copy(), expression=exp.Null()),
        exp.Is(this=right.copy(), expression=exp.Null()),
    )
    return exp.paren(exp.or_(exp.EQ(this=left, expression=right), both_null), copy=False)


def _normalize_fact_grain_physical_type_token(data_type: str) -> str:
    """Lower/strip; take the leading token before ``(`` or whitespace."""
    head = (data_type or "").strip().lower().split("(", 1)[0].strip()
    if not head:
        return ""
    return head.split()[0]


def _unsupported_fact_grain_physical_type(data_type: str) -> bool:
    """True when ``data_type`` is a non-scalar family unsafe for exact membership."""
    token = _normalize_fact_grain_physical_type_token(data_type)
    if not token:
        return False
    if token in _UNSUPPORTED_FACT_GRAIN_PHYSICAL_TYPES:
        return True
    # Postgres array spellings: ``integer[]``, ``ARRAY``, ``array of …``.
    if token.startswith("array") or token.endswith("[]"):
        return True
    return False


def selected_group_requires_exact_grain(bound_query: BoundQuery) -> bool:
    """Identify the selected deployed multi-fact source contract."""
    from src.semantic.snapshot_resolver import _validate_fact_group_membership

    shape = getattr(bound_query, "deployed_shape", None)
    selected = getattr(bound_query.logical_query, "composed_fact_group_id", None)
    if shape is not None and selected is not None:
        for group in shape.fact_groups:
            if str(group.get("id")) == str(selected):
                _, count = _validate_fact_group_membership(
                    shape, group, model_label=getattr(bound_query.model, "display_name", None),
                )
                return count > 1
    return False


async def preserve_bound_measure_row_grain(
    bound_query: BoundQuery, db: AsyncSession, decision: RouteDecision,
) -> str:
    """Use the renderer's deployed occurrence binding after security injection."""
    from src.rewrite.source_sql import (
        _prepare_source_dependencies, _load_model_graph, _bind_source_dependency_graph,
        _bind_no_column_source_graph,
    )
    from src.semantic.fact_group_population import source_population_plan

    if getattr(bound_query.logical_query, "drill_join_path_ids", None):
        raise SemanticBindingError(
            "Exact linked-fact source execution cannot yet prove an explicit drill join path."
        )

    from src.rewrite.dialect_resolution import verify_routed_source_sql

    evidence = getattr(bound_query, "source_evidence", None)
    verify_routed_source_sql(evidence, decision)
    dependencies = await _prepare_source_dependencies(bound_query, db)
    compiled = getattr(decision, "security_compiled", None)
    tables, joins, columns, udas = await _load_model_graph(bound_query, db, dependencies.uda_ids)
    owners = getattr(compiled, "security_column_owners", ()) or ()
    no_columns = not (dependencies.col_ids or dependencies.uda_ids or dependencies.calc_expression_table_ids)
    if no_columns:
        from src.rewrite.snapshot_graph_resolvers import resolve_base_table
        base = await resolve_base_table(
            bound_query.model, db, deployed_shape=bound_query.deployed_shape,
            bound_query=bound_query,
        )
        graph = _bind_no_column_source_graph(
            bound_query, base, tables, joins, columns,
            security_column_owners=owners, allow_fanout=True,
        )
    else:
        graph = _bind_source_dependency_graph(
            bound_query, dependencies, tables, joins, columns, udas,
            security_column_owners=owners, allow_fanout=True,
        )
    if source_population_plan(graph) is None:
        raise SemanticBindingError(
            "The selected source plan cannot preserve every population-defining join."
        )
    aliases = {
        table_id: (graph.tables_by_id[table_id].alias or f"t_{index}")
        for index, table_id in enumerate(sorted(graph.tables_by_id if no_columns else graph.required_table_ids, key=str))
        if table_id in graph.tables_by_id
    }
    aliases.setdefault(graph.base_table.id, graph.base_table.alias or "base")
    by_alias: dict[str, list[str]] = {}
    types_by_alias: dict[str, list[str]] = {}
    keys_by_alias: dict[str, list[str]] = {}
    for table_id, alias in aliases.items():
        cols = [
            col for col in graph.columns_by_id.values()
            if str(col.model_table_id) == str(table_id)
        ]
        by_alias[alias] = [col.column_name for col in cols]
        types_by_alias[alias] = [
            str(getattr(col, "data_type", None) or "") for col in cols
        ]
        # Bug-10319: the source's declared primary key (introspected, never
        # inferred from data) identifies a physical row on its own.
        keys_by_alias[alias] = [
            col.column_name for col in cols if getattr(col, "is_primary_key", False)
        ]
    dialect = decision.target_dialect or "postgres"
    rendered = preserve_measure_row_grain(
        decision.rewritten_query, columns_by_alias=by_alias,
        base_alias=aliases[graph.base_table.id], dialect=dialect,
        column_types_by_alias=types_by_alias,
        key_columns_by_alias=keys_by_alias,
        security_subqueries=security_subqueries(compiled, dialect),
        dimension_aliases=frozenset(
            table.alias for table in graph.tables_by_id.values()
            if table.alias and not is_fact_table(table)
        ),
    )
    if evidence is not None:
        evidence.rendered_source_tables = {
            table_id: graph.tables_by_id[table_id] for table_id in graph.required_table_ids
        }
        evidence.rendered_sql = rendered
        evidence.rendered_dialect = dialect
    return rendered


def _render(tree: exp.Expression, dialect: str) -> str:
    """Emit through the single render boundary (F-006-02). The trees here were
    parsed from SQL already rendered for ``dialect``, so they are not
    PostgreSQL-canonical."""
    from src.rewrite.dialects import render_tree_for_dialect

    return render_tree_for_dialect(tree, dialect, pg_canonical=False)


def security_subqueries(compiled, dialect: str) -> frozenset[str]:
    """The subqueries the row-security compiler produced for this request.

    Bug-10316: a user-mapping rule compiles to ``col IN (SELECT value FROM
    mapping WHERE user = ...)``. Rendered in the execution dialect exactly as the
    router injects it, so only these are admitted into the exact population and
    a user-authored subquery still refuses.
    """
    if compiled is None or not getattr(compiled, "sql_expression", None):
        return frozenset()
    from src.rewrite.dialects import render_predicate_for_dialect

    rendered = render_predicate_for_dialect(compiled, dialect)
    return frozenset(
        _render(node, dialect)
        for node in sqlglot.parse_one(rendered, read=dialect).find_all(exp.Subquery)
    )


def preserve_measure_row_grain(
    sql: str,
    *,
    columns_by_alias: Mapping[str, Sequence[str]],
    base_alias: str,
    dialect: str = "postgres",
    column_types_by_alias: Mapping[str, Sequence[str]] | None = None,
    key_columns_by_alias: Mapping[str, Sequence[str]] | None = None,
    security_subqueries: frozenset[str] = frozenset(),
    dimension_aliases: frozenset[str] | None = None,
) -> str:
    """Aggregate each physical owner through EXISTS in the governed population.

    Column lists must describe the complete deployed physical row, including
    join/filter columns. NULL-safe comparisons retain nullable physical rows.
    A presence column distinguishes an outer-join placeholder from a real row
    whose columns are all NULL. Requested grain defines the output groups.
    Unsupported shapes fail before SQL reaches the source.

    When ``column_types_by_alias`` is provided it must parallel
    ``columns_by_alias`` per alias. Types that cannot prove NullSafeEQ
    full-row membership (json/jsonb, arrays, xml, bytea/blob, geo, vector,
    hstore, tsvector/tsquery, …) raise ``SemanticBindingError`` before SQL
    is emitted. Omitting types preserves legacy callers.

    Bug-10319: when ``key_columns_by_alias`` names a table's declared primary
    key, a physical row is identified by those columns alone (plain equality;
    a primary key is never NULL), so only they are carried and type-checked
    and the source can use a hash semi-join. A table without a declared key
    keeps the complete-row comparison.

    Bug-10316: a subquery is admitted only in WHERE and only when it is one of
    ``security_subqueries`` (the row-security compiler's own semijoins). It
    stays inside the population, so row security still decides which physical
    rows count; its tables are not population members.
    """
    query = sqlglot.parse_one(sql, read=dialect)
    if not isinstance(query, exp.Select):
        raise SemanticBindingError("Exact fact-grain SQL requires a SELECT.")
    if query.find(exp.AggFunc) is None:
        return sql
    if query.args.get("with_"):
        raise SemanticBindingError(
            "A linked-fact CTE with aggregates cannot yet preserve physical row grain."
        )
    if any(query.args.get(key) for key in ("qualify", "distinct")):
        raise SemanticBindingError("This source shape has no exact fact-grain rendering yet.")
    where = query.args.get("where")
    admitted = [
        node for node in query.find_all(exp.Subquery)
        if _render(node, dialect) in security_subqueries
        and where is not None and node.find_ancestor(exp.Where) is where
    ]
    # Bug-13093: exact grain stops one fact's rows multiplying another's. A
    # query that reads at most one table not known to be a dimension (a member
    # query over dimension tables) has no such fan-out and runs as written.
    if dimension_aliases is not None and sum(
        table.alias_or_name not in dimension_aliases
        for table in query.find_all(exp.Table)
        if not any(table.find_ancestor(exp.Subquery) is node for node in admitted)
    ) <= 1:
        return sql
    if query.find(exp.Window) or any(
        node not in admitted for node in query.find_all(exp.Subquery)
    ):
        raise SemanticBindingError("Nested/window source expressions require exact grain preparation.")

    def in_security_subquery(node: exp.Expression) -> bool:
        return node.find_ancestor(exp.Subquery) is not None
    group = query.args.get("group")
    # Bug-10466: detect by node type, not by the ``group.args`` slot. From
    # sqlglot 30.19 GROUPING SETS/CUBE/ROLLUP parse into ``group.expressions``,
    # so a slot-only check silently admits them on newer releases.
    if group and (
        any(group.args.get(key) for key in ("grouping_sets", "cube", "rollup"))
        or group.find(exp.GroupingSets, exp.Cube, exp.Rollup) is not None
    ):
        raise SemanticBindingError("Grouping sets require exact grain preparation.")
    grains = list(group.expressions) if group else []
    tables = {
        table.alias_or_name: table for table in query.find_all(exp.Table)
        if not in_security_subquery(table)
    }
    if base_alias not in tables or any(alias not in columns_by_alias for alias in tables):
        raise SemanticBindingError("Exact fact-grain SQL is missing deployed source columns.")
    if any(not columns_by_alias[alias] for alias in tables):
        raise SemanticBindingError("Exact fact-grain SQL requires each source row's columns.")
    keys = {
        alias: list((key_columns_by_alias or {}).get(alias) or ())
        for alias in tables
    }
    for alias, key_columns in keys.items():
        if any(column not in columns_by_alias[alias] for column in key_columns):
            raise SemanticBindingError("Exact fact-grain key columns must be deployed source columns.")
    if column_types_by_alias is not None:
        for alias in tables:
            columns = columns_by_alias[alias]
            if alias not in column_types_by_alias:
                raise SemanticBindingError(
                    "Exact fact-grain SQL is missing deployed physical column types."
                )
            types = column_types_by_alias[alias]
            if len(types) != len(columns):
                raise SemanticBindingError(
                    "Exact fact-grain column types must match deployed source columns."
                )
            for column_name, data_type in zip(columns, types):
                if keys[alias] and column_name not in keys[alias]:
                    continue
                if _unsupported_fact_grain_physical_type(data_type):
                    raise SemanticBindingError(
                        "Exact fact-grain cannot compare unsupported physical "
                        f"column type {data_type!r} on {alias}.{column_name}."
                    )

    # Generated names are local to this statement and avoid authored identifiers.
    used = {node.name.casefold() for node in query.find_all(exp.Identifier)}

    def name(stem: str) -> str:
        candidate = stem
        while candidate.casefold() in used:
            candidate += "_"
        used.add(candidate.casefold())
        return candidate

    population_name, grain_name = name("_fact_population"), name("_fact_grain")
    presence = name("_fact_present")
    grain_columns = [name(f"_grain_{index}") for index in range(len(grains))]
    identity_columns = {
        alias: keys[alias] or list(columns_by_alias[alias]) for alias in tables
    }
    population_columns = {
        (alias, column): name(f"_row_{index}_{column_index}")
        for index, alias in enumerate(tables)
        for column_index, column in enumerate(identity_columns[alias])
    }
    present_columns = {alias: name(f"_present_{index}") for index, alias in enumerate(tables)}

    def column(value: str, table: str | None = None) -> exp.Column:
        return exp.column(value, table=table, quoted=True)

    def relation(value: str) -> exp.Table:
        return exp.Table(this=exp.to_identifier(value, quoted=True))

    population = query.copy()
    for key in ("group", "having", "order", "limit", "offset"):
        population.set(key, None)
    population.set("expressions", [
        exp.alias_(column(col, alias), out, quoted=True)
        for (alias, col), out in population_columns.items()
    ] + [
        exp.alias_(column(presence, alias), out, quoted=True)
        for alias, out in present_columns.items()
    ] + [exp.alias_(grain.copy(), out, quoted=True) for grain, out in zip(grains, grain_columns)])
    for table in [t for t in population.find_all(exp.Table) if not in_security_subquery(t)]:
        scan = exp.select(
            exp.Column(this=exp.Star(), table=exp.to_identifier(table.alias_or_name, quoted=True)),
            exp.alias_(exp.Literal.number(1), presence, quoted=True),
        ).from_(table.copy())
        table.replace(scan.subquery(table.alias_or_name))

    grain_by_sql = {_render(grain, dialect): out for grain, out in zip(grains, grain_columns)}

    def render(node: exp.Expression) -> exp.Expression:
        if isinstance(node, (exp.AggFunc, exp.Filter, exp.WithinGroup)):
            owners = {col.table for col in node.find_all(exp.Column)}
            if "" in owners or len(owners) > 1:
                raise SemanticBindingError("An aggregate must have one proven physical row owner.")
            owner = next(iter(owners), base_alias)
            if owner not in tables:
                raise SemanticBindingError("An aggregate's physical row owner is absent.")
            # Bug-10319: a declared primary key identifies the row by plain equality.
            def match(left: exp.Expression, right: exp.Expression) -> exp.Expression:
                if keys[owner]:
                    return exp.EQ(this=left, expression=right)
                return _null_safe_eq(left, right, dialect)

            comparisons = [
                match(column(col, owner), column(population_columns[owner, col], population_name))
                for col in identity_columns[owner]
            ] + [
                _null_safe_eq(column(out, grain_name), column(out, population_name), dialect)
                for out in grain_columns
            ] + [
                exp.EQ(this=column(present_columns[owner], population_name), expression=exp.Literal.number(1))
            ]
            membership = exp.select("1").from_(relation(population_name)).where(exp.and_(*comparisons))
            aggregate = exp.select(node.copy()).from_(tables[owner].copy()).where(exp.Exists(this=membership))
            return exp.Subquery(this=aggregate)
        grain_column = grain_by_sql.get(_render(node, dialect))
        if grain_column is not None:
            return column(grain_column, grain_name)
        result = node.copy()
        for key, value in list(result.args.items()):
            if isinstance(value, exp.Expression):
                result.set(key, render(value))
            elif isinstance(value, list):
                result.set(key, [render(item) if isinstance(item, exp.Expression) else item for item in value])
        return result

    output = exp.select(*(render(item) for item in query.expressions))
    output = output.with_(population_name, as_=population)
    if grains:
        domain = exp.select(*(column(out) for out in grain_columns)).from_(relation(population_name))
        domain = domain.group_by(*(column(out) for out in grain_columns))
        output = output.with_(grain_name, as_=domain).from_(relation(grain_name))
    having = query.args.get("having")
    if having:
        output = output.where(render(having.this))
    for key in ("order", "limit", "offset"):
        if query.args.get(key):
            output.set(key, render(query.args[key]))
    return _render(output, dialect)
