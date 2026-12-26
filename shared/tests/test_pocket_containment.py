import pytest

from shared.pocket.containment import predicate_set_contains


@pytest.mark.parametrize(
    ("pocket_op", "pattern", "query_op", "value", "contains"),
    [
        ("like", "abc", "eq", "abc", False),
        ("like", r"a\b", "eq", r"a\b", False),
        ("like", "abc", "eq", "def", False),
        ("like", "%abc%", "eq", "abc", False),
        ("not_like", "abc", "eq", "def", False),
        ("not_like", "cafe", "eq", "café", False),
        ("not_like", "abc", "eq", "abc", False),
        ("not_like", "abc", "eq", "ABC", False),
        ("not_like", "%abc%", "eq", "def", False),
        ("like", "%abc%", "like", "%abc%", True),
        ("not_like", "%abc%", "not_like", "%abc%", True),
    ],
)
def test_pattern_predicate_containment(pocket_op, pattern, query_op, value, contains):
    pocket = [{"column_name": "code", "operator": pocket_op, "value": pattern}]
    query = [{"column_name": "code", "operator": query_op, "value": value}]

    assert predicate_set_contains(pocket, query) is contains
