"""Focused D2a guards for exact-grain row-aligned staging and composition."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from contextlib import nullcontext
from decimal import Decimal
from dataclasses import replace
from types import SimpleNamespace
import uuid

import pytest

from shared.config.settings import get_settings
from shared.db.runtime_workarea import (
    WorkareaCapacityExceeded,
    WorkareaReservation,
    WorkareaUsage,
)
from shared.postgres_collation import PostgresCollation
from src.composition.row_aligned_runtime import (
    ROW_ALIGNED_VALUE_COLUMN,
    stage_and_combine_row_aligned_operands,
)
from src.composition.row_aligned_contract import validate_program
import src.composition.row_aligned_runtime as row_runtime
from src.composition.semantic_program import (
    PreparedCombineReference,
    PreparedSemanticAlignment,
    PreparedSemanticOperand,
    PreparedSemanticProgram,
)
from src.ir.logical_query import ResultTooLargeError, UnsupportedComposedQueryError


_TENANT = "tenant-a"
_PROJECT = uuid.UUID("11111111-1111-4111-8111-111111111111")
_REQUEST = uuid.UUID("22222222-2222-4222-8222-222222222222")
_MODEL_IDS = (
    uuid.UUID("33333333-3333-4333-8333-333333333333"),
    uuid.UUID("44444444-4444-4444-8444-444444444444"),
)
_CONFORMED_IDS = (
    uuid.UUID("55555555-5555-4555-8555-555555555555"),
    uuid.UUID("66666666-6666-4666-8666-666666666666"),
)


_DB_STARTED_AT = datetime(2026, 9, 25, tzinfo=timezone.utc)


class _Result:
    def __init__(self, rows=(), *, duplicate=None, error=None):
        self.rows = rows
        self.duplicate = duplicate
        self.error = error

    def first(self):
        if self.error is not None:
            raise self.error
        return self.duplicate

    def mappings(self):
        return self

    def all(self):
        if self.error is not None:
            raise self.error
        return self.rows


class _Session:
    def __init__(self, rows=(), *, duplicate=None, combine_error=None):
        self.rows = rows
        self.duplicate = duplicate
        self.combine_error = combine_error
        self.executed: list[tuple[str, object]] = []

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.executed.append((sql, params))
        if "pg_postmaster_start_time" in sql:
            return SimpleNamespace(scalar_one=lambda: _DB_STARTED_AT)
        if "GROUP BY" in sql:
            return _Result(duplicate=self.duplicate)
        if self.combine_error is not None:
            return _Result(error=self.combine_error)
        return _Result(self.rows)


class _Factory:
    def __init__(self, session):
        self.session = session

    def __call__(self):
        return self

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False


def _alignment(
    index: int,
    *,
    key_type: str,
    conformed: bool = True,
    compatibility: str | None = None,
):
    return PreparedSemanticAlignment(
        conformed_dimension_id=str(_CONFORMED_IDS[index]),
        grain_rank=0,
        binding_id=str(uuid.UUID(int=100 + index)),
        dimension_id=str(uuid.UUID(int=200 + index)),
        key_column_id=str(uuid.UUID(int=300 + index)),
        key_column_name=f"key_{index}",
        key_data_type=key_type,
        key_table_id=str(uuid.UUID(int=400 + index)),
        compatibility=(
            compatibility
            if compatibility is not None
            else "exact" if conformed else "non_conformed"
        ),
        model_id=None,
        fact_group_id=None,
        dimension_name=f"key_{index}",
        semantic_key=f"key_{index}",
        is_conformed=conformed,
    )


def _program(
    *,
    operator: str = "add",
    key_types: tuple[str, str] = ("INTEGER", "TEXT"),
    output_name: str = "value",
    non_conformed_index: int | None = None,
    duplicate_declared_id: bool = False,
    first_compatibility: str = "exact",
):
    operand_ids = (uuid.UUID(int=1), uuid.UUID(int=2))
    measure_ids = (uuid.UUID(int=11), uuid.UUID(int=12))
    alignments = tuple(_alignment(index, key_type=key_types[index]) for index in range(2))
    operands = []
    declared = []
    for index in range(2):
        operand_alignment = tuple(
            _alignment(
                key_index,
                key_type=key_types[key_index],
                conformed=not (
                    non_conformed_index == index and key_index == 1
                ),
                compatibility=(
                    first_compatibility
                    if index == 0 and key_index == 0
                    else None
                ),
            )
            for key_index in range(2)
        )
        logical = SimpleNamespace(
            select_expressions=[
                SimpleNamespace(alias=None),
                SimpleNamespace(alias=None),
                SimpleNamespace(alias=ROW_ALIGNED_VALUE_COLUMN),
            ]
        )
        model_id = _MODEL_IDS[index]
        operand = PreparedSemanticOperand(
            operand_ids=(str(operand_ids[index]),),
            model_id=str(model_id),
            fact_group_id=str(uuid.UUID(int=101 + index)),
            measure_id=str(measure_ids[index]),
            measure_name=f"measure_{index}",
            aggregation="sum",
            logical_query=logical,
            bound=SimpleNamespace(model=SimpleNamespace(id=model_id)),
            decision=SimpleNamespace(),
            persona=None,
            canonical_description={},
            operand_hash=f"hash-{index}",
            alignment=operand_alignment,
            non_conformed=non_conformed_index == index,
        )
        operands.append(operand)
        declared.append(
            {
                "id": str(operand_ids[index]),
                "model_id": str(model_id),
                "fact_group_id": operand.fact_group_id,
                "measure_ids": [operand.measure_id],
            }
        )
    if duplicate_declared_id:
        declared[1] = {**declared[1], "id": declared[0]["id"]}
    refs = tuple(
        PreparedCombineReference(
            operand_id=str(operand_ids[index]),
            measure_id=str(measure_ids[index]),
            prepared_operand_index=index,
        )
        for index in range(2)
    )
    combine = {
        "op": operator,
        "args": [
            {"ref": {"operand_id": ref.operand_id, "measure_id": ref.measure_id}}
            for ref in refs
        ],
    }
    declaration = {
        "kind": "table_program",
        "operands": declared,
        "combine": combine,
        "output": {
            "shape": "row_aligned",
            "columns": [{"name": output_name, "data_type": "numeric", "source": None}],
            "alignment": [
                {
                    "conformed_dimension_id": str(item.conformed_dimension_id),
                    "grain_rank": item.grain_rank,
                }
                for item in alignments
            ],
        },
    }
    return PreparedSemanticProgram(
        selected=SimpleNamespace(semantic_program=declaration),
        operands=tuple(operands),
        combine_refs=refs,
        combine_operator=operator,
        output_alignment=alignments,
        key_comparisons=tuple(
            PostgresCollation(("pg_catalog", "C"), ("c", "C", None, True, None, "UTF8"))
            if key_type == "TEXT" else None
            for key_type in key_types
        ),
    )


def _zero_key_program(shape):
    base = _program()
    declaration = {
        **base.selected.semantic_program,
        "output": {
            "shape": shape,
            "columns": [{"name": "value", "data_type": "numeric", "source": None}],
        },
    }
    return replace(
        base,
        selected=SimpleNamespace(semantic_program=declaration),
        output_alignment=(),
        key_comparisons=(),
        operands=tuple(replace(
            operand,
            alignment=(),
            logical_query=SimpleNamespace(select_expressions=[SimpleNamespace(alias=ROW_ALIGNED_VALUE_COLUMN)]),
        ) for operand in base.operands),
    )


@pytest.mark.parametrize("shape", ["scalar", "measure"])
def test_total_declarations_use_the_same_zero_key_workarea_contract(shape):
    """Bug-11082: retain the declaration instead of inventing alignment metadata."""
    from src.composition.row_aligned_contract import validate_program
    from shared.db.runtime_workarea import WorkareaColumn

    program = _zero_key_program(shape)
    before = dict(program.selected.semantic_program)
    validated = validate_program(program)

    assert validated.output_key_columns == validated.output_keys == ()
    assert validated.output_columns == (WorkareaColumn("value", "NUMERIC"),)
    assert validated.output_source_indices == {"value": None}
    assert len(validated.reference_indices) == 2
    assert program.selected.semantic_program == before
    assert program.selected.semantic_program["output"]["shape"] == shape


@pytest.mark.asyncio
@pytest.mark.parametrize("physical_count", [0, 2])
async def test_total_working_table_requires_exactly_one_physical_row(physical_count):
    """Bug-11082: NULL is a valid value; an absent/multiple total row is not."""
    statements = []

    async def execute(statement):
        statements.append(str(statement))
        return SimpleNamespace(first=lambda: (physical_count,))

    with pytest.raises(UnsupportedComposedQueryError, match="exactly one row"):
        await row_runtime._assert_no_duplicate_keys(
            SimpleNamespace(execute=execute),
            SimpleNamespace(relation_name=f"operand_{uuid.UUID(int=11082).hex}"),
            (),
            requires_one_row=True,
        )
    assert len(statements) == 1
    assert "HAVING COUNT(*) <> 1" in statements[0]


def _evidence(prepared, rows, *, step_id=None, query_fingerprint=None):
    step_id = step_id or uuid.uuid4()
    bound = prepared.bound
    if query_fingerprint is not None:
        bound = SimpleNamespace(
            model=getattr(bound, "model", None),
            logical_query=SimpleNamespace(query_fingerprint=query_fingerprint),
        )
    return SimpleNamespace(
        bound=bound,
        decision=SimpleNamespace(step_id=str(step_id)),
        rows=tuple(rows),
        columns=(
            "key_0",
            "key_1",
            ROW_ALIGNED_VALUE_COLUMN,
        ),
        receipt_draft=SimpleNamespace(
            tenant_id=_TENANT,
            project_id=_PROJECT,
            model_id=uuid.UUID(prepared.model_id),
            payload={"observation": {"step": {"step_id": str(step_id)}}},
        ),
    )


def _rows(first_key=1, second_key="north", value=Decimal("1.25")):
    return [
        {
            "key_0": first_key,
            "key_1": second_key,
            ROW_ALIGNED_VALUE_COLUMN: value,
        }
    ]


def test_validator_accepts_prepared_alignment_as_declared_ordered_subset():
    base = _program()
    operands = tuple(
        replace(
            operand,
            alignment=(operand.alignment[0],),
            logical_query=SimpleNamespace(
                select_expressions=[
                    SimpleNamespace(alias=None),
                    SimpleNamespace(alias=ROW_ALIGNED_VALUE_COLUMN),
                ]
            ),
        )
        for operand in base.operands
    )
    program = replace(
        base,
        operands=operands,
        output_alignment=(base.output_alignment[0],),
        key_comparisons=base.key_comparisons[:1],
    )

    validated = validate_program(program)

    assert [item.semantic_key for item in validated.output_keys] == ["key_0"]


def _multi_output_program():
    program = _program()
    first, second = program.operands
    program.selected.semantic_program["output"]["columns"] = [
        {
            "name": "actual_sales",
            "data_type": "numeric",
            "source": {
                "operand_id": first.operand_ids[0],
                "measure_id": first.measure_id,
            },
        },
        {
            "name": "budget",
            "data_type": "numeric",
            "source": {
                "operand_id": second.operand_ids[0],
                "measure_id": second.measure_id,
            },
        },
        {"name": "variance", "data_type": "numeric", "source": None},
    ]
    return program


@pytest.fixture
def runtime_stubs(monkeypatch):
    state = SimpleNamespace(
        reservations=[],
        reserved_keys=[],
        builds=[],
        retired=[],
        fail_build_at=None,
        lookup_hits={},
        lookups=[],
    )

    async def lookup(**kwargs):
        state.lookups.append(kwargs)
        model_id = str(kwargs.get("model_id"))
        return state.lookup_hits.get(model_id) or state.lookup_hits.get("*")

    async def reserve(**kwargs):
        state.reserved_keys.append(kwargs["semantic_fingerprint"])
        generation_id = uuid.uuid4()
        reservation = WorkareaReservation(
            generation_id=generation_id,
            relation_name=f"operand_{generation_id.hex}",
            tenant_id=kwargs["tenant_id"],
            project_id=uuid.UUID(str(kwargs["project_id"])),
            model_id=uuid.UUID(str(kwargs["model_id"])),
            request_id=uuid.UUID(str(kwargs["request_id"])),
            origin_step_id=uuid.UUID(str(kwargs["origin_step_id"])),
            reserved_bytes=100,
            row_limit=10,
            byte_limit=100,
            insert_batch_rows=2,
        )
        state.reservations.append(reservation)
        return reservation

    async def build(reservation, columns, rows, **_kwargs):
        index = len(state.builds)
        state.builds.append((reservation, tuple(columns), tuple(rows)))
        if state.fail_build_at is not None and index >= state.fail_build_at:
            raise RuntimeError("injected build failure")
        return WorkareaUsage(row_count=len(state.builds[-1][2]), byte_count=10)

    async def retire(generation_id, **_kwargs):
        state.retired.append(generation_id)

    async def selectable(*_args, **_kwargs):
        return None

    monkeypatch.setattr(row_runtime, "reserve_workarea_generation", reserve)
    monkeypatch.setattr(row_runtime, "build_operand_relation", build)
    monkeypatch.setattr(row_runtime, "retire_workarea_generation", retire)
    monkeypatch.setattr(row_runtime, "lookup_reusable_workarea_generation", lookup)
    monkeypatch.setattr(row_runtime, "_assert_workarea_selectable", selectable)
    return state


async def _run(program, evidence, rows, runtime_stubs, **session_kwargs):
    session = _Session(rows, **session_kwargs)
    result = await stage_and_combine_row_aligned_operands(
        program,
        evidence,
        _REQUEST,
        _TENANT,
        _PROJECT,
        session_factory=_Factory(session),
    )
    return result, session


@pytest.mark.asyncio
async def test_overlapping_and_disjoint_keys_use_union_spine_and_null_safe_joins(runtime_stubs):
    program = _program()
    evidence = [
        _evidence(program.operands[0], _rows(1, "north", Decimal("1.25")) + _rows(2, "south", 2)),
        _evidence(program.operands[1], _rows(2, "south", Decimal("3.50")) + _rows(3, "west", 4)),
    ]
    result, session = await _run(
        program,
        evidence,
        [
            {"key_0": 1, "key_1": "north", "value": Decimal("1.25")},
            {"key_0": 2, "key_1": "south", "value": Decimal("5.50")},
            {"key_0": 3, "key_1": "west", "value": Decimal("4")},
        ],
        runtime_stubs,
    )

    assert result.columns == ("key_0", "key_1", "value")
    assert result.rows[1]["value"] == Decimal("5.50")
    statement = session.executed[-1][0]
    assert statement.startswith("WITH alignment_spine AS")
    assert statement.count(" UNION ") == 1
    assert statement.count("LEFT JOIN") == 2
    # Bug-10467: NULL-matching keys join through hashable array equality.
    assert statement.count("IS NOT DISTINCT FROM") == 0
    assert statement.count("ARRAY[alignment_spine.") == 4
    assert "CREATE TEMP" not in statement.upper()
    assert len([item for item in session.executed if item[0].startswith("WITH")]) == 1


@pytest.mark.asyncio
async def test_row_runtime_projects_ordered_source_and_calculated_outputs(runtime_stubs):
    program = _multi_output_program()
    evidence = [
        _evidence(program.operands[0], _rows(value=Decimal("12.00"))),
        _evidence(program.operands[1], _rows(value=Decimal("5.00"))),
    ]
    session = _Session([
        {
            "key_0": 1,
            "key_1": "north",
            "actual_sales": Decimal("12.00"),
            "budget": Decimal("5.00"),
            "variance": Decimal("7.00"),
            "__tessallite_total_rows": 1,
        }
    ])

    result = await stage_and_combine_row_aligned_operands(
        program,
        evidence,
        _REQUEST,
        _TENANT,
        _PROJECT,
        session_factory=_Factory(session),
        parent_limit=1,
        parent_order_by=(("KEY_0", "asc"), ("ACTUAL_SALES", "desc")),
    )

    assert result.columns == (
        "key_0",
        "key_1",
        "actual_sales",
        "budget",
        "variance",
    )
    assert result.rows == (
        {
            "key_0": 1,
            "key_1": "north",
            "actual_sales": Decimal("12.00"),
            "budget": Decimal("5.00"),
            "variance": Decimal("7.00"),
        },
    )
    # The receipt records these descriptors as the engine validated them.
    first, second = program.operands
    assert result.output_descriptors == tuple(
        {"name": name, "data_type": "NUMERIC", "source": source}
        for name, source in (
            ("actual_sales", {"operand_id": str(uuid.UUID(first.operand_ids[0])),
                              "measure_id": str(uuid.UUID(first.measure_id))}),
            ("budget", {"operand_id": str(uuid.UUID(second.operand_ids[0])),
                        "measure_id": str(uuid.UUID(second.measure_id))}),
            ("variance", None),
        )
    )
    statement = session.executed[-1][0]
    assert 'ORDER BY "key_0" ASC, "actual_sales" DESC' in statement
    assert '"KEY_0"' not in statement
    assert '"ACTUAL_SALES"' not in statement


@pytest.mark.asyncio
async def test_rollup_operand_is_accepted_and_returns_exact_known_values(runtime_stubs):
    program = _program(first_compatibility="rollup")
    evidence = [
        _evidence(
            program.operands[0],
            _rows(1, "north", Decimal("12.00"))
            + _rows(2, "south", Decimal("100.00")),
        ),
        _evidence(
            program.operands[1],
            _rows(1, "north", Decimal("3.00"))
            + _rows(2, "south", Decimal("7.00"))
            + _rows(3, "west", Decimal("9.00")),
        ),
    ]

    result, session = await _run(
        program,
        evidence,
        [
            {"key_0": 1, "key_1": "north", "value": Decimal("15.00")},
            {"key_0": 2, "key_1": "south", "value": Decimal("107.00")},
            {"key_0": 3, "key_1": "west", "value": None},
        ],
        runtime_stubs,
    )

    assert result.rows == (
        {"key_0": 1, "key_1": "north", "value": Decimal("15.00")},
        {"key_0": 2, "key_1": "south", "value": Decimal("107.00")},
        {"key_0": 3, "key_1": "west", "value": None},
    )
    assert "GROUP BY" in session.executed[0][0]
    assert "GROUP BY" in session.executed[1][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("compatibility", ["unsupported"])
async def test_unsupported_conformed_compatibility_refuses_before_staging(
    compatibility, runtime_stubs
):
    program = _program(first_compatibility=compatibility)
    evidence = [
        _evidence(program.operands[0], _rows(value=1)),
        _evidence(program.operands[1], _rows(value=2)),
    ]

    with pytest.raises(UnsupportedComposedQueryError, match="alignment metadata"):
        await stage_and_combine_row_aligned_operands(
            program,
            evidence,
            _REQUEST,
            _TENANT,
            _PROJECT,
            session_factory=_Factory(_Session()),
        )
    assert not runtime_stubs.reservations


@pytest.mark.asyncio
async def test_missing_operand_row_resolves_to_typed_null(runtime_stubs):
    program = _program()
    evidence = [
        _evidence(program.operands[0], _rows(1, "north", Decimal("1.25"))),
        _evidence(program.operands[1], _rows(2, "south", Decimal("3.50"))),
    ]
    result, _session = await _run(
        program,
        evidence,
        [{"key_0": 1, "key_1": "north", "value": None}],
        runtime_stubs,
    )
    assert result.rows == ({"key_0": 1, "key_1": "north", "value": None},)


@pytest.mark.asyncio
async def test_grouped_null_key_rows_are_staged_and_aligned_by_sql(runtime_stubs):
    program = _program()
    evidence = [
        _evidence(program.operands[0], _rows(None, None, Decimal("1.25"))),
        _evidence(program.operands[1], _rows(None, None, Decimal("2.50"))),
    ]
    result, session = await _run(
        program,
        evidence,
        [{"key_0": None, "key_1": None, "value": Decimal("3.75")}],
        runtime_stubs,
    )
    assert result.rows[0]["key_0"] is None
    assert result.rows[0]["key_1"] is None
    assert (
        'ARRAY[alignment_spine."__tessallite_alignment_0"] = '
        'ARRAY[operand_0."__tessallite_alignment_0"]'
    ) in session.executed[-1][0]


@pytest.mark.asyncio
async def test_duplicate_null_tuple_is_grouped_by_postgresql_and_cleans_all(runtime_stubs):
    program = _program()
    duplicate = {"duplicate": 2}
    evidence = [
        _evidence(program.operands[0], _rows(None, None, Decimal("1.25")) + _rows(None, None, 2)),
        _evidence(program.operands[1], _rows(2, "south", Decimal("3.50"))),
    ]
    session = _Session(duplicate=duplicate)
    with pytest.raises(UnsupportedComposedQueryError, match="duplicate alignment"):
        await stage_and_combine_row_aligned_operands(
            program,
            evidence,
            _REQUEST,
            _TENANT,
            _PROJECT,
            session_factory=_Factory(session),
        )
    assert {str(item.generation_id) for item in runtime_stubs.reservations} == {
        str(item) for item in runtime_stubs.retired
    }
    assert all("GROUP BY" in statement for statement, _params in session.executed)
    assert all("LIMIT 1" in statement for statement, _params in session.executed)


@pytest.mark.asyncio
async def test_non_conformed_operand_has_no_evidence_or_relation_and_contributes_null(runtime_stubs):
    program = _program(non_conformed_index=1)
    evidence = [_evidence(program.operands[0], _rows(1, "north", 4)), None]
    result, session = await _run(
        program,
        evidence,
        [{"key_0": 1, "key_1": "north", "value": None}],
        runtime_stubs,
    )
    assert result.evidence == tuple(evidence)
    assert result.reservation_indices == (0,)
    assert tuple(result.usage_by_operand_index) == (0,)
    statement = session.executed[-1][0]
    assert statement.count('"workarea"."operand_') == 2
    assert len({reservation.relation_name for reservation in result.reservations}) == 1
    assert "CAST(NULL AS NUMERIC)" in statement


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operator", "needle"),
    [
        ("add", " + "),
        ("sub", " - "),
        ("mul", " * "),
        ("div", " / "),
        ("min", "LEAST"),
        ("max", "GREATEST"),
        ("sum", " + "),
    ],
)
async def test_row_runtime_uses_shared_exact_numeric_expression_compiler(
    operator, needle, runtime_stubs
):
    program = _program(operator=operator)
    evidence = [
        _evidence(program.operands[0], _rows(value=Decimal("7.50"))),
        _evidence(program.operands[1], _rows(value=Decimal("2.50"))),
    ]
    result, session = await _run(
        program,
        evidence,
        [{"key_0": 1, "key_1": "north", "value": Decimal("3.00")}],
        runtime_stubs,
    )
    assert result.rows[0]["value"] == Decimal("3.00")
    assert needle in session.executed[-1][0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key_types", "key_values"),
    [
        (("DATE", "TIMESTAMPTZ"), (date(2026, 9, 10), datetime(2026, 9, 10, tzinfo=timezone.utc))),
        (("UUID", "TEXT"), (uuid.UUID(int=900), "north")),
    ],
)
async def test_key_types_are_validated_and_returned_without_coercion(
    key_types, key_values, runtime_stubs
):
    program = _program(key_types=key_types)
    evidence = [
        _evidence(
            program.operands[0],
            _rows(key_values[0], key_values[1], Decimal("1.25")),
        ),
        _evidence(
            program.operands[1],
            _rows(key_values[0], key_values[1], Decimal("2.50")),
        ),
    ]
    result, _session = await _run(
        program,
        evidence,
        [
            {
                "key_0": key_values[0],
                "key_1": key_values[1],
                "value": Decimal("3.75"),
            }
        ],
        runtime_stubs,
    )
    assert result.rows[0]["key_0"] == key_values[0]
    assert result.rows[0]["key_1"] == key_values[1]


@pytest.mark.asyncio
async def test_key_type_mismatch_refuses_before_reservation(runtime_stubs):
    program = _program()
    evidence = [
        _evidence(program.operands[0], _rows("not-an-integer", "north", 1)),
        _evidence(program.operands[1], _rows(1, "north", 2)),
    ]
    with pytest.raises(UnsupportedComposedQueryError, match="pinned type"):
        await stage_and_combine_row_aligned_operands(
            program,
            evidence,
            _REQUEST,
            _TENANT,
            _PROJECT,
            session_factory=_Factory(_Session()),
        )
    assert not runtime_stubs.reservations


@pytest.mark.asyncio
@pytest.mark.parametrize("output_name", ["key_0", "", "bad\x00name"])
async def test_alignment_output_name_collision_or_unsafe_name_refuses_before_staging(
    output_name, runtime_stubs
):
    program = _program(output_name=output_name)
    evidence = [
        _evidence(program.operands[0], _rows(value=1)),
        _evidence(program.operands[1], _rows(value=2)),
    ]
    with pytest.raises(UnsupportedComposedQueryError):
        await stage_and_combine_row_aligned_operands(
            program,
            evidence,
            _REQUEST,
            _TENANT,
            _PROJECT,
            session_factory=_Factory(_Session()),
        )
    assert not runtime_stubs.reservations


@pytest.mark.asyncio
async def test_second_build_failure_retires_every_created_generation(runtime_stubs):
    runtime_stubs.fail_build_at = 1
    program = _program()
    evidence = [
        _evidence(program.operands[0], _rows(value=1)),
        _evidence(program.operands[1], _rows(value=2)),
    ]
    with pytest.raises(RuntimeError, match="injected build"):
        await stage_and_combine_row_aligned_operands(
            program,
            evidence,
            _REQUEST,
            _TENANT,
            _PROJECT,
            session_factory=_Factory(_Session()),
        )
    assert {str(item.generation_id) for item in runtime_stubs.reservations} == {
        str(item) for item in runtime_stubs.retired
    }


@pytest.mark.asyncio
async def test_staging_never_swaps_source_rows_for_an_older_published_table(runtime_stubs, monkeypatch):
    """Bug-10313 / Lane 5: reuse is decided once, before source execution. Rows the
    request fetched from the source are staged even when a published table exists."""
    monkeypatch.setattr(get_settings(), "RUNTIME_WORKAREA_PUBLISHED_REUSE_ENABLED", True)
    assert row_runtime.published_reuse_enabled() is True
    published_id = uuid.uuid4()
    runtime_stubs.lookup_hits[str(_MODEL_IDS[0])] = SimpleNamespace(
        generation_id=published_id,
        relation_name=f"operand_{published_id.hex}",
        tenant_id=_TENANT,
        project_id=_PROJECT,
        model_id=_MODEL_IDS[0],
        row_count=1,
        byte_count=10,
        reserved_bytes=10,
    )
    program = _program()
    for operand in program.operands:
        operand.decision.route_type = "aggregate"
        operand.decision.rewritten_query = "SELECT 1 FROM planned_aggregate"
        operand.decision.source_binding = _SOURCE_A
        operand.decision.model_data_epoch = 7
    evidence = (
        _evidence(program.operands[0], _rows(value=Decimal("2")), query_fingerprint="fp-0"),
        _evidence(program.operands[1], _rows(value=Decimal("3"))),
    )
    # The first child fell back to the source and the admitted table no longer
    # describes what ran. The second child actually ran its prepared decision.
    evidence[0].decision.route_type = "source"
    evidence[0].decision.rewritten_query = "SELECT 2 FROM source"
    step_id = evidence[1].decision.step_id
    evidence[1].decision = program.operands[1].decision
    evidence[1].decision.step_id = step_id
    refresh_time = datetime.now(timezone.utc)
    evidence[1].reuse_artifact_refreshed_at = refresh_time
    result, _session = await _run(
        program,
        evidence,
        rows=[{"key_0": 1, "key_1": "north", "value": Decimal("5")}],
        runtime_stubs=runtime_stubs,
    )

    assert runtime_stubs.lookups == []
    assert len(runtime_stubs.builds) == 2
    successful_key = row_runtime.secured_fingerprint(
        program.operands[1], artifact_refreshed_at=refresh_time,
    )
    assert successful_key is not None
    assert runtime_stubs.reserved_keys == [None, successful_key]
    assert str(published_id) not in {str(item.generation_id) for item in result.reservations}


_SOURCE_A = SimpleNamespace(source_connection_id="conn-1", routing_fingerprint="endpoint-a")


def _lookup_operand(*, sql="SELECT region, SUM(amount) FROM sales WHERE region IN ('EMEA') GROUP BY region",
                    mapping=False, source=_SOURCE_A, epoch=7):
    return SimpleNamespace(
        model_id=str(_MODEL_IDS[0]),
        decision=SimpleNamespace(
            rewritten_query=sql, route_type="source", aggregate_id=None, pocket_id=None,
            target_dialect=None, source_dialect="postgres",
            security_compiled=SimpleNamespace(mapping_source_ids=["m1"] if mapping else []),
            source_binding=source,
            model_data_epoch=epoch,
        ),
    )


@pytest.mark.parametrize(
    ("scenario", "changes", "same_key"),
    [
        ("current", {}, True),
        ("source_change", {"source": SimpleNamespace(
            source_connection_id="conn-2", routing_fingerprint="endpoint-a",
        )}, False),
        ("data_epoch_change", {"epoch": 8}, False),
        ("deploy_query_change", {"sql": (
            "SELECT region, SUM(amount) FROM sales_v2 "
            "WHERE region IN ('EMEA') GROUP BY region"
        )}, False),
        ("persona_cls_rls_change", {"sql": (
            "SELECT region, SUM(amount) FROM sales "
            "WHERE region IN ('NA') GROUP BY region"
        )}, False),
        ("security_mapping", {"mapping": True}, False),
        ("source_lost", {"source": None}, False),
    ],
)
def test_lane16_7_working_table_identity_conformance(scenario, changes, same_key):
    """Reuse follows the final governed query and published source epoch."""
    baseline = row_runtime.secured_fingerprint(_lookup_operand())
    candidate = row_runtime.secured_fingerprint(_lookup_operand(**changes))
    assert (candidate == baseline) is same_key, scenario


def test_secured_key_keeps_literal_whitespace_and_binds_the_source():
    """T20-R1-01/02: a literal differing only in spaces is a different question, and
    a table read from one database is never the answer after the source moves."""
    key = row_runtime.secured_fingerprint
    two = "SELECT SUM(amount) FROM sales WHERE region = 'A  B'"
    one = "SELECT SUM(amount) FROM sales WHERE region = 'A B'"
    assert key(_lookup_operand(sql=two)) != key(_lookup_operand(sql=one))
    assert key(_lookup_operand(sql=one)) == key(_lookup_operand(sql=one))
    moved = SimpleNamespace(source_connection_id="conn-1", routing_fingerprint="endpoint-b")
    repointed = SimpleNamespace(source_connection_id="conn-2", routing_fingerprint="endpoint-a")
    assert key(_lookup_operand(source=moved)) != key(_lookup_operand())
    assert key(_lookup_operand(source=repointed)) != key(_lookup_operand())
    # No single source connection: the operand is never reused.
    assert key(_lookup_operand(source=None)) is None


def test_secured_key_moves_with_every_data_refresh():
    """T20-DEEP-AUDIT F05: an aggregate refreshed in place keeps its table name and
    SQL; the model data epoch (bumped by the refresh) keeps the old rows out."""
    key = row_runtime.secured_fingerprint
    assert key(_lookup_operand(epoch=8)) != key(_lookup_operand(epoch=7))
    assert key(_lookup_operand(epoch=None)) is None
    operand = _lookup_operand()
    operand.decision.route_type = "aggregate"
    refreshed_at = datetime.now(timezone.utc)
    old = key(operand, artifact_refreshed_at=refreshed_at)
    assert old is not None
    assert key(operand, artifact_refreshed_at=refreshed_at + timedelta(seconds=1)) != old
    assert key(operand) is None


def _published(finalized_at):
    return SimpleNamespace(generation_id=uuid.uuid4(), finalized_at=finalized_at)


@pytest.mark.asyncio
async def test_lookup_is_keyed_by_the_secured_query(monkeypatch):
    """Lane 5 / Bug-10312: the key is the governed query after security, so a user
    with different effective security never meets another user's table."""
    seen = []

    async def _lookup(**kwargs):
        seen.append(kwargs["semantic_fingerprint"])
        return _published(datetime.now(timezone.utc))

    monkeypatch.setattr(row_runtime, "lookup_reusable_workarea_generation", _lookup)
    keys = row_runtime.WorkareaColumn("key_0", "INTEGER"), row_runtime.WorkareaColumn("key_1", "TEXT")
    assert await row_runtime.try_lookup_published_row_aligned_operand(
        prepared=_lookup_operand(), key_columns=keys, tenant_id=_TENANT, project_id=_PROJECT,
    ) is None
    assert seen == []
    monkeypatch.setattr(get_settings(), "RUNTIME_WORKAREA_PUBLISHED_REUSE_ENABLED", True)
    emea = await row_runtime.try_lookup_published_row_aligned_operand(
        prepared=_lookup_operand(), key_columns=keys, tenant_id=_TENANT, project_id=_PROJECT,
    )
    await row_runtime.try_lookup_published_row_aligned_operand(
        prepared=_lookup_operand(sql="SELECT region, SUM(amount) FROM sales WHERE region IN ('NA') GROUP BY region"),
        key_columns=keys, tenant_id=_TENANT, project_id=_PROJECT,
    )
    assert emea is not None
    assert len(seen) == 2 and seen[0] != seen[1]
    assert seen[0] == row_runtime.secured_fingerprint(_lookup_operand())


