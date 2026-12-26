"""Bug-6062: ``$N`` inside a quoted string or identifier is text, not a placeholder.

Before the fix the gateway replaced ``$1`` inside ``'costs $1'`` with the bound
value, so the query filtered on different text, and counted ``'price $2'`` as a
second parameter.
"""
from __future__ import annotations

from src.jdbc.server import _count_param_placeholders, _substitute_params


def test_substitution_leaves_dollar_text_inside_string_literal() -> None:
    sql = "SELECT * FROM t WHERE note = 'costs $1' AND id = $1"
    assert _substitute_params(sql, ["42"]) == (
        "SELECT * FROM t WHERE note = 'costs $1' AND id = '42'"
    )


def test_substitution_leaves_dollar_text_inside_quoted_identifier_and_escaped_quote() -> None:
    sql = "SELECT \"col $2\" FROM t WHERE a = 'it''s $1' AND b = $2"
    assert _substitute_params(sql, ["x", "y"]) == (
        "SELECT \"col $2\" FROM t WHERE a = 'it''s $1' AND b = 'y'"
    )


def test_count_ignores_placeholders_inside_quotes() -> None:
    assert _count_param_placeholders("SELECT 'price $2', $1") == 1
    assert _count_param_placeholders("SELECT \"$3\" FROM t") == 0
    assert _count_param_placeholders("SELECT $1, $2 FROM t WHERE x = '$9'") == 2
