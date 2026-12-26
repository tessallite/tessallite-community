"""Focused guards for Phase 3 scalar operand runtime staging/combine."""
from __future__ import annotations

import asyncio
from decimal import Decimal
from dataclasses import replace
from types import SimpleNamespace
import uuid
from unittest.mock import AsyncMock

import pytest

from shared.db.runtime_workarea import (
    WorkareaCapacityExceeded,
    WorkareaReservation,
    WorkareaUsage,
)
from src.composition.scalar_operand_runtime import (
    SCALAR_OPERAND_COLUMN,
    stage_and_combine_scalar_operands,
)
import src.composition.scalar_operand_runtime as scalar_runtime
import src.composition.row_aligned_runtime as row_runtime
from src.composition.semantic_program import (
    PreparedCombineReference,
    PreparedSemanticOperand,
    PreparedSemanticProgram,
)
from src.composition.semantic_expression import compile_numeric_expression
from src.ir.logical_query import UnsupportedComposedQueryError


_TENANT = "tenant-a"
_PROJECT_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
_REQUEST_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
_MODEL_A = uuid.UUID("33333333-3333-4333-8333-333333333333")
_MODEL_B = uuid.UUID("44444444-4444-4444-8444-444444444444")
_MODEL_C = uuid.UUID("55555555-5555-4555-8555-555555555555")


class _MappedResult:
    def __init__(self, row):
        self.row = row

    def mappings(self):
        return self

    def all(self):
        if isinstance(self.row, BaseException):
            raise self.row
        return [self.row]


class _Session:
    def __init__(self, result):
        self.result = result
        self.executed = []
        self.combines = []

    async def execute(self, statement, params=None):
        self.executed.append((str(statement), params))
        if "HAVING COUNT(*)" in str(statement):
            return SimpleNamespace(first=lambda: None)
        self.combines.append((str(statement), params))
        return self.result


class _Factory:
    def __init__(self, session):
        self.session = session

    def __call__(self):
        return self

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False


def _program(
    *,
    operator: str = "add",
    duplicate: bool = False,
    operand_count: int | None = None,
    output_name: str = "value",
    output_type: str = "numeric",
    output_shape: str = "scalar",
    output_columns=None,
):
    if operand_count is None:
        operand_count = 1 if duplicate else 2
    assert operand_count >= 1
    if duplicate:
        assert operand_count == 1
    duplicate_operand_id = str(uuid.UUID(int=999)) if duplicate else None
    model_ids = (_MODEL_A, _MODEL_B, _MODEL_C)[:operand_count]
    operands = []
    for index, model_id in enumerate(model_ids):
        operand_id = uuid.UUID(int=index + 1)
        measure_id = uuid.UUID(int=index + 11)
        logical = SimpleNamespace(
            select_expressions=[
                SimpleNamespace(alias=SCALAR_OPERAND_COLUMN),
            ]
        )
        operands.append(
            PreparedSemanticOperand(
                operand_ids=(
                    (str(operand_id), duplicate_operand_id)
                    if duplicate and index == 0
                    else (str(operand_id),)
                ),
                model_id=str(model_id),
                fact_group_id=str(uuid.UUID(int=index + 101)),
                measure_id=str(measure_id),
                measure_name=f"measure_{index}",
                aggregation="sum",
                logical_query=logical,
                bound=SimpleNamespace(model=SimpleNamespace(id=model_id)),
                decision=SimpleNamespace(),
                persona=None,
                canonical_description={},
                operand_hash=f"hash-{index}",
            )
        )
    ref_count = 2 if duplicate else len(operands)
    refs = [
        PreparedCombineReference(
            operand_id=operands[index].operand_ids[0],
            measure_id=operands[index].measure_id,
            prepared_operand_index=index,
        )
        for index in range(len(operands))
    ]
    declared_operands = [
        {
            "id": operand.operand_ids[0],
            "model_id": operand.model_id,
            "fact_group_id": operand.fact_group_id,
            "measure_ids": [operand.measure_id],
        }
        for operand in operands
    ]
    if duplicate:
        declared_operands.append({
            "id": duplicate_operand_id,
            "model_id": operands[0].model_id,
            "fact_group_id": operands[0].fact_group_id,
            "measure_ids": [operands[0].measure_id],
        })
        refs.append(
            PreparedCombineReference(
                operand_id=duplicate_operand_id,
                measure_id=operands[0].measure_id,
                prepared_operand_index=0,
            )
        )
    refs = tuple(refs[:ref_count])
    combine = (
        {
            "ref": {
                "operand_id": refs[0].operand_id,
                "measure_id": refs[0].measure_id,
            }
        }
        if len(refs) == 1
        else {
            "op": operator,
            "args": [
                {
                    "ref": {
                        "operand_id": reference.operand_id,
                        "measure_id": reference.measure_id,
                    }
                }
                for reference in refs
            ],
        }
    )
    root_operator = "ref" if len(refs) == 1 else operator
    program = {
        "kind": "composite_measure",
        "operands": declared_operands,
        "combine": combine,
        "output": {
            "shape": output_shape,
            "columns": (
                output_columns
                if output_columns is not None
                else [{"name": output_name, "data_type": output_type, "source": None}]
            ),
            "alignment": [],
        },
    }
    return PreparedSemanticProgram(
        selected=SimpleNamespace(semantic_program=program),
        operands=tuple(operands),
        combine_refs=refs,
        combine_operator=root_operator,
    )


