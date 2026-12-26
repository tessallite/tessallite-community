"""Focused guards for parent composite receipt construction and retrieval."""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from datetime import datetime, timezone
from types import SimpleNamespace
from dataclasses import replace
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from shared.db.runtime import ExecutionReceiptDraft
from shared.db.runtime import receipt_content_hash
from shared.db.runtime_workarea import WorkareaColumn, WorkareaReservation, WorkareaUsage
from src.composition.composite_receipt import build_parent_composite_receipt_draft
from src.composition.scalar_operand_runtime import ScalarOperandRuntimeResult
from src.composition.row_aligned_runtime import RowAlignedRuntimeResult
from src.composition.semantic_program import (
    PreparedCombineReference,
    PreparedSemanticAlignment,
    PreparedSemanticOperand,
    PreparedSemanticProgram,
)
from src.ir.logical_query import LogicalFilter, LogicalQuery
from result_fakes import ScalarResult


_TENANT = "acme"
_PROJECT_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
_PARENT_MODEL_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
_MODEL_A = uuid.UUID("33333333-3333-4333-8333-333333333333")
_MODEL_B = uuid.UUID("44444444-4444-4444-8444-444444444444")
_REQUEST_ID = uuid.UUID("55555555-5555-4555-8555-555555555555")
_ROOT_PERSONA_ID = uuid.UUID("88888888-8888-4888-8888-888888888888")
_PARENT_RECEIPT_ID = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")


def _child_payload(model_id, persona_id, step_id, *, nested=False):
    payload = {
        "schema_version": 1,
        "scope": {
            "tenant_id": _TENANT,
            "project_id": str(_PROJECT_ID),
            "model_id": str(model_id),
        },
        "binding": {
            "deployed_version_id": None,
            "measures": [],
            "filter_measures": [],
            "dimensions": [],
            "filter_dimensions": [],
            "grain": [],
            "where_dimensions": [],
            "where_dimension_ids": [],
            "derived_expressions": [],
        },
        "security": {
            "persona_id": str(persona_id) if persona_id else None,
            "rule_ids": [f"rule-{model_id}"],
            "policy_hash": "policy-hash",
            "default_filters": {},
        },
        "request": {
            "protocol": "jdbc",
            "fingerprint": "child-fingerprint",
            "measure_names": [],
            "dimension_names": [],
            "filters": [],
            "measure_filters": [],
            "select_expressions": [],
            "resolved_parameters": {},
            "has_unresolvable_where": False,
            "grain": [],
            "order_by": [],
            "limit": 1,
            "offset": None,
        },
        "route": {
            "type": "source",
            "cache_status": None,
            "origin_receipt_id": None,
            "aggregate_id": None,
            "pocket_id": None,
            "reason_sha256": None,
            "rewritten_query_sha256": None,
        },
        "observation": {
            "step": {
                "step_id": str(step_id),
                "kind": "source",
                "status": "succeeded",
                "source_observation_ids": [],
                "materialization_generation": None,
            },
            "elapsed_ms": 7,
            "rows_returned": 1,
            "bytes_processed": 12,
            "columns": ["__tessallite_operand_value"],
            "source": None,
            "materialization_generation": None,
            "origin": None,
        },
    }
    if nested:
        payload["nested"] = {"children": []}
    return payload


def _child(model_id, index, *, nested=False, decision_step=None, draft_model_id=None):
    persona_id = _ROOT_PERSONA_ID if model_id == _PARENT_MODEL_ID else uuid.UUID(int=100 + index)
    step_id = uuid.UUID(int=300 + index)
    draft = ExecutionReceiptDraft(
        tenant_id=_TENANT,
        project_id=_PROJECT_ID,
        model_id=draft_model_id or model_id,
        user_identity="analyst@acme.test",
        protocol="jdbc",
        client_kind="agent",
        persona_id=persona_id,
        payload=_child_payload(
            draft_model_id or model_id,
            persona_id,
            step_id,
            nested=nested,
        ),
    )
    evidence = SimpleNamespace(
        bound=SimpleNamespace(),
        decision=SimpleNamespace(step_id=decision_step or step_id),
        rows=({"__tessallite_operand_value": Decimal(index + 1)},),
        columns=("__tessallite_operand_value",),
        persona=SimpleNamespace(id=persona_id),
        elapsed_ms=7,
        bytes_processed=12,
        receipt_draft=draft,
    )
    return evidence


