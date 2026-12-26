"""PostgreSQL aggregate semantics for targets without FILTER or with other empty results."""
from __future__ import annotations

from decimal import Decimal

from sqlglot import exp

from shared.sqlglot_compat import group_constant_keys_once, group_uses_output_alias, redshift_text_bytes
from shared.sqlglot_postgres_functions import (
    PostgresFunctionUnavailable, annotate_source_types, has_repeatable_arguments, is_code_point_collation,
)


def lower_aggregate_filters(tree: exp.Expression, dialect: str, *, schema=None) -> exp.Expression:
    if dialect not in {"bigquery", "tsql", "redshift", "snowflake"} or not tree.find(exp.Filter):
        return tree
    # ARRAY_AGG retains NULL inputs and needs its dialect's specific rule.
    # Visit children first so a replacement never hides a nested filter.
    for node in reversed(list(tree.find_all(exp.Filter))):
        if isinstance(node.this, exp.ArrayAgg):
            continue
        replacement = filter_to_case(node, dialect)
        if node is tree:
            tree = replacement
        else:
            node.replace(replacement)
    if dialect == "redshift":
        _lower_filtered_ranks(tree, schema)
    return tree


def filter_to_case(node: exp.Filter, dialect: str) -> exp.Expression:
    """``agg(x) FILTER (WHERE c)`` -> ``agg(CASE WHEN c THEN x END)``.

    The aggregates ignore NULL, so rows outside the filter drop out exactly as
    the FILTER clause drops them; ``COUNT(*)`` counts a non-NULL marker."""
    agg = node.this.copy()
    cond = node.expression.this

    def _when(value: exp.Expression) -> exp.Expression:
        return exp.Case(ifs=[exp.If(this=cond.copy(), true=value)])

    if isinstance(agg, exp.WithinGroup):
        # Direct arguments (e.g. the percentile fraction) are group
        # constants. Only the ordered input varies by row.
        keys = agg.expression.expressions
        if len(keys) != 1 or not isinstance(keys[0], exp.Ordered):
            raise PostgresFunctionUnavailable("Filtered ordered aggregates require a single sort key.")
        if isinstance(agg.this, exp.PercentileDisc):
            agg.meta["filtered_rank"] = "discrete"
        elif agg.this.key == "mode" or agg.this.name.upper() == "MODE":
            agg.meta["filtered_rank"] = "mode"
        keys[0].set("this", _when(keys[0].this))
        return agg

    order = agg.this if isinstance(agg.this, exp.Order) else None
    owner = order if order is not None else agg
    target = owner.this
    if isinstance(target, exp.Distinct):
        if order is not None:
            values = target.expressions
            if (len(values) != 1 or any(key.this != values[0] for key in order.expressions)
                    or not has_repeatable_arguments(values[0])):
                raise PostgresFunctionUnavailable("Cannot preserve the filtered DISTINCT ordering.")
            if isinstance(agg, exp.Count):
                # COUNT depends only on membership, never on input order.
                agg.set("this", target)
            elif (dialect == "bigquery" and isinstance(agg, exp.GroupConcat)
                  and has_repeatable_arguments(cond)):
                for key in order.expressions:
                    key.set("this", _when(key.this))
            else:
                raise PostgresFunctionUnavailable("Cannot preserve the filtered DISTINCT ordering.")
        target.set("expressions", [_when(e) for e in target.expressions])
    elif isinstance(target, exp.Star) or (isinstance(agg, exp.Count) and target is None):
        owner.set("this", _when(exp.Literal.number(1)))
    elif isinstance(target, exp.Expression):
        owner.set("this", _when(target))
    else:
        raise PostgresFunctionUnavailable("Cannot preserve FILTER on this aggregate. Use an explicit CASE expression.")
    return agg


