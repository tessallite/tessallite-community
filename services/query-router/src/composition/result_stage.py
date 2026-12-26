"""SQL controls over already aggregated, aligned governed figures."""
from __future__ import annotations

from dataclasses import dataclass, replace

import sqlglot
from sqlglot import exp

from shared.connector_qualify import identifier_node
from shared.result_column_names import disambiguate_column_names
from shared.semantic.calculated_expression import guard_query_divisions
from shared.semantic.sql_nodes import call, fragment, render
from src.ir.logical_query import UnsupportedComposedQueryError, raw_query_statement


def refuse(reason):
    return UnsupportedComposedQueryError(reason)


@dataclass(frozen=True)
class ResultStage:
    calculation_name: str | None
    calculation_sql: str | None
    threshold_sql: str | None
    order_by: tuple[tuple[str, str], ...]
    projections: tuple[tuple[str, str], ...]
    aggregations: dict[str, str]
    # The plain request behind the stage: every governed figure it reads, at
    # its aggregation. It is what an answer's record keeps as the request.
    plain_query: object = None
    # Per order key: empty values first, and the number an empty value ranks as.
    order_nulls_first: tuple[bool, ...] = ()
    order_coalesce: tuple[str | None, ...] = ()

    def receipt(self):
        return {"calculation_name": self.calculation_name,
                "calculation_sql": self.calculation_sql,
                "threshold_sql": self.threshold_sql,
                "order_by": [list(item) for item in self.order_by],
                "projections": [list(item) for item in self.projections]}


def result_measure_names(query, shape):
    """Inventory every measure a question reads; binding still decides access.

    Besides the measures asked with an aggregation: a measure tested or ordered
    by and, in a grouped statement, a measure named bare in a selected column.
    """
    names = list(query.requested_measures)
    if query.has_complex_sql:
        return names
    try:
        tree = raw_query_statement(query)
    except sqlglot.errors.ParseError:
        return names
    available = {m.name.casefold(): m.name for m in shape.measures}
    columns = [column for clause in (tree.args.get("having"), tree.args.get("order")) if clause is not None
               for column in clause.find_all(exp.Column)]
    if query.grain or getattr(query, "explicit_empty_grouping", False):
        # A measure named bare in a grouped selection is that measure at its own
        # aggregation, as the binder serves it; a grouping key, or a field of the
        # same name (which the binder resolves first), stays that field.
        keys = {str(key).casefold() for key in query.grain or []} | {
            str(dimension.name).casefold() for dimension in shape.dimensions}
        columns = [column for item in tree.expressions for column in item.find_all(exp.Column)
                   if column.name.casefold() not in keys] + columns
    for column in columns:
        name = available.get(column.name.casefold())
        if name and name.casefold() not in {n.casefold() for n in names}:
            names.append(name)
    return names



