"""Which table references in a statement bind to the model, not to a CTE.

Bug-10293. Passthrough rewrites replace the model name with the model's
physical relation. Matching by name alone also replaced a CTE that shadows the
model name (``WITH modely AS (... WHERE ...) SELECT COUNT(*) FROM modely``), so
the outer query read the unfiltered model and returned the whole-model count.

Scope resolution decides what each reference binds to: a name visible as a CTE
in the reference's scope is the CTE; otherwise it is the physical table.
"""
from __future__ import annotations

from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from shared.semantic.mathematical_functions import mathematical_function_name, mathematical_function_names
from src.ir.logical_query import LogicalQuery, SemanticBindingError, raw_query_statement


# This exemption serves calculations over completed model values. It is not
# permission to run arbitrary source functions, casts, operators or SQL clauses.
_CALCULATION_NODES = frozenset({
    exp.Select, exp.From, exp.Subquery, exp.Table, exp.TableAlias,
    exp.Alias, exp.Column, exp.Identifier, exp.Star, exp.Literal, exp.Null, exp.Boolean,
    exp.Paren, exp.Add, exp.Sub, exp.Mul, exp.Div, exp.IntDiv, exp.Mod, exp.Pow, exp.Neg,
    exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.And, exp.Or, exp.Not,
    exp.Is, exp.In, exp.Between, exp.Tuple, exp.Array, exp.Distinct,
    exp.Where, exp.Group, exp.Having, exp.Order, exp.Ordered, exp.Limit, exp.Offset,
    exp.DataType, exp.DataTypeParam,
})
_CALCULATION_FUNCTIONS = mathematical_function_names() | {
    "coalesce", "nullif", "greatest", "least", "case", "if",
    "sum", "avg", "count", "min", "max", "trim",
}
_CALCULATION_TYPES = frozenset({
    exp.DataType.Type.BIGINT, exp.DataType.Type.INT, exp.DataType.Type.SMALLINT,
    exp.DataType.Type.DECIMAL, exp.DataType.Type.DOUBLE, exp.DataType.Type.FLOAT,
    exp.DataType.Type.BOOLEAN, exp.DataType.Type.TEXT, exp.DataType.Type.VARCHAR,
    exp.DataType.Type.CHAR, exp.DataType.Type.DATE, exp.DataType.Type.TIME,
    exp.DataType.Type.TIMESTAMP, exp.DataType.Type.TIMESTAMPTZ,
})


def _calculation_only(tree: exp.Expression) -> bool:
    """Fail closed on syntax outside the approved side-effect-free vocabulary."""
    for node in tree.walk():
        # Restored MDX cells carry literal row identities beside the completed
        # model result. Admit only this constant relation, never a second read,
        # correlated expression, function call or a general join.
        if isinstance(node, exp.Join):
            if (node.kind != "CROSS" or not isinstance(node.this, exp.Values)
                    or any(value for key, value in node.args.items() if key not in {"this", "kind"})):
                return False
            continue
        if isinstance(node, exp.Values):
            if (not isinstance(node.parent, exp.Join) or node.parent.this is not node
                    or any(value for key, value in node.args.items() if key not in {"expressions", "alias"})
                    or not node.expressions
                    or any(not isinstance(row, exp.Tuple) or not row.expressions
                           or any(type(value) not in {exp.Literal, exp.Null, exp.Boolean} for value in row.expressions)
                           for row in node.expressions)):
                return False
            continue
        if isinstance(node, exp.DataType) and node.this not in _CALCULATION_TYPES:
            return False
        if type(node) in _CALCULATION_NODES or isinstance(node, exp.Cast):
            continue
        if isinstance(node, exp.Func) and mathematical_function_name(node) in _CALCULATION_FUNCTIONS:
            continue
        return False
    return True


