"""Bug-10410: result disclosure consumes the router's bound field identities."""
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.semantic.ai_disclosure import result_values_may_reach_ai

from src.api.routes import _ai_bound_field_ids, _ai_bound_source_columns, _mcp_disclosure_result
from src.api.query_contracts import ExecuteResponse


def _field(**changes):
    values = dict(
        id=uuid4(), source_column_id=uuid4(),
        user_defined_attribute_id=None, measure_type="standard",
    )
    values.update(changes)
    return SimpleNamespace(**values)


def test_bound_ids_are_independent_of_output_aliases():
    dimension, measure = _field(), _field()
    bound = SimpleNamespace(resolved_dimensions=[dimension], resolved_measures=[measure])
    assert _ai_bound_field_ids(bound) == [str(measure.id), str(dimension.id)]


def test_unknown_value_lineage_does_not_claim_disclosure_proof():
    for field in (
        _field(id=None), _field(source_column_id=None),
        _field(user_defined_attribute_id=uuid4()),
        _field(measure_type="calculated"),
    ):
        bound = SimpleNamespace(resolved_dimensions=[], resolved_measures=[field])
        assert _ai_bound_field_ids(bound) is None
    assert _ai_bound_field_ids(SimpleNamespace(resolved_dimensions=[], resolved_measures=[])) is None


def test_pinned_source_column_ignores_mutable_field_name():
    model_id, source_id = uuid4(), uuid4()
    field = _field(source_column_id=source_id)
    bound = SimpleNamespace(
        model=SimpleNamespace(id=model_id), resolved_measures=[], resolved_dimensions=[field],
    )
    assert _ai_bound_source_columns(bound) == [
        {"model_id": str(model_id), "column_id": str(source_id)}
    ]
    field.name = "changed draft label"
    assert _ai_bound_source_columns(bound) == [
        {"model_id": str(model_id), "column_id": str(source_id)}
    ]
    # Bug-17976: COUNT(*) reads no column value. Beside a proven field it adds
    # nothing; alone, or beside an unproven field, the result stays withheld.
    row_count = SimpleNamespace(name="__row_count", default_agg="count", source_column_id=None)
    bound.resolved_measures = [row_count]
    assert _ai_bound_source_columns(bound) == [
        {"model_id": str(model_id), "column_id": str(source_id)}
    ]
    field.source_column_id = None
    assert _ai_bound_source_columns(bound) is None
    bound.resolved_dimensions = []
    bound.logical_query = SimpleNamespace(has_complex_sql=False)
    assert _ai_bound_source_columns(bound) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("grain", ["month", "year"])
@pytest.mark.parametrize("tagged", [False, True])
async def test_calendar_dimension_uses_pinned_date_column_for_disclosure(grain, tagged):
    model_id, date_id, amount_id, table_id = uuid4(), uuid4(), uuid4(), uuid4()
    uda_id = uuid4()
    shape = SimpleNamespace(
        user_defined_attribute_rows=[{"id": str(uda_id), "table_id": str(table_id)}],
        uda_column_ref_rows=[{"attribute_id": str(uda_id), "column_id": str(date_id)}],
        columns_by_id={str(date_id): {"id": str(date_id), "model_table_id": str(table_id)}},
    )
    bound = SimpleNamespace(
        model=SimpleNamespace(id=model_id), deployed_shape=shape,
        resolved_measures=[_field(source_column_id=amount_id)],
        resolved_dimensions=[_field(name=f"business_date_{grain}", source_column_id=None,
                                    user_defined_attribute_id=uda_id)],
    )
    lineage = _ai_bound_source_columns(bound)
    assert lineage == [
        {"model_id": str(model_id), "column_id": column_id}
        for column_id in sorted([str(amount_id), str(date_id)])
    ]
    db = AsyncMock()
    known = MagicMock()
    known.all.return_value = [(model_id, amount_id), (model_id, date_id)]
    db.execute.return_value = known
    with patch("shared.semantic.ai_disclosure.tagged_column_ids",
               AsyncMock(return_value={date_id} if tagged else set())):
        assert await result_values_may_reach_ai(db, lineage) is not tagged


