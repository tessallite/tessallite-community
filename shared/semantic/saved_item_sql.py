"""Syntax checks for the SQL text disclosed by the saved-query library."""

from sqlglot import Dialect, exp
from sqlglot.errors import OptimizeError, ParseError, TokenError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import Scope, traverse_scope


def _saved_select(sql: str) -> exp.Query | None:
    dialect = Dialect.get_or_raise("postgres")
    tokens = dialect.tokenize(sql)
    statements = [
        tree for tree in dialect.parser().parse(tokens, sql=sql)
        if tree is not None and not isinstance(tree, exp.Semicolon)
    ]
    return statements[0] if len(statements) == 1 and isinstance(statements[0], exp.Query) else None


def comment_free_saved_sql(sql: str) -> str | None:
    """Remove author comments while keeping unresolved SQL references intact."""
    try:
        if not any(token.comments for token in Dialect.get_or_raise("postgres").tokenize(sql)):
            return sql
        statement = _saved_select(sql)
        if statement is not None:
            return statement.sql(dialect="postgres", comments=False)
    except (ParseError, TokenError, RecursionError):
        pass
    return None


def saved_sql_reads_only_model(sql: str, model_slug: str) -> bool:
    """Prove locality after the router has resolved parameters and named objects."""
    try:
        statement = _saved_select(sql)
        if statement is None:
            return False
        if statement.find(exp.Parameter, exp.DML, exp.DDL, exp.Into, exp.Command, exp.Hint):
            return False
        tree = normalize_identifiers(statement, dialect="postgres")
        scopes = traverse_scope(tree)
        if not scopes:
            return False
        for scope in scopes:
            relation = scope.expression
            if isinstance(relation, exp.UDTF) and not (
                isinstance(relation, exp.Values)
                or (isinstance(relation, exp.Lateral) and isinstance(relation.this, exp.Subquery))
            ):
                return False
        cte_tables = {
            id(node)
            for scope in scopes
            for node, source in scope.selected_sources.values()
            if isinstance(node, exp.Table) and isinstance(source, Scope)
            and scope.cte_sources.get(node.name) is source
        }
    except (ParseError, TokenError, OptimizeError, RecursionError):
        return False

    # Qualified names, table functions, and physical reads all need validation,
    # including table nodes that selected_sources does not enumerate.
    model_name = model_slug.casefold()
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier) or table.db or table.catalog:
            return False
        if id(table) not in cte_tables and table.name.casefold() != model_name:
            return False
    return True
