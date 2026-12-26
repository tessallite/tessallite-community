"""Canonical operator corrections at the existing SQLGlot render boundary."""
from __future__ import annotations

from sqlglot import exp

from shared.semantic.mathematical_functions import stable_expression as _stable_expression
from shared.sqlglot_aggregate_filters import filter_to_case
from shared.sqlglot_compat import SimilarToUnavailable, similar_to_pattern
from shared.sqlglot_postgres_functions import annotate_source_types
from src.ir.logical_query import SemanticBindingError
from src.rewrite.constant_keys import place_constant_keys
from src.rewrite.quantified_arrays import quantified_array_to_chain
from src.rewrite.snowflake_numeric import fractional_random, validate_array_coercion, validate_float_precision


def _refuse(what: str, instead: str = "") -> None:
    raise SemanticBindingError(f"Snowflake cannot preserve {what}. {instead}".strip())


def _regexp_replace(node: exp.RegexpReplace) -> exp.Expression:
    modifiers = node.args.get("modifiers")
    if modifiers is not None and not (isinstance(modifiers, exp.Literal) and modifiers.is_string):
        _refuse("REGEXP_REPLACE with nonliteral flags")
    flags = modifiers.this if modifiers is not None else ""
    if set(flags) - set("gicnmpws"):
        _refuse("these PostgreSQL REGEXP_REPLACE flags")
    case, newline = "c", "s"
    for flag in flags:
        if flag in "ic":
            case = flag
        elif flag in "nmpws":
            newline = {"n": "m", "m": "m", "p": "", "w": "ms", "s": "s"}[flag]
    return exp.Anonymous(this="REGEXP_REPLACE", expressions=[
        node.this.copy(), node.expression.copy(),
        (node.args.get("replacement") or exp.Literal.string("")).copy(),
        (node.args.get("position") or exp.Literal.number(1)).copy(),
        (node.args.get("occurrence") or exp.Literal.number(0 if "g" in flags else 1)).copy(),
        exp.Literal.string(case + newline),
    ])


def _regex_substring(node: exp.Substring) -> exp.Expression:
    pattern = node.args.get("start")
    if node.args.get("length") is not None or not (isinstance(pattern, exp.Literal) and pattern.is_string):
        return node
    # These literal patterns use the common POSIX syntax. A capture changes
    # PostgreSQL's result to that capture, so do not silently return the whole.
    if "(" in pattern.this.replace("\\\\", "").replace("\\(", ""):
        _refuse("regex SUBSTRING with capture groups")
    return exp.RegexpExtract(
        this=node.this.copy(), expression=pattern.copy(),
        group=exp.Literal.number(0), parameters=exp.Literal.string("s"),
    )


def _elapsed_seconds(node: exp.Extract) -> exp.Expression:
    difference = node.expression.unnest()
    if node.this.name.upper() != "EPOCH" or not isinstance(difference, exp.Sub):
        return node
    operands = [difference.this, difference.expression]
    if not all(value.type is not None and value.type.is_type("timestamp", "timestamptz", "datetime")
               for value in operands):
        _refuse("EPOCH of a difference without proven timestamp operand types")
    # PostgreSQL timestamps carry microseconds. Multiplication avoids the
    # source's division scale truncating fractional or negative durations.
    return exp.Mul(
        this=exp.TimestampDiff(this=operands[0].copy(), expression=operands[1].copy(),
                               unit=exp.Var(this="MICROSECOND")),
        expression=exp.Literal.number("0.000001"),
    )