def _prepared(model_id, index):
    operand_id = uuid.UUID(int=10 + index)
    measure_id = uuid.UUID(int=20 + index)
    return PreparedSemanticOperand(
        operand_ids=(str(operand_id),),
        model_id=str(model_id),
        fact_group_id=str(uuid.UUID(int=30 + index)),
        measure_id=str(measure_id),
        measure_name=f"measure_{index}",
        aggregation="sum",
        logical_query=SimpleNamespace(),
        bound=SimpleNamespace(),
        decision=SimpleNamespace(),
        persona=None,
        canonical_description={
            "model_id": str(model_id),
            "measure_id": str(measure_id),
            "stable": True,
        },
        operand_hash=(f"{index + 1:064x}"),
    )


def _program(*, duplicate=False):
    model_ids = (_PARENT_MODEL_ID,) if duplicate else (_PARENT_MODEL_ID, _MODEL_B)
    operands = tuple(_prepared(model_id, index) for index, model_id in enumerate(model_ids))
    if duplicate:
        duplicate_operand_id = str(uuid.UUID(int=999))
        operands = (replace(
            operands[0],
            operand_ids=(operands[0].operand_ids[0], duplicate_operand_id),
        ),)
    declared_operands = [
        {"id": item.operand_ids[0], "model_id": item.model_id}
        for item in operands
    ]
    if duplicate:
        declared_operands.append({
            "id": str(uuid.UUID(int=999)),
            "model_id": operands[0].model_id,
        })
    refs = (
        PreparedCombineReference(
            operand_id=operands[0].operand_ids[0],
            measure_id=operands[0].measure_id,
            prepared_operand_index=0,
        ),
        PreparedCombineReference(
            operand_id=(
                operands[0].operand_ids[1]
                if duplicate
                else operands[1].operand_ids[0]
            ),
            measure_id=operands[0 if duplicate else 1].measure_id,
            prepared_operand_index=0 if duplicate else 1,
        ),
    )
    return PreparedSemanticProgram(
        selected=SimpleNamespace(
            model=SimpleNamespace(
                id=_PARENT_MODEL_ID,
                project_id=_PROJECT_ID,
                deployed_version_id=uuid.UUID("66666666-6666-4666-8666-666666666666"),
            ),
            declaration={"id": str(uuid.UUID("77777777-7777-4777-8777-777777777777"))},
            semantic_program={
                "kind": "composite_measure",
                "operands": declared_operands,
                "combine": {"op": "add"},
                "output": {
                    "shape": "scalar",
                    "columns": [{"name": "value", "data_type": "numeric"}],
                },
            },
        ),
        operands=operands,
        combine_refs=refs,
        combine_operator="add",
    )


@pytest.mark.parametrize("same_group", [False, True])
def test_same_model_children_retain_each_group_policy_and_reject_intragroup_disagreement(same_group):
    """Bug-11150: a receipt preserves scoped child proofs without a parent grant."""
    program = _program()
    second = replace(program.operands[1], model_id=str(_PARENT_MODEL_ID),
                     fact_group_id=program.operands[0].fact_group_id if same_group else program.operands[1].fact_group_id)
    program = replace(program, operands=(program.operands[0], second))
    evidence = (_child(_PARENT_MODEL_ID, 0), _child(_PARENT_MODEL_ID, 1))
    evidence[1].receipt_draft.payload["security"]["rule_ids"] = ["budget-rule"]
    evidence[1].receipt_draft.payload["security"]["policy_hash"] = "budget-policy"
    if same_group:
        with pytest.raises(ValueError, match="disagrees within its fact group"):
            _build(program, _runtime(program, evidence))
    else:
        payload = _build(program, _runtime(program, evidence)).validate()
        assert payload["security"]["rule_ids"] == ["budget-rule", f"rule-{_PARENT_MODEL_ID}"]
        assert payload["children"][0]["payload"]["security"]["rule_ids"] == [f"rule-{_PARENT_MODEL_ID}"]
        assert payload["children"][1]["payload"]["security"]["rule_ids"] == ["budget-rule"]