def prepare_result_stage(query, program, alignment, default_aggregations=None):
    """Accept one arithmetic column and predicates/orders on selected figures.

    Aggregate leaves are the child's figures, never a further aggregation of
    aligned rows. The parent's original columns decide positional ordering.
    """
    tree = raw_query_statement(query)
    names = {c["name"].casefold(): c["name"] for c in program["output"]["columns"]}
    dimensions = {name.casefold(): name for name in alignment}
    fields = names | dimensions
    aggregations = {}
    aliases = {}
    calculation_name = calculation_sql = None

    def own_aggregation(key):
        # A figure asked without an aggregation keeps the one its measure is defined with.
        return (default_aggregations or {}).get(key) or "sum"

    def aggregate(key, agg):
        # One figure per measure is lined up: every use of it asks the same aggregation.
        if key in aggregations and aggregations[key] != agg:
            raise refuse(f'The measure "{names[key]}" uses different aggregations in this question. Ask for each aggregation separately.')
        aggregations[key] = agg

    def bare(key):
        # An input measure named bare keeps its own aggregation. Output aliases
        # are resolved separately only in the supported result contexts.
        if key in names and key not in dimensions:
            aggregate(key, own_aggregation(key))

    def compile_node(node, *, predicate=False, aliases_allowed=False):
        if isinstance(node, exp.Paren):
            return exp.Paren(this=compile_node(node.this, predicate=predicate, aliases_allowed=aliases_allowed))
        if isinstance(node, exp.AggFunc):
            argument = node.this
            agg = node.key
            if isinstance(argument, exp.Distinct) and isinstance(node, exp.Count) and len(argument.expressions) == 1:
                agg, argument = "count_distinct", argument.expressions[0]
            if agg not in {"sum", "avg", "min", "max", "count", "count_distinct"} or not isinstance(argument, exp.Column):
                raise refuse("This calculation needs unsupported aggregation. Use the model's measures without further aggregation.")
            key = argument.name.casefold()
            if key not in names:
                raise refuse("One or more requested objects are not available for this query.")
            aggregate(key, agg)
            return exp.column(names[key], quoted=True)
        if isinstance(node, exp.Column):
            key = node.name.casefold()
            canonical = aliases.get(key) if aliases_allowed and not node.table else None
            if canonical is not None:
                return exp.column(canonical, quoted=True)
            canonical = fields.get(key)
            if canonical is None:
                raise refuse("One or more requested objects are not available for this query.")
            bare(key)
            return exp.column(canonical, quoted=True)
        if isinstance(node, (exp.Literal, exp.Null)) and (predicate or not isinstance(node, exp.Literal) or not node.is_string):
            return node.copy()
        if isinstance(node, exp.Neg):
            return exp.Neg(this=compile_node(node.this, predicate=predicate, aliases_allowed=aliases_allowed))
        # A divisor already written as NULLIF(x, 0) is the query's own division
        # rule, as the conversational agent writes it; it is no other function.
        if (isinstance(node, exp.Nullif) and isinstance(node.expression, exp.Literal)
                and node.expression.is_number and float(node.expression.this) == 0):
            return exp.Nullif(this=compile_node(node.this, predicate=predicate, aliases_allowed=aliases_allowed), expression=node.expression.copy())
        # Functions of one row's value: they change neither which rows there
        # are nor what a figure is of. Aggregations and windows stay refused.
        if isinstance(node, (exp.Abs, exp.Ceil, exp.Floor)) and not (node.args.get("decimals") or node.args.get("to")):
            return type(node)(this=compile_node(node.this, predicate=predicate, aliases_allowed=aliases_allowed))
        if isinstance(node, exp.Round) and not node.args.get("truncate"):
            places = node.args.get("decimals")
            if places is None or (isinstance(places, exp.Literal) and places.is_int):
                return exp.Round(this=compile_node(node.this, predicate=predicate, aliases_allowed=aliases_allowed),
                                 **({"decimals": places.copy()} if places is not None else {}))
        if isinstance(node, exp.Coalesce):
            return exp.Coalesce(this=compile_node(node.this, predicate=predicate, aliases_allowed=aliases_allowed),
                                expressions=[compile_node(item, predicate=predicate, aliases_allowed=aliases_allowed) for item in node.expressions])
        arithmetic = (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod)
        comparisons = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.And, exp.Or)
        if isinstance(node, arithmetic + (comparisons if predicate else ())):
            left = compile_node(node.this, predicate=predicate, aliases_allowed=aliases_allowed)
            right = compile_node(node.expression, predicate=predicate, aliases_allowed=aliases_allowed)
            return type(node)(this=left, expression=right)
        if predicate and isinstance(node, exp.Is):
            return exp.Is(this=compile_node(node.this, predicate=True, aliases_allowed=aliases_allowed),
                          expression=compile_node(node.expression, predicate=True, aliases_allowed=aliases_allowed))
        if predicate and isinstance(node, exp.Not):
            return exp.Not(this=compile_node(node.this, predicate=True, aliases_allowed=aliases_allowed))
        if predicate and isinstance(node, exp.Between):
            return exp.Between(this=compile_node(node.this, aliases_allowed=aliases_allowed),
                               low=compile_node(node.args["low"], predicate=True, aliases_allowed=aliases_allowed),
                               high=compile_node(node.args["high"], predicate=True, aliases_allowed=aliases_allowed))
        if predicate and isinstance(node, exp.In) and not node.args.get("query"):
            return exp.In(this=compile_node(node.this, aliases_allowed=aliases_allowed),
                          expressions=[compile_node(item, predicate=True, aliases_allowed=aliases_allowed) for item in node.expressions])
        raise refuse("Across these measures, use at most one calculated column, written with arithmetic and the functions "
                     "ROUND, ABS, CEIL, FLOOR and COALESCE. Windows, other functions and further aggregation are not supported.")

    projections = []
    original = []
    for index, expression in enumerate(tree.expressions):
        value = written = expression.this if isinstance(expression, exp.Alias) else expression
        own_name = None
        bound = query.select_expressions[index] if index < len(query.select_expressions) else None
        if (isinstance(value.unnest(), exp.Column) and value.unnest().table and bound is not None and bound.alias
                and (bound.inner_column or "").casefold() in dimensions):
            # A group's own field, asked by its qualified name, was already
            # resolved to its shared dimension and answers under its own name,
            # in parentheses or not.
            own_name = bound.alias
            value = exp.column(dimensions[bound.inner_column.casefold()], quoted=True)
        # Parentheses only group: a calculation in them is still a calculation.
        if not isinstance(value.unnest(), exp.Column) and any(
            column.name.casefold() in dimensions for column in value.find_all(exp.Column)
        ):
            # A member shown under a transformed value would not be the member the rows were lined up by.
            raise refuse("parent dimensions must be plain columns, optionally aliased; "
                         "a calculated column may use measures only")
        compiled = compile_node(value)
        if isinstance(compiled.unnest(), exp.Column):
            # A field or figure in parentheses is that column, under its own name.
            canonical = compiled.unnest().name
        else:
            if calculation_name is not None:
                raise refuse("Only one calculated column is supported per question. Ask for each calculation separately.")
            canonical = expression.alias or "__tessallite_calculation"
            if canonical.casefold() in fields:
                raise refuse("A calculated column needs a name different from the model's fields.")
            calculation_name, calculation_sql = canonical, guard_query_divisions(compiled).sql(dialect="postgres")
        label = expression.alias or own_name or canonical
        if fields.get(label.casefold(), canonical) != canonical:
            # A threshold or an order by that name would read the field, not this column.
            raise refuse(f'The column name "{label}" is the name of another field of the model. Use a different name.')
        aliases[label.casefold()] = canonical
        projections.append((canonical, label))
        # An order written as the same expression names this column.
        original.append((written, canonical))
    if not (query.grain or tree.args.get("having") or tree.args.get("order")):
        # A grand total without a result predicate or order has no alias to
        # resolve after projection. Preserve its labels by output position.
        labels = disambiguate_column_names([label for _name, label in projections])
        projections = [(name, label) for (name, _), label in zip(projections, labels, strict=True)]
    elif len({label.casefold() for _name, label in projections}) != len(projections):
        raise refuse("Output column names must be unique.")
    threshold = tree.args.get("having")
    threshold_sql = guard_query_divisions(compile_node(threshold.this, predicate=True, aliases_allowed=True)).sql(dialect="postgres") if threshold else None
    ordering = []
    nulls_first = []
    # Aggregate sort leaves read the same governed figures as selected leaves,
    # including when the figure is internal to a single-column member list.
    # Then reuse the one reader of COALESCE(name, <number>) for empty placement.
    order_tree = tree.copy()
    if order_tree.args.get("order"):
        for ordered in order_tree.args["order"].expressions:
            ordered.set("this", ordered.this.transform(
                lambda node: compile_node(node) if isinstance(node, exp.AggFunc) else node,
            ))
    from src.rewrite.aggregate import null_placed_order
    placed = null_placed_order(replace(query, raw_query=order_tree.sql(dialect="postgres"), input_dialect="postgres"))
    order_keys = tree.args.get("order").expressions if tree.args.get("order") else []
    empty_values = [entry[3] for entry in placed[0]] if placed and len(placed[0]) == len(order_keys) else [None] * len(order_keys)
    for ordered, empty_value in zip(order_keys, empty_values):
        node = ordered.this.this if empty_value is not None else ordered.this
        if isinstance(node, exp.Literal) and node.is_int:
            position = int(node.this) - 1
            if not 0 <= position < len(original):
                raise refuse("The order position is outside the selected columns.")
            canonical = original[position][1]
        elif isinstance(node, exp.Column):
            canonical = compile_node(node, aliases_allowed=True).name
        elif isinstance(node, exp.AggFunc):
            canonical = compile_node(node).name
        else:
            selected = [name for expression, name in original if expression == node]
            if len(selected) != 1:
                raise refuse("The order expression must be the same expression as a selected column. Select that figure first.")
            canonical = selected[0]
        ordering.append((canonical, "desc" if ordered.args.get("desc") else "asc"))
        # The parser fills in PostgreSQL's placement when none is written:
        # empty values last on an ascending key, first on a descending one.
        nulls_first.append(bool(ordered.args.get("nulls_first")))
    # The legacy parent validator sees a plain projection of all governed
    # inputs. Public projection and result controls remain with this stage.
    # A measure named bare is parsed as a field; it is one of the figures below.
    selections: list[exp.Expression] = [
        _column(d) for d in query.requested_dimensions if d.casefold() not in names
    ]
    for key, name in names.items():
        agg = aggregations.get(key) or own_aggregation(key)
        if agg not in {"sum", "avg", "min", "max", "count", "count_distinct"}:
            raise refuse(f'The measure "{name}" needs an aggregation in this question, for example SUM("{name}").')
        figure = (exp.Count(this=exp.Distinct(expressions=[_column(name)])) if agg == "count_distinct"
                  else call(agg.upper(), _column(name)))
        selections.append(exp.alias_(figure, identifier_node(name)))
    # The relation stays the text the parser already rendered for it.
    governed = exp.select(*selections).from_(fragment(tree.args["from_"].this.sql(dialect="postgres")))
    if query.grain:
        governed = governed.group_by(*(_column(d) for d in query.grain))
    from src.parsing.sql_parser import parse_sql_to_ir
    normalized = parse_sql_to_ir(render(governed), query.model_id, protocol="jdbc", input_dialect="postgres")
    normalized = replace(normalized, filters=query.filters, order_by=[], limit=query.limit, offset=query.offset,
                         resolved_parameters=dict(query.resolved_parameters or {}),
                         has_unresolvable_where=query.has_unresolvable_where)
    return ResultStage(calculation_name, calculation_sql, threshold_sql, tuple(ordering),
                       tuple(projections), aggregations, normalized,
                       tuple(nulls_first), tuple(empty_values)), normalized


def _column(name):
    return exp.Column(this=identifier_node(name))


def stage_sql(stage, base_query):
    def derived(query, alias):
        return exp.Subquery(this=query, alias=exp.TableAlias(this=exp.to_identifier(alias)))

    aligned = derived(fragment(base_query), "aligned_result")
    query = exp.select(exp.Star()).from_(aligned)
    if stage.calculation_name:
        query = exp.select(
            exp.Column(this=exp.Star(), table=exp.to_identifier("aligned_result")),
            exp.alias_(fragment(stage.calculation_sql), identifier_node(stage.calculation_name)),
        ).from_(aligned)
    if stage.threshold_sql:
        query = exp.select(exp.Star()).from_(derived(query, "calculated_result")).where(fragment(stage.threshold_sql))
    return render(query)
