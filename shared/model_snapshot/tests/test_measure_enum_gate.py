"""Snapshot enums and flags are validated without repairing present values."""
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from shared.model_snapshot.rehydrator import (
    SnapshotSchemaError, _coerce_measure_additivity, _insert_measures, _validate_measure_enums,
)


@pytest.mark.parametrize("row", [
    {"default_agg": "sum", "semi_additive_behavior": None},
    {"default_agg": "p50"},
    {"semi_additive_behavior": "last_non_empty"},
    {"format": "decimal_2dp"}, {"format": None}, {"format": ""},
    {"format": "#,##0.00"}, {"format": "$#,##0"}, {"format": '#,##0.00;(#,##0.00);"zero"'},
])
def test_valid_measure_enums_survive_unchanged(row):
    original = dict(row)
    _validate_measure_enums(row)
    assert row == original


@pytest.mark.parametrize("field,value", [
    ("default_agg", "average"), ("default_agg", "AVG"),
    ("default_agg", "garbage"), ("default_agg", None),
    ("semi_additive_behavior", "last_value"),
    ("semi_additive_behavior", "by_account"),
    # Bug-13271: the measure edit API refuses these, so import does too.
    ("format", "0.0;[<0]0.0"), ("format", "0.00;"), ("format", 2),
])
def test_forbidden_measure_enum_is_refused_without_changing_definition(field, value):
    """Bug-12136: honest restore supersedes legacy coercion."""
    row = {field: value}
    with pytest.raises(SnapshotSchemaError, match=field):
        _validate_measure_enums(row)
    assert row == {field: value}


@pytest.mark.parametrize("row", [
    pytest.param({"measure_type": "calculated"}, id="calculated-without-a-mode"),
    pytest.param({"measure_type": "calculated", "calc_agg_mode": None}, id="calculated-null-mode"),
    pytest.param({"measure_type": "calculated", "calc_agg_mode": "row_first"}, id="unknown-mode"),
    pytest.param({"measure_type": "calculated", "calc_agg_mode": ["x"]}, id="not-text"),
    pytest.param({"measure_type": "standard", "calc_agg_mode": "expression_as_written"},
                 id="mode-on-a-plain-measure"),
])
def test_calculated_measure_mode_follows_the_measure_api(row):
    """Import and restore refuse the aggregation modes the measure API refuses,
    so no calculated measure reaches a reader that would pick a default.

    Bug-17002.
    """
    row = {"name": "margin", **row}
    with pytest.raises(SnapshotSchemaError, match="calc_agg_mode"):
        _validate_measure_enums(row)


@pytest.mark.parametrize("mode", ["expression_as_written", "per_row_then_aggregate"])
def test_calculated_measure_with_a_declared_mode_imports(mode):
    _validate_measure_enums({"name": "margin", "measure_type": "calculated", "calc_agg_mode": mode})


@pytest.mark.asyncio
async def test_contradictory_additivity_refuses_instead_of_changing_the_flag():
    """Bug-12136: an AVG definition may not silently acquire a different flag."""
    db = _capture_measure_inserts()
    row = {"id": str(uuid.uuid4()), "name": "average", "measure_type": "standard",
           "source_column_id": str(uuid.uuid4()), "default_agg": "avg", "is_additive": True}
    with pytest.raises(SnapshotSchemaError, match="is_additive"):
        await _insert_measures(uuid.uuid4(), {"measures": [row]}, db)
    assert db._inserts == []
    assert row["is_additive"] is True


def test_imported_cross_model_reference_is_non_additive():
    """The import derives a reference's flag from what it reads, not its own
    ``sum``, and refuses a contradicting declared flag. Bug-15723."""
    reference = {"name": "avg_ticket", "measure_type": "standard", "default_agg": "sum",
                 "cross_model_source_model_id": str(uuid.uuid4()),
                 "cross_model_source_measure_id": str(uuid.uuid4())}
    row = dict(reference)
    _coerce_measure_additivity(row)
    assert row["is_additive"] is False
    with pytest.raises(SnapshotSchemaError, match="'avg_ticket'.*another model"):
        _coerce_measure_additivity({**reference, "is_additive": True})