def _evidence(prepared, value, *, step_id=None, columns=None, rows=None):
    step_id = step_id or uuid.uuid4()
    model_id = uuid.UUID(prepared.model_id)
    draft = SimpleNamespace(
        tenant_id=_TENANT,
        project_id=_PROJECT_ID,
        model_id=model_id,
        payload={
            "observation": {"step": {"step_id": str(step_id)}},
        },
    )
    return SimpleNamespace(
        bound=prepared.bound,
        decision=SimpleNamespace(step_id=str(step_id)),
        rows=tuple(rows if rows is not None else [{SCALAR_OPERAND_COLUMN: value}]),
        columns=tuple(columns if columns is not None else [SCALAR_OPERAND_COLUMN]),
        receipt_draft=draft,
    )


def _noncontiguous_measure_program():
    program = _program(operator="sum", output_shape="measure", operand_count=2)
    first, second = program.operands
    duplicate_operand_id = str(uuid.UUID(int=999))
    operands = (
        replace(
            first,
            operand_ids=(first.operand_ids[0], duplicate_operand_id),
        ),
        second,
    )
    declared_operands = program.selected.semantic_program["operands"]
    declared_operands.append({
        **declared_operands[0],
        "id": duplicate_operand_id,
        "name": "measure_0_copy",
    })
    refs = (
        program.combine_refs[0],
        program.combine_refs[1],
        PreparedCombineReference(
            operand_id=duplicate_operand_id,
            measure_id=first.measure_id,
            prepared_operand_index=0,
        ),
    )
    program.selected.semantic_program["combine"] = {
        "op": "sum",
        "args": [
            {
                "ref": {
                    "operand_id": ref.operand_id,
                    "measure_id": ref.measure_id,
                }
            }
            for ref in refs
        ],
    }
    return replace(program, operands=operands, combine_refs=refs)


def _reservation(model_id, request_id, origin_id):
    generation_id = uuid.uuid4()
    return WorkareaReservation(
        generation_id=generation_id,
        relation_name=f"operand_{generation_id.hex}",
        tenant_id=_TENANT,
        project_id=_PROJECT_ID,
        model_id=model_id,
        request_id=request_id,
        origin_step_id=origin_id,
        reserved_bytes=100,
        row_limit=10,
        byte_limit=100,
        insert_batch_rows=2,
    )


