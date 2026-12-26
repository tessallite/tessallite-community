"""Bug-10107: shared result finisher for query/compound/recipe canonical rows."""
from __future__ import annotations

from types import SimpleNamespace

from src.planning.contracts import FieldRole, ShapeLimits
from src.planning.enums import AxisRole, ValueRole
from src.planning.matcher import load_shape_registry
from src.planning.presentation import CHARTS_OFF, TABLE
from src.planning.result_finisher import prepare_result_finishing, rows_as_dicts


def test_rows_as_dicts_accepts_list_and_dict_rows():
    cols = ["city", "amount"]
    assert rows_as_dicts(cols, [{"city": "A", "amount": 1}]) == [{"city": "A", "amount": 1}]
    assert rows_as_dicts(cols, [["B", 2]]) == [{"city": "B", "amount": 2}]


def test_prepare_result_finishing_scalar_compound_metric_charts_off():
    roles = [
        FieldRole(
            name="Germany share (%)",
            role=ValueRole.COMPOUND_METRIC,
            confidence="result",
            source="computed",
            is_additive=False,
        )
    ]
    prep = prepare_result_finishing(
        columns=["Germany share (%)"],
        rows=[[11.1]],
        roles=roles,
        chart_setting="none",
        registry=load_shape_registry(),
        limits=ShapeLimits(),
    )
    assert prep.dump is False
    assert prep.fixtures_payload is not None
    assert prep.fixtures_payload["row_count"] == 1
    assert prep.fixed_presentation_payload is not None
    assert prep.fixed_presentation_payload["presentation"] == TABLE
    assert prep.fixed_presentation_payload["reason"] == CHARTS_OFF
    assert prep.presentation_plan is not None
    assert prep.presentation_plan.fixed_presentation == TABLE


def test_prepare_result_finishing_multi_row_breakdown_offers_or_fixes():
    roles = [
        FieldRole(name="country", role=AxisRole.CATEGORY, confidence="result", source="computed"),
        FieldRole(
            name="share",
            role=ValueRole.COMPOUND_METRIC,
            confidence="result",
            source="computed",
            is_additive=False,
        ),
    ]
    rows = [
        {"country": "DE", "share": 11.1},
        {"country": "FR", "share": 9.0},
    ]
    prep = prepare_result_finishing(
        columns=["country", "share"],
        rows=rows,
        roles=roles,
        chart_setting="none",
        registry=load_shape_registry(),
        limits=ShapeLimits(),
    )
    assert prep.dump is False
    assert prep.fixtures_payload is not None
    assert prep.fixtures_payload["row_count"] == 2
    assert prep.fixed_presentation_payload["presentation"] == TABLE




def _breakdown_roles() -> list[FieldRole]:
    return [
        FieldRole(name="country", role=AxisRole.CATEGORY, confidence="result", source="dimension"),
        FieldRole(
            name="amount",
            role=ValueRole.SINGLE_METRIC,
            confidence="result",
            source="measure",
            is_additive=True,
        ),
    ]


def _breakdown_rows() -> list[dict]:
    return [
        {"country": "DE", "amount": 100},
        {"country": "FR", "amount": 80},
        {"country": "GB", "amount": 60},
    ]


def test_phase_d_same_final_counts_same_presentation_candidates():
    """Mode R Phase D: query/compound/recipe converge on shared finishing.

    Same canonical columns, rows, and roles must yield the same eligible
    presentations and fixed-table outcome regardless of provenance label.
    """
    columns = ["country", "amount"]
    rows = _breakdown_rows()
    roles = _breakdown_roles()
    registry = load_shape_registry()
    limits = ShapeLimits()
    plans = {
        "query": SimpleNamespace(sort=None, limit=None, limit_explicit=False, where=None),
        "compound": SimpleNamespace(expression={"op": "div"}, result_label="share"),
        "recipe": SimpleNamespace(recipe_id="r1", parameters={}),
    }
    payloads = {}
    for name, plan in plans.items():
        prep = prepare_result_finishing(
            columns=columns,
            rows=rows,
            roles=roles,
            plan=plan,
            chart_setting="auto",
            registry=registry,
            limits=limits,
        )
        assert prep.dump is False, name
        payloads[name] = {
            "eligible": prep.eligible_payload,
            "fixed": prep.fixed_presentation_payload,
            "row_count": prep.fixtures_payload["row_count"] if prep.fixtures_payload else None,
            "shape_ids": [item["shape_id"] for item in (prep.eligible_payload or [])],
            "presentations": {
                item["shape_id"]: list(item["presentations"])
                for item in (prep.eligible_payload or [])
            },
        }

    assert payloads["query"]["row_count"] == 3
    assert payloads["query"]["eligible"] == payloads["compound"]["eligible"]
    assert payloads["query"]["eligible"] == payloads["recipe"]["eligible"]
    assert payloads["query"]["fixed"] == payloads["compound"]["fixed"]
    assert payloads["query"]["fixed"] == payloads["recipe"]["fixed"]
    assert payloads["query"]["shape_ids"]
    assert payloads["query"]["presentations"] == payloads["compound"]["presentations"]
    assert payloads["query"]["presentations"] == payloads["recipe"]["presentations"]


def test_phase_d_charts_off_converges_to_table_for_all_provenances():
    columns = ["country", "amount"]
    rows = _breakdown_rows()
    roles = _breakdown_roles()
    registry = load_shape_registry()
    limits = ShapeLimits()
    for plan in (None, SimpleNamespace(expression={}), SimpleNamespace(recipe_id="x")):
        prep = prepare_result_finishing(
            columns=columns,
            rows=rows,
            roles=roles,
            plan=plan,
            chart_setting="none",
            registry=registry,
            limits=limits,
        )
        assert prep.fixed_presentation_payload["presentation"] == TABLE
        assert prep.fixed_presentation_payload["reason"] == CHARTS_OFF