def _reservation(model_id, origin_id):
    generation_id = uuid.uuid4()
    return WorkareaReservation(
        generation_id=generation_id,
        relation_name=f"operand_{generation_id.hex}",
        tenant_id=_TENANT,
        project_id=_PROJECT_ID,
        model_id=model_id,
        request_id=_REQUEST_ID,
        origin_step_id=origin_id,
        reserved_bytes=100,
        row_limit=1,
        byte_limit=100,
        insert_batch_rows=1,
    )


def _runtime(program, evidence, *, output_value=Decimal("3")):
    # Evidence order is the prepared-operand order; the origin IDs are stored
    # in each child draft's observation step.
    reservations = tuple(
        _reservation(
            uuid.UUID(prepared.model_id),
            uuid.UUID(str(child.decision.step_id)),
        )
        for prepared, child in zip(program.operands, evidence, strict=True)
    )
    return ScalarOperandRuntimeResult(
        output_value=output_value,
        output_column=WorkareaColumn("value", "NUMERIC"),
        reservations=reservations,
        usages={
            item.generation_id: WorkareaUsage(row_count=1, byte_count=10)
            for item in reservations
        },
        evidence=tuple(evidence),
        staging_elapsed_ms=10,
        combine_elapsed_ms=3,
        output_descriptors=({"name": "value", "data_type": "NUMERIC", "source": None},),
    )


def _row_program(*, non_conformed_index=None):
    base = _program()
    conformed_id = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    output_key = PreparedSemanticAlignment(
        conformed_dimension_id=str(conformed_id),
        grain_rank=0,
        binding_id=None,
        dimension_id=None,
        key_column_id=None,
        key_column_name=None,
        key_data_type="INTEGER",
        key_table_id=None,
        compatibility="exact",
        model_id=None,
        fact_group_id=None,
        dimension_name=None,
        semantic_key="region",
        is_conformed=True,
    )
    operands = tuple(
        replace(
            operand,
            alignment=(
                replace(
                    output_key,
                    binding_id=str(uuid.UUID(int=500 + index)),
                    dimension_id=str(uuid.UUID(int=600 + index)),
                    key_column_id=str(uuid.UUID(int=700 + index)),
                    key_column_name="region_id",
                    key_table_id=str(uuid.UUID(int=800 + index)),
                    model_id=operand.model_id,
                    fact_group_id=operand.fact_group_id,
                    dimension_name="region_id",
                    is_conformed=index != non_conformed_index,
                    compatibility=(
                        "exact" if index != non_conformed_index else "non_conformed"
                    ),
                ),
            ),
            non_conformed=index == non_conformed_index,
        )
        for index, operand in enumerate(base.operands)
    )
    declaration = base.selected.semantic_program
    declaration["kind"] = "table_program"
    declaration["operands"] = [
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
    ]
    declaration["output"] = {
        "shape": "row_aligned",
        "columns": [{"name": "value", "data_type": "numeric", "source": None}],
        "alignment": [{"conformed_dimension_id": str(conformed_id), "grain_rank": 0}],
    }
    return replace(
        base,
        operands=operands,
        output_alignment=(output_key,),
    )


def _row_runtime(program, evidence):
    conforming_indices = tuple(
        index
        for index, operand in enumerate(program.operands)
        if not operand.non_conformed
    )
    reservations = tuple(
        _reservation(
            uuid.UUID(program.operands[index].model_id),
            uuid.UUID(str(evidence[index].decision.step_id)),
        )
        for index in conforming_indices
    )
    usages = {
        item.generation_id: WorkareaUsage(row_count=1, byte_count=20)
        for item in reservations
    }
    return RowAlignedRuntimeResult(
        rows=({"region": 1, "value": Decimal("3")},),
        columns=("region", "value"),
        output_column=WorkareaColumn("value", "NUMERIC"),
        reservations=reservations,
        reservation_indices=conforming_indices,
        usages=usages,
        usage_by_operand_index={
            index: usages[reservations[position].generation_id]
            for position, index in enumerate(conforming_indices)
        },
        evidence=tuple(evidence),
        staging_elapsed_ms=10,
        combine_elapsed_ms=3,
        output_descriptors=({"name": "value", "data_type": "NUMERIC", "source": None},),
    )


