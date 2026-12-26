"""Lane 4: the composite measure create body."""
import uuid

import pytest
from pydantic import ValidationError

from shared.tests.scoped_records import scoped_scalar
from shared.schemas.domains.dimensions_measures import MeasureCreate

pytestmark = pytest.mark.unit

_OPERAND = {"id": str(uuid.uuid4()), "model_id": str(uuid.uuid4()), "measure_id": str(uuid.uuid4())}
_PROGRAM = {
    "operands": [_OPERAND],
    "combine": {"ref": {"operand_id": _OPERAND["id"], "measure_id": _OPERAND["measure_id"]}},
}


def test_composite_measure_takes_its_program_only():
    """Bug-14191. A standalone reference is an executable composite expression."""
    body = MeasureCreate(name="variance", measure_type="composite", composite_program=_PROGRAM)
    assert body.composite_program == _PROGRAM
    with pytest.raises(ValidationError, match="require composite_program"):
        MeasureCreate(name="variance", measure_type="composite")
    with pytest.raises(ValidationError, match="take only composite_program"):
        MeasureCreate(name="variance", measure_type="composite", composite_program=_PROGRAM,
                      source_table_id=uuid.uuid4(), source_column_name="amount")


@pytest.mark.parametrize("field,value", [
    ("calc_agg_mode", ""),
    ("calc_agg_mode", "expression_as_written"),
    ("expression", ""),
    ("source_column_name", ""),
])
def test_composite_measure_refuses_any_present_value_of_another_kind(field, value):
    """An empty string is a declaration too: it is refused at validation, not
    left to the database constraint. Bug-17330."""
    with pytest.raises(ValidationError):
        MeasureCreate(name="variance", measure_type="composite", composite_program=_PROGRAM,
                      **{field: value})
    assert MeasureCreate(name="variance", measure_type="composite", composite_program=_PROGRAM,
                         **{field: None}).composite_program == _PROGRAM


def test_composite_program_is_refused_on_other_measure_types():
    with pytest.raises(ValidationError, match="only valid when measure_type='composite'"):
        MeasureCreate(name="amount", composite_program=_PROGRAM)


@pytest.mark.asyncio
async def test_a_composite_can_use_only_foreign_model_operands(monkeypatch):
    import types
    import uuid
    from unittest.mock import AsyncMock

    from src.api import _composite_measures as cm

    project, home, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    db = types.SimpleNamespace(get=AsyncMock(return_value=types.SimpleNamespace(project_id=project)))
    db.scalar = scoped_scalar(db)
    async def measure(db, model, *, ref_id, **kwargs):
        return types.SimpleNamespace(id=ref_id, measure_type="standard")

    monkeypatch.setattr(cm, "ensure_ref_in_model", measure)
    monkeypatch.setattr(cm, "_operand_fact_group", AsyncMock(return_value=str(uuid.uuid4())))

    def program(*models):
        ops = [{"id": str(uuid.uuid4()), "model_id": str(m), "measure_id": str(uuid.uuid4())} for m in models]
        return {"operands": ops, "combine": {"op": "sub", "args": [
            {"ref": {"operand_id": ops[0]["id"], "measure_id": ops[0]["measure_id"]}},
            {"ref": {"operand_id": ops[-1]["id"], "measure_id": ops[-1]["measure_id"]}}]}}

    foreign = await cm.build_composite_program(
        db, project_id=project, measure_name="margin",
        composite_program=program(other, other))
    assert {op["model_id"] for op in foreign["operands"]} == {str(other)}
    built = await cm.build_composite_program(
        db, project_id=project, measure_name="margin",
        composite_program=program(home, other))
    assert {op["model_id"] for op in built["operands"]} == {str(home), str(other)}


@pytest.mark.parametrize("source", [
    {"source_table_id": uuid.uuid4(), "source_column_name": "amount"},
    {"user_defined_attribute_id": uuid.uuid4()},
    {"measure_type": "calculated", "expression": "revenue", "calc_agg_mode": "expression_as_written"},
])
def test_cross_model_create_refuses_a_second_source(source):
    with pytest.raises(ValidationError, match="cannot also have a local source"):
        MeasureCreate(
            name="revenue",
            cross_model_source_model_id=uuid.uuid4(),
            cross_model_source_measure_id=uuid.uuid4(),
            **source,
        )