@pytest.fixture
def runtime_stubs(monkeypatch):
    state = SimpleNamespace(
        reservations=[],
        builds=[],
        retired=[],
        fail_reserve_at=None,
        fail_build_at=None,
        slow_build_at=None,
        session=None,
    )

    async def reserve(**kwargs):
        if state.fail_reserve_at is not None and len(state.reservations) >= state.fail_reserve_at:
            raise WorkareaCapacityExceeded("injected capacity refusal")
        origin_id = uuid.UUID(str(kwargs["origin_step_id"]))
        reservation = _reservation(
            uuid.UUID(str(kwargs["model_id"])),
            uuid.UUID(str(kwargs["request_id"])),
            origin_id,
        )
        state.reservations.append(reservation)
        return reservation

    async def build(reservation, _columns, rows, **_kwargs):
        index = len(state.builds)
        state.builds.append((reservation, list(rows)))
        if state.fail_build_at is not None and index >= state.fail_build_at:
            raise RuntimeError("injected build failure")
        if state.slow_build_at is not None and index >= state.slow_build_at:
            await asyncio.sleep(0.05)
        return WorkareaUsage(row_count=1, byte_count=10)

    async def retire(generation_id, **_kwargs):
        state.retired.append(generation_id)

    monkeypatch.setattr(row_runtime, "reserve_workarea_generation", reserve)
    monkeypatch.setattr(row_runtime, "build_operand_relation", build)
    monkeypatch.setattr(row_runtime, "retire_workarea_generation", retire)
    monkeypatch.setattr(row_runtime, "read_database_started_at", AsyncMock(return_value=None))
    return state


async def _run(
    program,
    evidence,
    result,
    runtime_stubs,
):
    session = _Session(_MappedResult(result))
    factory = _Factory(session)
    runtime_stubs.session = session
    output = await stage_and_combine_scalar_operands(
        program,
        evidence,
        _REQUEST_ID,
        _TENANT,
        _PROJECT_ID,
        session_factory=factory,
    )
    return output, session


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operator", "left", "right", "combined"),
    [
        ("add", Decimal("1.25"), Decimal("2.50"), Decimal("3.75")),
        ("div", Decimal("7.50"), Decimal("2.50"), Decimal("3.00")),
    ],
)
async def test_decimal_add_and_div_are_combined_by_one_runtime_select(
    operator, left, right, combined, runtime_stubs
):
    program = _program(operator=operator)
    evidence = [_evidence(program.operands[0], left), _evidence(program.operands[1], right)]
    result, session = await _run(program, evidence, {"value": combined}, runtime_stubs)

    assert result.output_value == combined
    assert result.output_column.name == "value"
    assert result.output_column.sql_type == "NUMERIC"
    assert len(result.reservations) == 2
    assert set(result.usages) == {reservation.generation_id for reservation in result.reservations}
    assert len(session.combines) == 1
    statement = session.combines[0][0]
    assert " + " in statement if operator == "add" else " / " in statement
    assert "TEMP" not in statement.upper()


def _nested_numeric_expression(operator: str, depth: int) -> dict:
    node = {
        "ref": {
            "operand_id": "base",
            "measure_id": "value",
        }
    }
    for index in range(depth):
        node = {
            "op": operator,
            "args": [
                node,
                {
                    "ref": {
                        "operand_id": f"right_{index}",
                        "measure_id": "value",
                    }
                },
            ],
        }
    return node


def _resolve_numeric_reference(operand_id: str, measure_id: str) -> str:
    return f'"{operand_id}_{measure_id}"'


@pytest.mark.parametrize("operator", ["add", "sub", "mul", "div", "min", "max"])
def test_nested_numeric_expression_sql_grows_linearly_and_emits_children_once(
    operator,
):
    sql_by_depth = {
        depth: compile_numeric_expression(
            _nested_numeric_expression(operator, depth),
            resolve_reference=_resolve_numeric_reference,
        )
        for depth in (4, 8, 16)
    }

    deepest = sql_by_depth[16]
    assert deepest.count('"base_value"') == 1
    for index in range(16):
        assert deepest.count(f'"right_{index}_value"') == 1
    assert len(deepest) < 100_000
    assert len(deepest) < len(sql_by_depth[8]) * 3


