"""Focused selected semantic-program execution orchestration guards."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from dataclasses import replace
from types import SimpleNamespace
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, status

from shared.config.settings import get_settings
from shared.db.runtime import RuntimeDatabaseUnavailable
from shared.db.runtime_workarea import (
    WorkareaBusy,
    WorkareaColumn,
    WorkareaCapacityExceeded,
    WorkareaReservation,
    WorkareaUsage,
)
from src.api import routes
from src.api.routes import _record_success_telemetry as record_success_telemetry
from src.composition.semantic_program import (
    PreparedCombineReference,
    PreparedSemanticAlignment,
    PreparedSemanticOperand,
    PreparedSemanticProgram,
)
from src.composition.scalar_operand_runtime import ScalarOperandRuntimeResult
from src.composition.row_aligned_runtime import RowAlignedRuntimeResult
from src.ir.logical_query import BoundQuery, RouteDecision
from src.execution.dispatcher import source_row_limit

import shared.audit.logger as qr_logger
import shared.db.runtime as qr_runtime
import shared.query_log_client_kinds as qr_query_log_client_kinds
import src.api.query_observation as qr_query_observation
import src.api.query_parameters as qr_query_parameters
import src.api.query_success_log as qr_query_success_log
import src.semantic.snapshot_resolver as qr_snapshot_resolver


_TENANT = "tenant-a"
_PROJECT_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
_ROOT_MODEL_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
_OTHER_MODEL_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
_PROGRAM_ID = uuid.UUID("44444444-4444-4444-8444-444444444444")


def _logical_query(*, limit=None, offset=None):
    return SimpleNamespace(
        model_id=str(_ROOT_MODEL_ID),
        protocol="jdbc",
        filters=[],
        grain=[],
        query_fingerprint="parent-fingerprint",
        resolved_parameters={},
        limit=limit,
        offset=offset,
        raw_query="",
        raw_query_is_sql=False,
        # A composite request names its measure, so the shared-member path declines it.
        requested_measures=["Composite"],
        requested_dimensions=[],
        # A LogicalQuery always carries its select list; one composite is not
        # a set of side-by-side grand totals.
        select_expressions=[],
    )


def _model(model_id, name):
    return SimpleNamespace(
        id=model_id,
        project_id=_PROJECT_ID,
        display_name=name,
        project=SimpleNamespace(display_name="Project"),
        deployed_version_id=uuid.uuid4(),
    )


def _prepared_program(*, duplicate=False, operator="add"):
    models = [_model(_ROOT_MODEL_ID, "Root")]
    if not duplicate:
        models.append(_model(_OTHER_MODEL_ID, "Other"))
    operands = []
    for index, model in enumerate(models):
        child_bound = BoundQuery(
            logical_query=SimpleNamespace(
                protocol="jdbc", requested_measures=[], has_complex_sql=False,
            ),
            model=model,
            resolved_measures=[],
            resolved_dimensions=[],
            resolved_filters=[],
        )
        operands.append(
            PreparedSemanticOperand(
                operand_ids=(str(uuid.UUID(int=index + 10)),),
                model_id=str(model.id),
                fact_group_id=str(uuid.UUID(int=index + 20)),
                measure_id=str(uuid.UUID(int=index + 30)),
                measure_name=f"measure_{index}",
                aggregation="sum",
                logical_query=SimpleNamespace(select_expressions=[
                    SimpleNamespace(alias="__tessallite_operand_value")
                ]),
                bound=child_bound,
                decision=RouteDecision(
                    route_type="source",
                    rewritten_query="SELECT 1",
                    reason="child",
                ),
                persona=SimpleNamespace(id=uuid.UUID(int=index + 40)),
                canonical_description={"index": index},
                operand_hash=f"{index + 1:064x}",
            )
        )
    right_index = 0 if duplicate else 1
    return PreparedSemanticProgram(
        selected=SimpleNamespace(
            model=models[0],
            declaration={"id": str(_PROGRAM_ID)},
            semantic_program={
                "kind": "composite_measure",
                "operands": [{"id": operand.operand_ids[0]} for operand in operands],
                "combine": {"op": operator, "args": [
                    {"ref": {"operand_id": operands[index].operand_ids[0],
                             "measure_id": operands[index].measure_id}}
                    for index in (0, right_index)
                ]},
                "output": {"shape": "measure" if duplicate else "scalar",
                           "columns": [{"name": "answer", "data_type": "numeric", "source": None}]},
            },
        ),
        operands=tuple(operands),
        combine_refs=(
            PreparedCombineReference(
                operand_id=operands[0].operand_ids[0],
                measure_id=operands[0].measure_id,
                prepared_operand_index=0,
            ),
            PreparedCombineReference(
                operand_id=operands[right_index].operand_ids[0],
                measure_id=operands[right_index].measure_id,
                prepared_operand_index=right_index,
            ),
        ),
        combine_operator=operator,
    )


def _reservation(model_id, index):
    generation_id = uuid.UUID(int=index + 100)
    return WorkareaReservation(
        generation_id=generation_id,
        relation_name=f"operand_{generation_id.hex}",
        tenant_id=_TENANT,
        project_id=_PROJECT_ID,
        model_id=model_id,
        request_id=uuid.UUID("55555555-5555-4555-8555-555555555555"),
        origin_step_id=uuid.UUID(int=index + 200),
        reserved_bytes=100,
        row_limit=1,
        byte_limit=100,
        insert_batch_rows=1,
    )


def _runtime(program, value, evidence=()):
    reservations = tuple(
        _reservation(uuid.UUID(operand.model_id), index)
        for index, operand in enumerate(program.operands)
    )
    return ScalarOperandRuntimeResult(
        output_value=value,
        output_column=WorkareaColumn("answer", "NUMERIC"),
        reservations=reservations,
        usages={
            reservation.generation_id: WorkareaUsage(row_count=1, byte_count=10)
            for reservation in reservations
        },
        evidence=tuple(evidence),
        staging_elapsed_ms=2,
        combine_elapsed_ms=1,
    )


def _row_program(*, non_conformed_index=None):
    program = _prepared_program()
    conformed_id = uuid.UUID("77777777-7777-4777-8777-777777777777")
    operands = []
    for index, operand in enumerate(program.operands):
        alignment = PreparedSemanticAlignment(
            conformed_dimension_id=str(conformed_id),
            grain_rank=0,
            binding_id=str(uuid.UUID(int=700 + index)),
            dimension_id=str(uuid.UUID(int=800 + index)),
            key_column_id=str(uuid.UUID(int=900 + index)),
            key_column_name="region_id",
            key_data_type="INTEGER",
            key_table_id=str(uuid.UUID(int=1000 + index)),
            compatibility=(
                "exact" if index != non_conformed_index else "non_conformed"
            ),
            model_id=operand.model_id,
            fact_group_id=operand.fact_group_id,
            dimension_name="region_id",
            semantic_key="region",
            is_conformed=index != non_conformed_index,
        )
        operands.append(
            replace(
                operand,
                alignment=(alignment,),
                non_conformed=index == non_conformed_index,
            )
        )
    declaration = {
        "kind": "table_program",
        "operands": [
            {
                "id": operand.operand_ids[0],
                "model_id": operand.model_id,
                "fact_group_id": operand.fact_group_id,
                "measure_ids": [operand.measure_id],
                "dimension_bindings": [
                    {
                        "conformed_dimension_id": str(conformed_id),
                        "binding_id": operand.alignment[0].binding_id,
                        "grain_rank": 0,
                    }
                ],
            }
            for operand in operands
        ],
        "combine": {
            "op": "add",
            "args": [
                {
                    "ref": {
                        "operand_id": ref.operand_id,
                        "measure_id": ref.measure_id,
                    }
                }
                for ref in program.combine_refs
            ],
        },
        "output": {
            "shape": "row_aligned",
            "columns": [{"name": "answer", "data_type": "numeric", "source": None}],
            "alignment": [{"conformed_dimension_id": str(conformed_id), "grain_rank": 0}],
        },
    }
    return replace(
        program,
        selected=SimpleNamespace(
            model=program.selected.model,
            declaration=program.selected.declaration,
            semantic_program=declaration,
        ),
        operands=tuple(operands),
        output_alignment=(operands[0].alignment[0],),
    )


def _row_runtime(program, evidence):
    reservation = _reservation(uuid.UUID(program.operands[0].model_id), 0)
    usage = WorkareaUsage(row_count=1, byte_count=10)
    return RowAlignedRuntimeResult(
        rows=({"region": 1, "answer": Decimal("4")},),
        columns=("region", "answer"),
        output_column=WorkareaColumn("answer", "NUMERIC"),
        reservations=(reservation,),
        reservation_indices=(0,),
        usages={reservation.generation_id: usage},
        usage_by_operand_index={0: usage},
        evidence=tuple(evidence),
        staging_elapsed_ms=2,
        combine_elapsed_ms=1,
    )


def _evidence(index, *, credit=None, bytes_processed=7):
    return SimpleNamespace(
        decision=SimpleNamespace(pending_hit_credit=credit, step_id=str(uuid.uuid4()), reason="child"),
        bytes_processed=bytes_processed,
        elapsed_ms=3,
        rows=({},),
        bound=SimpleNamespace(),
        persona=None,
        reused_generation=None,
        freshness=None,
    )


@pytest.fixture(autouse=True)
def _no_working_table_reuse(monkeypatch):
    """These tests cover dispatch, windows and caps of freshly staged operands; the
    Lane 5 reuse lookup needs a runtime database and is covered in
    test_phase3_row_aligned_runtime and the real-PostgreSQL harness."""
    import src.composition.row_aligned_runtime as row_runtime

    monkeypatch.setattr(row_runtime, "published_reuse_enabled", lambda: False)
    # Bug-10473's early workarea admission read also needs the runtime
    # database; it is covered in test_phase3_row_aligned_runtime and below.
    monkeypatch.setattr('src.composition.row_aligned_runtime.assert_workarea_admits_cold_operands', AsyncMock())


@pytest.fixture
def composition_stubs(monkeypatch):
    program = _prepared_program()
    child_calls = []
    child_kwargs = []
    stage_calls = []
    finalize_calls = []
    credit_calls = []
    retire_calls = []
    evidence = [_evidence(0, credit="hit-a"), _evidence(1, credit="hit-b")]
    receipt = SimpleNamespace(receipt_id=uuid.UUID("66666666-6666-4666-8666-666666666666"))
    receipt_writer = AsyncMock()

    async def execute_child(**kwargs):
        child_kwargs.append(kwargs)
        child_calls.append(kwargs["bound"].model.id)
        child = evidence[len(child_calls) - 1]
        child.bound = kwargs["bound"]
        return child

    async def stage(*args):
        stage_calls.append(args)
        return _runtime(program, Decimal("3"), evidence)

    def build(**kwargs):
        return SimpleNamespace(receipt_id=kwargs["receipt_id"])

    async def finalize(usages, draft):
        finalize_calls.append((usages, draft))
        return (), receipt

    async def credit(value, _db):
        credit_calls.append(value)

    async def retire(generation_id, **_kwargs):
        retire_calls.append(generation_id)

    monkeypatch.setattr(qr_query_observation, "execute_deferred_observation", execute_child)
    monkeypatch.setattr('src.composition.scalar_operand_runtime.stage_and_combine_scalar_operands', stage)
    monkeypatch.setattr('src.composition.composite_receipt.build_parent_composite_receipt_draft', build)
    monkeypatch.setattr('shared.db.runtime_workarea.finalize_workarea_generations', finalize)
    monkeypatch.setattr('src.routing.aggregate_matcher.record_aggregate_hit', credit)
    monkeypatch.setattr('shared.db.runtime_workarea.retire_workarea_generation', retire)
    monkeypatch.setattr(qr_runtime, "write_execution_receipt", receipt_writer)
    monkeypatch.setattr(qr_query_success_log, "_record_success_telemetry", AsyncMock())
    return SimpleNamespace(
        program=program,
        evidence=evidence,
        child_calls=child_calls,
        child_kwargs=child_kwargs,
        stage_calls=stage_calls,
        finalize_calls=finalize_calls,
        credit_calls=credit_calls,
        retire_calls=retire_calls,
        receipt=receipt,
        receipt_writer=receipt_writer,
    )


async def _handle_selected(
    monkeypatch,
    program,
    *,
    row_limit=None,
    limit=None,
    offset=None,
):
    body = routes.ExecuteRequest(
        model_id=str(_ROOT_MODEL_ID),
        raw_query="SELECT 1",
        protocol="jdbc",
        row_limit=row_limit,
    )
    monkeypatch.setattr(qr_query_parameters, "_bind_query_parameters", AsyncMock())
    monkeypatch.setattr('src.api.query_parameters._parse', lambda _body: _logical_query(limit=limit, offset=offset))
    monkeypatch.setattr(
        qr_snapshot_resolver,
        "resolve_ordinary_semantic_program_id",
        AsyncMock(return_value=str(_PROGRAM_ID)),
    )
    monkeypatch.setattr(
        qr_snapshot_resolver,
        "resolve_selected_semantic_program",
        AsyncMock(return_value=program.selected),
    )
    monkeypatch.setattr(
        "src.composition.semantic_program.prepare_selected_semantic_program",
        AsyncMock(return_value=program),
    )
    return await routes._handle_execute(
        body,
        AsyncMock(),
        user_identity="analyst@example.com",
        current_user=SimpleNamespace(),
        tenant_id=_TENANT,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [Decimal("3.25"), Decimal("0"), None])
async def test_handle_execute_returns_exact_composite_value_and_one_parent_ack(
    monkeypatch, composition_stubs, value
):
    stubs = composition_stubs

    async def stage(*args):
        stubs.stage_calls.append(args)
        return _runtime(stubs.program, value, stubs.evidence)

    monkeypatch.setattr('src.composition.scalar_operand_runtime.stage_and_combine_scalar_operands', stage)
    response = await _handle_selected(monkeypatch, stubs.program)

    assert response.rows == [{"answer": value}]
    assert response.columns == ["answer"]
    assert response.route_type == "composite"
    assert response.routed_sql is None
    assert response.receipt_id == str(stubs.receipt.receipt_id)
    assert len(stubs.child_calls) == 2
    assert len(stubs.stage_calls) == 1
    assert len(stubs.finalize_calls) == 1
    stubs.receipt_writer.assert_not_awaited()
    assert stubs.credit_calls == ["hit-a", "hit-b"]
    assert stubs.retire_calls == []


@pytest.mark.asyncio
async def test_declared_composite_measure_formats_the_completed_alias(monkeypatch, composition_stubs):
    from src.composition.semantic_program import ParentProjection

    stubs = composition_stubs
    home = SimpleNamespace(id=uuid.uuid4(), name="answer", format="percent_2dp")
    selected = stubs.program.selected
    selected.shape = SimpleNamespace(measures=[home])
    selected.declaration.update(
        ordinary_derived=True, composite_measures=[{"id": str(home.id), "name": home.name}],
    )
    program = replace(stubs.program, parent_projections=(ParentProjection("answer", "ratio"),))
    monkeypatch.setattr(
        "src.composition.scalar_operand_runtime.stage_and_combine_scalar_operands",
        AsyncMock(return_value=_runtime(program, Decimal("0.25"), stubs.evidence)),
    )
    response = await _handle_selected(monkeypatch, program)
    assert response.rows == [{"ratio": Decimal("0.25")}]
    assert response.output_measures["ratio"].measure_id == str(home.id)
    assert response.output_measures["ratio"].format == "percent_2dp"


@pytest.mark.asyncio
async def test_composite_logs_one_line_per_operand_under_its_own_line(
    monkeypatch, composition_stubs
):
    """The composite line and each operand line are logged separately; each
    operand line carries the composite line's id. An operand served from a
    warm working table is a re-serve and records no optimizer miss."""
    stubs = composition_stubs
    stubs.evidence[1].reused_generation = SimpleNamespace(receipt_id=None)
    telemetry = AsyncMock()
    monkeypatch.setattr(qr_query_success_log, "_record_success_telemetry", telemetry)

    await _handle_selected(monkeypatch, stubs.program)

    calls = [c.kwargs for c in telemetry.await_args_list]
    assert len(calls) == 3
    *operands, parent = calls
    assert parent["decision"].route_type == "composite"
    assert parent["log_miss"] is False
    assert parent["log_id"] is not None
    assert all(op["parent_log_id"] == parent["log_id"] for op in operands)
    assert [op["cache_status"] for op in operands] == [None, "cache_hit"]
    assert [op["log_miss"] for op in operands] == [True, False]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "offset"),
    [(0, None), (None, 1)],
)
async def test_scalar_parent_window_keeps_column_and_receipt_row_count(
    monkeypatch, composition_stubs, limit, offset
):
    stubs = composition_stubs
    captured = {}

    def build(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(receipt_id=kwargs["receipt_id"])

    monkeypatch.setattr('src.composition.composite_receipt.build_parent_composite_receipt_draft', build)

    response = await _handle_selected(
        monkeypatch,
        stubs.program,
        limit=limit,
        offset=offset,
    )

    assert response.rows == []
    assert response.columns == ["answer"]
    assert response.rows_returned == 0
    assert response.truncated is False
    assert response.row_limit is None
    assert captured["result_rows_returned"] == 0
    assert captured["parent_logical_query"].limit == limit
    assert captured["parent_logical_query"].offset == offset


@pytest.mark.asyncio
async def test_composite_response_reports_deduplicated_child_security_rules(
    monkeypatch, composition_stubs
):
    stubs = composition_stubs
    stubs.evidence[0].decision.security_rules_applied = [
        {"rule_id": "shared-rule"}
    ]
    stubs.evidence[1].decision.security_rules_applied = [
        {"rule_id": "child-only"},
        {"rule_id": "shared-rule"},
    ]

    first, second = stubs.program.operands
    program = replace(stubs.program, operands=(first, replace(second, persona_defaults_applied=True)))
    response = await _handle_selected(monkeypatch, program)

    assert response.persona_defaults_applied
    assert response.security_rules_applied == ["child-only", "shared-rule"]


@pytest.mark.asyncio
@pytest.mark.parametrize("row_aligned", [False, True])
async def test_composite_reports_a_live_fallback_with_its_own_refresh(
    monkeypatch, composition_stubs, row_aligned,
):
    stubs = composition_stubs
    program = stubs.program
    if row_aligned:
        program = _row_program()

        async def stage(*args, max_result_rows):
            return _row_runtime(program, stubs.evidence)

        monkeypatch.setattr(
            "src.composition.row_aligned_runtime.stage_and_combine_row_aligned_operands", stage,
        )
    invalidated_at = datetime(2026, 10, 3, tzinfo=timezone.utc)
    last_refresh = datetime(2026, 10, 2, tzinfo=timezone.utc)
    stubs.evidence[0].freshness = routes.ResultFreshness(
        is_live=True, is_stale=False, source_invalidated_at=invalidated_at, last_refreshed_at=last_refresh,
    )
    stubs.evidence[1].freshness = routes.ResultFreshness(
        is_live=False, is_stale=False, last_refreshed_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
    )

    response = await _handle_selected(monkeypatch, program)

    assert response.freshness.is_live is False
    assert response.freshness.source_invalidated_at == invalidated_at
    assert response.freshness.last_refreshed_at == last_refresh
    assert [
        (item.invalidated_at, item.last_refreshed_at) for item in response.freshness.source_invalidations
    ] == [(invalidated_at, last_refresh)]


@pytest.mark.asyncio
@pytest.mark.parametrize("note_count", [0, 1, 2])
async def test_scalar_parent_keeps_only_one_public_comparison_note(
    monkeypatch, composition_stubs, note_count
):
    from src.rewrite.period_operations import UNPROVEN_COUNTERPART_NOTE

    stubs = composition_stubs
    for index, child in enumerate(stubs.evidence):
        child.decision.reason = "private child diagnostic SELECT _period_correspondence__0"
        child.decision.comparison_unavailable = index < note_count
    response = await _handle_selected(monkeypatch, stubs.program)
    assert response.rows == [{"answer": Decimal("3")}]
    assert response.reason == "local composite semantic-program composition" + (
        ". " + UNPROVEN_COUNTERPART_NOTE if note_count else ""
    )


@pytest.mark.asyncio
async def test_handle_execute_passes_division_program_and_preserves_null_result(
    monkeypatch, composition_stubs
):
    stubs = composition_stubs
    program = _prepared_program(operator="div")
    stubs.program = program

    async def stage(*args):
        stubs.stage_calls.append(args)
        return _runtime(program, None, stubs.evidence)

    monkeypatch.setattr('src.composition.scalar_operand_runtime.stage_and_combine_scalar_operands', stage)
    response = await _handle_selected(monkeypatch, program)

    assert response.rows == [{"answer": None}]
    assert stubs.stage_calls[0][0].combine_operator == "div"


@pytest.mark.asyncio
async def test_selected_operands_execute_in_order_and_duplicate_prepared_operand_once(
    monkeypatch, composition_stubs
):
    stubs = composition_stubs
    duplicate = _prepared_program(duplicate=True)
    stubs.program = duplicate
    stubs.evidence = [_evidence(0, credit="hit-once")]

    async def execute_child(**kwargs):
        stubs.child_calls.append(kwargs["bound"].model.id)
        return stubs.evidence[0]

    async def stage(*args):
        stubs.stage_calls.append(args)
        return _runtime(duplicate, Decimal("4"), stubs.evidence)

    monkeypatch.setattr(qr_query_observation, "execute_deferred_observation", execute_child)
    monkeypatch.setattr('src.composition.scalar_operand_runtime.stage_and_combine_scalar_operands', stage)
    await _handle_selected(monkeypatch, duplicate)

    assert stubs.child_calls == [_ROOT_MODEL_ID]
    assert len(stubs.stage_calls) == 1
    assert stubs.credit_calls == ["hit-once"]


@pytest.mark.asyncio
async def test_selected_operands_pass_their_retained_route_decisions_in_order(
    monkeypatch, composition_stubs
):
    stubs = composition_stubs
    aggregate_decision = RouteDecision(
        route_type="aggregate",
        rewritten_query="SELECT aggregate",
        reason="fixture aggregate",
    )
    source_decision = RouteDecision(
        route_type="source",
        rewritten_query="SELECT source",
        reason="fixture source",
    )
    program = replace(
        stubs.program,
        operands=(
            replace(stubs.program.operands[0], decision=aggregate_decision),
            replace(stubs.program.operands[1], decision=source_decision),
        ),
    )

    response = await _handle_selected(monkeypatch, program)

    decisions = [call["decision"] for call in stubs.child_kwargs]
    assert len(decisions) == 2
    assert decisions[0] is program.operands[0].decision is aggregate_decision
    assert decisions[1] is program.operands[1].decision is source_decision
    assert response.rows == [{"answer": Decimal("3")}]


@pytest.mark.asyncio
async def test_staging_capacity_failure_does_not_finalize_or_credit(
    monkeypatch, composition_stubs
):
    stubs = composition_stubs

    async def fail_stage(*_args):
        raise WorkareaCapacityExceeded("capacity exhausted")

    monkeypatch.setattr('src.composition.scalar_operand_runtime.stage_and_combine_scalar_operands', fail_stage)
    with pytest.raises(HTTPException) as raised:
        await _handle_selected(monkeypatch, stubs.program)

    assert raised.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert stubs.finalize_calls == []
    assert stubs.retire_calls == []
    assert stubs.credit_calls == []


@pytest.mark.asyncio
async def test_a_receipt_that_cannot_be_built_does_not_fail_the_answer(monkeypatch, composition_stubs):
    """Bug-11321: the receipt is an internal log. The working tables are
    published with no receipt and nothing is retired."""
    stubs = composition_stubs
    monkeypatch.setattr('src.composition.composite_receipt.build_parent_composite_receipt_draft', lambda **_kwargs: (_ for _ in ()).throw(ValueError('bad parent draft')))

    await _handle_selected(monkeypatch, stubs.program)

    assert len(stubs.finalize_calls) == 1
    assert stubs.retire_calls == []


@pytest.mark.asyncio
async def test_finalize_failure_is_not_double_retired_and_credits_wait_for_commit(
    monkeypatch, composition_stubs
):
    stubs = composition_stubs

    async def fail_finalize(_usages, _draft):
        raise RuntimeDatabaseUnavailable("runtime database down")

    monkeypatch.setattr('shared.db.runtime_workarea.finalize_workarea_generations', fail_finalize)
    with pytest.raises(HTTPException) as raised:
        await _handle_selected(monkeypatch, stubs.program)

    assert raised.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert raised.value.detail["error_type"] == "runtime_database_unavailable"
    assert stubs.retire_calls == []
    assert stubs.credit_calls == []


@pytest.mark.asyncio
async def test_child_failure_is_not_recursive_and_does_not_stage_or_finalize(
    monkeypatch, composition_stubs
):
    stubs = composition_stubs

    async def fail_child(**_kwargs):
        raise HTTPException(status_code=502, detail="child failed")

    monkeypatch.setattr(qr_query_observation, "execute_deferred_observation", fail_child)
    with pytest.raises(HTTPException) as raised:
        await _handle_selected(monkeypatch, stubs.program)

    assert raised.value.status_code == 502
    assert getattr(raised.value, "_tessallite_failure_logged", False) is True
    assert stubs.stage_calls == []
    assert stubs.finalize_calls == []
    assert stubs.retire_calls == []


@pytest.mark.asyncio
async def test_selected_completion_timeout_refuses_before_workarea_reservation(
    monkeypatch, composition_stubs
):
    stubs = composition_stubs

    async def slow_child(**_kwargs):
        await asyncio.sleep(0.05)
        return stubs.evidence[0]

    monkeypatch.setattr(qr_query_observation, "execute_deferred_observation", slow_child)
    monkeypatch.setattr('shared.config.settings.get_settings', lambda: SimpleNamespace(RUNTIME_WORKAREA_ADMITTED_REQUEST_COMPLETION_MARGIN_SECONDS=0.001))
    with pytest.raises(HTTPException) as raised:
        await _handle_selected(monkeypatch, stubs.program)

    assert raised.value.status_code == status.HTTP_408_REQUEST_TIMEOUT
    assert raised.value.detail["error_type"] == "timeout"
    assert stubs.stage_calls == []
    assert stubs.finalize_calls == []
    assert stubs.retire_calls == []


@pytest.mark.asyncio
async def test_one_shared_request_id_reaches_staging_and_parent_draft(monkeypatch, composition_stubs):
    stubs = composition_stubs
    captured = {}

    async def stage(*args):
        captured["stage_request_id"] = args[2]
        return _runtime(stubs.program, Decimal("5"), stubs.evidence)

    def build(**kwargs):
        captured["draft_request_id"] = kwargs["request_id"]
        return SimpleNamespace(receipt_id=kwargs["receipt_id"])

    monkeypatch.setattr('src.composition.scalar_operand_runtime.stage_and_combine_scalar_operands', stage)
    monkeypatch.setattr('src.composition.composite_receipt.build_parent_composite_receipt_draft', build)
    await _handle_selected(monkeypatch, stubs.program)

    assert captured["stage_request_id"] == captured["draft_request_id"]


@pytest.mark.asyncio
async def test_row_aligned_dispatch_skips_nonconformed_child_and_returns_rows(
    monkeypatch, composition_stubs
):
    stubs = composition_stubs
    program = _row_program(non_conformed_index=1)
    stubs.program = program
    stubs.evidence = [_evidence(0, credit="hit-root")]
    child_calls = []

    async def execute_child(**kwargs):
        child_calls.append(kwargs["bound"].model.id)
        return stubs.evidence[0]

    async def stage(*args, max_result_rows):
        stubs.stage_calls.append(args)
        return _row_runtime(program, (stubs.evidence[0], None))

    monkeypatch.setattr(qr_query_observation, "execute_deferred_observation", execute_child)
    monkeypatch.setattr('src.composition.row_aligned_runtime.stage_and_combine_row_aligned_operands', stage)
    monkeypatch.setattr('src.composition.composite_receipt.build_parent_composite_receipt_draft', lambda **kwargs: SimpleNamespace(receipt_id=kwargs['receipt_id']))

    response = await _handle_selected(monkeypatch, program)

    assert child_calls == [_ROOT_MODEL_ID]
    assert response.rows == [{"region": 1, "answer": Decimal("4")}]
    assert response.columns == ["region", "answer"]
    assert response.route_type == "composite"
    assert response.execution_ms >= 0
    assert len(stubs.finalize_calls) == 1
    assert stubs.credit_calls == ["hit-root"]
    stubs.receipt_writer.assert_not_awaited()


@pytest.mark.asyncio
async def test_row_aligned_caller_limit_trims_final_rows_and_counts_delivered_rows(
    monkeypatch, composition_stubs
):
    stubs = composition_stubs
    program = _row_program()
    stubs.program = program
    captured = {}
    runtime = _row_runtime(program, (stubs.evidence[0], stubs.evidence[1]))
    runtime = replace(
        runtime,
        rows=(
            {"region": 1, "answer": Decimal("4")},
            {"region": 2, "answer": Decimal("5")},
        ),
        truncated=True,
        row_limit=1,
    )

    async def stage(*args, **kwargs):
        captured["stage_args"] = args
        captured["stage_kwargs"] = kwargs
        return runtime

    def build(**kwargs):
        captured["receipt_rows"] = kwargs["runtime"].rows
        return SimpleNamespace(receipt_id=kwargs["receipt_id"])

    telemetry = AsyncMock()
    monkeypatch.setattr('src.composition.row_aligned_runtime.stage_and_combine_row_aligned_operands', stage)
    monkeypatch.setattr('src.composition.composite_receipt.build_parent_composite_receipt_draft', build)
    monkeypatch.setattr(qr_query_success_log, "_record_success_telemetry", telemetry)

    response = await _handle_selected(monkeypatch, program, row_limit=1)

    assert response.rows == [{"region": 1, "answer": Decimal("4")}]
    assert response.rows_returned == 1
    assert response.truncated is True
    assert response.row_limit == 1
    assert captured["stage_kwargs"]["row_limit"] == 1
    assert captured["receipt_rows"] == tuple(response.rows)
    assert telemetry.await_args.kwargs["rows_returned"] == 1
    assert all("row_limit" not in call for call in stubs.child_kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "limit",
        "offset",
        "row_limit",
        "expected_regions",
        "expected_truncated",
        "expected_stage_kwargs",
        "expected_response_limit",
    ),
    [
        (2, 1, None, [2, 3], False, {"parent_offset": 1, "parent_limit": 2}, None),
        (
            3,
            1,
            1,
            [2],
            True,
            {"row_limit": 1, "parent_offset": 1, "parent_limit": 3},
            1,
        ),
        (
            2,
            1,
            5,
            [2, 3],
            False,
            {"row_limit": 5, "parent_offset": 1, "parent_limit": 2},
            None,
        ),
        (
            None,
            1,
            1,
            [2],
            True,
            {"row_limit": 1, "parent_offset": 1, "parent_limit": None},
            1,
        ),
        (0, None, None, [], False, {"parent_offset": 0, "parent_limit": 0}, None),
    ],
)
async def test_row_aligned_parent_window_applies_after_composition(
    monkeypatch,
    composition_stubs,
    limit,
    offset,
    row_limit,
    expected_regions,
    expected_truncated,
    expected_stage_kwargs,
    expected_response_limit,
):
    stubs = composition_stubs
    program = _row_program()
    stubs.program = program
    stubs.evidence = [_evidence(0), _evidence(1)]
    captured = {}
    runtime = replace(
        _row_runtime(program, stubs.evidence),
        rows=tuple(
            {"region": region, "answer": Decimal(str(region + 3))}
            for region in (1, 2, 3, 4)
        ),
    )

    async def stage(*_args, **kwargs):
        captured["stage_kwargs"] = kwargs
        return runtime

    def build(**kwargs):
        captured["receipt_rows"] = kwargs["runtime"].rows
        captured["result_rows_returned"] = kwargs["result_rows_returned"]
        return SimpleNamespace(receipt_id=kwargs["receipt_id"])

    monkeypatch.setattr('src.composition.row_aligned_runtime.stage_and_combine_row_aligned_operands', stage)
    monkeypatch.setattr('src.composition.composite_receipt.build_parent_composite_receipt_draft', build)

    response = await _handle_selected(
        monkeypatch,
        program,
        row_limit=row_limit,
        limit=limit,
        offset=offset,
    )

    assert [row["region"] for row in response.rows] == expected_regions
    assert response.columns == ["region", "answer"]
    assert response.rows_returned == len(expected_regions)
    assert response.truncated is expected_truncated
    assert response.row_limit == expected_response_limit
    assert captured["stage_kwargs"] == {
        "max_result_rows": source_row_limit(), **expected_stage_kwargs,
    }
    assert captured["receipt_rows"] == tuple(response.rows)
    assert captured["result_rows_returned"] == len(expected_regions)


@pytest.mark.asyncio
async def test_row_aligned_hard_result_cap_refuses_before_finalize_or_credit(
    monkeypatch, composition_stubs
):
    stubs = composition_stubs
    program = _row_program()

    async def fail_stage(*_args, **_kwargs):
        raise routes.ResultTooLargeError("Result exceeds 1 rows")

    monkeypatch.setattr('src.composition.row_aligned_runtime.stage_and_combine_row_aligned_operands', fail_stage)
    with pytest.raises(HTTPException) as raised:
        await _handle_selected(monkeypatch, program, row_limit=1)

    assert raised.value.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    assert stubs.finalize_calls == []
    assert stubs.credit_calls == []


@pytest.mark.asyncio
async def test_row_aligned_result_limit_uses_ordinary_413_contract(
    monkeypatch, composition_stubs
):
    program = _row_program()

    async def fail_stage(*_args, max_result_rows):
        raise routes.ResultTooLargeError("Result exceeds 1 rows")

    monkeypatch.setattr('src.composition.row_aligned_runtime.stage_and_combine_row_aligned_operands', fail_stage)
    with pytest.raises(HTTPException) as raised:
        await _handle_selected(monkeypatch, program)

    assert raised.value.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    assert "Result exceeds 1 rows" in str(raised.value.detail)


@pytest.mark.asyncio
async def test_row_aligned_full_workarea_refuses_before_any_source_operand_runs(
    monkeypatch, composition_stubs
):
    """Bug-10473: a known-full runtime workarea refuses with the runtime
    capacity error before any cold operand executes on its source.

    Test escape: staging reserved only after every cold operand had executed
    and buffered its rows; no test asserted the order. Tier: T1."""
    stubs = composition_stubs
    program = _row_program()
    admission = AsyncMock(
        side_effect=WorkareaBusy("runtime workarea byte capacity is exhausted")
    )
    monkeypatch.setattr(get_settings(), "RUNTIME_WORKAREA_BUSY_WAIT_SECONDS", 0)
    monkeypatch.setattr('src.composition.row_aligned_runtime.assert_workarea_admits_cold_operands', admission)

    with pytest.raises(HTTPException) as raised:
        await _handle_selected(monkeypatch, program)

    assert raised.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert raised.value.detail["error_type"] == "runtime_workarea_capacity"
    assert "Try again" in raised.value.detail["message"]
    # Two conforming operands, none warm: both are cold.
    assert admission.await_args.args == (2, 2)
    assert stubs.child_calls == []
    assert stubs.stage_calls == []
    assert stubs.finalize_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("routes_used, reused, expected", [
    (("aggregate", "pocket"), False, "hit"),
    (("aggregate", "source"), False, "partial"),
    (("source", "source"), False, "miss"),
    (("source", "source"), True, "hit"),
])
async def test_composite_execute_exposes_the_operand_acceleration_outcome(
    monkeypatch, composition_stubs, routes_used, reused, expected, grouped,
):
    """F5 / Bug-12380: execution reports the same outcome as operand logs."""
    for child, route_type in zip(composition_stubs.evidence, routes_used):
        child.decision.route_type = route_type
        if reused:
            child.reused_generation = SimpleNamespace()
    program = _row_program() if grouped else composition_stubs.program
    if grouped:
        async def stage(*args, **kwargs):
            return _row_runtime(program, composition_stubs.evidence)
        monkeypatch.setattr('src.composition.row_aligned_runtime.stage_and_combine_row_aligned_operands', stage)
    response = await _handle_selected(monkeypatch, program)
    assert response.acceleration == expected
    assert response.route_type == "composite"


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["scalar", "row_aligned"])
async def test_bug12544_composite_metrics_count_only_physical_operands(monkeypatch, composition_stubs, shape):
    from prometheus_client import CollectorRegistry, Counter, Histogram
    from shared import metrics as shared_metrics

    registry = CollectorRegistry()
    labels = ("tenant", "project", "model_name")
    metrics = {
        "QUERY_ROUTED_COUNT": Counter("test_routed", "routed", ["routed_to"], registry=registry),
        "MODEL_QUERY_COUNT": Counter("test_count", "count", [*labels, "protocol", "route_type"], registry=registry),
        "MODEL_QUERY_DURATION": Histogram("test_duration", "duration", labels, registry=registry),
        "MODEL_BYTES_PROCESSED": Counter("test_bytes", "bytes", labels, registry=registry),
        "MODEL_ROWS_RETURNED": Counter("test_rows", "rows", labels, registry=registry),
    }
    for name, metric in metrics.items():
        monkeypatch.setattr(shared_metrics, name, metric)
    log = AsyncMock()
    monkeypatch.setattr('src.logging.query_logger.log_query', log)
    monkeypatch.setattr(qr_logger, "audit", AsyncMock())
    monkeypatch.setattr(qr_query_log_client_kinds, "is_optimizer_workload", lambda **kwargs: False)
    monkeypatch.setattr(qr_query_success_log, "_record_success_telemetry", record_success_telemetry)
    program = composition_stubs.program if shape == "scalar" else _row_program()
    if shape == "row_aligned":
        async def stage(*args, max_result_rows):
            return _row_runtime(program, composition_stubs.evidence)
        monkeypatch.setattr('src.composition.row_aligned_runtime.stage_and_combine_row_aligned_operands', stage)
    for child in composition_stubs.evidence:
        child.decision.route_type = "source"
    for operand in program.operands:
        operand.bound.logical_query.query_fingerprint = "test-child-fingerprint"
    await _handle_selected(monkeypatch, program)
    assert log.await_count == 3
    assert [c.kwargs["decision"].route_type for c in log.await_args_list] == ["source", "source", "composite"]

    def total(name):
        return sum(sample.value for metric in registry.collect() for sample in metric.samples if sample.name == name)

    assert total("test_routed_total") == 2
    assert total("test_count_total") == 2
    assert total("test_duration_count") == 2
    assert total("test_bytes_total") == sum(child.bytes_processed for child in composition_stubs.evidence)
    assert total("test_rows_total") == sum(len(child.rows) for child in composition_stubs.evidence)
