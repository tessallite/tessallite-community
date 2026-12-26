from __future__ import annotations

from copy import deepcopy
from uuid import uuid4

import pytest

from shared.recipes.schema import (
    SemanticProgramSchemaError,
    validate_semantic_program,
)


def _program(kind: str, shape: str) -> dict:
    model_id = str(uuid4())
    fact_group_id = str(uuid4())
    measure_id = str(uuid4())
    operand_id = str(uuid4())
    conformed_id = str(uuid4())
    binding_id = str(uuid4())
    operand = {
        "id": operand_id,
        "name": "sales",
        "model_id": model_id,
        "fact_group_id": fact_group_id,
        "measure_ids": [measure_id],
        "dimension_bindings": [
            {
                "conformed_dimension_id": conformed_id,
                "binding_id": binding_id,
                "grain_rank": 0,
            }
        ],
    }
    program = {
        "kind": kind,
        "operands": [operand],
        "combine": {
            "ref": {"operand_id": operand_id, "measure_id": measure_id}
        },
        "output": {
            "shape": shape,
            "columns": [
                {
                    "name": "value",
                    "data_type": "numeric",
                    "source": {
                        "operand_id": operand_id,
                        "measure_id": measure_id,
                    },
                }
            ],
            "alignment": (
                [{"conformed_dimension_id": conformed_id, "grain_rank": 0}]
                if shape == "row_aligned"
                else []
            ),
        },
    }
    return program


@pytest.mark.parametrize(
    ("kind", "shape"),
    [
        ("composite_measure", "scalar"),
        ("composite_measure", "measure"),
        ("table_program", "row_aligned"),
    ],
)
def test_all_shared_calculation_output_shapes_are_typed(kind, shape):
    validate_semantic_program(_program(kind, shape))


@pytest.mark.parametrize(
    ("kind", "shape", "path", "detail"),
    [
        (
            "stacked_program",
            "scalar",
            "$.semantic_program.kind",
            "must be one of ['composite_measure', 'table_program']",
        ),
        (
            "composite_measure",
            "stacked",
            "$.semantic_program.output.shape",
            "must be one of ['measure', 'row_aligned', 'scalar']",
        ),
    ],
)
def test_retracted_shared_calculation_declarations_are_rejected(
    kind, shape, path, detail
):
    with pytest.raises(SemanticProgramSchemaError) as exc:
        validate_semantic_program(_program(kind, shape))

    assert exc.value.path == path
    assert exc.value.detail == detail


def test_semantic_reference_cannot_point_at_unlisted_measure():
    program = _program("composite_measure", "scalar")
    program["combine"]["ref"]["measure_id"] = str(uuid4())

    with pytest.raises(SemanticProgramSchemaError, match="measure_id"):
        validate_semantic_program(program)


def test_row_aligned_requires_explicit_conformed_grain():
    program = _program("table_program", "row_aligned")
    program["output"]["alignment"] = []

    with pytest.raises(SemanticProgramSchemaError, match="alignment"):
        validate_semantic_program(program)


def test_row_aligned_rejects_unbound_output_grain():
    program = _program("table_program", "row_aligned")
    program["output"]["alignment"][0]["conformed_dimension_id"] = str(uuid4())

    with pytest.raises(SemanticProgramSchemaError, match="explicit operand"):
        validate_semantic_program(program)


def test_duplicate_output_names_are_rejected_case_insensitively():
    program = _program("composite_measure", "measure")
    program["output"]["columns"].append(
        {"name": "VALUE", "data_type": "numeric", "source": None}
    )

    with pytest.raises(SemanticProgramSchemaError, match="must be unique"):
        validate_semantic_program(program)


def test_duplicate_operand_names_are_rejected_case_insensitively():
    program = _program("composite_measure", "measure")
    duplicate = deepcopy(program["operands"][0])
    duplicate["id"] = str(uuid4())
    duplicate["dimension_bindings"][0]["binding_id"] = str(uuid4())
    duplicate["name"] = " SALES "
    program["operands"].append(duplicate)

    with pytest.raises(SemanticProgramSchemaError, match="must be unique"):
        validate_semantic_program(program)


def test_two_operands_of_one_group_may_share_its_dimension_binding():
    """Lane 3: two measures of one FactGroup side by side reuse its binding."""
    program = _program("table_program", "row_aligned")
    second = deepcopy(program["operands"][0])
    second["id"] = str(uuid4())
    second["name"] = "second measure"
    second["measure_ids"] = [str(uuid4())]
    program["operands"].append(second)
    validate_semantic_program(program)
    # Within one operand a binding is still declared once.
    program["operands"][0]["dimension_bindings"].append(
        deepcopy(program["operands"][0]["dimension_bindings"][0])
    )
    with pytest.raises(SemanticProgramSchemaError, match="must be unique"):
        validate_semantic_program(program)


def test_a_further_calculated_column_is_allowed_only_in_a_router_built_program():
    """Bug-14002: several composites in one report; a saved declaration keeps one formula."""
    program = _program("table_program", "row_aligned")
    reference = deepcopy(program["combine"])
    program["output"]["columns"].append(
        {"name": "second", "data_type": "numeric", "source": None, "combine": reference}
    )

    with pytest.raises(SemanticProgramSchemaError, match="not allowed in a saved declaration"):
        validate_semantic_program(program)
    validate_semantic_program(program, allow_column_combines=True)

    program["output"]["columns"][-1]["combine"]["ref"]["measure_id"] = str(uuid4())
    with pytest.raises(SemanticProgramSchemaError, match="measure_id"):
        validate_semantic_program(program, allow_column_combines=True)