@pytest.mark.parametrize(
    ("operator", "marker"),
    [
        ("add", " + "),
        ("sub", " - "),
        ("mul", " * "),
        ("div", "NULLIF"),
        ("sum", " + "),
    ],
)
def test_numeric_expression_compiler_uses_null_propagation_and_zero_guard(
    operator, marker
):
    expression = {
        "op": operator,
        "args": [
            {"ref": {"operand_id": "left", "measure_id": "value"}},
            {"ref": {"operand_id": "right", "measure_id": "value"}},
        ],
    }
    sql = compile_numeric_expression(
        expression,
        resolve_reference=_resolve_numeric_reference,
    )

    assert marker in sql
    if operator == "div":
        assert "NULLIF((\"right_value\"), 0)" in sql
        assert "= 0" not in sql
    else:
        assert "CASE WHEN" not in sql


@pytest.mark.parametrize(
    ("operator", "function"),
    [("min", "LEAST"), ("max", "GREATEST")],
)
def test_min_max_compiler_keeps_explicit_null_semantics_without_child_duplication(
    operator, function
):
    expression = {
        "op": operator,
        "args": [
            {"ref": {"operand_id": "left", "measure_id": "value"}},
            {"ref": {"operand_id": "right", "measure_id": "value"}},
        ],
    }
    sql = compile_numeric_expression(
        expression,
        resolve_reference=_resolve_numeric_reference,
    )

    assert "v.c0 IS NULL OR v.c1 IS NULL" in sql
    assert f"{function}(v.c0, v.c1)" in sql
    assert sql.count('"left_value"') == 1
    assert sql.count('"right_value"') == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operator", "left", "right", "combined", "needle"),
    [
        ("add", None, Decimal("2"), None, " + "),
        ("add", Decimal("2"), None, None, " + "),
        ("sub", Decimal("2"), None, None, " - "),
        ("mul", Decimal("2"), None, None, " * "),
        ("div", Decimal("2"), None, None, "NULLIF"),
        ("div", Decimal("2"), 0, None, "NULLIF"),
        ("add", 0, 7, 7, " + "),
    ],
)
async def test_null_zero_denominator_and_integer_zero_are_preserved(
    operator, left, right, combined, needle, runtime_stubs
):
    program = _program(operator=operator)
    evidence = [_evidence(program.operands[0], left), _evidence(program.operands[1], right)]
    result, session = await _run(program, evidence, {"value": combined}, runtime_stubs)

    assert result.output_value == combined
    assert needle in session.combines[0][0]


@pytest.mark.asyncio
async def test_duplicate_prepared_operand_is_staged_once(runtime_stubs):
    program = _program(duplicate=True)
    evidence = [_evidence(program.operands[0], Decimal("4"))]
    result, session = await _run(program, evidence, {"value": Decimal("8")}, runtime_stubs)

    assert len(result.reservations) == 1
    assert len(runtime_stubs.builds) == 1
    statement = session.combines[0][0]
    assert statement.count('"workarea"."operand_') == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("operand_ids", [("00000000-0000-0000-0000-000000000001",), ("00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000001")])
async def test_duplicate_scalar_requires_unique_prepared_ids_covering_declaration(
    operand_ids, runtime_stubs
):
    program = _program(duplicate=True)
    program = replace(
        program,
        operands=(replace(program.operands[0], operand_ids=operand_ids),),
    )
    evidence = [_evidence(program.operands[0], Decimal("4"))]

    with pytest.raises(UnsupportedComposedQueryError, match="operand IDs"):
        await stage_and_combine_scalar_operands(
            program,
            evidence,
            _REQUEST_ID,
            _TENANT,
            _PROJECT_ID,
            session_factory=_Factory(_Session(_MappedResult({"value": Decimal("8")}))),
        )

    assert not runtime_stubs.reservations


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutator",
    [
        lambda evidence: setattr(evidence[0], "rows", ()),
        lambda evidence: setattr(evidence[0], "rows", ({SCALAR_OPERAND_COLUMN: 1}, {SCALAR_OPERAND_COLUMN: 2})),
        lambda evidence: setattr(evidence[0], "columns", ("wrong",)),
        lambda evidence: setattr(evidence[0], "rows", ({SCALAR_OPERAND_COLUMN: 1, "extra": 2},)),
        lambda evidence: setattr(evidence[0], "rows", ({SCALAR_OPERAND_COLUMN: float("inf")},)),
        lambda evidence: setattr(evidence[0], "rows", ({SCALAR_OPERAND_COLUMN: Decimal("NaN")},)),
    ],
)
async def test_scalar_evidence_validation_refuses_bad_shape_or_value(mutator, runtime_stubs):
    program = _program()
    evidence = [_evidence(program.operands[0], Decimal("1")), _evidence(program.operands[1], Decimal("2"))]
    mutator(evidence)
    session = _Session(_MappedResult({"value": Decimal("3")}))
    with pytest.raises(UnsupportedComposedQueryError):
        await stage_and_combine_scalar_operands(
            program,
            evidence,
            _REQUEST_ID,
            _TENANT,
            _PROJECT_ID,
            session_factory=_Factory(session),
        )
    assert not runtime_stubs.reservations
    assert not runtime_stubs.retired
    assert not session.executed