def _sourced(operand, name):
    return {"name": name, "data_type": "NUMERIC", "source": {
        "operand_id": operand.operand_ids[0], "measure_id": operand.measure_id,
    }}


def _multi_output_row_program():
    program = _row_program()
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


def _multi_output_row_runtime(program, evidence):
    runtime = _row_runtime(program, evidence)
    return replace(
        runtime,
        rows=({
            "region": 1,
            "actual_sales": Decimal("12.00"),
            "budget": Decimal("5.00"),
            "variance": Decimal("7.00"),
        },),
        columns=("region", "actual_sales", "budget", "variance"),
        output_column=WorkareaColumn("variance", "NUMERIC"),
        output_descriptors=(
            _sourced(program.operands[0], "actual_sales"),
            _sourced(program.operands[1], "budget"),
            {"name": "variance", "data_type": "NUMERIC", "source": None},
        ),
    )


def _sourced_only_row_program():
    """Ordinary separate-FactGroup shape: sourced measure columns, no calculated."""
    program = _multi_output_row_program()
    program.selected.semantic_program["output"]["columns"] = [
        column
        for column in program.selected.semantic_program["output"]["columns"]
        if column.get("source") is not None
    ]
    program = replace(
        program,
        requested_output_columns=("actual_sales", "budget"),
    )
    return program


def _sourced_only_row_runtime(program, evidence):
    runtime = _row_runtime(program, evidence)
    return replace(
        runtime,
        rows=({
            "region": 1,
            "actual_sales": Decimal("12.00"),
            "budget": Decimal("5.00"),
        },),
        columns=("region", "actual_sales", "budget"),
        output_column=WorkareaColumn("actual_sales", "NUMERIC"),
        output_descriptors=(
            _sourced(program.operands[0], "actual_sales"),
            _sourced(program.operands[1], "budget"),
        ),
    )



def _parent_query(*, limit=None, offset=None, filters=None):
    return LogicalQuery(
        model_id=str(_PARENT_MODEL_ID),
        protocol="jdbc",
        raw_query="SELECT 1",
        requested_measures=[],
        requested_dimensions=[],
        filters=list(filters or []),
        grain=[],
        order_by=[],
        limit=limit,
        offset=offset,
        query_fingerprint="parent-fingerprint",
    )


def _build(
    program,
    runtime,
    *,
    parent_limit=None,
    parent_offset=None,
    parent_filters=None,
    **kwargs,
):
    kwargs.setdefault("receipt_id", _PARENT_RECEIPT_ID)
    kwargs.setdefault("total_elapsed_ms", 30)
    return build_parent_composite_receipt_draft(
        program=program,
        runtime=runtime,
        parent_logical_query=_parent_query(
            limit=parent_limit,
            offset=parent_offset,
            filters=parent_filters,
        ),
        tenant_id=_TENANT,
        user_identity="analyst@acme.test",
        client_kind="agent",
        root_persona=SimpleNamespace(
            id=_ROOT_PERSONA_ID,
            default_filters={},
            bypass_row_security=False,
            includes_hidden_columns=False,
        ),
        request_id=_REQUEST_ID,
        parent_step_id=uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
        **kwargs,
    )


