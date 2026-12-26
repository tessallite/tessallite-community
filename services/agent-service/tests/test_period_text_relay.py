"""Period filters reach the query service as the plan wrote them."""
from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from src.prompt.assembler import _hierarchy_summaries
from src.tools.expressions import normalize_filter
from src.tools.spec import ToolCallParseError


def guard_text_period_ranges(call, _bundle):
    """Exercise the actual outgoing predicate renderer, never a planner repair.

    Historical range cases now prove authored relay; calendar values and refusal
    protections moved to the authoritative router condition/binding suite.
    """
    from src.exec.query import _filter_to_sql
    before = copy.deepcopy(call.where)
    for predicate in call.where:
        rendered = _filter_to_sql(predicate)
        if predicate.get("op") in {"lt", "lte", "gt", "gte", "between"}:
            assert rendered and predicate["name"] in rendered
    for reference in call.where_refs:
        assert normalize_filter(reference.raw, clause="WHERE").render() == reference.render()
    assert call.where == before


def _period_bundle(date_type: str = "DATE", hierarchies: list | None = None, extra: dict | None = None):
    dimensions = {
        "business_date": {"data_type": date_type, "time_grain": "day"},
        "fiscal_yr": {"data_type": "INTEGER", "time_grain": "year"},
        "fiscal_mo": {"data_type": "INTEGER", "time_grain": "month"},
        "month_name": {"data_type": "VARCHAR", "time_grain": "month"},
        **(extra or {}),
    }
    profile = SimpleNamespace(
        id="m",
        dimension_names=list(dimensions),
        dimensions=dimensions,
        hierarchies=hierarchies if hierarchies is not None else [{
            "name": "Dates",
            "kind": "time",
            "calendar_type": "standard",
            "date_dimension": "business_date",
            "generated": True,
            "levels": [
                {"dimension": "fiscal_yr", "time_unit": "year", "generator_key": True,
                 "key_encoding": "year_integer"},
                {"dimension": "fiscal_mo", "time_unit": "month", "generator_key": True,
                 "key_encoding": "month_integer"},
                {"dimension": "business_date", "time_unit": "day"},
            ],
        }],
    )
    return SimpleNamespace(model_profiles=[profile])


def _call(where, where_refs=None, dimensions=None):
    return SimpleNamespace(
        model_id="m", where=where, where_refs=where_refs or [],
        dimensions=dimensions or [], period=None,
    )


def _between(name, start, end):
    return {"name": name, "op": "between", "value": [start, end]}


def _declared_text_month_bundle():
    bundle = _period_bundle()
    bundle.model_profiles[0].hierarchies.append({
        "name": "Named months", "kind": "time", "calendar_type": "standard",
        "date_dimension": "business_date", "levels": [{
            "dimension": "month_name", "time_unit": "month",
            "key_encoding": "month_name_en",
        }],
    })
    return bundle


def test_hierarchy_summary_carries_its_declared_date():
    rows = [
        ("quarters", "time", 0, "Year", "year", "user_defined_attribute", "u1",
         None, None, None, None, ("physical_column", "c1")),
        ("quarters", "time", 1, "Month", "month", "user_defined_attribute", "u2",
         None, None, None, None, ("physical_column", "c1")),
    ]
    by_attribute = {
        ("user_defined_attribute", "u1"): "bd_year",
        ("user_defined_attribute", "u2"): "bd_month",
        ("physical_column", "c1"): "business_date",
    }
    (summary,) = _hierarchy_summaries(rows, by_attribute)
    assert summary["date_dimension"] == "business_date"


def test_declared_same_month_text_range_is_relayed_with_its_date_filter():
    date_filter = _between("business_date", "2026-03-01", "2026-03-31")
    call = _call([_between("month_name", "March", "March"), date_filter])
    guard_text_period_ranges(call, _declared_text_month_bundle())
    assert call.where == [_between("month_name", "March", "March"), date_filter]


def test_f01_independent_date_cannot_delete_requested_text_population():
    text_range = _between("month_name", "January", "March")
    other_date = {"name": "order_date", "op": "gte", "value": "2025-01-01"}
    bundle = _period_bundle(extra={"order_date": {"data_type": "DATE"}})
    call = _call([text_range, other_date])
    guard_text_period_ranges(call, bundle)
    assert call.where == [text_range, other_date]


def test_f01_same_axis_but_broader_date_cannot_delete_text_population():
    text_range = _between("month_name", "March", "March")
    date_filter = _between("business_date", "2026-01-01", "2026-03-31")
    call = _call([text_range, date_filter])
    guard_text_period_ranges(call, _declared_text_month_bundle())
    assert call.where == [text_range, date_filter]