@pytest.mark.asyncio
async def test_malformed_output_declaration_is_refused_before_reservation(runtime_stubs):
    program = _program(output_columns=[{"name": "a", "data_type": "numeric"}, {"name": "b", "data_type": "numeric"}])
    evidence = [_evidence(program.operands[0], 1), _evidence(program.operands[1], 2)]
    with pytest.raises(UnsupportedComposedQueryError, match="exactly one column"):
        await stage_and_combine_scalar_operands(
            program,
            evidence,
            _REQUEST_ID,
            _TENANT,
            _PROJECT_ID,
            session_factory=_Factory(_Session(_MappedResult({"value": 3}))),
        )
    assert not runtime_stubs.reservations


@pytest.mark.asyncio
async def test_second_build_failure_retires_every_created_generation(runtime_stubs):
    runtime_stubs.fail_build_at = 1
    program = _program()
    evidence = [_evidence(program.operands[0], 1), _evidence(program.operands[1], 2)]
    with pytest.raises(RuntimeError, match="injected build failure"):
        await stage_and_combine_scalar_operands(
            program,
            evidence,
            _REQUEST_ID,
            _TENANT,
            _PROJECT_ID,
            session_factory=_Factory(_Session(_MappedResult({"value": 3}))),
        )
    assert {str(item) for item in runtime_stubs.retired} == {
        str(item.generation_id) for item in runtime_stubs.reservations
    }


@pytest.mark.asyncio
async def test_second_capacity_failure_retires_first_generation(runtime_stubs):
    runtime_stubs.fail_reserve_at = 1
    program = _program()
    evidence = [_evidence(program.operands[0], 1), _evidence(program.operands[1], 2)]
    with pytest.raises(WorkareaCapacityExceeded, match="injected capacity refusal"):
        await stage_and_combine_scalar_operands(
            program,
            evidence,
            _REQUEST_ID,
            _TENANT,
            _PROJECT_ID,
            session_factory=_Factory(_Session(_MappedResult({"value": 3}))),
        )
    assert [str(item) for item in runtime_stubs.retired] == [
        str(runtime_stubs.reservations[0].generation_id)
    ]


@pytest.mark.asyncio
async def test_combine_failure_retires_all_generations_and_does_not_publish(runtime_stubs):
    program = _program()
    evidence = [_evidence(program.operands[0], 1), _evidence(program.operands[1], 2)]
    session = _Session(_MappedResult(RuntimeError("injected combine failure")))
    with pytest.raises(RuntimeError, match="injected combine failure"):
        await stage_and_combine_scalar_operands(
            program,
            evidence,
            _REQUEST_ID,
            _TENANT,
            _PROJECT_ID,
            session_factory=_Factory(session),
        )
    assert {str(item) for item in runtime_stubs.retired} == {
        str(item.generation_id) for item in runtime_stubs.reservations
    }
    assert len(session.combines) == 1