def _measure_program(operand_count=3):
    model_ids = (_PARENT_MODEL_ID, _MODEL_B, uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"))
    operands = tuple(_prepared(model_id, index) for index, model_id in enumerate(model_ids[:operand_count]))
    declared_operands = [
        {
            "id": operand.operand_ids[0],
            "name": f"operand-{index}",
            "model_id": operand.model_id,
            "fact_group_id": operand.fact_group_id,
            "measure_ids": [operand.measure_id],
            "dimension_bindings": [],
        }
        for index, operand in enumerate(operands)
    ]
    refs = tuple(
        PreparedCombineReference(
            operand_id=operand.operand_ids[0],
            measure_id=operand.measure_id,
            prepared_operand_index=index,
        )
        for index, operand in enumerate(operands)
    )
    return PreparedSemanticProgram(
        selected=SimpleNamespace(
            model=SimpleNamespace(
                id=_PARENT_MODEL_ID,
                project_id=_PROJECT_ID,
                deployed_version_id=uuid.UUID("66666666-6666-4666-8666-666666666666"),
            ),
            declaration={"id": str(uuid.UUID("77777777-7777-4777-8777-777777777777"))},
            semantic_program={
                "kind": "composite_measure",
                "operands": declared_operands,
                "combine": {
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
                },
                "output": {
                    "shape": "measure",
                    "columns": [{
                        "name": "value",
                        "data_type": "numeric",
                        "source": {
                            "operand_id": operands[0].operand_ids[0],
                            "measure_id": operands[0].measure_id,
                        },
                    }],
                    "alignment": [],
                },
            },
        ),
        operands=operands,
        combine_refs=refs,
        combine_operator="sum",
    )


def _noncontiguous_measure_program():
    program = _measure_program(operand_count=2)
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
        "name": "operand-0-copy",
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


def _parent_row(draft):
    return SimpleNamespace(
        receipt_id=draft.receipt_id,
        tenant_id=_TENANT,
        project_id=_PROJECT_ID,
        model_id=_PARENT_MODEL_ID,
        user_identity="analyst@acme.test",
        persona_id=_ROOT_PERSONA_ID,
        protocol="jdbc",
        client_kind="agent",
        canonical_hash=receipt_content_hash(
            draft.canonical_identity(draft.payload)
        ),
        payload=draft.payload,
        created_at=datetime.now(timezone.utc),
    )


class _EmptyReceiptDb:
    class _Rows:
        def scalars(self):
            # Bug-9012: scalars() must return a separate ScalarResult, not self.
            return ScalarResult([])

        def all(self):
            return []

    async def execute(self, _statement):
        return self._Rows()


async def _tenant_db(db):
    yield db


def _route_model(model_id):
    return SimpleNamespace(id=model_id, project_id=_PROJECT_ID)



@pytest.mark.asyncio
async def test_parent_draft_preserves_two_children_and_generation_evidence():
    program = _program()
    evidence = (_child(_PARENT_MODEL_ID, 0), _child(_MODEL_B, 1))
    draft = _build(program, _runtime(program, evidence))
    payload = draft.validate()

    assert payload["route"]["type"] == "composite"
    assert payload["route"]["kind"] == "local_composite"
    assert payload["binding"]["measures"] == []
    assert payload["binding"]["dimensions"] == []
    assert payload["binding"]["semantic_program_hash"]
    assert len(payload["binding"]["operands"]) == 2
    assert len(payload["children"]) == 2
    assert payload["children"][0]["identity"]["model_id"] == str(_PARENT_MODEL_ID)
    assert payload["children"][1]["identity"]["persona_id"] == str(evidence[1].persona.id)
    assert payload["children"][0]["payload"]["security"]["rule_ids"] == [
        f"rule-{_PARENT_MODEL_ID}"
    ]
    assert payload["children"][1]["payload"]["security"]["rule_ids"] == [
        f"rule-{_MODEL_B}"
    ]
    assert payload["observation"]["generations"][0]["origin_step_id"] == str(
        uuid.UUID(str(evidence[0].decision.step_id))
    )
    assert payload["observation"]["child_steps"][1]["generation_id"] == payload[
        "observation"
    ]["generations"][1]["generation_id"]
    assert payload["observation"]["staging_elapsed_ms"] == 10
    assert payload["observation"]["combine_elapsed_ms"] == 3
    assert "output_value" not in payload["observation"]
    assert "value" not in payload["observation"]


def test_parent_draft_records_parent_window_and_final_row_count():
    program = _program()
    evidence = (_child(_PARENT_MODEL_ID, 0), _child(_MODEL_B, 1))
    draft = _build(
        program,
        _runtime(program, evidence),
        parent_limit=0,
        parent_offset=1,
        result_rows_returned=0,
    )
    payload = draft.validate()

    assert payload["request"]["limit"] == 0
    assert payload["request"]["offset"] == 1
    assert payload["observation"]["rows_returned"] == 0
    # Bug-10562: the daily purge deletes receipts without this marker.
    assert payload["request"]["has_complex_sql"] is False


def test_parent_draft_contains_no_rows_values_sql_or_relation_names():
    program = _program()
    evidence = (_child(_PARENT_MODEL_ID, 0), _child(_MODEL_B, 1))
    payload = _build(program, _runtime(program, evidence)).payload
    forbidden_keys = {
        "raw_query",
        "sql",
        "routed_sql",
        "source_sql",
        "rows",
        "result_rows",
        "output_value",
        "relation_name",
        "relation_names",
        "secrets",
        "credentials",
    }

    def walk(value):
        if isinstance(value, dict):
            for key, nested in value.items():
                yield str(key)
                yield from walk(nested)
        elif isinstance(value, list):
            for nested in value:
                yield from walk(nested)

    assert forbidden_keys.isdisjoint(set(walk(payload)))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "nested",
        "mismatched_model",
        "mismatched_step",
    ],
)
async def test_child_structure_and_identity_mismatches_fail_closed(case):
    program = _program()
    if case == "nested":
        evidence = (
            _child(_PARENT_MODEL_ID, 0, nested=True),
            _child(_MODEL_B, 1),
        )
    elif case == "mismatched_model":
        evidence = (
            _child(_PARENT_MODEL_ID, 0, draft_model_id=_MODEL_B),
            _child(_MODEL_B, 1),
        )
    else:
        evidence = (
            _child(_PARENT_MODEL_ID, 0, decision_step=uuid.uuid4()),
            _child(_MODEL_B, 1),
        )
    with pytest.raises(ValueError):
        _build(program, _runtime(program, evidence))


