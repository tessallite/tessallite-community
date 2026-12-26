"""Bounded sample values for proposed calculated and composite measures."""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import sqlite3
import uuid

import pytest

from src.api._measure_sample import (
    evaluate_numeric_expression,
    sample_calculated_measure,
    sample_composite_measure,
)

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_calculated_sample_renders_and_translates_the_expression_once():
    table_id, revenue_col, cost_col = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    table = SimpleNamespace(
        id=table_id, model_id=uuid.uuid4(), physical_name="public.sales",
        source_id=uuid.uuid4(),
    )
    revenue = SimpleNamespace(
        id=uuid.uuid4(), name="revenue", measure_type="standard",
        default_agg="sum", source_column_id=revenue_col,
        user_defined_attribute_id=None, variant_kind=None,
        semi_additive_behavior=None, cross_model_source_model_id=None,
    )
    cost = SimpleNamespace(
        id=uuid.uuid4(), name="cost", measure_type="standard",
        default_agg="sum", source_column_id=cost_col,
        user_defined_attribute_id=None, variant_kind=None,
        semi_additive_behavior=None, cross_model_source_model_id=None,
    )
    structure = SimpleNamespace(
        measures_by_name={"revenue": revenue, "cost": cost},
        measures_by_id={revenue.id: revenue, cost.id: cost},
        columns={
            revenue_col: SimpleNamespace(id=revenue_col, column_name="revenue",
                                         model_table_id=table_id, data_type="numeric"),
            cost_col: SimpleNamespace(id=cost_col, column_name="cost",
                                      model_table_id=table_id, data_type="numeric"),
        },
        tables={table_id: table},
        attributes={}, fact_groups=[],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])))
    captured = {}
    aggregate = None
    async def fake_probe(db, *, physical_name, connection, expression, **kwargs):
        if aggregate:
            with sqlite3.connect(":memory:") as conn:
                result = conn.execute(
                    f"SELECT {expression} FROM (SELECT 10 AS revenue UNION ALL SELECT 30)"
                ).fetchone()[0]
            return SimpleNamespace(executed=True, success=True, error=None, sample_value=str(result))
        captured["expression"] = expression
        return SimpleNamespace(executed=True, success=True, error=None, sample_value="0.4")
    with (
        patch("src.api._measure_sample.resolve_source_connection", AsyncMock(return_value=object())),
        patch("src.api._measure_sample.probe_uda_expression", side_effect=fake_probe),
    ):
        db.get = AsyncMock(side_effect=lambda cls, key: SimpleNamespace(
            model_id=table.model_id,
        ) if key == table.source_id else None)
        value, error = await sample_calculated_measure(
            db, project_id=uuid.uuid4(), model_id=table.model_id,
            current_user=SimpleNamespace(tenant_id="t"),
            expression='safe_div(measure("revenue") - measure("cost"), measure("revenue"))',
            calc_agg_mode="expression_as_written", measure_name="margin",
            structure=structure, udas=[],
        )
        for aggregate, expected in (("sum", 40), ("avg", 20), ("min", 10), ("max", 30)):
            sample, problem = await sample_calculated_measure(
                db, project_id=uuid.uuid4(), model_id=table.model_id, current_user=SimpleNamespace(tenant_id="t"),
                expression='measure("revenue")', calc_agg_mode="per_row_then_aggregate",
                default_agg=aggregate, structure=structure, udas=[],
            )
            assert problem is None
            assert Decimal(sample) == expected

        average = SimpleNamespace(
            id=uuid.uuid4(), model_id=table.model_id, name="Mean", measure_type="calculated",
            default_agg="avg", expression='measure("revenue")', calc_agg_mode="per_row_then_aggregate",
        )
        program = {
            "operands": [{"id": "a", "model_id": str(table.model_id), "measure_ids": [str(average.id)]}],
            "combine": {"op": "add", "args": [
                {"ref": {"operand_id": "a", "measure_id": str(average.id)}}, {"const": 1},
            ]},
        }
        with (
            patch("src.api._composite_measures.build_composite_program", AsyncMock(return_value=program)),
            patch("src.api._measure_sample.resolve_semantic_program_references", AsyncMock(return_value=[average])),
            patch("src.api._measure_sample._load_model_structure", AsyncMock(return_value=structure)),
        ):
            preview, problem = await sample_composite_measure(
                db, project_id=uuid.uuid4(), model_id=table.model_id,
                current_user=SimpleNamespace(tenant_id="t"), composite_program=program,
            )
            assert problem is None
            assert Decimal(preview) == 21
    assert error is None and value == "0.4"
    assert 'SUM("revenue")' in captured["expression"]
    assert 'SUM("cost")' in captured["expression"]
    assert "CASE WHEN" in captured["expression"]


def test_composite_sample_applies_its_combine_expression_exactly():
    values = {"a": Decimal("100"), "b": Decimal("40")}
    tree = {"op": "div", "args": [
        {"ref": {"operand_id": "a", "measure_id": "m1"}},
        {"ref": {"operand_id": "b", "measure_id": "m2"}},
    ]}
    assert Decimal(evaluate_numeric_expression(tree, values)) == Decimal("2.5")
    ref = tree["args"][0]
    large = {"const": "1e50"}
    for op in ("sum", "add"):
        addition = {"op": op, "args": [large, ref]}
        assert evaluate_numeric_expression({"op": "sub", "args": [addition, large]}, {"a": Decimal(1)}) == "1"
    rounded = {"op": "round", "args": [ref, {"const": 50}]}
    assert evaluate_numeric_expression(rounded, {"a": Decimal(1)}) == "1." + "0" * 50
    assert evaluate_numeric_expression({"op": "round", "args": [ref]}, {"a": Decimal("-1.5")}) == "-2"
    assert evaluate_numeric_expression(tree, {**values, "a": None}) is None
    assert evaluate_numeric_expression(
        {"op": "div", "args": [
            {"ref": {"operand_id": "a", "measure_id": "m1"}},
            {"const": 0},
        ]}, values,
    ) is None