@pytest.mark.asyncio
async def test_whole_operation_timeout_retires_staged_building_generations(runtime_stubs):
    runtime_stubs.slow_build_at = 0
    program = _program()
    evidence = [_evidence(program.operands[0], 1), _evidence(program.operands[1], 2)]
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            stage_and_combine_scalar_operands(
                program,
                evidence,
                _REQUEST_ID,
                _TENANT,
                _PROJECT_ID,
                session_factory=_Factory(_Session(_MappedResult({"value": 3}))),
            ),
            timeout=0.001,
        )
    assert [str(item) for item in runtime_stubs.retired] == [
        str(runtime_stubs.reservations[0].generation_id)
    ]


@pytest.mark.asyncio
async def test_success_returns_staged_state_without_receipt_or_finalize_call(
    runtime_stubs, monkeypatch
):
    finalize = AsyncMock()
    stage_receipt = AsyncMock()
    monkeypatch.setattr(
        "shared.db.runtime_workarea.finalize_workarea_generations", finalize
    )
    monkeypatch.setattr("shared.db.runtime.stage_execution_receipt", stage_receipt)
    program = _program()
    evidence = [_evidence(program.operands[0], 1), _evidence(program.operands[1], 2)]

    result, _session = await _run(program, evidence, {"value": 3}, runtime_stubs)

    assert result.reservations
    assert result.usages
    assert result.evidence == tuple(evidence)
    finalize.assert_not_awaited()
    stage_receipt.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_result_carries_measured_staging_and_combine_elapsed(
    runtime_stubs, monkeypatch
):
    ticks = iter((0, 2, 5, 9))
    monkeypatch.setattr(
        row_runtime,
        "time",
        SimpleNamespace(monotonic=lambda: next(ticks)),
    )
    program = _program()
    evidence = [_evidence(program.operands[0], 1), _evidence(program.operands[1], 2)]

    result, _session = await _run(program, evidence, {"value": 3}, runtime_stubs)

    assert result.staging_elapsed_ms == 2000
    assert result.combine_elapsed_ms == 4000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operator", "left", "right", "combined", "needle"),
    [
        ("add", Decimal("1.25"), Decimal("2.50"), Decimal("3.75"), " + "),
        ("sub", Decimal("5.00"), Decimal("2.50"), Decimal("2.50"), " - "),
        ("mul", Decimal("1.25"), Decimal("2.50"), Decimal("3.1250"), " * "),
        ("div", Decimal("7.50"), Decimal("2.50"), Decimal("3.00"), " / "),
        ("min", Decimal("1.25"), Decimal("2.50"), Decimal("1.25"), "LEAST"),
        ("max", Decimal("1.25"), Decimal("2.50"), Decimal("2.50"), "GREATEST"),
        ("sum", Decimal("1.25"), Decimal("2.50"), Decimal("3.75"), " + "),
    ],
)
async def test_measure_shape_uses_one_exact_numeric_combine_statement(
    operator, left, right, combined, needle, runtime_stubs
):
    program = _program(operator=operator, output_shape="measure")
    evidence = [_evidence(program.operands[0], left), _evidence(program.operands[1], right)]

    result, session = await _run(program, evidence, {"value": combined}, runtime_stubs)

    assert result.output_value == combined
    assert result.output_column == scalar_runtime.WorkareaColumn("value", "NUMERIC")
    assert result.staging_elapsed_ms >= 0
    assert result.combine_elapsed_ms >= 0
    assert len(session.combines) == 1
    statement = session.combines[0][0]
    assert needle in statement
    assert "CREATE TEMP" not in statement.upper()


@pytest.mark.asyncio
async def test_measure_shape_supports_three_operand_sum_and_distinct_relation_joins(
    runtime_stubs,
):
    program = _program(operator="sum", output_shape="measure", operand_count=3)
    evidence = [
        _evidence(program.operands[0], Decimal("1.25")),
        _evidence(program.operands[1], Decimal("2.50")),
        _evidence(program.operands[2], Decimal("3.75")),
    ]

    result, session = await _run(program, evidence, {"value": Decimal("7.50")}, runtime_stubs)

    assert result.output_value == Decimal("7.50")
    assert len(result.reservations) == 3
    statement = session.combines[0][0]
    assert statement.count('"workarea"."operand_') == 3
    assert statement.count("LEFT JOIN") == 3


