"""A grouping coordinate's IN / NOT IN follows SQL three-valued logic (Bug-11587)."""
import pytest
import sqlglot
from sqlglot import exp

from src.dax.session_cube_query import _decide_constants


def _decide(predicate: str):
    """The decided WHERE for ``predicate``, as SQL text."""
    tree = sqlglot.parse_one(f"SELECT 1 FROM t WHERE {predicate}", read="postgres")
    return tree.transform(_decide_constants).args["where"].this.sql(dialect="postgres").upper()


@pytest.mark.parametrize("predicate, expected", [
    ("'Included' IN ('Included', NULL)", "TRUE"),
    ("'Included' IN ('Excluded', NULL)", "NULL"),        # UNKNOWN, not false
    ("'Included' IN ('Excluded')", "FALSE"),
    ("NOT 'Included' IN ('Excluded', NULL)", "NOT NULL"),  # still UNKNOWN: row excluded
    ("NOT 'Included' IN ('Excluded')", "NOT FALSE"),
    ("NULL IN ('Excluded')", "NULL"),
])
def test_in_and_not_in_follow_sql_three_valued_logic(predicate, expected):
    assert _decide(predicate) == expected


def test_not_in_with_a_null_option_never_keeps_a_member():
    """The decided predicate is UNKNOWN; SQL keeps no row on UNKNOWN."""
    tree = sqlglot.parse_one("SELECT 1 FROM t WHERE NOT 'Included' IN ('Excluded', NULL)")
    decided = tree.transform(_decide_constants).args["where"].this
    assert not isinstance(decided, exp.Boolean) and decided.find(exp.Null) is not None


@pytest.mark.parametrize("predicate, expected", [
    ("5.00 = 5", "TRUE"),
    ("5.00 <> 5", "FALSE"),
    ("5.00 IN (5, 6)", "TRUE"),
    ("'1' = '1'", "TRUE"),
    ("'1' = 1", "'1' = 1"),
    ("'5' IN (5, 6)", "'5' IN (5, 6)"),
])
def test_member_keys_are_compared_by_typed_value(predicate, expected):
    """Numbers compare by value and text by text; a text key and a number key
    are not decided by spelling but left for the source.

    Covers Bug-14166.
    """
    assert _decide(predicate) == expected
