"""Bug-377: create_measure must enforce variant eligibility rules.

Previously _check_variant_eligibility was advisory-only (called by
/available-variants but not by the create endpoint). Now the create
endpoint calls it and returns 422 when the variant is ineligible.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.db.models import Measure
from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    client,
    make_mock_db,
    routed_execute,
)

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/measures"


def _patch_scope():
    async def _noop(db, *, project_id, model_id):
        return None
    return patch("src.api.measures.ensure_model_in_project", _noop)


def _col_row(col_id, table_id):
    return types.SimpleNamespace(
        id=col_id,
        column_name="amount",
        model_table_id=table_id,
        data_type="numeric",
    )


def _make_db_for_variant(col_id, table_id, *, base_measure=None):
    mock_db = make_mock_db()
    col = _col_row(col_id, table_id)

    async def _exec(stmt):
        text = str(stmt)
        r = MagicMock()
        if "model_columns" in text.lower():
            r.scalar_one_or_none.return_value = col
        else:
            r.scalar_one_or_none.return_value = None
            r.scalars.return_value.all.return_value = []
            r.first.return_value = None
        return r

    mock_db.execute = AsyncMock(side_effect=routed_execute(
        selected_rows={Measure: [base_measure] if base_measure else []}, fallback=_exec,
    ))

    async def _get(cls, key):
        if key == col_id:
            return types.SimpleNamespace(
                id=col_id,
                column_name="amount",
                model_table_id=table_id,
                is_hidden=False,
            )
        if base_measure and key == base_measure.id:
            return base_measure
        return None

    mock_db.get = AsyncMock(side_effect=_get)

    async def _refresh(obj):
        obj.id = obj.id or uuid.uuid4()
        obj.created_at = obj.created_at or NOW
        obj.updated_at = obj.updated_at or NOW
        obj.is_hidden = getattr(obj, "is_hidden", False)
        obj.is_invalid = getattr(obj, "is_invalid", False)
        obj.invalid_reason = getattr(obj, "invalid_reason", None)

    mock_db.refresh = AsyncMock(side_effect=_refresh)
    return mock_db


@pytest.mark.asyncio
async def test_create_ytd_variant_without_hierarchy_rejected(client):
    """ytd variant requires a time hierarchy linked to the base measure.
    Without one, the endpoint must return 422."""
    col_id = uuid.uuid4()
    table_id = uuid.uuid4()
    base_id = uuid.uuid4()
    base = types.SimpleNamespace(
        id=base_id,
        model_id=TEST_MODEL_ID,
        name="revenue",
        measure_type="standard",
        variant_kind=None,
        calendar_model_table_id=None,
        # A plain measure: it reads a source column.
        source_column_id=col_id,
        user_defined_attribute_id=None,
        # The base has a default date dimension, so the missing hierarchy is
        # the only thing in the way.
        date_dimension_column_id=col_id,
        date_dimension_uda_id=None,
        hierarchy_id=None,
    )
    mock_db = _make_db_for_variant(col_id, table_id, base_measure=base)
    structure = types.SimpleNamespace(
        columns={col_id: _col_row(col_id, table_id)},
        tables={table_id: types.SimpleNamespace(id=table_id, table_type="fact")},
        attributes={},
        reachable_from_anchor={table_id},
    )

    with (
        _patch_scope(),
        patch("src.api.measures.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.measures._load_model_structure", AsyncMock(return_value=structure)),
        patch("src.api.measures._glossary_text_for_target", AsyncMock(return_value=None)),
    ):
        resp = await client.post(PREFIX, json={
            "name": "revenue_ytd",
            "source_table_id": str(table_id),
            "source_column_name": "amount",
            "measure_type": "standard",
            "variant_kind": "ytd",
            "variant_of_measure_id": str(base_id),
        })

    assert resp.status_code == 422, resp.text
    assert "hierarchy" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_create_variant_of_composite_measure_rejected_with_clear_message(client):
    """A composite combines measures across models or calendars; a time
    comparison on it is refused clearly. A calculated measure is allowed and
    covered by the calculated-measure rules and rendering tests."""
    col_id = uuid.uuid4()
    table_id = uuid.uuid4()
    base_id = uuid.uuid4()
    base = types.SimpleNamespace(
        id=base_id,
        model_id=TEST_MODEL_ID,
        name="margin",
        measure_type="composite",
        variant_kind=None,
        calendar_model_table_id=None,
        source_column_id=None,
        user_defined_attribute_id=None,
        date_dimension_column_id=col_id,
        date_dimension_uda_id=None,
        hierarchy_id=None,
        default_agg="sum",
        data_type="numeric",
        semi_additive_behavior=None,
        semi_additive_account_column_id=None,
    )
    mock_db = _make_db_for_variant(col_id, table_id, base_measure=base)

    with (
        _patch_scope(),
        patch("src.api.measures.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.measures._glossary_text_for_target", AsyncMock(return_value=None)),
    ):
        resp = await client.post(PREFIX, json={
            "name": "margin_lag",
            "source_table_id": str(table_id),
            "source_column_name": "amount",
            "measure_type": "standard",
            "variant_kind": "lag",
            "variant_of_measure_id": str(base_id),
        })

    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert "'margin_lag' is a time variant of 'margin'" in detail
    assert "composite or cross-model" in detail
    assert "input measures" in detail
    mock_db.add.assert_not_called()


class TestVariantReason:
    """The save rule for a base measure that has its Default date dimension:
    the aggregation rule, then the unit of the level the kind refers to
    (Bug-6222, Bug-11016, Bug-11019). Both rules are the shared ones."""

    _UNITS = {"year", "quarter", "month", "week"}

    def _reason(self, kind, **over):
        from shared.semantic.variant_eligibility import variant_kind_reason

        return variant_kind_reason(kind, **{
            "measure_name": "balance", "units": self._UNITS, **over,
        })

    @pytest.mark.parametrize("kind", ["ytd", "qtd", "mtd", "wtd", "ytd_prior_year",
                                      "trailing_n", "moving_avg_n"])
    def test_accumulating_kinds_are_refused_on_a_balance(self, kind):
        """Monthly balances 100, 110, 120: a running total would say 100, 210,
        330. The kind is refused, never served."""
        reason = self._reason(kind, semi_additive_behavior="last_non_empty",
                              base_aggregation="last_non_empty")
        assert reason is not None and "semi-additive" in reason.lower()
        assert "Prior Year" in reason, "the allowed kinds are listed"

    @pytest.mark.parametrize("kind", ["prior_year", "prior_quarter", "prior_month", "lag"])
    def test_single_period_kinds_are_allowed_on_a_balance(self, kind):
        assert self._reason(kind, semi_additive_behavior="last_non_empty",
                            base_aggregation="last_non_empty") is None

    def test_a_trailing_sum_is_refused_on_an_average_with_the_allowed_kinds(self):
        reason = self._reason("trailing_n", measure_name="nps", base_aggregation="avg")
        assert "'nps'" in reason and "average (avg)" in reason
        assert "Moving Average N" in reason
        assert self._reason("moving_avg_n", base_aggregation="avg") is None
        assert self._reason("trailing_n", base_aggregation="sum") is None

    @pytest.mark.parametrize("kind", ["lag", "trailing_n", "moving_avg_n"])
    def test_neighbour_kinds_need_no_level(self, kind):
        assert self._reason(kind, units=set()) is None

    @pytest.mark.parametrize("kind, unit", [("ytd", "year"), ("qtd", "quarter"),
                                            ("prior_month", "month"), ("wtd", "week")])
    def test_a_kind_without_a_level_of_its_unit_says_what_to_add(self, kind, unit):
        reason = self._reason(kind, units=self._UNITS - {unit})
        assert f"'{unit}'" in reason and "Default date dimension" in reason
        assert self._reason(kind) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", [None, "missing", "different", "split", "unowned", "count_distinct", "p90"])
async def test_calculated_base_availability_matches_creation(client, defect):
    table, second, column, attr, day = (uuid.uuid4() for _ in range(5))
    base = Measure(
        id=uuid.uuid4(), model_id=TEST_MODEL_ID, name="Margin", display_name="Margin",
        measure_type="calculated", calc_agg_mode="expression_as_written",
        expression='safe_div(measure("Revenue") - measure("Cost"), measure("Revenue"))',
        data_type="numeric", default_agg="sum", date_dimension_column_id=day,
    )
    revenue = Measure(id=uuid.uuid4(), name="Revenue", source_column_id=column,
                      date_dimension_column_id=day, default_agg="sum")
    cost = Measure(id=uuid.uuid4(), name="Cost", user_defined_attribute_id=attr, default_agg="sum",
                   date_dimension_column_id={"missing": None, "different": uuid.uuid4()}.get(defect, day))
    kind = {"count_distinct": "trailing_n", "p90": "ytd"}.get(defect, "prior_year")
    if defect in {"count_distinct", "p90"}:
        revenue.default_agg = defect
    rows = [base, revenue, cost]
    structure = types.SimpleNamespace(
        measures_by_name={row.name: row for row in rows}, measures_by_id={row.id: row for row in rows},
        columns={column: _col_row(column, table)},
        attributes={attr: types.SimpleNamespace(id=attr, name="Cost", validated=True, output_data_type="numeric",
                                                table_id=second if defect == "split" else table)},
        tables={key: types.SimpleNamespace(id=key, table_type="fact") for key in (table, second)},
        reachable_from_anchor={table, second},
        fact_groups=[] if defect == "unowned" else [
            {"id": key, "table_bindings": [{"model_table_id": key}]} for key in (table, second)
        ],
    )
    db = _make_db_for_variant(column, table, base_measure=base)
    with (
        _patch_scope(),
        patch("src.api.measures.get_tenant_db", async_gen_from(db)),
        patch("src.api.measures._measure_catalogue", AsyncMock(return_value=None)),
        patch("src.api.measures._load_model_structure", AsyncMock(return_value=structure)),
        patch("src.api.measures._glossary_text_for_target", AsyncMock(return_value=None)),
        patch("src.api.measures.period_units_on_date", AsyncMock(return_value={"year"})),
        patch("shared.semantic.variant_eligibility.period_units_on_date", AsyncMock(return_value={"year"})),
    ):
        available = await client.get(f"{PREFIX}/{base.id}/available-variants")
        option = next(item for item in available.json()["variants"] if item["kind"] == kind)
        assert option["eligible"] is (defect is None), option
        created = await client.post(PREFIX, json={
            "name": f"Margin_{kind}", "measure_type": "standard", "variant_kind": kind,
            **({"variant_n": 3} if kind == "trailing_n" else {}),
            "variant_of_measure_id": str(base.id), "default_agg": "sum", "data_type": "numeric",
        })
    if defect:
        assert created.status_code == 422
        assert option["reason"] == created.json()["detail"]
        if defect in {"count_distinct", "p90"}:
            assert "Revenue" not in option["reason"]
            assert "distinct count" in option["reason"] or "cannot be rebuilt" in option["reason"]
    else:
        assert created.status_code == 201, created.text
        assert created.json()["variant_of_measure_id"] == str(base.id)
        assert created.json()["expression"] is None