def test_declared_named_month_range_preserves_boolean_year_identity_and_independent_population():
    bundle = _declared_text_month_bundle()
    profile = bundle.model_profiles[0]
    profile.dimensions["order_date"] = {"data_type": "DATE", "time_grain": "day"}
    raw = {"and": [
        {"or": [
            {"and": [{"left": {"field": "month_name"}, "op": "between", "right": [{"literal": "January"}, {"literal": "March"}]},
                     {"left": {"field": "fiscal_yr"}, "op": "eq", "right": {"literal": 2025}}]},
            {"and": [{"left": {"field": "month_name"}, "op": "between", "right": [{"literal": "November"}, {"literal": "December"}]},
                     {"left": {"field": "fiscal_yr"}, "op": "eq", "right": {"literal": 2024}}]},
        ]},
        {"left": {"field": "order_date"}, "op": "gte", "right": {"literal": "2025-01-01"}},
    ]}
    call = _call([], [normalize_filter(raw, clause="WHERE")])
    guard_text_period_ranges(call, bundle)
    predicate = call.where_refs[0]
    assert predicate.raw == raw
    assert normalize_filter(predicate.raw, clause="WHERE").render() == predicate.render()
    assert call.where_refs[0] is predicate


def test_declared_unpadded_combined_month_range_keeps_year_identity_and_original_date():
    bundle = _period_bundle(extra={"period_key": {"data_type": "VARCHAR", "time_grain": "month"}})
    bundle.model_profiles[0].hierarchies = [{"kind": "time", "calendar_type": "standard", "date_dimension": "business_date",
        "levels": [{"dimension": "period_key", "time_unit": "month", "key_encoding": "year_month_text_dash_unpadded"}]}]
    original = _between("business_date", "2025-10-01", "2026-01-31")
    call = _call([_between("period_key", "2025-9", "2026-2"), original])
    guard_text_period_ranges(call, bundle)
    assert call.where == [_between("period_key", "2025-9", "2026-2"), original]


def test_declared_open_combined_month_bound_uses_its_date_and_keeps_independent_filter():
    bundle = _period_bundle(extra={"period_key": {"data_type": "VARCHAR", "time_grain": "month"}, "order_date": {"data_type": "DATE"}})
    bundle.model_profiles[0].hierarchies = [{"kind": "time", "date_dimension": "business_date", "levels": [
        {"dimension": "period_key", "time_unit": "month", "key_encoding": "year_month_text_dash_unpadded"}]}]
    independent = _between("order_date", "2025-01-01", "2025-03-31")
    call = _call([{"name": "period_key", "op": "lte", "value": "2025-9"}, independent])
    guard_text_period_ranges(call, bundle)
    assert call.where == [{"name": "period_key", "op": "lte", "value": "2025-9"}, independent]


def test_declared_empty_month_range_is_never_dropped_and_negation_preserves_nulls():
    bundle = _declared_text_month_bundle()
    call = _call([{"name": "month_name", "op": "gt", "value": "December"}])
    guard_text_period_ranges(call, bundle)
    assert call.where == [{"name": "month_name", "op": "gt", "value": "December"}]
    assert call.where_refs == []
    raw = {"not": {"left": {"field": "month_name"}, "op": "gt", "right": {"literal": "December"}}}
    negated = _call([], [normalize_filter(raw, clause="WHERE")])
    guard_text_period_ranges(negated, bundle)
    assert negated.where_refs[0].raw == raw


def test_text_range_without_a_date_is_relayed_for_owner_binding():
    call = _call([_between("month_name", "January", "March")])
    guard_text_period_ranges(call, _period_bundle())
    assert call.where == [_between("month_name", "January", "March")]


@pytest.mark.parametrize("value", [[], None])
def test_an_empty_date_list_does_not_delete_the_text_period(value):
    text_range = _between("month_name", "January", "March")
    call = _call([text_range, {"name": "business_date", "op": "in", "value": value}])
    before = copy.deepcopy(call.where)
    with pytest.raises(ToolCallParseError, match="where 'in' requires a non-empty list"):
        guard_text_period_ranges(call, _period_bundle())
    assert call.where == before


def test_a_half_open_date_window_does_not_prove_a_text_range_redundant():
    date_filters = [
        {"name": "business_date", "op": "gte", "value": "2026-09-01"},
        {"name": "business_date", "op": "lt", "value": "2026-10-01"},
    ]
    call = _call([{"name": "month_name", "op": "gte", "value": "September"}, *date_filters])
    guard_text_period_ranges(call, _period_bundle())
    assert len(call.where) == 3