def completed_model_derivation(query: LogicalQuery, model):
    """Prove one completed model read under purely derived outer query scopes."""
    from src.rewrite.dialects import CANONICAL, dialect_capability

    if not query.has_complex_sql or not dialect_capability(query.input_dialect, CANONICAL):
        return None
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.model_relation import parse_passthrough

    tree = parse_passthrough(query.raw_query, "postgres", statement=raw_query_statement(query))
    if not isinstance(tree, exp.Select) or tree.find(exp.With, exp.Lateral, exp.Window, exp.Union, exp.Intersect, exp.Except):
        return None
    if not _calculation_only(tree):
        return None
    tables = list(tree.find_all(exp.Table))
    names = getattr(query, "admitted_model_relations", None)
    if names is None:
        # Before binder admission this only recognises the short model name.
        names = {str(model.slug).casefold(), str(model.id).casefold()}
    if len(tables) != 1 or model_table_ids(tree, names) != {id(tables[0])}:
        return None
    inner = tables[0].find_ancestor(exp.Select)
    if inner is None or inner is tree or not isinstance(inner.parent, exp.Subquery):
        return None
    if not isinstance(inner.parent.parent, exp.From) or inner.args.get("joins"):
        return None
    if not inner.args.get("group") and not any(item.find(exp.AggFunc) for item in inner.expressions):
        return None
    inner_query = parse_sql_to_ir(
        inner.sql(dialect="postgres"), query.model_id,
        protocol=query.protocol, input_dialect="postgres",
    )
    if inner_query.has_complex_sql:
        return None
    # Rebinding the same scan must retain the protocol names admitted on the
    # enclosing statement. The binder still checks the written qualifiers.
    inner_query.relation_aliases = query.relation_aliases
    return tree, inner, inner_query


def physical_table_nodes(tree: exp.Expression) -> list[exp.Table]:
    """Return physical table references, excluding CTE/derived scope inputs.

    SQLGlot represents a physical table source as ``exp.Table`` and a CTE or
    derived-table reference as its child ``Scope``. Keeping that distinction
    here lets containment callers validate the actual reads without treating
    an intermediate relation name as a physical table.
    """
    scopes = traverse_scope(tree)
    physical_tables = []
    for scope in scopes:
        # ``sources`` can overwrite duplicate aliases and thereby hide a
        # physical relation. ``selected_sources`` resolves each visible source
        # and raises when an alias is ambiguous, so callers can fail closed.
        physical_tables.extend(
            source
            for _node, source in scope.selected_sources.values()
            if isinstance(source, exp.Table)
        )
    return physical_tables


def model_join_using_names(scope) -> list[exp.Identifier]:
    """Names USING reads from a model source in this SELECT scope."""
    select = scope.expression
    if not isinstance(select, exp.Select) or not select.args.get("joins"):
        return []
    sources = {alias: source for alias, (_node, source) in scope.selected_sources.items()}
    start = select.args.get("from_")
    left = [sources.get(start.this.alias_or_name)] if start is not None else []

    names = []
    for join in select.args["joins"]:
        right = sources.get(join.this.alias_or_name)
        left_model = any(isinstance(source, exp.Table) for source in left)
        if left_model or isinstance(right, exp.Table):
            local_names = {
                name.lower()
                for source in left if source is not None and not isinstance(source, exp.Table)
                for name in (source.outer_columns or source.expression.named_selects)
            }
            names.extend(
                name for name in (join.args.get("using") or [])
                if isinstance(name, exp.Identifier)
                and (isinstance(right, exp.Table) or name.name.lower() not in local_names)
            )
        left.append(right)
    return names


def table_reference(table: exp.Table) -> tuple[str, ...]:
    """The model relation and each explicit namespace component."""
    parts = table.parts
    return tuple(
        part.name if index < len(parts) - 1 and part.args.get("quoted") else part.name.lower()
        for index, part in enumerate(parts)
    )


def model_table_ids(
    tree: exp.Expression, match_names: set[str] | tuple[tuple[str, ...], ...],
) -> set[int]:
    """Locate the admitted physical relation occurrences in this SQL tree.

    Plain names match by the table's terminal name, which is all a pre-binding
    caller may know. Tuple identities, including one-part references,
    match the complete reference admitted by the binder.
    """
    short_names = {name.lower() for name in match_names if isinstance(name, str)}
    identities = {tuple(name) for name in match_names if not isinstance(name, str)}
    try:
        physical_tables = physical_table_nodes(tree)
    except Exception:
        cte_names = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        if (short_names & cte_names) or any(
            len(name) == 1 and name[0] in cte_names for name in identities
        ):
            raise SemanticBindingError(
                "A CTE in this statement has the same name as the model and the "
                "statement's scopes could not be resolved. Rename the CTE."
            )
        physical_tables = tree.find_all(exp.Table)
    return {
        id(table) for table in physical_tables
        if table.name.lower() in short_names or table_reference(table) in identities
    }