def _capture_measure_inserts():
    """Mock AsyncSession that records the params of every Measure insert."""
    db = AsyncMock()
    inserts: list[dict] = []

    async def _execute(stmt):
        try:
            params = dict(stmt.compile().params)
        except Exception:
            params = {}
        inserts.append(params)
        return MagicMock()

    db.execute = AsyncMock(side_effect=_execute)
    db._inserts = inserts
    return db


@pytest.mark.asyncio
async def test_insert_measures_stores_physical_as_plain_when_column_backed():
    model_id = uuid.uuid4()
    column = str(uuid.uuid4())
    snap = {
        "measures": [
            {"id": str(uuid.uuid4()), "name": "avg_transaction", "default_agg": "avg",
             "measure_type": "physical", "source_column_id": column},
            {"id": str(uuid.uuid4()), "name": "no_token", "source_column_id": column},
            {"id": str(uuid.uuid4()), "name": "margin", "measure_type": "calculated",
             "expression": 'measure("a") / measure("b")',
             "calc_agg_mode": "expression_as_written"},
        ]
    }
    db = _capture_measure_inserts()
    await _insert_measures(model_id, snap, db)

    by_name = {p["name"]: p for p in db._inserts}
    assert by_name["avg_transaction"]["measure_type"] == "standard"
    assert by_name["no_token"]["measure_type"] == "standard"
    assert by_name["margin"]["measure_type"] == "calculated"
    # A plain measure keeps its declared aggregation's additivity.
    assert by_name["avg_transaction"]["is_additive"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        pytest.param({"measure_type": "physical"}, id="physical-without-a-column"),
        pytest.param(
            {"measure_type": "physical", "source_column_id": str(uuid.uuid4()),
             "user_defined_attribute_id": str(uuid.uuid4())},
            id="physical-on-a-user-defined-attribute",
        ),
        pytest.param(
            {"measure_type": "variant", "source_column_id": str(uuid.uuid4())},
            id="unknown-token",
        ),
        pytest.param(
            {"measure_type": "calc", "expression": "a/b"}, id="alias",
        ),
    ],
)
async def test_insert_measures_refuses_a_measure_type_it_cannot_classify(row):
    snap = {"measures": [{"id": str(uuid.uuid4()), "name": "odd_one", **row}]}
    db = _capture_measure_inserts()
    with pytest.raises(SnapshotSchemaError, match="'odd_one'"):
        await _insert_measures(uuid.uuid4(), snap, db)
    assert db._inserts == []


def test_snapshot_refuses_a_cycle_between_calculated_measures():
    from shared.model_snapshot.preflight import snapshot_measure_problems

    table_id, column_id = "t1", "c1"
    snapshot = {
        "model": {"id": "model-1"},
        "tables": [{"id": table_id, "physical_name": "public.fact", "table_type": "fact"}],
        "columns": [{"id": column_id, "model_table_id": table_id, "column_name": "amount",
                     "data_type": "numeric"}],
        "measures": [
            {"id": "m-a", "name": "a", "measure_type": "calculated",
             "expression": 'measure("b")', "calc_agg_mode": "expression_as_written"},
            {"id": "m-b", "name": "b", "measure_type": "calculated",
             "expression": 'measure("a")', "calc_agg_mode": "expression_as_written"},
        ],
    }
    problems = snapshot_measure_problems(snapshot)
    assert any("cycle" in problem for problem in problems)


