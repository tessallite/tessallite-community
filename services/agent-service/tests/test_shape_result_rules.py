"""Result rules: presentation decided from the executed result."""
from __future__ import annotations

import copy

import pytest

from src.planning.contracts import FieldRole, ShapeLimits
from src.planning.enums import AxisRole, ValueRole
from src.planning.matcher import (
    load_default_registry_document,
    load_shape_registry,
    match_shape_contract,
    parse_shape_registry,
)
from src.planning.shape import normalize_result_shape
from src.planning.shape_registry_schema import RegistryValidationError


def _roles() -> list[FieldRole]:
    return [
        FieldRole(name="city", role=AxisRole.CATEGORY, confidence="metadata", source="dimension"),
        FieldRole(
            name="amount",
            role=ValueRole.SINGLE_METRIC,
            confidence="metadata",
            source="measure",
            is_additive=True,
        ),
    ]


def _shaped(rows, *, chart_selector=None, registry=None):
    contract = match_shape_contract(
        field_roles=_roles(),
        call=None,
        chart_type_selector=chart_selector,
        limits=ShapeLimits(),
        registry=registry if registry is not None else load_shape_registry(),
    )
    return normalize_result_shape(["city", "amount"], rows, _roles(), contract, ShapeLimits())


def test_single_top_row_is_shown_as_value_banner_naming_the_dimension():
    shaped = _shaped([{"city": "London", "amount": 5000}])

    assert shaped.contract.shape_id == "single_category_breakdown"
    assert shaped.chart_type == "kpi"
    assert shaped.output_mode == "kpi"
    assert shaped.contract.renderer_binding["labels"] == "city"
    assert "result_rule=single_row" in shaped.notes


def test_ranking_with_several_rows_keeps_its_bar_chart():
    shaped = _shaped(
        [{"city": "London", "amount": 5000}, {"city": "Paris", "amount": 4000}],
    )

    assert shaped.chart_type == "bar"
    assert not any(note.startswith("result_rule=") for note in shaped.notes)


def test_percent_of_whole_requires_an_additive_measure():
    roles = [
        FieldRole(name="city", role=AxisRole.CATEGORY, confidence="metadata", source="dimension"),
        FieldRole(
            name="amount",
            role=ValueRole.SINGLE_METRIC,
            confidence="metadata",
            source="measure",
            notes=["calculated_measure_treated_non_additive"],
        ),
    ]
    contract = match_shape_contract(
        field_roles=roles,
        call=None,
        chart_type_selector=None,
        limits=ShapeLimits(),
        registry=load_shape_registry(),
    )
    shaped = normalize_result_shape(
        ["city", "amount"],
        [{"city": "London", "amount": 60}, {"city": "Paris", "amount": 40}],
        roles,
        contract,
        ShapeLimits(),
    )
    assert shaped.chart_type == "bar"


@pytest.mark.parametrize("values", [(60, 40), (0.6, 0.4)])
def test_breakdown_whose_values_add_up_to_a_whole_is_shown_as_pie(values):
    shaped = _shaped([
        {"city": "London", "amount": values[0]},
        {"city": "Paris", "amount": values[1]},
    ])

    assert shaped.contract.shape_id == "single_category_breakdown"
    assert shaped.chart_type == "pie"
    assert shaped.contract.renderer_binding == {"segment": "city", "value": "amount"}


def test_breakdown_of_plain_amounts_keeps_its_bar_chart():
    shaped = _shaped([{"city": "London", "amount": 5000}, {"city": "Paris", "amount": 4000}])

    assert shaped.chart_type == "bar"


def test_pie_rule_that_fails_pie_checks_falls_back_to_the_shape_chart():
    rows = [{"city": f"c{i}", "amount": 10} for i in range(10)]  # 10 segments > max_pie_segments
    shaped = _shaped(rows)

    assert shaped.chart_type == "bar"
    assert "chart_blocked_by_quality" not in shaped.notes


def test_explicit_chart_request_wins_over_a_result_rule():
    shaped = _shaped([{"city": "London", "amount": 5000}], chart_selector="bar")

    assert shaped.chart_type == "bar"


def _document_with_rules(rules):
    document = copy.deepcopy(load_default_registry_document())
    entry = next(e for e in document["families"]["category_breakdown"] if e["id"] == "single_category_breakdown")
    entry["result_rules"] = rules
    return document


def test_project_document_can_send_a_single_row_to_a_table():
    document = _document_with_rules([{"when": "single_row", "chart": "table"}])
    registry = parse_shape_registry(document, builtin=load_default_registry_document())
    shaped = _shaped([{"city": "London", "amount": 5000}], registry=registry)

    assert shaped.chart_type is None
    assert shaped.output_mode == "table"


@pytest.mark.parametrize(
    "rules, fragment",
    [
        ([{"when": "two_rows", "chart": "kpi"}], "unsupported condition"),
        ([{"when": "single_row", "chart": "pie"}], "can show"),
        ([{"when": "single_row", "chart": "kpi"}, {"when": "single_row", "chart": "table"}], "more than once"),
        ([{"when": "single_row"}], "must be an object"),
        ("single_row", "must be a list"),
    ],
)
def test_invalid_result_rules_are_refused(rules, fragment):
    with pytest.raises(RegistryValidationError) as exc:
        parse_shape_registry(_document_with_rules(rules), builtin=load_default_registry_document())

    assert fragment in str(exc.value)


def test_guard_entries_may_not_carry_result_rules():
    document = copy.deepcopy(load_default_registry_document())
    document["families"]["guards"][0]["result_rules"] = [{"when": "single_row", "chart": "kpi"}]

    with pytest.raises(RegistryValidationError) as exc:
        parse_shape_registry(document, builtin=load_default_registry_document())

    assert "not allowed in family 'guards'" in str(exc.value)
