"""POST /measures/validate-expression — Phase 4B frontend validation contract.

The endpoint reuses ``_resolve_calculated_expression`` so the same rules
(allow-listed functions, cycle detection, layered references, reference resolution)
apply to live frontend validation and to save-time enforcement.

Covers:
  * Happy path returns ``valid=true`` with the list of referenced names + ids.
  * Malformed expression returns ``valid=false`` with a diagnostic string, not 400.
  * Unknown references return ``valid=false`` naming the missing measures.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from .conftest import (
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    client,
    make_mock_db,
)

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/measures"


def _patch_scope():
    async def _noop(db, *, project_id, model_id):
        return None
    return patch("src.api.measures.ensure_model_in_project", _noop)


def _measure_row(
    name: str,
    *,
    measure_type: str = "standard",
    variant_kind: str | None = None,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        name=name,
        measure_type=measure_type,
        variant_kind=variant_kind,
        expression=None,
    )


def _db_with_measures(measures: list) -> AsyncMock:
    """Build a mock DB whose execute(select(Measure)) returns the given rows."""
    db = make_mock_db()
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(measures)
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.mark.asyncio
async def test_validate_expression_happy_path(client):
    gm = _measure_row("gm")
    sales = _measure_row("sales")
    db = _db_with_measures([gm, sales])
    table_id, column_id = uuid.uuid4(), uuid.uuid4()
    gm.source_column_id = sales.source_column_id = column_id
    gm.user_defined_attribute_id = sales.user_defined_attribute_id = None
    structure = types.SimpleNamespace(
        measures_by_id={gm.id: gm, sales.id: sales},
        columns={column_id: types.SimpleNamespace(model_table_id=table_id)},
        tables={table_id: types.SimpleNamespace(table_type="fact")},
        attributes={},
        reachable_from_anchor={table_id},
    )

    body = {"expression": 'safe_div(measure("gm"), measure("sales"))'}

    with (
        _patch_scope(),
        patch("src.api.measures.get_tenant_db", async_gen_from(db)),
        patch("src.api.measures._load_model_structure", AsyncMock(return_value=structure)),
    ):
        resp = await client.post(f"{PREFIX}/validate-expression", json=body)

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["valid"] is True
    assert payload["error"] is None
    assert set(payload["referenced_measure_names"]) == {"gm", "sales"}
    assert set(payload["referenced_measure_ids"]) == {str(gm.id), str(sales.id)}


@pytest.mark.asyncio
async def test_validate_expression_malformed_returns_valid_false(client):
    db = _db_with_measures([])
    body = {"expression": "this is not a real expression"}

    with _patch_scope(), patch(
        "src.api.measures.get_tenant_db", async_gen_from(db)
    ):
        resp = await client.post(f"{PREFIX}/validate-expression", json=body)

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["valid"] is False
    assert isinstance(payload["error"], str) and payload["error"]
    assert payload["referenced_measure_names"] == []


@pytest.mark.asyncio
async def test_validate_expression_refuses_byte_literal(client):
    """Bug-13382: the calculated-measure save validator refuses authored bytes."""
    db = _db_with_measures([])
    body = {"expression": 'measure("sales") + b\'abc\''}

    with _patch_scope(), patch(
        "src.api.measures.get_tenant_db", async_gen_from(db)
    ):
        response = await client.post(f"{PREFIX}/validate-expression", json=body)

    assert response.status_code == 200
    assert response.json()["valid"] is False
    assert "Byte literals are not supported" in response.json()["error"]


@pytest.mark.asyncio
async def test_validate_expression_unknown_reference_returns_valid_false(client):
    gm = _measure_row("gm")  # only "gm" exists; expression references "sales" too
    db = _db_with_measures([gm])

    body = {"expression": 'measure("gm") / measure("sales")'}

    with _patch_scope(), patch(
        "src.api.measures.get_tenant_db", async_gen_from(db)
    ):
        resp = await client.post(f"{PREFIX}/validate-expression", json=body)

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["valid"] is False
    assert "sales" in payload["error"]


@pytest.mark.asyncio
async def test_validate_expression_rejects_variant_reference(client):
    # F-015-04: a calculated measure that references a time-variant measure
    # silently rewrote to the variant's base column (e.g. measure("rev_ytd")
    # -> SUM(rev)), so safe_div(measure("rev_ytd"), measure("rev")) collapsed
    # to constant 1.0. The reference must be rejected at save/validate time.
    rev = _measure_row("rev")
    rev_ytd = _measure_row("rev_ytd", variant_kind="ytd")
    db = _db_with_measures([rev, rev_ytd])

    body = {"expression": 'safe_div(measure("rev_ytd"), measure("rev"))'}

    with _patch_scope(), patch(
        "src.api.measures.get_tenant_db", async_gen_from(db)
    ):
        resp = await client.post(f"{PREFIX}/validate-expression", json=body)

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["valid"] is False
    assert "rev_ytd" in payload["error"]
    assert "variant" in payload["error"].lower()
    # The message says where the calculation can be written. It does not send
    # the modeller to a time variant of the calculated measure: that save is
    # refused too.
    assert "report's query" in payload["error"] and "Excel" in payload["error"]
    assert "apply the variant" not in payload["error"]


@pytest.mark.asyncio
async def test_validate_expression_accepts_a_calculated_measure_reference(client):
    revenue = _measure_row("revenue")
    cost = _measure_row("cost")
    margin = _measure_row("margin", measure_type="calculated")
    margin.expression = 'measure("revenue") - measure("cost")'
    for measure in (revenue, cost, margin):
        measure.source_column_id = None
        measure.user_defined_attribute_id = None
    column_id = uuid.uuid4()
    revenue.source_column_id = cost.source_column_id = column_id
    structure = types.SimpleNamespace(
        measures_by_id={revenue.id: revenue, cost.id: cost, margin.id: margin},
        measures_by_name={"revenue": revenue, "cost": cost, "margin": margin},
        columns={column_id: types.SimpleNamespace(model_table_id=uuid.uuid4())},
        tables={},
        reachable_from_anchor=set(),
    )
    db = _db_with_measures([revenue, cost, margin])

    with (
        _patch_scope(),
        patch("src.api.measures.get_tenant_db", async_gen_from(db)),
        patch("src.api.measures._load_model_structure", AsyncMock(return_value=structure)),
        patch("src.api.measures.calculated_measure_operand_error", AsyncMock(return_value=None)),
    ):
        invalid = await client.post(
            f"{PREFIX}/validate-expression",
            json={"expression": 'measure("margin") * 2', "calc_agg_mode": "per_row_then_aggregate"},
        )
        assert invalid.json()["valid"] is False
        assert "expression_as_written" in invalid.json()["error"]
        resp = await client.post(
            f"{PREFIX}/validate-expression",
            json={"expression": 'safe_div(measure("margin"), measure("revenue"))'},
        )

    assert resp.status_code == 200
    assert resp.json()["valid"] is True
    assert set(resp.json()["referenced_measure_names"]) == {"margin", "revenue"}


@pytest.mark.asyncio
async def test_validate_expression_returns_requested_sample_value(client):
    revenue = _measure_row("revenue")
    db = _db_with_measures([revenue])
    structure = types.SimpleNamespace(
        measures_by_id={revenue.id: revenue}, measures_by_name={"revenue": revenue},
        columns={}, tables={}, attributes={}, reachable_from_anchor=set(),
    )
    with (
        _patch_scope(),
        patch("src.api.measures.get_tenant_db", async_gen_from(db)),
        patch("src.api.measures._load_model_structure", AsyncMock(return_value=structure)),
        patch("src.api.measures._resolve_calculated_expression", AsyncMock(return_value=(
            types.SimpleNamespace(referenced_names=("revenue",)), [revenue.id],
        ))),
        patch("src.api._measure_sample.sample_calculated_measure", AsyncMock(return_value=("42", None))) as probe,
    ):
        resp = await client.post(
            f"{PREFIX}/validate-expression",
            json={"expression": 'measure("revenue")', "sample": True, "measure_name": "double_revenue",
                  "calc_agg_mode": "per_row_then_aggregate", "default_agg": "avg"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is True
    assert probe.await_args.kwargs["default_agg"] == "avg"
    assert body["sample_value"] == "42"
    assert body["sample_error"] is None


@pytest.mark.asyncio
async def test_validate_composite_returns_sample_value(client):
    with (
        _patch_scope(),
        patch("src.api.measures.get_tenant_db", async_gen_from(_db_with_measures([]))),
        patch("src.api._measure_sample.sample_composite_measure", AsyncMock(return_value=("7", None))),
    ):
        resp = await client.post(
            f"{PREFIX}/validate-composite",
            json={
                "measure_name": "combined",
                "sample": True,
                "composite_program": {
                    "operands": [], "combine": {"const": 7},
                },
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is True
    assert body["sample_value"] == "7"


@pytest.mark.asyncio
async def test_composite_overflow_has_a_bounded_sample_error(client):
    operand_id, measure_id = str(uuid.uuid4()), str(uuid.uuid4())
    program = {
        "operands": [{"id": operand_id, "model_id": str(TEST_MODEL_ID), "measure_ids": [measure_id]}],
        "combine": {"op": "mul", "args": [
            {"ref": {"operand_id": operand_id, "measure_id": measure_id}}, {"const": "1e100000"},
        ]},
    }
    db = _db_with_measures([])
    resolved = types.SimpleNamespace(id=uuid.UUID(measure_id), model_id=TEST_MODEL_ID)
    with (
        _patch_scope(),
        patch("src.api.measures.get_tenant_db", async_gen_from(db)),
        patch("src.api._composite_measures.build_composite_program", AsyncMock(return_value=program)),
        patch("src.api._measure_sample.resolve_semantic_program_references", AsyncMock(return_value=[resolved])),
        patch("src.api._measure_sample.sample_existing_measure", AsyncMock(return_value=("1e100000", None))),
    ):
        response = await client.post(f"{PREFIX}/validate-composite", json={"sample": True, "composite_program": program})
    assert response.status_code == 200
    assert response.json()["sample_value"] is None
    assert "numeric range" in response.json()["sample_error"]


@pytest.mark.asyncio
async def test_layered_row_calculation_requires_one_table_for_validation_and_save(client):
    from shared.db.models import Measure

    table, column, attribute = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    amount = Measure(id=uuid.uuid4(), name="Amount", source_column_id=column)
    adjustment = Measure(id=uuid.uuid4(), name="Adjustment", user_defined_attribute_id=attribute)
    line = Measure(id=uuid.uuid4(), name="LineValue", measure_type="calculated",
                   expression='measure("Amount") * 2', calc_agg_mode="per_row_then_aggregate")
    existing = Measure(id=uuid.uuid4(), name="Total", model_id=TEST_MODEL_ID, measure_type="calculated",
                       expression='measure("LineValue")', calc_agg_mode="expression_as_written")
    structure = types.SimpleNamespace(
        measures_by_name={m.name: m for m in [amount, line, adjustment]},
        columns={column: types.SimpleNamespace(model_table_id=table)},
        attributes={attribute: types.SimpleNamespace(table_id=uuid.uuid4())},
    )
    db = _db_with_measures([line, adjustment])
    db.get = AsyncMock(return_value=existing)
    fields = dict(expression='measure("LineValue") + measure("Adjustment")',
                  calc_agg_mode="per_row_then_aggregate")
    with (
        _patch_scope(),
        patch("src.api.measures.get_tenant_db", async_gen_from(db)),
        patch("src.api.measures._load_model_structure", AsyncMock(return_value=structure)),
        patch("src.api.measures.calculated_measure_operand_error", AsyncMock(return_value=None)),
        patch("src.api.measures._dependent_measure_models", AsyncMock(return_value=set())),
        patch("src.api.measures.assert_attribute_names_available", AsyncMock()),
    ):
        endpoint = f"{PREFIX}/validate-expression"
        live = (await client.post(endpoint, json={**fields, "sample": True})).json()
        assert live["valid"] is False and "same source table" in live["error"]
        created = await client.post(PREFIX, json=dict(name="NewTotal", measure_type="calculated", **fields))
        edited = await client.patch(f"{PREFIX}/{existing.id}", json=fields)
        for response in [created, edited]:
            assert response.status_code == 400, response.text
            assert response.json()["detail"] == live["error"]
        db.commit.assert_not_awaited()
        assert existing.expression == 'measure("LineValue")'
        assert existing.calc_agg_mode == "expression_as_written"
        written = await client.post(endpoint, json={**fields, "calc_agg_mode": "expression_as_written"})
        assert written.json()["valid"] is True
        structure.attributes[attribute].table_id = table
        assert (await client.post(endpoint, json=fields)).json()["valid"] is True
