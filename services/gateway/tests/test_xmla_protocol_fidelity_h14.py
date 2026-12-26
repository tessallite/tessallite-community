"""H14 — XMLA/MDX gateway protocol fidelity.

Bug-1060: an unresolvable / unapplied WHERE slicer must fail loud, never run
          the query unfiltered.
Bug-1067: a persona-excluded measure must fail with a clean fault, not forward
          raw MDX downstream.
F-002-02: subtotal / grand-total queries must honour label filters.
"""
from __future__ import annotations

import pytest

from src.dax.xmla_server import (
    _mdx_to_sql,
    _assert_where_members_applied,
    _translate_label_filter_calls,
)


_MEASURES = [{"name": "transaction_amount", "default_agg": "sum"}]
_DIMS = [
    {"name": "country"},
    {"name": "business_date_month"},
    {"name": "business_date_year"},
]


# ---------------------------------------------------------------------------
# Bug-1060 — fail loud on an unresolvable / dropped WHERE slicer
# ---------------------------------------------------------------------------


def test_where_on_nonexistent_dimension_raises():
    mdx = (
        "SELECT {[Measures].[transaction_amount]} ON COLUMNS "
        "FROM [ModelX] WHERE ([nonexistent_dim].[nonexistent_dim].&[99])"
    )
    with pytest.raises(ValueError, match="unknown dimension or hierarchy"):
        _mdx_to_sql(mdx, _MEASURES, _DIMS, model_slug="modelx")


def test_canonical_two_part_where_slicer_still_filters():
    """The well-formed two-part form must continue to apply (no false reject)."""
    mdx = (
        "SELECT {[Measures].[transaction_amount]} ON COLUMNS "
        "FROM [ModelX] WHERE ([business_date_month].[business_date_month].&[4])"
    )
    sql, protocol = _mdx_to_sql(mdx, _MEASURES, _DIMS, model_slug="modelx")
    assert '"business_date_month"' in sql
    assert "= '4'" in sql or "= '4'" in sql.replace('"', "")


def test_single_bracket_attribute_form_fails_loud_not_silent():
    """The single-bracket form the extractor cannot capture must fail loud."""
    mdx = (
        "SELECT {[Measures].[transaction_amount]} ON COLUMNS "
        "FROM [ModelX] WHERE ([business_date_month].&[4])"
    )
    with pytest.raises(ValueError):
        _mdx_to_sql(mdx, _MEASURES, _DIMS, model_slug="modelx")


def test_all_member_where_does_not_raise():
    where_filters: dict[str, list[str]] = {}
    # An [All] member produces no filter and must not be flagged.
    _assert_where_members_applied(
        "[country].[country].[All]", where_filters, {"country"},
    )


# ---------------------------------------------------------------------------
# Bug-1067 / Bug-11708 — a measure outside the cube metadata is forwarded
# as SQL (never raw MDX) and the model service decides
# ---------------------------------------------------------------------------


def test_persona_excluded_measure_is_forwarded_unchanged():
    """transaction_amount is NOT in the persona's measure metadata. The
    gateway forwards it; the model service refuses it (constitution 1.8, 2.18)."""
    persona_measures = [{"name": "avg_base_amount", "default_agg": "avg"}]
    mdx = "SELECT {[Measures].[transaction_amount]} ON COLUMNS FROM [modely]"
    sql, protocol = _mdx_to_sql(mdx, persona_measures, _DIMS, model_slug="modely")
    assert protocol == "jdbc"
    assert sql == 'SELECT "transaction_amount" FROM "modely" GROUP BY ()'


def test_persona_allowed_measure_translates():
    persona_measures = [{"name": "avg_base_amount", "default_agg": "avg"}]
    mdx = "SELECT {[Measures].[avg_base_amount]} ON COLUMNS FROM [modely]"
    sql, protocol = _mdx_to_sql(mdx, persona_measures, _DIMS, model_slug="modely")
    assert protocol == "jdbc"
    assert "avg_base_amount" in sql.lower()


# ---------------------------------------------------------------------------
# F-002-02 — label filters reach the subtotal/grain queries
# ---------------------------------------------------------------------------


def test_label_filter_extracted_and_compiled():
    axis = (
        '{Filter([country].[country].Members, '
        'Left([country].[country].CurrentMember.Name, 1) = "N")}'
    )
    applied = _translate_label_filter_calls(
        axis, {"country"}, {}, {}, quote_fn=lambda n: f'"{n}"',
    )
    assert len(applied) == 1
    sql = applied[0].sql_clause
    assert 'LOWER("country")' in sql
    assert "LIKE LOWER('N%')" in sql


# ---------------------------------------------------------------------------
# F-002-03 — Show Values As computed over the correct (detail) grain
# ---------------------------------------------------------------------------


def test_pct_grand_total_ignores_subtotal_rows():
    from src.dax.mdx_calc_members import CalcMember, evaluate_calc_members
    from src.dax.subtotal_engine import SUBTOTAL_LEVEL_KEY, SUBTOTAL_GRAIN_KEY

    calc = CalcMember(
        name="PctTotal", expression="x", calc_type="pct_grand_total",
        base_measure="Amount",
    )
    # detail leaves France 300, Germany 500, UK 200 (true total 1000), plus a
    # region subtotal (1000) and a grand total (1000) — denominator would be
    # 3000 without grain partitioning, halving every percentage.
    rows = [
        {"Region": "France", "Amount": 300, SUBTOTAL_LEVEL_KEY: "detail", SUBTOTAL_GRAIN_KEY: 2},
        {"Region": "Germany", "Amount": 500, SUBTOTAL_LEVEL_KEY: "detail", SUBTOTAL_GRAIN_KEY: 2},
        {"Region": "UK", "Amount": 200, SUBTOTAL_LEVEL_KEY: "detail", SUBTOTAL_GRAIN_KEY: 2},
        {"Region": "EU", "Amount": 1000, SUBTOTAL_LEVEL_KEY: "region", SUBTOTAL_GRAIN_KEY: 0},
        {"Region": "", "Amount": 1000, SUBTOTAL_LEVEL_KEY: "grand_total", SUBTOTAL_GRAIN_KEY: -1},
    ]
    evaluate_calc_members([calc], rows, ["Amount"], ["Region"])

    assert rows[0]["PctTotal"] == pytest.approx(0.30)
    assert rows[1]["PctTotal"] == pytest.approx(0.50)
    assert rows[2]["PctTotal"] == pytest.approx(0.20)
    # A subtotal row has a share as well, as in Analysis Services (Bug-19601):
    # its own total over the same 1000, never over a sum that counts it twice.
    assert rows[3]["PctTotal"] == pytest.approx(1.0)
    assert rows[4]["PctTotal"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# A legacy ``last_non_empty`` aggregation token with no balance behaviour is
# refused; balances are calculated by the query router from the measure's
# semi-additive behaviour.
# ---------------------------------------------------------------------------


def test_legacy_last_non_empty_token_is_refused():
    measures = [{"name": "Balance", "default_agg": "last_non_empty"}]
    mdx = (
        "SELECT {[Measures].[Balance]} ON COLUMNS, "
        "{[country].[country].Members} ON ROWS FROM [modelx]"
    )
    with pytest.raises(ValueError, match="semi-additive behaviour"):
        _mdx_to_sql(mdx, measures, [{"name": "country"}], model_slug="modelx")
