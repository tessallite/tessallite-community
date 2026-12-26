"""User-defined-attribute (UDA) expression rendering for the query rewriter.

Pure helpers: normalise stored UDA expression quoting to PostgreSQL style and
render a UDA expression qualified to a table alias and transpiled to the target
dialect.

Extracted from query_rewriter.py (Phase 3 decomposition); behaviour-identical.
"""
from __future__ import annotations

from functools import lru_cache

import sqlglot
from sqlglot import exp

from shared.semantic.uda_expansion import normalize_uda_expression_quoting
from shared.sqlglot_compat import UnsupportedByteLiteralError, refuse_authored_byte_literals
from src.ir.logical_query import SemanticBindingError
from src.rewrite.dialects import render_expression_for_dialect


# The quoting normaliser moved to ``shared.semantic.uda_expansion`` (Bug-10639)
# so the UDA reference expansion, which also parses stored expressions, uses
# the same one. The old name stays for this module's callers.
_normalize_uda_expression_quoting = normalize_uda_expression_quoting


# Repeated governed catalogue probes render the same immutable fragment.
# All render inputs are in the bounded key; binding, policy, RLS and query
# planning still run for every request. No access verdict or result is cached.
# The caller's expression is authoritative: changes produce a different key.
# Identical syntax is tenant-independent. Each process keeps at most 512 strings,
# evicts by LRU and starts empty after restart; no cross-replica state is needed.
@lru_cache(maxsize=512)
def _render_uda_expression(
    *,
    expression: str,
    table_alias: str,
    target_dialect: str,
) -> str:
    """
    Parse canonical PostgreSQL expression, qualify columns with the table alias,
    then transpile to target dialect.

    Stored expressions may use backtick quoting (BigQuery/MySQL style).
    ``_normalize_uda_expression_quoting`` converts those to double-quotes
    before parsing so the parser always sees valid PostgreSQL syntax.
    """
    normalised = _normalize_uda_expression_quoting(expression)
    try:
        tree = sqlglot.parse_one(normalised, read="postgres")
    except Exception as exc:
        if isinstance(exc, (sqlglot.errors.ParseError, sqlglot.errors.TokenError)):
            try:
                refuse_authored_byte_literals(unparsed_sql=normalised)
            except UnsupportedByteLiteralError as byte_exc:
                raise SemanticBindingError(str(byte_exc)) from exc
        raise ValueError(f"Invalid user-defined expression: {exc}") from exc
    try:
        refuse_authored_byte_literals(tree)
    except UnsupportedByteLiteralError as exc:
        raise SemanticBindingError(str(exc)) from exc

    def _qualify(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column):
            return exp.column(node.name, table=table_alias, quoted=True)
        return node

    try:
        qualified = tree.transform(_qualify)
        # F-006-02: emit through the single dialect render boundary so week
        # semantics and fail-loud dialect guards apply to UDA expressions too
        # (a UDA can carry EXTRACT(WEEK ...) / DATE_TRUNC('week', ...)). The
        # expression is parsed from a PG-canonical normalised form above, so
        # pg_canonical stays True. A direct ``.sql(dialect=target_dialect)``
        # here bypassed those guards (the F-006-02 defect).
        return render_expression_for_dialect(qualified, target_dialect)
    except Exception as exc:
        raise ValueError(
            f"Failed to translate user-defined expression to {target_dialect}: {exc}"
        ) from exc