@pytest.mark.asyncio
async def test_measure_shape_noncontiguous_duplicate_ids_stage_two_physical_operands(
    runtime_stubs,
):
    program = _noncontiguous_measure_program()
    evidence = [
        _evidence(program.operands[0], Decimal("1.25")),
        _evidence(program.operands[1], Decimal("2.50")),
    ]

    result, session = await _run(
        program,
        evidence,
        {"value": Decimal("5.00")},
        runtime_stubs,
    )

    assert result.output_value == Decimal("5.00")
    assert len(result.reservations) == len(result.usages) == 2
    assert len(runtime_stubs.builds) == 2
    statement = session.combines[0][0]
    assert statement.count('"workarea"."operand_') == 2


@pytest.mark.asyncio
async def test_measure_shape_rejects_same_cardinality_wrong_operand_id(runtime_stubs):
    program = _noncontiguous_measure_program()
    program.selected.semantic_program["operands"][2]["id"] = str(uuid.UUID(int=1000))
    evidence = [
        _evidence(program.operands[0], Decimal("1.25")),
        _evidence(program.operands[1], Decimal("2.50")),
    ]

    with pytest.raises(UnsupportedComposedQueryError, match="operand IDs"):
        await stage_and_combine_scalar_operands(
            program,
            evidence,
            _REQUEST_ID,
            _TENANT,
            _PROJECT_ID,
            session_factory=_Factory(
                _Session(_MappedResult({"value": Decimal("5.00")}))
            ),
        )

    assert not runtime_stubs.reservations


@pytest.mark.asyncio
async def test_measure_shape_direct_reference_preserves_integer_zero_and_uses_one_relation(
    runtime_stubs,
):
    program = _program(output_shape="measure", operand_count=1, output_type="bigint")
    evidence = [_evidence(program.operands[0], 0)]

    result, session = await _run(program, evidence, {"value": 0}, runtime_stubs)

    assert result.output_value == 0
    assert result.output_column.sql_type == "BIGINT"
    assert len(result.reservations) == 1
    assert session.combines[0][0].count('"workarea"."operand_') == 1


@pytest.mark.asyncio
async def test_measure_shape_min_max_and_sum_propagate_null_arguments(
    runtime_stubs,
):
    for operator in ("min", "max", "sum"):
        program = _program(operator=operator, output_shape="measure")
        evidence = [
            _evidence(program.operands[0], None),
            _evidence(program.operands[1], Decimal("2.50")),
        ]
        result, session = await _run(program, evidence, {"value": None}, runtime_stubs)

        assert result.output_value is None
        if operator in {"min", "max"}:
            assert "IS NULL" in session.combines[0][0]
        else:
            assert " + " in session.combines[0][0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("combine", "reason"),
    [
        ({"const": "not a number"}, "constants must be finite numbers"),
        ({"const": "1e-16384"}, "exceeds the supported decimal range"),
        ({"op": "round", "args": [{"const": 1}, {"const": 1.5}]}, "precision must be an integer"),
        ({"op": "round", "args": [{"const": 1}, {"const": "2.00000000000000001"}]}, "precision must be an integer"),
        ({"op": "if", "args": [{"const": 1}, {"const": 2}, {"const": 3}]}, "conditions require a comparison"),
    ],
)
async def test_measure_shape_refuses_unsupported_expression_before_reservation(runtime_stubs, combine, reason):
    program = _program(output_shape="measure")
    program.selected.semantic_program["combine"] = combine
    evidence = [_evidence(program.operands[0], 1), _evidence(program.operands[1], 2)]

    with pytest.raises(UnsupportedComposedQueryError, match=reason):
        await stage_and_combine_scalar_operands(
            program,
            evidence,
            _REQUEST_ID,
            _TENANT,
            _PROJECT_ID,
            session_factory=_Factory(_Session(_MappedResult({"value": 1}))),
        )

    assert runtime_stubs.reservations == []