def _comparison_interval(node: exp.Interval) -> exp.Expression:
    if not isinstance(node.parent, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
        return node
    unit = node.args.get("unit")
    if unit is None or unit.name.upper().rstrip("S") not in {"DAY", "HOUR", "MINUTE", "SECOND"}:
        return node
    # Snowflake's legacy INTERVAL '30 MINUTE' is an arithmetic modifier,
    # whereas a timestamp difference is a stored interval value.
    return exp.Cast(this=node.this.copy(), to=exp.DataType(this=exp.Interval(unit=exp.Var(this=unit.name.upper().rstrip("S")))))


def _postgres_array(node: exp.Filter | exp.ArrayAgg) -> exp.Expression:
    """``ARRAY_AGG``, with or without FILTER, as PostgreSQL answers it: NULL
    elements stay in the list, and no input row gives NULL, not an empty list."""
    filtered = isinstance(node, exp.Filter)
    source = node.this if filtered else node
    if isinstance(node.parent, exp.Window):
        _refuse("ARRAY_AGG with OVER", "Group the rows instead.")
    aggregate = source.copy()
    target = aggregate.this.this if isinstance(aggregate.this, exp.Order) else aggregate.this
    if isinstance(target, exp.Distinct):
        _refuse("the element order of ARRAY_AGG(DISTINCT ...)",
                "Return the distinct values as rows instead.")
    if target.type is not None and target.type.is_type("array"):
        _refuse("ARRAY_AGG of array-valued inputs")
    # A matched SQL NULL occupies an array position in PostgreSQL. Snowflake
    # drops SQL NULL, but retains a JSON null. Unmatched rows must still drop.
    value = exp.Coalesce(this=exp.Cast(this=target.copy(), to=exp.DataType.build("VARIANT")),
                         expressions=[exp.ParseJSON(this=exp.Literal.string("null"))])
    if isinstance(aggregate.this, exp.Order):
        aggregate.this.set("this", value)
    else:
        aggregate.set("this", value)
    count = exp.Count(this=exp.Star())
    if filtered:
        aggregate, count = (
            filter_to_case(exp.Filter(this=value, expression=node.expression.copy()), "snowflake")
            for value in (aggregate, count)
        )
    result = exp.Case(ifs=[exp.If(this=exp.GT(this=count, expression=exp.Literal.number(0)), true=aggregate)])
    if source.type is not None:
        result.type = source.type.copy()
    if target.type is not None and not target.type.is_type("array", "unknown"):
        result.meta["postgres_array_dimensions"] = 1
    return result


def _cardinality(node: exp.Anonymous) -> exp.Expression:
    array = node.expressions[0]
    literal_vector = isinstance(array, exp.Array) and all(
        value.type is not None and not value.type.is_type("array", "unknown")
        and value.find(exp.Array) is None for value in array.expressions
    )
    if array.meta.get("postgres_array_dimensions") == 1 or literal_vector:
        return exp.ArraySize(this=array.copy())
    _refuse("CARDINALITY without a proven one-dimensional array")


def _similar_to_regex(node: exp.SimilarTo, escape: exp.Expression | None) -> exp.Expression:
    pattern = node.expression
    if escape is not None and isinstance(escape, exp.Null):
        pattern = exp.Null()
    if isinstance(pattern, exp.Null):
        return exp.RegexpLike(this=node.this.copy(), expression=pattern.copy(), flag=exp.Literal.string("s"))
    if not isinstance(pattern, exp.Literal) or not pattern.is_string:
        _refuse("SIMILAR TO with a nonliteral pattern", "Use a literal pattern.")
    if escape is not None and (not isinstance(escape, exp.Literal) or not escape.is_string):
        _refuse("SIMILAR TO with a nonliteral escape", "Use a literal escape character.")
    try:
        converted = similar_to_pattern(pattern.this, escape.this if escape is not None else "\\")
    except SimilarToUnavailable as exc:
        _refuse(str(exc))
    # REGEXP_LIKE matches the full string; s makes SQL wildcards span newlines.
    return exp.RegexpLike(
        this=node.this.copy(), expression=exp.Literal.string(converted), flag=exp.Literal.string("s"),
    )


def _recursive_source_names(tree: exp.Expression) -> None:
    """Snowflake requires recursive CTE source names to resolve in uppercase.

    Rename only internal relations, retaining their original table aliases
    and column names. Scope identity protects same-named nested CTEs/tables.
    """
    if not any(with_.args.get("recursive") for with_ in tree.find_all(exp.With)):
        return
    from sqlglot.helper import find_new_name
    from sqlglot.optimizer.scope import Scope, traverse_scope

    reads: list[tuple[exp.Table, exp.CTE]] = []
    recursive: set[int] = set()
    for scope in traverse_scope(tree):
        for _alias, (reference, source) in scope.selected_sources.items():
            if not isinstance(source, Scope) or not isinstance(reference, exp.Table):
                continue
            cte = source.expression.find_ancestor(exp.CTE)
            if cte is None or not isinstance(cte.parent, exp.With) or not cte.parent.args.get("recursive"):
                continue
            reads.append((reference, cte))
            if reference.find_ancestor(exp.CTE) is cte:
                recursive.add(id(cte))
    taken = {identifier.name for identifier in tree.find_all(exp.Identifier)}
    renamed: dict[int, str] = {}
    for cte in tree.find_all(exp.CTE):
        if id(cte) in recursive and cte.alias != cte.alias.upper():
            name = find_new_name(taken, cte.alias.upper())
            taken.add(name)
            renamed[id(cte)] = name
            cte.args["alias"].set("this", exp.to_identifier(name, quoted=True))
    for reference, cte in reads:
        if id(cte) not in renamed:
            continue
        if not reference.alias:
            reference.set("alias", exp.TableAlias(this=reference.this.copy()))
        reference.set("this", exp.to_identifier(renamed[id(cte)], quoted=True))


def rewrite_for_snowflake(tree: exp.Expression, *, schema=None) -> exp.Expression:
    _recursive_source_names(tree)
    if tree.find(exp.Lateral) is not None:
        from src.rewrite.snowflake_lateral import decorrelate_lateral_limits, rewrite_lateral_values

        if any(isinstance(node.this.unnest(), exp.Values) for node in tree.find_all(exp.Lateral)):
            annotate_source_types(tree, schema)
            rewrite_lateral_values(tree)
        decorrelate_lateral_limits(tree, stable_expression=_stable_expression)
    has_age = any(node.name.upper() == "AGE" for node in tree.find_all(exp.Anonymous))
    # A quantified comparison needs its operand types for both literal array
    # forms: ARRAY[...] and the cast text form '{...}'::type[].
    has_quantified = tree.find(exp.Any, exp.All) is not None or any(
        node.name.upper() in {"ALL", "ANY", "SOME"} for node in tree.find_all(exp.Anonymous))
    if tree.find(exp.Array, exp.ArrayAgg, exp.Extract) is not None or has_age or has_quantified:
        # A quantified scalar's integer cast needs its operand's declared type.
        annotate_source_types(tree, schema, mark_physical_columns=has_quantified)
    if has_age:
        from src.rewrite.snowflake_age import extract_age

        for age in tree.find_all(exp.Anonymous):
            if age.name.upper() == "AGE" and not all(_stable_expression(value) for value in age.expressions):
                _refuse("AGE with volatile or unknown operand functions", "Use stable date or timestamp operands.")
        for node in list(tree.find_all(exp.Extract)):
            replacement = extract_age(node)
            if replacement is not node:
                if node is tree:
                    tree = replacement
                else:
                    node.replace(replacement)
    for select in tree.find_all(exp.Select):
        for projection in list(select.selects):
            value = projection.unnest()
            if isinstance(value, exp.Rand) and not list(value.iter_expressions()):
                projection.replace(exp.alias_(projection.copy(), "random", quoted=True))
    for node in reversed(list(tree.walk())):
        replacement = node
        if (isinstance(node, exp.Filter) and isinstance(node.this, exp.ArrayAgg)
                or isinstance(node, exp.ArrayAgg) and not isinstance(node.parent, exp.Filter)):
            replacement = _postgres_array(node)
        elif isinstance(node, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
            quantified = node.expression
            inner = quantified.this if isinstance(quantified, (exp.Any, exp.All)) else (
                quantified.expressions[0] if isinstance(quantified, exp.Anonymous)
                and quantified.name.upper() in {"ALL", "ANY", "SOME"} and quantified.expressions else None
            )
            if inner is not None:
                # An array cast (ARRAY[...]::int[]) keeps this validation;
                # its outermost element type is the comparison's.
                array, element_type = inner, None
                while isinstance(array, exp.Paren) or (isinstance(array, exp.Cast) and array.to.is_type("array")):
                    if isinstance(array, exp.Cast) and element_type is None and array.to.expressions:
                        element_type = array.to.expressions[0]
                    array = array.this
                if isinstance(array, exp.Array) and array.expressions:
                    if element_type is None and (array.type is None or not array.type.is_type("array")):
                        _refuse("array comparisons without proven element types")
                    validate_array_coercion(node.this, array, element_type)
            # The shared lowering refuses volatile scalars and evaluated elements.
            replacement = quantified_array_to_chain(node, refuse=_refuse, integer_ranges=True)
        elif isinstance(node, exp.Escape) and isinstance(node.this, exp.SimilarTo):
            replacement = _similar_to_regex(node.this, node.expression)
        elif isinstance(node, exp.SimilarTo) and not isinstance(node.parent, exp.Escape):
            replacement = _similar_to_regex(node, None)
        elif isinstance(node, exp.RegexpReplace):
            replacement = _regexp_replace(node)
        elif isinstance(node, exp.Substring):
            replacement = _regex_substring(node)
        elif isinstance(node, exp.Extract):
            replacement = _elapsed_seconds(node)
        elif isinstance(node, exp.Interval):
            replacement = _comparison_interval(node)
        elif isinstance(node, exp.Anonymous) and node.name.upper() == "CARDINALITY" and len(node.expressions) == 1:
            replacement = _cardinality(node)
        elif isinstance(node, exp.Anonymous) and node.name.upper() == "AGE":
            from src.rewrite.snowflake_age import result_age

            replacement = result_age(node)
        elif isinstance(node, exp.Rand) and not list(node.iter_expressions()):
            replacement = fractional_random()
        if replacement is not node:
            if node is tree:
                tree = replacement
            else:
                node.replace(replacement)
    validate_float_precision(tree)
    return place_constant_keys(tree, _refuse)