def snowflake_string_aggregate(node: exp.Expression) -> exp.Expression:
    """PostgreSQL ``STRING_AGG`` over no value other than NULL is NULL, while
    Snowflake ``LISTAGG`` returns ''. Return the aggregate only when the same
    values, after any lowered FILTER and over the same window, count at least
    one that is not NULL, so a genuine empty string stays ''."""
    aggregate = node.this if isinstance(node, exp.Window) else node
    target = aggregate.this.this if isinstance(aggregate.this, exp.Order) else aggregate.this
    if isinstance(target, exp.Distinct):
        target = target.expressions[0] if len(target.expressions) == 1 else None
    if not isinstance(target, exp.Expression) or not has_repeatable_arguments(target):
        raise PostgresFunctionUnavailable(
            "The snowflake source cannot preserve PostgreSQL STRING_AGG of a value that cannot "
            "safely be evaluated twice."
        )
    count = exp.Count(this=target.copy())
    if isinstance(node, exp.Window):
        window = node.copy()
        window.set("this", count)
        count = window
    present = exp.GT(this=count, expression=exp.Literal.number(0))
    return exp.Case(ifs=[exp.If(this=present, true=node.copy())])


def _lower_filtered_ranks(tree: exp.Expression, schema) -> None:
    """Compute frequencies or population sizes before ranking within each group.

    Keep one row per input until the original aggregation, including groups
    with no qualifying values. Other measures still see the original rows.
    """
    by_query: dict[int, list[exp.WithinGroup]] = {}
    for node in tree.find_all(exp.WithinGroup):
        if not node.meta.get("filtered_rank"):
            continue
        query = node.find_ancestor(exp.Select)
        if query is None:
            raise PostgresFunctionUnavailable("Filtered mode and discrete percentile require a complete SELECT.")
        by_query.setdefault(id(query), []).append(node)
    if not by_query:
        return
    from sqlglot.errors import OptimizeError
    from sqlglot.optimizer.scope import traverse_scope
    from sqlglot.schema import ensure_schema

    schema = ensure_schema(schema, dialect="postgres")
    exposed: dict[int, list[str] | None] = {}
    try:
        annotate_source_types(tree, schema, exposed_columns=exposed)
    except OptimizeError as exc:
        raise PostgresFunctionUnavailable("Cannot resolve the filtered aggregate grouping or ordering.") from exc
    for scope in traverse_scope(tree):
        nodes = by_query.pop(id(scope.expression), None)
        if nodes:
            _lower_query(scope, nodes, schema, exposed)
    if by_query:
        raise PostgresFunctionUnavailable("Cannot resolve the filtered aggregate input relation.")


def _ordering_bytes(node: exp.WithinGroup) -> bool:
    """Whether the ordered argument is text ranked by its UTF-8 bytes."""
    case = node.expression.expressions[0].this
    branch = case.args["ifs"][0]
    value = branch.args["true"]
    explicit_binary = isinstance(value.unnest(), exp.Collate)
    if explicit_binary:
        if not is_code_point_collation(value.unnest()):
            raise PostgresFunctionUnavailable(
                "Cannot preserve the filtered aggregate ordering. Use COLLATE pg_catalog.ucs_basic "
                "or no collation."
            )
        # Byte order is code point order; the target needs no collation.
        value = value.unnest().this
        branch.set("true", value)
    dtype = value.type
    if dtype is not None and value.find(exp.Collate) is None:
        if dtype.is_type("varchar", "text"):
            # PostgreSQL documents an arbitrary choice among equally frequent
            # values, so MODE needs only byte equality. A discrete percentile
            # selects by position, which only a code point collation fixes.
            if explicit_binary or node.meta["filtered_rank"] == "mode":
                return True
            raise PostgresFunctionUnavailable(
                "Cannot preserve the filtered aggregate ordering of text. Order the discrete "
                "percentile by the text COLLATE pg_catalog.ucs_basic."
            )
        if not explicit_binary and (dtype.this in exp.DataType.NUMERIC_TYPES
                                    or dtype.is_type("date", "timestamp", "timestamptz")):
            return False
    raise PostgresFunctionUnavailable(
        "Cannot preserve the filtered aggregate ordering. Use a known numeric, date, timestamp "
        "or ordinary text expression without a custom collation."
    )


def _grouping_bytes(key: exp.Expression) -> bool:
    """Whether a grouping key is text whose groups need byte identity."""
    dtype = key.type
    if dtype is not None and key.find(exp.Collate) is None:
        if dtype.is_type("varchar", "text"):
            return True
        if dtype.this in exp.DataType.NUMERIC_TYPES or dtype.is_type("date", "timestamp", "timestamptz", "boolean"):
            return False
    raise PostgresFunctionUnavailable(
        "Cannot preserve the filtered aggregate grouping. Group by a known numeric, date, timestamp, "
        "boolean or ordinary text expression without a custom collation."
    )