def test_timing_must_fit_parent_total_and_output_descriptor_is_pinned():
    program = _program()
    evidence = (_child(_PARENT_MODEL_ID, 0), _child(_MODEL_B, 1))
    runtime = _runtime(program, evidence)
    with pytest.raises(ValueError, match="durations exceed total"):
        build_parent_composite_receipt_draft(
            program=program,
            runtime=runtime,
            parent_logical_query=_parent_query(),
            tenant_id=_TENANT,
            user_identity="analyst@acme.test",
            client_kind="agent",
            root_persona=None,
            total_elapsed_ms=2,
            request_id=_REQUEST_ID,
        )


def test_builder_requires_runtime_measured_staging_and_combine_timing():
    program = _program()
    evidence = (_child(_PARENT_MODEL_ID, 0), _child(_MODEL_B, 1))
    runtime = _runtime(program, evidence)
    with pytest.raises(ValueError, match="runtime staging_elapsed_ms"):
        _build(program, replace(runtime, staging_elapsed_ms=-1))


def _composite_fixture():
    program = _program()
    evidence = (_child(_PARENT_MODEL_ID, 0), _child(_MODEL_B, 1))
    runtime = _runtime(program, evidence)
    draft = _build(program, runtime)
    return program, evidence, runtime, draft, _parent_row(draft)


def test_row_aligned_parent_receipt_accepts_prepared_alignment_subset():
    program = _row_program()
    program.selected.semantic_program["output"]["alignment"].append({
        "conformed_dimension_id": str(
            uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaab")
        ),
        "grain_rank": 0,
    })
    evidence = (_child(_PARENT_MODEL_ID, 0), _child(_MODEL_B, 1))
    draft = _build(program, _row_runtime(program, evidence), total_elapsed_ms=50)
    payload = draft.validate()

    assert len(payload["binding"]["output"]["alignment"]) == 1
    assert payload["observation"]["columns"] == ["region", "value"]