@pytest.mark.asyncio
async def test_lookup_refuses_source_requests_mapping_rules_and_stale_tables(monkeypatch):
    """Bug-10313: an explicit source request never reuses; a user-mapping rule follows
    the safe-RLS condition (no reuse); the shared freshness rule applies."""
    from shared.saved_result_legality import FreshnessMode, RequestedFreshness

    monkeypatch.setattr(get_settings(), "RUNTIME_WORKAREA_PUBLISHED_REUSE_ENABLED", True)
    calls = []
    age = {"value": timedelta(hours=2)}

    async def _lookup(**kwargs):
        calls.append(kwargs)
        return _published(datetime.now(timezone.utc) - age["value"])

    monkeypatch.setattr(row_runtime, "lookup_reusable_workarea_generation", _lookup)
    keys = (row_runtime.WorkareaColumn("key_0", "INTEGER"),)
    common = dict(key_columns=keys, tenant_id=_TENANT, project_id=_PROJECT)

    assert await row_runtime.try_lookup_published_row_aligned_operand(
        prepared=_lookup_operand(), force_route="source", **common) is None
    assert await row_runtime.try_lookup_published_row_aligned_operand(
        prepared=_lookup_operand(mapping=True), **common) is None
    assert calls == []

    one_hour = RequestedFreshness(mode=FreshnessMode.MAX_AGE, max_age_seconds=3600)
    assert await row_runtime.try_lookup_published_row_aligned_operand(
        prepared=_lookup_operand(), requested_freshness=one_hour, **common) is None
    age["value"] = timedelta(minutes=10)
    assert await row_runtime.try_lookup_published_row_aligned_operand(
        prepared=_lookup_operand(), requested_freshness=one_hour, **common) is not None
    assert await row_runtime.try_lookup_published_row_aligned_operand(
        prepared=_lookup_operand(), **common) is not None  # CURRENT inside the TTL