def _folded(identifier: exp.Expression) -> str:
    """The name PostgreSQL compares: unquoted identifiers fold to lower case."""
    from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

    return normalize_identifiers(identifier.copy(), dialect="postgres").name


def _resolve_group_keys(scope, group, schema, exposed) -> None:
    query = scope.expression
    aliases = {}
    for item in query.expressions:
        if isinstance(item, exp.Alias):
            aliases.setdefault(_folded(item.args["alias"]), []).append(item.unalias())
    inputs = set()
    complete = True
    for reference, source in scope.selected_sources.values():
        if isinstance(source, exp.Table):
            names = list(schema.column_names(source))
        elif isinstance(source.expression, exp.Values):
            names = [f"column{i + 1}" for i in range(len(source.expression.expressions[0].expressions))]
        else:
            names = list(exposed.get(id(source.expression)) or ())
        # A CTE's declaration renames a prefix. A reference can in turn
        # rename a different prefix, leaving both tails in place.
        complete = complete and bool(names)
        if not isinstance(source, exp.Table):
            declaration = source.expression.parent
            if isinstance(declaration, exp.CTE):
                prefix = [_folded(c) for c in declaration.args["alias"].columns]
                names[:len(prefix)] = prefix
        alias = reference.args.get("alias")
        if alias is None and isinstance(reference.parent, exp.Subquery):
            alias = reference.parent.args.get("alias")
        if alias:
            names[:len(alias.columns)] = [_folded(c) for c in alias.columns]
        inputs.update(names)

    for key in list(group.expressions):
        bare = key.unnest()
        if isinstance(bare, exp.Literal):
            if not bare.is_int or not 1 <= int(bare.this) <= len(query.expressions):
                raise PostgresFunctionUnavailable("Use a valid projection number for the grouping key.")
            value = query.expressions[int(bare.this) - 1].unalias()
        elif isinstance(bare, exp.Column) and group_uses_output_alias(
                bare, name := _folded(bare), group, aliases, inputs):
            value, *others = aliases[name]
            if not complete or any(other != value for other in others):
                raise PostgresFunctionUnavailable(f'GROUP BY "{bare.name}" is ambiguous.')
        else:
            continue
        if value.find(exp.AggFunc, exp.Window, exp.WithinGroup, exp.Star):
            raise PostgresFunctionUnavailable("Use a non-aggregate grouping expression.")
        key.replace(value.copy())


def _constant_key(key: exp.Expression) -> bool:
    return key.find(exp.Column) is None