def test_row_aligned_parent_receipt_stamps_conformed_filter_identity():
    """M5 write: parent filters carry conformed_dimension_id, not invented root dims."""
    program = _row_program()
    evidence = (_child(_PARENT_MODEL_ID, 0), _child(_MODEL_B, 1))
    draft = _build(
        program,
        _row_runtime(program, evidence),
        parent_filters=[
            LogicalFilter(dimension_name="region", operator="eq", value=101),
        ],
    )
    payload = draft.validate()
    assert payload["request"]["filters"] == [{
        "dimension_name": "region",
        "operator": "eq",
        "value": 101,
        "like_escape": None,
        "conformed_dimension_id": program.output_alignment[0].conformed_dimension_id,
    }]
    assert payload["binding"]["filter_dimensions"] == []
    assert payload["binding"]["dimensions"] == []


def _complex_child_observation():
    from src.composition.composite_receipt import capture_complex_child_receipts, observe_complex_child_receipt

    version = uuid.uuid4()
    draft = _child(_PARENT_MODEL_ID, 0).receipt_draft
    payload = deepcopy(draft.payload)
    payload["binding"].update(deployed_version_id=str(version), deploy_epoch=4)
    receipt = SimpleNamespace(
        tenant_id=draft.tenant_id, project_id=draft.project_id, model_id=draft.model_id,
        user_identity=draft.user_identity, protocol=draft.protocol, client_kind=draft.client_kind,
        persona_id=draft.persona_id, receipt_id=uuid.uuid4(), payload=payload,
    )
    with capture_complex_child_receipts() as observations:
        observe_complex_child_receipt(receipt)
    part = SimpleNamespace(receipt_id=str(receipt.receipt_id),
        executed_deployed_version_id=str(version), executed_deploy_epoch=4)
    scope = dict(model=SimpleNamespace(id=_PARENT_MODEL_ID, project_id=_PROJECT_ID,
        deployed_version_id=version, deploy_epoch=4), tenant_id=_TENANT,
        user_identity=draft.user_identity, protocol=draft.protocol, client_kind=draft.client_kind,
        persona=SimpleNamespace(id=draft.persona_id), columns=["total"])
    return receipt, part, observations, scope


def test_complex_parent_retains_verified_child_binding_and_policy():
    """Bug-12551/Bug-12388: a parent links actual immutable child audit evidence."""
    from src.composition.composite_receipt import build_complex_parent_origin

    receipt, part, observations, scope = _complex_child_observation()
    receipt.payload["security"]["policy_hash"] = "later-object-mutation"
    origin = build_complex_parent_origin(parts=[part], observations=observations, **scope)
    child = origin["children"][0]
    assert child["identity"]["receipt_id"] == part.receipt_id
    assert child["payload"]["binding"]["deployed_version_id"] == part.executed_deployed_version_id
    assert child["payload"]["security"]["policy_hash"] == "policy-hash"
    assert origin["output_positions"] == [{"position": 0, "name": "total"}]
    assert origin["policy_hash"] == receipt_content_hash(["policy-hash"])
    with pytest.raises(ValueError, match="deployment"):
        build_complex_parent_origin(parts=[part], observations=observations,
            **{**scope, "model": SimpleNamespace(id=_PARENT_MODEL_ID, project_id=_PROJECT_ID,
                deployed_version_id=uuid.uuid4(), deploy_epoch=4)})


def test_complex_parent_keeps_missing_best_effort_child_receipt_missing():
    """Bug-12551/Bug-12388: missing logging is not a fabricated bind or policy."""
    from src.composition.composite_receipt import build_complex_parent_origin

    _, part, _, scope = _complex_child_observation()
    part.receipt_id = None
    origin = build_complex_parent_origin(parts=[part], observations=[None], **scope)
    assert origin["children"] == [{"part_index": 0, "identity": {"receipt_id": None}, "payload": None}]
    assert origin["binding_fingerprint"] is None
    assert origin["policy_hash"] is None
