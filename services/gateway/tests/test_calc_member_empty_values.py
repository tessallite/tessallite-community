"""Empty values in a client-written MDX calculated member (Bug-10843).

Owner decision 2026-10-06: an expression is evaluated by the rules of the
language it is written in. A calculated member written in MDX follows
Microsoft's MDX rules ("Working with Empty Values"): in arithmetic an empty
operand counts as zero when the other operand is not empty, and the result is
empty when both are; a comparison reads empty as zero; IsEmpty is true only
for empty. Division by an empty or zero divisor is empty (Tessallite-specific).
Authority: docs/architecture/architecture_cross-cutting-contracts.md.

These tests replace the earlier ones that pinned "an empty operand gives
blank": the owner's rule changed. The cases of the help page "Empty values in
calculated fields" are pinned here so the help stays true.
"""
import pytest

from src.dax.mdx_calc_members import evaluate_calc_members, parse_calc_members
from src.dax.ts_mdx_parser import parse_mdx


def _evaluate(formula, rows, measures=("A", "B")):
    mdx = (
        f"WITH MEMBER [Measures].[X] AS {formula} "
        "SELECT {[Measures].[X]} ON COLUMNS, [Year].[Year].Members ON ROWS FROM [demo]"
    )
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    evaluate_calc_members(calcs, rows, list(measures), ["Year"])
    return [row["X"] for row in rows]


def _rows(*pairs):
    return [{"Year": str(2020 + index), "A": a, "B": b} for index, (a, b) in enumerate(pairs)]


# (5, empty), (empty, 3), (empty, empty), (2, 3)
@pytest.mark.parametrize("operator, expected", [
    ("+", [5.0, 3.0, None, 5.0]),
    ("-", [5.0, -3.0, None, -1.0]),
    ("*", [0.0, 0.0, None, 6.0]),
    ("/", [None, 0.0, None, 2 / 3]),
])
def test_one_empty_operand_counts_as_zero_and_two_give_empty(operator, expected):
    values = _evaluate(
        f"[Measures].[A] {operator} [Measures].[B]",
        _rows((5, None), (None, 3), (None, None), (2, 3)),
    )
    assert values == [None if value is None else pytest.approx(value) for value in expected]


@pytest.mark.parametrize("formula, expected", [
    ("9 + [Measures].[A]", 9.0),
    ("9 - [Measures].[A]", 9.0),
    ("[Measures].[A] - 9", -9.0),
    ("9 * [Measures].[A]", 0.0),
    ("[Measures].[A] / 9", 0.0),
])
def test_an_empty_measure_beside_a_number(formula, expected):
    assert _evaluate(formula, _rows((None, None))) == [pytest.approx(expected)]


@pytest.mark.parametrize("current, reference, expected", [
    (80, None, 80), (None, 30, -30), (None, None, None), (80, 0, 80), (80, 50, 30),
])
@pytest.mark.parametrize("percentage", [False, True])
def test_queried_reference_values_follow_mdx_empty_arithmetic(current, reference, expected, percentage):
    """Bug-11989: a returned NULL is a present operand, not a missing partition."""
    ref = "([Measures].[A], [Year].[Year].[2020])"
    formula = f"[Measures].[A] - {ref}"
    if percentage:
        formula = f"({formula}) / {ref}"
        expected = expected / reference if expected is not None and reference else None
    parsed = parse_mdx(f"WITH MEMBER [Measures].[X] AS '{formula}' SELECT {{[Measures].[X]}} ON 0 FROM [demo]")
    calcs = parse_calc_members(parsed.with_members)
    rows = [{"Year": "2021", "A": current}]
    evaluate_calc_members(calcs, rows, ["A"], ["Year"],
                          denom_requery_results={("X", ("__reference__", ())): reference})
    assert rows[0]["X"] == (None if expected is None else pytest.approx(expected))


def test_a_missing_queried_reference_partition_stays_unavailable():
    """Bug-11989: a value for a different independent partition is not zero."""
    parsed = parse_mdx("WITH MEMBER [Measures].[X] AS "
                      "'[Measures].[A] - ([Measures].[A], [Year].[Year].[2020])' "
                      "SELECT {[Measures].[X]} ON 0 FROM [demo]")
    rows = [{"Year": "2021", "A": 80}]
    evaluate_calc_members(parse_calc_members(parsed.with_members), rows, ["A"], ["Year"],
                          denom_requery_results={("X", ("__reference__", (("Other", "absent"),))): None})
    assert rows[0]["X"] is None


def test_split_difference_blanks_only_the_nonfinite_reference_cell():
    from src.dax.member_uname import member_key_identity

    parsed = parse_mdx(
        "WITH MEMBER [Measures].[X] AS '[Measures].[A] - "
        "([Measures].[A], [Year].[Year].[2020])' "
        "SELECT {[Measures].[X]} ON 0 FROM [demo]"
    )
    rows = [
        {"Year": "2021", "Region": "East", "A": 80},
        {"Year": "2021", "Region": "West", "A": 70},
    ]
    references = {
        ("X", ("__reference__", (("Region", member_key_identity("East")),))): float("nan"),
        ("X", ("__reference__", (("Region", member_key_identity("West")),))): 20,
    }
    evaluate_calc_members(
        parse_calc_members(parsed.with_members), rows, ["A"], ["Year", "Region"],
        denom_requery_results=references,
    )
    assert [row["X"] for row in rows] == [None, 50.0]