@pytest.mark.asyncio
@pytest.mark.parametrize("tagged", [False, True])
async def test_mcp_result_rows_follow_live_tag_verdict(tagged):
    model_id, column_id = uuid4(), uuid4()
    result = ExecuteResponse.model_construct(
        rows=[{"customer": "111-22-3333"}],
        bound_source_columns=[{"model_id": str(model_id), "column_id": str(column_id)}],
    )
    db = AsyncMock()
    known = MagicMock()
    known.all.return_value = [(model_id, column_id)]
    db.execute.return_value = known
    with patch("shared.semantic.ai_disclosure.tagged_column_ids",
               AsyncMock(return_value={column_id} if tagged else set())):
        returned = await _mcp_disclosure_result(result, db)
    assert returned.ai_disclosure == ("withheld" if tagged else "allowed")
    assert returned.rows == ([] if tagged else [{"customer": "111-22-3333"}])
    assert result.rows == [{"customer": "111-22-3333"}]
    assert result.ai_disclosure is None


@pytest.mark.asyncio
async def test_mcp_result_refuses_unproven_lineage_or_tag_lookup_failure():
    result = ExecuteResponse.model_construct(rows=[{"customer": "111-22-3333"}], bound_source_columns=None)
    assert (await _mcp_disclosure_result(result, AsyncMock())).rows == []
    assert result.ai_disclosure is None

    result.rows = [{"customer": "111-22-3333"}]
    result.bound_source_columns = [{"model_id": str(uuid4()), "column_id": str(uuid4())}]
    db = AsyncMock()
    db.execute.side_effect = RuntimeError("tag store unavailable")
    assert (await _mcp_disclosure_result(result, db)).rows == []
    assert result.rows == [{"customer": "111-22-3333"}]
    assert result.ai_disclosure is None


def test_derived_dimension_without_pinned_column_refs_remains_withheld():
    model_id, uda_id, table_id = uuid4(), uuid4(), uuid4()
    shape = SimpleNamespace(
        user_defined_attribute_rows=[{"id": str(uda_id), "table_id": str(table_id)}],
        uda_column_ref_rows=[], columns_by_id={},
    )
    bound = SimpleNamespace(
        model=SimpleNamespace(id=model_id), deployed_shape=shape,
        resolved_measures=[], resolved_dimensions=[_field(
            source_column_id=None, user_defined_attribute_id=uda_id,
        )],
    )
    assert _ai_bound_source_columns(bound) is None
    bound.resolved_dimensions = [_field(
        source_column_id=None, calc_expression='DATE_TRUNC(\'month\', "business_date")',
    )]
    assert _ai_bound_source_columns(bound) is None


def test_hierarchy_level_uses_its_bound_uda_not_its_name():
    model_id, uda_id, date_id, table_id = uuid4(), uuid4(), uuid4(), uuid4()
    shape = SimpleNamespace(
        user_defined_attribute_rows=[{"id": str(uda_id), "table_id": str(table_id)}],
        uda_column_ref_rows=[{"attribute_id": str(uda_id), "column_id": str(date_id)}],
        columns_by_id={str(date_id): {"id": str(date_id), "model_table_id": str(table_id)}},
    )
    bound = SimpleNamespace(
        model=SimpleNamespace(id=model_id), deployed_shape=shape,
        resolved_measures=[], resolved_dimensions=[_field(
            name="Calendar.Year", is_hierarchy_level=True, source_column_id=None,
            user_defined_attribute_id=uda_id,
        )],
    )
    assert _ai_bound_source_columns(bound) == [
        {"model_id": str(model_id), "column_id": str(date_id)}
    ]
    shape.columns_by_id[str(date_id)]["model_table_id"] = str(uuid4())
    assert _ai_bound_source_columns(bound) is None