def _lower_query(scope, nodes: list[exp.WithinGroup], schema, exposed) -> None:
    query = scope.expression
    text_keys = [_ordering_bytes(node) for node in nodes]
    group = query.args.get("group")
    keys = group.expressions if group else []
    if group and any(group.args.get(k) for k in ("rollup", "cube", "grouping_sets", "totals")):
        raise PostgresFunctionUnavailable("Filtered mode and discrete percentile require a single grouping level.")
    if group:
        _resolve_group_keys(scope, group, schema, exposed)
        keys = group.expressions
    if any(not has_repeatable_arguments(key) for key in keys):
        raise PostgresFunctionUnavailable(
            "Filtered mode and discrete percentile require repeatable grouping expressions."
        )
    # A resolved key that reads no input column, such as the value of
    # ``SELECT 2 AS bucket ... GROUP BY bucket``, is one value for every row:
    # it separates no rows, Redshift refuses it as a window key and would read
    # a bare number as a projection position. Only varying keys stay.
    keys = [key for key in keys if not _constant_key(key)]
    # Redshift ignores trailing blanks in comparisons. Use bytes in each grouping layer.
    byte_keys = [_grouping_bytes(key) for key in keys]

    # Move source relations and row restrictions together. Project only the
    # inputs used above this boundary, keeping joined names unambiguous.
    sources = scope.selected_sources
    inputs = exp.Select()
    for arg in ("from_", "joins", "where"):
        inputs.set(arg, query.args.pop(arg, None))
    for i, node in enumerate(nodes):
        ordered = node.expression.expressions[0]
        inputs.append("expressions", exp.alias_(ordered.this.copy(), f"_value_{i}"))
        ordered.set("this", exp.Null())
    if any(isinstance(n, exp.Select) and n is not query and n.find_ancestor(exp.CTE) is None
           for n in query.walk()):
        raise PostgresFunctionUnavailable("Cannot rank filtered values across a nested scalar query.")
    columns = [c for c in query.find_all(exp.Column) if c.find_ancestor(exp.Select) is query]
    aliases = {_folded(item.args["alias"]) for item in query.expressions if isinstance(item, exp.Alias)}
    order = query.args.get("order")
    projected = {}
    for column in columns:
        if not column.table and _folded(column) in aliases:
            if order and column.find_ancestor(exp.Order) is order and isinstance(column.parent, exp.Ordered):
                continue
        relation, field = column.meta.get("qualified_input", ("", _folded(column)))
        if not relation:
            if column.table:
                relation = _folded(column.args["table"])
            elif len(sources) == 1:
                relation = next(iter(sources))
            else:
                raise PostgresFunctionUnavailable(f'Cannot resolve the filtered aggregate input "{column.name}".')
        token = relation, field
        if token not in projected:
            name = f"_input_{len(projected)}"
            projected[token] = name
            inputs.append("expressions", exp.alias_(column.copy(), name))
        ref = exp.column(projected[token])
        column.replace(exp.Alias(this=ref, alias=column.this.copy()) if column.parent is query else ref)

    keys = [key for key in group.expressions if not _constant_key(key)] if group else []
    counts = exp.select("*").from_(inputs.subquery("_inputs", copy=False), copy=False)
    ranked = exp.select("*").from_(counts.subquery("_counts", copy=False), copy=False)
    for i, node in enumerate(nodes):
        ordered = node.expression.expressions[0]
        mode = node.meta["filtered_rank"] == "mode"
        value, size, rank = f"_value_{i}", f"_size_{i}", f"_rank_{i}"
        partition = [redshift_text_bytes(key.copy()) if text else key.copy()
                     for key, text in zip(keys, byte_keys)]
        # Rank and break frequency ties in byte order. Only the untouched
        # value is counted and returned, including NULL for rejected rows.
        comparison = redshift_text_bytes(exp.column(value)) if text_keys[i] else exp.column(value)
        if mode:
            partition.append(comparison.copy())
        count = exp.Window(this=exp.Count(this=exp.column(value)), partition_by=partition)
        counts.append("expressions", exp.alias_(count, size))
        sorts = [exp.Ordered(this=comparison, desc=ordered.args.get("desc"), nulls_first=False)]
        if mode:
            sorts.insert(0, exp.Ordered(this=exp.column(size), desc=True, nulls_first=False))
        number = exp.Window(this=exp.RowNumber(), partition_by=[key.copy() for key in partition[:len(keys)]],
                            order=exp.Order(expressions=sorts))
        ranked.append("expressions", exp.alias_(number, rank))
        position = exp.Literal.number(1)
        if not mode:
            fraction = node.this.this
            if not isinstance(fraction, exp.Literal) or not fraction.is_number or not 0 <= Decimal(fraction.this) <= 1:
                raise PostgresFunctionUnavailable("Use a constant percentile between zero and one.")
            # PostgreSQL multiplies in float8 before rounding up to a row number.
            product = exp.Mul(this=exp.cast(fraction.copy(), "DOUBLE"), expression=exp.column(size))
            position = exp.Greatest(this=position, expressions=[exp.cast(exp.Ceil(this=product), "BIGINT")])
        selected = exp.Case(ifs=[exp.If(this=exp.column(rank).eq(position), true=exp.column(value))])
        node.replace(exp.Max(this=selected))
    if group and not keys:
        group_constant_keys_once(query)
    elif group:
        # The original keys stay grouped for the projection; the byte keys
        # only separate values that Redshift would compare as equal.
        group.set("expressions", [*keys, *(redshift_text_bytes(key.copy())
                                           for key, text in zip(keys, byte_keys) if text)])
    query.set("from_", exp.From(this=ranked.subquery("_ranked", copy=False)))