@pytest.mark.parametrize("numerator, divisor", [(10, 0), (10, None), (None, 0), (None, None)])
def test_division_by_zero_or_by_an_empty_value_is_blank(numerator, divisor):
    assert _evaluate("[Measures].[A] / [Measures].[B]", _rows((numerator, divisor))) == [None]


def test_an_iif_around_the_arithmetic_follows_the_same_rule():
    values = _evaluate(
        "IIF([Measures].[A] - [Measures].[B] > 0, [Measures].[A] - [Measures].[B], 0 - 1)",
        _rows((80, None), (None, 30), (None, None)),
    )
    # 80 - empty = 80, so the condition is true; empty - 30 = -30, so it is
    # false; empty - empty is empty, which the comparison reads as zero.
    assert values == [pytest.approx(80.0), pytest.approx(-1.0), pytest.approx(-1.0)]


def test_arithmetic_and_comparison_agree_on_an_empty_value():
    """Never two rules inside one language: A + 0 and A = 0 both read an
    empty A as zero."""
    assert _evaluate("[Measures].[A] + 0", _rows((None, None))) == [pytest.approx(0.0)]
    assert _evaluate("IIF([Measures].[A] = 0, 1, 2)", _rows((None, None))) == [pytest.approx(1.0)]


def test_a_single_operand_that_is_empty_stays_empty():
    for formula in ("-[Measures].[A]", "Abs([Measures].[A])", "Round([Measures].[A], 1)"):
        assert _evaluate(formula, _rows((None, 1))) == [None]


def test_the_help_page_example_net_is_sales_minus_returns():
    rows = [
        {"Year": "Jan", "Sales": 100, "Returns": 10},
        {"Year": "Feb", "Sales": 80, "Returns": None},
        {"Year": "Mar", "Sales": None, "Returns": None},
        {"Year": "Apr", "Sales": 50, "Returns": 0},
    ]

    def run(formula):
        return _evaluate(formula, [dict(row) for row in rows], measures=("Sales", "Returns"))

    assert run("[Measures].[Sales] - [Measures].[Returns]") == [
        pytest.approx(90.0), pytest.approx(80.0), None, pytest.approx(50.0),
    ]
    # "= 0" is true for an empty Returns as well as for a real zero.
    assert run("IIF([Measures].[Returns] = 0, 1, 2)") == [2.0, 1.0, 1.0, 1.0]
    # IsEmpty is true only for empty, false for a real zero.
    assert run("IIF(IsEmpty([Measures].[Returns]), 1, 2)") == [2.0, 1.0, 1.0, 2.0]
    assert run("CoalesceEmpty([Measures].[Returns], 0)") == [10.0, 0.0, 0.0, 0.0]
    # Dividing by an empty or zero value gives a blank cell.
    assert run("[Measures].[Sales] / [Measures].[Returns]") == [pytest.approx(10.0), None, None, None]


@pytest.mark.parametrize("values, expected", [
    ([10, 20, 30], [10, 10, 10]),
    ([10, None, 30], [10, -10, 30]),
    ([None, 20, 30], [None, 20, 10]),
    ([None, None, None], [None, None, None]),
])
def test_relative_difference_uses_mdx_empty_arithmetic(values, expected):
    """Bug-10896: the actual Microsoft Data Model reference includes a missing
    predecessor, an empty current/previous cell, and two empty operands."""
    mdx = (
        "WITH MEMBER [Measures].[Diff] AS "
        "[Measures].[A] - ([Measures].[A], [Year].[Year].CurrentMember.PrevMember) "
        "SELECT {[Measures].[Diff]} ON COLUMNS, [Year].[Year].Members ON ROWS FROM [demo]"
    )
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    members = ["CREDIT", "CURRENT", "SAVINGS"]
    rows = [{"Year": member, "A": value} for member, value in zip(members, values)]
    evaluate_calc_members(
        calcs, rows, ["A"], ["Year"],
        relative_member_sequences={calcs[0].ref_offset_dim: ("Year", members)},
    )
    assert [row["Diff"] for row in rows] == [
        None if value is None else pytest.approx(value) for value in expected
    ]


@pytest.mark.parametrize("formula, values, expected", [
    ("[Measures].[A] - ([Measures].[A], [Year].[Year].&[2021])",
     [10, 0, None], [10, 0, 0]),
    ("([Measures].[A] - ([Measures].[A], [Year].[Year].&[2020])) / "
     "([Measures].[A], [Year].[Year].&[2020])",
     [10, 0, None], [0, -1, -1]),
    ("Sum(Head([Year].[Year].CurrentMember.Level.Members, "
     "Rank([Year].[Year].CurrentMember, [Year].[Year].CurrentMember.Level.Members)), [Measures].[A])",
     [None, None, None], [None, None, None]),
    ("Rank([Year].[Year].CurrentMember, [Year].[Year].CurrentMember.Level.Members, [Measures].[A])",
     [10, 0, None], [1, 2, 2]),
    ("Rank([Year].[Year].CurrentMember, [Year].[Year].CurrentMember.Level.Members, [Measures].[A])",
     [None, None, None], [1, 1, 1]),
])
def test_typed_context_empty_contracts_match_microsoft(formula, values, expected):
    """Bug-10896: actual reference empty/zero operands, not Excel option flags.
    Numeric rank compares empty as zero; ordinal rank remains a set position.
    """
    rows = _rows(*[(value, None) for value in values])
    assert _evaluate(formula, rows) == [
        None if value is None else pytest.approx(value) for value in expected
    ]