@pytest.mark.asyncio
async def test_combine_refuses_operands_built_before_a_database_restart(runtime_stubs):
    """Bug-10314: an operand built in another database incarnation is never read."""
    published_id = uuid.uuid4()
    program = _program()
    evidence0 = _evidence(program.operands[0], _rows(value=Decimal("2")), query_fingerprint="fp-0")
    evidence0 = SimpleNamespace(**{**evidence0.__dict__, "rows": (), "reused_generation": SimpleNamespace(
        generation_id=published_id, relation_name=f"operand_{published_id.hex}",
        tenant_id=_TENANT, project_id=_PROJECT, model_id=_MODEL_IDS[0],
        row_count=1, byte_count=10, reserved_bytes=10,
        database_started_at=_DB_STARTED_AT - timedelta(days=1),
    )})
    evidence = (evidence0, _evidence(program.operands[1], _rows(value=Decimal("3"))))
    with pytest.raises(row_runtime.WorkareaRelationGoneError):
        await _run(program, evidence, rows=[], runtime_stubs=runtime_stubs)


@pytest.mark.asyncio
async def test_reused_generation_on_evidence_skips_lookup_and_build(runtime_stubs):
    """Bug-10041: pre-selected generation on evidence attaches without rebuild."""
    published_id = uuid.uuid4()
    published = SimpleNamespace(
        generation_id=published_id,
        relation_name=f"operand_{published_id.hex}",
        tenant_id=_TENANT,
        project_id=_PROJECT,
        model_id=_MODEL_IDS[0],
        row_count=2,
        byte_count=20,
        reserved_bytes=20,
    )
    program = _program()
    evidence0 = _evidence(
        program.operands[0],
        _rows(value=Decimal("2")),
        query_fingerprint="fp-0",
    )
    evidence0 = SimpleNamespace(
        **{**evidence0.__dict__, "reused_generation": published, "rows": ()}
    )
    evidence = (
        evidence0,
        _evidence(program.operands[1], _rows(value=Decimal("3"))),
    )
    result, _session = await _run(
        program,
        evidence,
        rows=[{"key_0": 1, "key_1": "north", "value": Decimal("5")}],
        runtime_stubs=runtime_stubs,
    )

    # Pre-attached generation must not call lookup for model 0.
    assert all(
        str(call.get("model_id")) != str(_MODEL_IDS[0])
        for call in runtime_stubs.lookups
    )
    assert str(result.reservations[0].generation_id) == str(published_id)
    assert getattr(result.reservations[0], "reused", False) is True
    assert len(runtime_stubs.builds) == 1
    assert result.columns == ("key_0", "key_1", "value")


