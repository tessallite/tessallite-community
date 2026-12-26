"""Bug-10268 / Bug-10269 / Bug-10270 (owner decisions 2026-09-23).

2. The planner, judge and narrator see only the attributes available to the
   requesting persona: no prompt section carries an attribute outside it.
3. A named attribute outside the caller's model is handled like one that does
   not exist: no substitute is executed and its existence is not revealed.
Bug-10269: a capped result is never narrated as the full result.

The planner and the judge read the same assembled sections, so asserting on
the rendered model layer covers both.
"""
from __future__ import annotations

import uuid
from dataclasses import replace
from types import SimpleNamespace

from src.prompt.assembler import (
    _DimensionStats,
    _KpiInfo,
    _ModelProfile,
    _NamedSetInfo,
    _TERM_RESOLUTION_RULES,
    _format_model_layer,
    _narrow_profile,
    _visible_alias_maps,
)
from src.retrieval.glossary import AliasMapBlock

MODEL = uuid.uuid4()
REVENUE_ID = uuid.uuid4()
SECRET_ID = uuid.uuid4()


def _profile() -> _ModelProfile:
    return _ModelProfile(
        id=MODEL,
        slug="modely",
        display_name="Model Y",
        overview="Overview mentions customer_id.",
        analytical_capabilities="Capabilities mention customer_id.",
        abbreviation_conflict_rules="cust = customer_id",
        example_questions=[{"q": "base amount by customer_id"}],
        measure_names=["revenue", "secret_margin"],
        dimension_names=["region", "customer_id"],
        filterable_where_names=["region", "customer_id"],
        sortable_names=["region", "customer_id", "revenue"],
        calendar_aliases=[{"table_name": "internal_calendar", "year_column": "hidden_year"}],
        dimension_aliases=[
            {"alias": "region", "canonical": "region", "is_base": True},
            {"alias": "client", "canonical": "customer_id", "is_base": False},
        ],
        dimension_value_hints={
            "region": _DimensionStats(
                distinct_count=3, null_ratio=0.0, min_value=None,
                max_value=None, values=["EMEA", "APAC"],
            ),
            "customer_id": _DimensionStats(
                distinct_count=900000, null_ratio=0.0,
                min_value=100003873, max_value=999986232, values=[],
            ),
        },
        kpis=[
            _KpiInfo(id=uuid.uuid4(), name="rev_kpi", display_name="Revenue KPI",
                     description=None, certification_status="certified",
                     expression=None, value_measure_id=REVENUE_ID),
            _KpiInfo(id=uuid.uuid4(), name="margin_kpi", display_name="Margin KPI",
                     description=None, certification_status="certified",
                     expression=None, value_measure_id=SECRET_ID),
        ],
        named_sets=[
            _NamedSetInfo(id=uuid.uuid4(), name="top_regions", display_name=None,
                          description=None, certification_status="shared",
                          builder_definition={"type": "topN", "entity": "region",
                                              "measure": "revenue", "count": 5}),
            _NamedSetInfo(id=uuid.uuid4(), name="top_customers", display_name=None,
                          description=None, certification_status="shared",
                          builder_definition={"type": "topN", "entity": "customer_id",
                                              "measure": "revenue", "count": 5}),
        ],
        measure_descriptions={"secret_margin": "Margin after cost."},
        dimension_descriptions={"customer_id": "The customer key."},
        measure_name_by_id={str(REVENUE_ID): "revenue", str(SECRET_ID): "secret_margin"},
    )


def _restricted() -> _ModelProfile:
    # The executor surface for a persona that cannot see customer_id or
    # secret_margin (hidden column / CLS), as _apply_executor_surface narrows.
    p = _profile()
    # The served-list owner has admitted these derived objects; field
    # narrowing only copies that verdict, as the HTTP contract guard proves.
    served = replace(p, derived_catalogue_bound=True, kpis=p.kpis[:1], named_sets=p.named_sets[:1])
    return _narrow_profile(served, {"revenue"}, {"region"})


def test_bug10270_statistics_and_every_structured_section_are_narrowed():
    text = _format_model_layer([_restricted()])
    # KPIs and named sets are narrowed by their owner's served lists, not here
    # (test_bug9897_grounding_is_the_executor_surface.py).
    for leaked in ("internal_calendar", "hidden_year", "customer_id", "999986232", "secret_margin", "client"):
        assert leaked not in text, leaked
    for kept in ("EMEA", "Revenue KPI", "top_regions"):
        assert kept in text, kept


def test_bug10270_free_text_is_withheld_for_a_restricted_surface_only():
    restricted = _format_model_layer([_restricted()])
    assert "Overview mentions" not in restricted
    assert "Capabilities mention" not in restricted
    assert "cust = customer_id" not in restricted
    assert "Example questions" not in restricted
    # A caller who sees the whole model (e.g. the Technical persona) keeps it all.
    full = _format_model_layer([
        _narrow_profile(_profile(), {"revenue", "secret_margin"}, {"region", "customer_id"})
    ])
    assert "Overview mentions customer_id." in full
    assert "999986232" in full
    assert "Margin KPI" in full


def test_bug10270_restriction_is_sticky_across_repeated_narrowing():
    twice = _narrow_profile(_restricted(), {"revenue"}, {"region"})
    assert twice.surface_restricted is True
    assert twice.overview is None


def test_bug10270_alias_maps_carry_only_surface_attributes():
    p = _restricted()
    kept = _visible_alias_maps(
        [
            AliasMapBlock(model_id=MODEL, pairs={"sales": "revenue", "cust": "customer_id"}),
            AliasMapBlock(model_id=uuid.uuid4(), pairs={"x": "revenue"}),
        ],
        [p],
    )
    assert [(b.model_id, b.pairs) for b in kept] == [(MODEL, {"sales": "revenue"})]


def test_bug10268_a_named_unavailable_attribute_is_never_substituted():
    rules = _TERM_RESOLUTION_RULES
    assert "NAMED ATTRIBUTE RULE" in rules
    assert "never execute a substitute" in rules
    assert "never suggest that it exists but is hidden" in rules


def test_bug10269_partial_result_statistics_state_their_scope():
    from src.narrate.narrate import _build_narrate_prompt
    from src.planning.fixtures import ResultFixtures

    execution = SimpleNamespace(
        rows=[{"account": f"****{i:04d}", "base_amount": i} for i in range(100)],
        rows_returned=100,
        columns=["account", "base_amount"],
        truncated=True,
    )
    fixtures = ResultFixtures(row_count=100, truncated=True).as_payload()
    assert fixtures["row_scope"] == "first_rows_of_larger_result"
    _system, prompt = _build_narrate_prompt(
        "", "base amount by account", execution, fixtures=fixtures,
    )
    assert "Never call these rows the full result" in prompt
    assert "They describe only the rows returned" in prompt


def test_bug10269_complete_result_is_unchanged():
    from src.planning.fixtures import ResultFixtures

    assert "row_scope" not in ResultFixtures(row_count=5, truncated=False).as_payload()


def test_restricted_profile_without_a_served_verdict_withholds_derived_objects():
    """Bug-11148: missing authority cannot be replaced by name comparisons."""
    narrowed = _narrow_profile(_profile(), {"revenue"}, {"region"})
    assert narrowed.kpis == [] and narrowed.named_sets == []