def test_a_structured_text_range_is_relayed_unchanged():
    ref = normalize_filter(
        {"left": {"field": "month_name"}, "op": "between",
         "right": [{"literal": "January"}, {"literal": "March"}]},
        clause="WHERE",
    )
    call = _call([_between("business_date", "2026-01-01", "2026-03-31")], [ref])
    guard_text_period_ranges(call, _period_bundle())
    assert call.where_refs == [ref]


def test_a_text_selection_is_left_as_written():
    """January to March with month name = March still answers March only."""
    where = [
        _between("business_date", "2026-01-01", "2026-03-31"),
        {"name": "month_name", "op": "eq", "value": "March"},
    ]
    call = _call(list(where))
    guard_text_period_ranges(call, _period_bundle())
    assert call.where == where
    assert call.period is None


def test_the_pipeline_relays_text_predicates_without_a_local_calendar_compiler():
    """Bug-10778/CG-03: no new agent semantic/calendar normalization owner."""
    import inspect

    from src import pipeline

    source = inspect.getsource(pipeline)
    assert "guard_text_period_ranges" not in source
    assert "_translate_text_range" not in source


def test_uppercase_model_id_still_runs_the_text_guard():
    """Bug-10739. Validation accepts any UUID spelling; the guard must find
    the same profile."""
    model_id = "abcdefab-1234-4321-8123-abcdefabcdef"
    bundle = _period_bundle()
    bundle.model_profiles[0].id = model_id
    call = _call([{"name": "month_name", "op": "gte", "value": "March"}])
    call.model_id = model_id.upper().replace("-", "")
    guard_text_period_ranges(call, bundle)
    assert call.where == [{"name": "month_name", "op": "gte", "value": "March"}]


@pytest.mark.parametrize("data_type", ["NVARCHAR(20)", "NCHAR(10)", "nvarchar"])
def test_native_character_types_are_text_periods(data_type):
    """Bug-10740."""
    bundle = _period_bundle(extra={"month_label": {"data_type": data_type, "time_grain": "month"}})
    call = _call([{"name": "month_label", "op": "between", "value": ["Jan", "Mar"]}])
    guard_text_period_ranges(call, bundle)
    assert call.where == [{"name": "month_label", "op": "between", "value": ["Jan", "Mar"]}]


@pytest.mark.parametrize("data_type", ["DATETIME2", "DATETIMEOFFSET(7)"])
def test_native_timestamps_do_not_prove_text_range_redundant(data_type):
    """A native timestamp on another axis cannot erase a text population."""
    bundle = _period_bundle(extra={"posted_at": {"data_type": data_type}})
    call = _call([
        {"name": "month_name", "op": "between", "value": ["Jan", "Mar"]},
        _between("posted_at", "2026-01-01T00:00:00", "2026-03-31T23:59:59"),
    ])
    guard_text_period_ranges(call, bundle)
    assert [item["name"] for item in call.where] == ["month_name", "posted_at"]


def test_a_text_level_of_a_time_hierarchy_is_a_period():
    """Bug-10740: the period role can come from the hierarchy level alone."""
    bundle = _period_bundle(
        hierarchies=[{
            "name": "Captions", "kind": "time", "calendar_type": "standard",
            "levels": [{"dimension": "month_caption", "time_unit": "month"}],
        }],
        extra={"month_caption": {"data_type": "VARCHAR"}},
    )
    call = _call([{"name": "month_caption", "op": "gte", "value": "March"}])
    guard_text_period_ranges(call, bundle)
    assert call.where == [{"name": "month_caption", "op": "gte", "value": "March"}]


def test_hierarchy_summary_carries_declared_encodings_and_the_generated_flag():
    rows = [
        ("Periods", "time", 0, "Month", "month", "physical_column", "k1",
         "standard", None, None, None, ("physical_column", "c1"), "year_month_text_dash", "explicit"),
        ("Periods", "time", 1, "Day", "day", "physical_column", "c1",
         "standard", None, None, None, ("physical_column", "c1"), "yyyyq", "explicit"),
        ("quarters", "time", 0, "Year", "year", "user_defined_attribute", "u1",
         None, None, None, None, ("physical_column", "c1"), None, "date_embedded"),
    ]
    by_attribute = {
        ("physical_column", "k1"): "period_dash",
        ("physical_column", "c1"): "business_date",
        ("user_defined_attribute", "u1"): "bd_year",
    }
    by_name = {s["name"]: s for s in _hierarchy_summaries(rows, by_attribute)}
    periods = by_name["Periods"]
    assert "generated" not in periods
    assert periods["levels"][0]["key_encoding"] == "year_month_text_dash"
    assert "key_encoding" not in periods["levels"][1]
    assert by_name["quarters"]["generated"] is True