def test_snapshot_refuses_a_per_row_calculation_reading_an_as_written_calculation():
    from shared.model_snapshot.preflight import snapshot_measure_problems

    snapshot = {
        "model": {"id": "model-1"},
        "tables": [{"id": "t1", "physical_name": "public.fact", "table_type": "fact"}],
        "columns": [{"id": "c1", "model_table_id": "t1", "column_name": "amount",
                     "data_type": "numeric"}],
        "measures": [
            {"id": "m-amount", "name": "amount", "measure_type": "standard",
             "source_column_id": "c1", "default_agg": "sum"},
            {"id": "m-margin", "name": "margin", "measure_type": "calculated",
             "expression": 'measure("amount") * 2',
             "calc_agg_mode": "expression_as_written"},
            {"id": "m-outer", "name": "outer", "measure_type": "calculated",
             "expression": 'measure("margin")', "calc_agg_mode": "per_row_then_aggregate"},
        ],
    }
    problems = snapshot_measure_problems(snapshot)
    assert any("per_row_then_aggregate" in problem and "margin" in problem for problem in problems)


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", [None, "missing", "different", "split", "unowned", "count_distinct", "p90", "row_child"])
async def test_calculated_comparison_needs_one_calendar_and_group(defect):
    from shared.model_snapshot.import_contracts import SnapshotSchemaError
    from shared.model_snapshot.preflight import validate_snapshot_variant_eligibility

    snapshot = {
        "model": {"id": "model"},
        "hierarchies": [{"id": "calendar", "dimension_kind": "time", "name": "Calendar",
                         "date_config": {"source_attribute_id": "day"}, "levels": [{"time_unit": "year"}]}],
        "tables": [{"id": "sales"}, {"id": "returns"}],
        "columns": [{"id": "amount", "model_table_id": "sales"}],
        "user_defined_attributes": [{"id": "cost", "table_id": "returns" if defect == "split" else "sales"}],
        "fact_groups": [] if defect == "unowned" else [
            {"id": table, "table_bindings": [{"model_table_id": table}]} for table in ("sales", "returns")
        ],
        "measures": [
            {"id": "r", "name": "Revenue", "source_column_id": "amount", "date_dimension_column_id": "day"},
            {"id": "c", "name": "Cost", "user_defined_attribute_id": "cost",
             "date_dimension_column_id": {"missing": None, "different": "other"}.get(defect, "day")},
            {"id": "m", "name": "Margin", "measure_type": "calculated", "default_agg": "sum",
             "expression": 'safe_div(measure("Revenue") - measure("Cost"), measure("Revenue"))',
             "calc_agg_mode": "expression_as_written", "date_dimension_column_id": "day"},
            {"id": "v", "name": "Comparison", "measure_type": "standard", "default_agg": "sum",
             "variant_kind": "prior_year", "variant_of_measure_id": "m", "date_dimension_column_id": "day"},
        ],
    }
    if defect == "row_child":
        revenue, _, margin, variant = snapshot["measures"]
        revenue["default_agg"] = "avg"
        variant.update(variant_kind="trailing_n", variant_n=3)
        child = {**margin, "id": "p", "name": "Profit", "calc_agg_mode": "per_row_then_aggregate",
                 "expression": 'measure("Revenue") - measure("Cost")'}
        margin["expression"] = 'measure("Profit") * 2'
        snapshot["measures"].append(child)
        await validate_snapshot_variant_eligibility(snapshot, action="published")
        child["default_agg"] = "avg"
        with pytest.raises(SnapshotSchemaError, match="an average"):
            await validate_snapshot_variant_eligibility(snapshot, action="published")
    elif defect in ("count_distinct", "p90"):
        snapshot["measures"][0]["default_agg"] = defect
        snapshot["measures"][-1]["variant_kind"] = "ytd" if defect == "p90" else "trailing_n"
        if defect == "count_distinct":
            snapshot["measures"][-1]["variant_n"] = 3
        for action in ("published", "imported"):
            with pytest.raises(SnapshotSchemaError, match="cannot be rebuilt|distinct count"):
                await validate_snapshot_variant_eligibility(snapshot, action=action)
    elif defect:
        with pytest.raises(SnapshotSchemaError, match="Default date dimension|one fact group"):
            await validate_snapshot_variant_eligibility(snapshot, action="published")
    else:
        await validate_snapshot_variant_eligibility(snapshot, action="published")