async def test_second_capacity_failure_retires_first_generation(runtime_stubs, monkeypatch):
    calls = 0

    async def reserve(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise WorkareaCapacityExceeded("injected capacity")
        generation_id = uuid.uuid4()
        reservation = WorkareaReservation(
            generation_id=generation_id,
            relation_name=f"operand_{generation_id.hex}",
            tenant_id=_TENANT,
            project_id=_PROJECT,
            model_id=uuid.UUID(str(kwargs["model_id"])),
            request_id=_REQUEST,
            origin_step_id=uuid.UUID(str(kwargs["origin_step_id"])),
            reserved_bytes=100,
            row_limit=10,
            byte_limit=100,
            insert_batch_rows=2,
        )
        runtime_stubs.reservations.append(reservation)
        return reservation

    monkeypatch.setattr(row_runtime, "reserve_workarea_generation", reserve)
    program = _program()
    evidence = [
        _evidence(program.operands[0], _rows(value=1)),
        _evidence(program.operands[1], _rows(value=2)),
    ]
    with pytest.raises(WorkareaCapacityExceeded, match="injected capacity"):
        await stage_and_combine_row_aligned_operands(
            program,
            evidence,
            _REQUEST,
            _TENANT,
            _PROJECT,
            session_factory=_Factory(_Session()),
        )
    assert [str(item) for item in runtime_stubs.retired] == [
        str(runtime_stubs.reservations[0].generation_id)
    ]


@pytest.mark.asyncio
async def test_combine_failure_retires_all_generations(runtime_stubs):
    program = _program()
    evidence = [
        _evidence(program.operands[0], _rows(value=1)),
        _evidence(program.operands[1], _rows(value=2)),
    ]
    with pytest.raises(RuntimeError, match="injected combine"):
        await stage_and_combine_row_aligned_operands(
            program,
            evidence,
            _REQUEST,
            _TENANT,
            _PROJECT,
            session_factory=_Factory(
                _Session(combine_error=RuntimeError("injected combine"))
            ),
        )
    assert {str(item.generation_id) for item in runtime_stubs.reservations} == {
        str(item) for item in runtime_stubs.retired
    }


@pytest.mark.asyncio
async def test_a_child_value_that_is_not_a_finite_number_is_refused_before_reservation(runtime_stubs):
    # A finite float is admitted as its exact decimal (Bug-11343); a value with
    # no number, such as NaN, is still refused before anything is reserved.
    program = _program()
    evidence = [
        _evidence(program.operands[0], _rows(value=float("nan"))),
        _evidence(program.operands[1], _rows(value=2)),
    ]
    with pytest.raises(UnsupportedComposedQueryError, match="finite number"):
        await stage_and_combine_row_aligned_operands(
            program,
            evidence,
            _REQUEST,
            _TENANT,
            _PROJECT,
            session_factory=_Factory(_Session()),
        )
    assert not runtime_stubs.reservations


@pytest.mark.asyncio
async def test_declaration_id_mismatch_refuses_before_reservation(runtime_stubs):
    program = _program(duplicate_declared_id=True)
    evidence = [
        _evidence(program.operands[0], _rows(value=1)),
        _evidence(program.operands[1], _rows(value=2)),
    ]
    with pytest.raises(UnsupportedComposedQueryError, match="declared operand IDs"):
        await stage_and_combine_row_aligned_operands(
            program,
            evidence,
            _REQUEST,
            _TENANT,
            _PROJECT,
            session_factory=_Factory(_Session()),
        )
    assert not runtime_stubs.reservations


@pytest.mark.asyncio
async def test_result_max_rows_probes_one_extra_and_refuses_without_truncation(
    runtime_stubs, monkeypatch
):
    monkeypatch.setattr(row_runtime, "system_snapshot_get", lambda _key: 1)
    program = _program()
    evidence = [
        _evidence(program.operands[0], _rows(value=1)),
        _evidence(program.operands[1], _rows(value=2)),
    ]
    session = _Session(
        [
            {"key_0": 1, "key_1": "north", "value": Decimal("3")},
            {"key_0": 2, "key_1": "south", "value": Decimal("4")},
        ]
    )
    with pytest.raises(ResultTooLargeError, match="Result exceeds 1 rows"):
        await stage_and_combine_row_aligned_operands(
            program,
            evidence,
            _REQUEST,
            _TENANT,
            _PROJECT,
            session_factory=_Factory(session),
        )
    assert "LIMIT 2" in session.executed[-1][0]
    assert {str(item.generation_id) for item in runtime_stubs.reservations} == {
        str(item) for item in runtime_stubs.retired
    }


@pytest.mark.asyncio
async def test_caller_row_limit_probes_cap_plus_one_and_trims_final_composition(
    runtime_stubs, monkeypatch
):
    monkeypatch.setattr(row_runtime, "system_snapshot_get", lambda _key: 100)
    program = _program()
    evidence = [
        _evidence(program.operands[0], _rows(value=1)),
        _evidence(program.operands[1], _rows(value=2)),
    ]
    session = _Session(
        [
            {
                "key_0": 1,
                "key_1": "north",
                "value": Decimal("3"),
                "__tessallite_total_rows": 2,
            },
            {
                "key_0": 2,
                "key_1": "south",
                "value": Decimal("4"),
                "__tessallite_total_rows": 2,
            },
        ]
    )

    result = await stage_and_combine_row_aligned_operands(
        program,
        evidence,
        _REQUEST,
        _TENANT,
        _PROJECT,
        session_factory=_Factory(session),
        row_limit=1,
    )

    assert result.rows == ({"key_0": 1, "key_1": "north", "value": Decimal("3")},)
    assert result.truncated is True
    assert result.row_limit == 1
    statement = session.executed[-1][0]
    assert "LIMIT 2" in statement
    assert "COUNT(*) OVER ()" in statement
    assert "__tessallite_total_rows" not in result.rows[0]


@pytest.mark.asyncio
async def test_caller_row_limit_within_the_hard_cap_truncates_an_oversized_answer(
    runtime_stubs, monkeypatch
):
    """Bug-14122: the caller's first rows are returned and marked truncated."""
    monkeypatch.setattr(row_runtime, "system_snapshot_get", lambda _key: 1)
    program = _program()
    evidence = [
        _evidence(program.operands[0], _rows(value=1)),
        _evidence(program.operands[1], _rows(value=2)),
    ]
    session = _Session(
        [
            {"key_0": 1, "key_1": "north", "value": Decimal("3"), "__tessallite_total_rows": 5},
            {"key_0": 2, "key_1": "south", "value": Decimal("4"), "__tessallite_total_rows": 5},
        ]
    )

    result = await stage_and_combine_row_aligned_operands(
        program,
        evidence,
        _REQUEST,
        _TENANT,
        _PROJECT,
        session_factory=_Factory(session),
        row_limit=1,
    )

    assert result.rows == ({"key_0": 1, "key_1": "north", "value": Decimal("3")},)
    assert result.truncated is True
    assert "LIMIT 2" in session.executed[-1][0]


@pytest.mark.asyncio
async def test_caller_row_limit_above_the_hard_cap_still_refuses_overflow(
    runtime_stubs, monkeypatch
):
    monkeypatch.setattr(row_runtime, "system_snapshot_get", lambda _key: 1)
    program = _program()
    evidence = [
        _evidence(program.operands[0], _rows(value=1)),
        _evidence(program.operands[1], _rows(value=2)),
    ]
    session = _Session(
        [
            {
                "key_0": 1,
                "key_1": "north",
                "value": Decimal("3"),
                "__tessallite_total_rows": 2,
            },
            {
                "key_0": 2,
                "key_1": "south",
                "value": Decimal("4"),
                "__tessallite_total_rows": 2,
            },
        ]
    )

    with pytest.raises(ResultTooLargeError, match="Result exceeds 1 rows"):
        await stage_and_combine_row_aligned_operands(
            program,
            evidence,
            _REQUEST,
            _TENANT,
            _PROJECT,
            session_factory=_Factory(session),
            row_limit=2,
        )
    assert {str(item.generation_id) for item in runtime_stubs.reservations} == {
        str(item) for item in runtime_stubs.retired
    }
    assert "LIMIT 2" in session.executed[-1][0]


@pytest.mark.asyncio
async def test_parent_window_applies_before_hard_cap_probe(runtime_stubs, monkeypatch):
    monkeypatch.setattr(row_runtime, "system_snapshot_get", lambda _key: 2)
    program = _program(output_name="answer")
    evidence = [
        _evidence(program.operands[0], _rows(value=1)),
        _evidence(program.operands[1], _rows(value=2)),
    ]
    session = _Session(
        [
            {
                "key_0": 1,
                "key_1": "north",
                "answer": Decimal("3"),
                "__tessallite_total_rows": 2,
            },
            {
                "key_0": 2,
                "key_1": "south",
                "answer": Decimal("4"),
                "__tessallite_total_rows": 2,
            },
        ]
    )

    result = await stage_and_combine_row_aligned_operands(
        program,
        evidence,
        _REQUEST,
        _TENANT,
        _PROJECT,
        session_factory=_Factory(session),
        parent_offset=1,
        parent_limit=2,
    )

    assert [row["key_0"] for row in result.rows] == [1, 2]
    assert result.response_controls_applied is True
    statement = session.executed[-1][0]
    assert "requested_window AS (SELECT * FROM composed OFFSET 1 LIMIT 2)" in statement
    assert "probed AS (SELECT requested_window.*, COUNT(*) OVER ()" in statement
    assert "SELECT * FROM probed LIMIT 3" in statement


@pytest.mark.asyncio
async def test_parent_window_still_refuses_when_final_rows_exceed_hard_cap(
    runtime_stubs, monkeypatch
):
    monkeypatch.setattr(row_runtime, "system_snapshot_get", lambda _key: 2)
    program = _program(output_name="answer")
    evidence = [
        _evidence(program.operands[0], _rows(value=1)),
        _evidence(program.operands[1], _rows(value=2)),
    ]
    session = _Session(
        [
            {
                "key_0": 1,
                "key_1": "north",
                "answer": Decimal("3"),
                "__tessallite_total_rows": 3,
            },
            {
                "key_0": 2,
                "key_1": "south",
                "answer": Decimal("4"),
                "__tessallite_total_rows": 3,
            },
            {
                "key_0": 3,
                "key_1": "west",
                "answer": Decimal("5"),
                "__tessallite_total_rows": 3,
            },
        ]
    )

    with pytest.raises(ResultTooLargeError, match="Result exceeds 2 rows"):
        await stage_and_combine_row_aligned_operands(
            program,
            evidence,
            _REQUEST,
            _TENANT,
            _PROJECT,
            session_factory=_Factory(session),
            parent_offset=1,
            parent_limit=3,
        )
    assert (
        "requested_window AS (SELECT * FROM composed OFFSET 1 LIMIT 3)"
        in session.executed[-1][0]
    )
    assert {str(item.generation_id) for item in runtime_stubs.reservations} == {
        str(item) for item in runtime_stubs.retired
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared_index", [True, 2, -1])
async def test_malformed_prepared_reference_index_refuses_typed(
    prepared_index, runtime_stubs
):
    program = _program()
    refs = list(program.combine_refs)
    refs[0] = PreparedCombineReference(
        operand_id=refs[0].operand_id,
        measure_id=refs[0].measure_id,
        prepared_operand_index=prepared_index,
    )
    program = PreparedSemanticProgram(
        selected=program.selected,
        operands=program.operands,
        combine_refs=tuple(refs),
        combine_operator=program.combine_operator,
        output_alignment=program.output_alignment,
    )
    evidence = [
        _evidence(program.operands[0], _rows(value=1)),
        _evidence(program.operands[1], _rows(value=2)),
    ]
    with pytest.raises(UnsupportedComposedQueryError, match="prepared expression"):
        await stage_and_combine_row_aligned_operands(
            program,
            evidence,
            _REQUEST,
            _TENANT,
            _PROJECT,
            session_factory=_Factory(_Session()),
        )
    assert not runtime_stubs.reservations




# ---------------------------------------------------------------------------
# Bug-10473 — early workarea admission before cold source operands run
# ---------------------------------------------------------------------------

def _admission_limits(**overrides):
    from shared.db.runtime_workarea import WorkareaLimits

    values = dict(
        operand_max_rows=100, operand_max_bytes=1000, insert_batch_rows=10,
        max_bytes=10_000, request_max_rows=200, request_max_bytes=2000,
        max_live_entries=10, max_concurrent_builds=4, orphan_safety_seconds=100,
        admit_seconds=10, completion_margin_seconds=10,
        cleanup_interval_seconds=10, cleanup_batch_size=10,
    )
    values.update(overrides)
    return WorkareaLimits(**values)


class _CapacitySession:
    def __init__(self, capacity):
        self.capacity = capacity
        self.gets = 0

    async def get(self, _cls, _id, **_kwargs):
        self.gets += 1
        return self.capacity

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


def _capacity(reserved_bytes=0, reserved_entries=0, active_builds=0):
    return SimpleNamespace(
        reserved_bytes=reserved_bytes,
        reserved_entries=reserved_entries,
        active_builds=active_builds,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "capacity, match",
    [
        # Two cold operands of three shares (composite answer counted): 666 each.
        (_capacity(reserved_bytes=10_000 - 1000), "byte capacity"),
        (_capacity(reserved_entries=9), "live-entry capacity"),
        (_capacity(active_builds=4), "build capacity"),
    ],
)
async def test_full_workarea_refuses_cold_operands_before_source_work(capacity, match):
    session = _CapacitySession(capacity)
    with pytest.raises(WorkareaCapacityExceeded, match=match):
        await row_runtime.assert_workarea_admits_cold_operands(
            2, 2, session_factory=lambda: session, limits=_admission_limits(),
        )


@pytest.mark.asyncio
async def test_workarea_with_room_admits_cold_operands():
    session = _CapacitySession(
        _capacity(reserved_bytes=10_000 - 2000, reserved_entries=8, active_builds=2)
    )
    await row_runtime.assert_workarea_admits_cold_operands(
        2, 2, session_factory=lambda: session, limits=_admission_limits(),
    )
    assert session.gets == 1


@pytest.mark.asyncio
async def test_more_cold_operands_than_build_slots_are_admitted_with_one_free_slot():
    """Operands are built one after another and each releases its build slot when
    built, so six cold operands need one free slot, not six (Bug-13494)."""
    session = _CapacitySession(_capacity(active_builds=3))
    await row_runtime.assert_workarea_admits_cold_operands(
        6, 6, session_factory=lambda: session, limits=_admission_limits(),
    )


@pytest.mark.asyncio
async def test_all_warm_operands_need_no_workarea_admission_read():
    session = _CapacitySession(_capacity(reserved_bytes=10_000))
    await row_runtime.assert_workarea_admits_cold_operands(
        0, 2, session_factory=lambda: session, limits=_admission_limits(),
    )
    assert session.gets == 0


@pytest.mark.asyncio
async def test_missing_capacity_ledger_refuses_as_runtime_unavailable():
    from shared.db.runtime import RuntimeDatabaseUnavailable

    session = _CapacitySession(None)
    with pytest.raises(RuntimeDatabaseUnavailable):
        await row_runtime.assert_workarea_admits_cold_operands(
            1, 1, session_factory=lambda: session, limits=_admission_limits(),
        )





@pytest.mark.asyncio
async def test_operand_binding_failure_records_typed_reason_and_disables_reuse():
    """Bug-10588: a failed source-binding read leaves the operand never reusable
    and says why on its routing reason (its receipt step), not only in the log."""
    from unittest.mock import AsyncMock, patch

    from src.composition.row_aligned_contract import secured_fingerprint

    failing = SimpleNamespace(
        model_id=str(uuid.uuid4()), non_conformed=False,
        decision=SimpleNamespace(reason="source route", source_binding="stale",
                                 model_data_epoch=7, rewritten_query="SELECT 1",
                                 security_compiled=None),
    )
    skipped = SimpleNamespace(
        model_id=str(uuid.uuid4()), non_conformed=True,
        decision=SimpleNamespace(reason=None, source_binding=None, model_data_epoch=None),
    )
    with patch(
        "shared.artifact_target_binding.current_source_build_binding",
        AsyncMock(side_effect=RuntimeError("metadata outage")),
    ):
        await row_runtime.capture_operand_source_bindings(SimpleNamespace(begin_nested=nullcontext), [failing, skipped])

    assert failing.decision.source_binding is None
    assert failing.decision.model_data_epoch is None
    assert failing.decision.reason == (
        f"source route. {row_runtime.SOURCE_BINDING_UNAVAILABLE_REASON}"
    )
    assert secured_fingerprint(failing) is None
    assert skipped.decision.reason is None


@pytest.mark.asyncio
async def test_operand_binding_success_stamps_source_and_epoch():
    from unittest.mock import AsyncMock, MagicMock, patch

    binding = SimpleNamespace(source_connection_id="conn", routing_fingerprint="fp")
    operand = SimpleNamespace(
        model_id=str(uuid.uuid4()), non_conformed=False,
        decision=SimpleNamespace(reason="source route", source_binding=None, model_data_epoch=None),
    )
    result = MagicMock()
    result.scalar_one_or_none.return_value = 4
    db = SimpleNamespace(execute=AsyncMock(return_value=result), begin_nested=nullcontext)
    with patch(
        "shared.artifact_target_binding.current_source_build_binding",
        AsyncMock(return_value=binding),
    ):
        await row_runtime.capture_operand_source_bindings(db, [operand])

    assert operand.decision.source_binding is binding
    assert operand.decision.model_data_epoch == 4
    assert operand.decision.reason == "source route"


class _DriverError(Exception):
    def __init__(self, message, sqlstate):
        super().__init__(message)
        self.sqlstate = sqlstate


@pytest.mark.asyncio
@pytest.mark.parametrize("sqlstate, gone", [("42P01", True), ("42703", False)])
async def test_a_dropped_working_table_is_recognised_by_its_error_code(runtime_stubs, sqlstate, gone):
    """Bug-14128: the undefined-table code decides, not the words of the message."""
    program = _program()
    evidence = [
        _evidence(program.operands[0], _rows(value=1)),
        _evidence(program.operands[1], _rows(value=2)),
    ]
    error = _DriverError('column "value" does not exist', sqlstate)
    expected = row_runtime.WorkareaRelationGoneError if gone else _DriverError
    with pytest.raises(expected):
        await _run(program, evidence, rows=[], runtime_stubs=runtime_stubs, combine_error=error)
