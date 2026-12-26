"""Assemble redacted child provenance for composite execution's internal log.

Selected programs and complex SQL share child identity/security validation.
This owner never executes queries, publishes working tables or grants access.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import Any

from shared.db.runtime import ExecutionReceiptDraft, receipt_content_hash
from shared.db.runtime_workarea import WorkareaColumn, WorkareaReservation, WorkareaUsage
from src.composition.semantic_expression import SUPPORTED_NUMERIC_OPERATORS
from src.composition.row_aligned_runtime import RowAlignedRuntimeResult
from src.composition.scalar_operand_runtime import ScalarOperandRuntimeResult
from src.composition.semantic_program import PreparedSemanticOperand, PreparedSemanticProgram
from src.receipts import _json_safe, retained_result_scope_fingerprint


_PROGRAM_HASH_FIELDS = ("kind", "operands", "combine", "output")


def _refuse(detail: str) -> ValueError:
    return ValueError(f"The composite receipt cannot be built: {detail}")


def _uuid(value: Any, *, field: str) -> uuid.UUID:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise _refuse(f"{field} is not a valid UUID") from exc


def _uuid_text(value: Any, *, field: str) -> str:
    return str(_uuid(value, field=field))


def _optional_uuid_text(value: Any, *, field: str) -> str | None:
    if value is None:
        return None
    return _uuid_text(value, field=field)


def _nonnegative_int(value: Any, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _refuse(f"{field} must be a non-negative integer")
    return value


def _canonical_program_hash(program: Mapping[str, Any]) -> str:
    selected = {key: program.get(key) for key in _PROGRAM_HASH_FIELDS}
    try:
        encoded = json.dumps(
            selected,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise _refuse("the selected semantic-program declaration is not canonical JSON") from exc
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def composite_retained_result_scope_fingerprint(
    program: PreparedSemanticProgram, root_persona: Any,
) -> str | None:
    """Parent population identity; each physical child proves its own RLS."""
    root_scope = retained_result_scope_fingerprint(
        model=program.selected.model, persona=root_persona, compiled=None,
    )
    if root_scope is None:
        return None
    return hashlib.sha256(json.dumps({
        "root_scope": root_scope,
        "program": _canonical_program_hash(program.selected.semantic_program),
        "fact_groups": sorted({(item.model_id, item.fact_group_id) for item in program.operands}),
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _contains_key(value: Any, target: str) -> bool:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if str(key).casefold() == target:
                return True
            if _contains_key(nested, target):
                return True
    elif isinstance(value, (list, tuple)):
        return any(_contains_key(nested, target) for nested in value)
    return False


def _persona_identity(persona: Any) -> str | None:
    return _optional_uuid_text(getattr(persona, "id", None), field="persona_id")


def _child_step_id(evidence: Any, payload: Mapping[str, Any]) -> str:
    observation = payload.get("observation")
    if not isinstance(observation, Mapping):
        raise _refuse("child receipt observation evidence is malformed")
    step = observation.get("step")
    if not isinstance(step, Mapping):
        raise _refuse("child receipt step evidence is malformed")
    payload_step = _uuid_text(step.get("step_id"), field="child step_id")
    decision_step = _uuid_text(
        getattr(getattr(evidence, "decision", None), "step_id", None),
        field="child decision step_id",
    )
    if payload_step != decision_step:
        raise _refuse("child receipt and decision step IDs disagree")
    return payload_step


def _runtime_output(
    runtime: ScalarOperandRuntimeResult | RowAlignedRuntimeResult,
) -> tuple[WorkareaColumn, list[dict[str, Any]]]:
    """The output column and descriptors the engine validated for this answer.

    The engine's contract (``row_aligned_contract.validate_program``) owns the
    declaration checks; the receipt records its result and checks nothing twice.
    """
    output_column = getattr(runtime, "output_column", None)
    descriptors = getattr(runtime, "output_descriptors", None)
    if not isinstance(output_column, WorkareaColumn):
        raise _refuse("the composite runtime result has no typed output column")
    if not isinstance(descriptors, tuple) or not descriptors:
        raise _refuse("the composite runtime result has no validated output columns")
    if output_column.name not in {item.get("name") for item in descriptors}:
        raise _refuse("the runtime output column is not one of its validated outputs")
    return output_column, [
        {"name": item["name"], "data_type": item["data_type"],
         "source": dict(item["source"]) if item["source"] is not None else None}
        for item in descriptors
    ]


def _validate_runtime_state(
    program: PreparedSemanticProgram,
    runtime: ScalarOperandRuntimeResult | RowAlignedRuntimeResult,
    request_id: uuid.UUID,
    project_id: uuid.UUID,
    tenant_id: str,
) -> tuple[
    tuple[WorkareaReservation, ...],
    dict[uuid.UUID, WorkareaUsage],
    tuple[int, ...],
]:
    operands = getattr(program, "operands", None)
    declaration = getattr(getattr(program, "selected", None), "semantic_program", None)
    output = declaration.get("output") if isinstance(declaration, Mapping) else None
    shape = output.get("shape") if isinstance(output, Mapping) else None
    if not isinstance(operands, tuple) or not operands:
        raise _refuse("the composite parent must have distinct operands")
    if shape not in {"scalar", "measure", "row_aligned"}:
        raise _refuse("the parent output declaration has an unsupported shape")
    reservations = getattr(runtime, "reservations", None)
    if not isinstance(reservations, tuple):
        raise _refuse("runtime reservations do not match distinct prepared operands")
    if shape == "row_aligned":
        reservation_indices_raw = getattr(runtime, "reservation_indices", None)
        if not isinstance(reservation_indices_raw, tuple):
            raise _refuse("row-aligned runtime reservation indices are malformed")
        reservation_indices = tuple(reservation_indices_raw)
        if any(
            isinstance(index, bool)
            or not isinstance(index, int)
            or not 0 <= index < len(operands)
            for index in reservation_indices
        ):
            raise _refuse("row-aligned runtime reservation indices are malformed")
        expected_indices = tuple(
            index
            for index, operand in enumerate(operands)
            if not bool(getattr(operand, "non_conformed", False))
        )
        if not expected_indices or reservation_indices != expected_indices:
            raise _refuse(
                "row-aligned runtime reservations do not match conforming operands"
            )
    else:
        reservation_indices = tuple(range(len(operands)))
        if len(reservations) != len(operands):
            raise _refuse("runtime reservations do not match distinct prepared operands")
    if len(reservations) != len(reservation_indices):
        raise _refuse("runtime reservations do not match distinct prepared operands")
    usages = getattr(runtime, "usages", None)
    if not isinstance(usages, Mapping):
        raise _refuse("runtime usage evidence is malformed")
    normalized_reservations: list[WorkareaReservation] = []
    generation_ids: set[uuid.UUID] = set()
    origin_ids: set[uuid.UUID] = set()
    for operand_index, (reservation_index, reservation) in enumerate(
        zip(reservation_indices, reservations, strict=True)
    ):
        operand = operands[reservation_index]
        if not isinstance(reservation, WorkareaReservation):
            raise _refuse(f"runtime reservation {operand_index} is malformed")
        generation_id = _uuid(reservation.generation_id, field="generation_id")
        origin_id = _uuid(reservation.origin_step_id, field="origin_step_id")
        if generation_id in generation_ids or origin_id in origin_ids:
            raise _refuse("runtime generation or origin identity is duplicated")
        generation_ids.add(generation_id)
        origin_ids.add(origin_id)
        if _uuid(reservation.request_id, field="reservation request_id") != request_id:
            raise _refuse("runtime reservation request scope does not match the parent")
        if str(reservation.tenant_id) != tenant_id:
            raise _refuse("runtime reservation tenant scope does not match the parent")
        if _uuid(reservation.project_id, field="reservation project_id") != project_id:
            raise _refuse("runtime reservation project scope does not match the parent")
        if _uuid(reservation.model_id, field="reservation model_id") != _uuid(
            operand.model_id,
            field=f"operand {reservation_index} model_id",
        ):
            raise _refuse("runtime reservation model scope does not match its operand")
        normalized_reservations.append(reservation)
    normalized_usages: dict[uuid.UUID, WorkareaUsage] = {}
    usage_ids: set[uuid.UUID] = set()
    for generation_id_raw, usage in usages.items():
        generation_id = _uuid(generation_id_raw, field="usage generation_id")
        if generation_id in usage_ids or generation_id not in generation_ids:
            raise _refuse("runtime usage generation mapping is malformed")
        if not isinstance(usage, WorkareaUsage):
            raise _refuse("runtime usage evidence is malformed")
        _nonnegative_int(usage.row_count, field="usage row_count")
        _nonnegative_int(usage.byte_count, field="usage byte_count")
        usage_ids.add(generation_id)
        normalized_usages[generation_id] = usage
    if usage_ids != generation_ids:
        raise _refuse("runtime usage evidence does not cover every generation")
    if shape == "row_aligned":
        usage_by_operand_index = getattr(runtime, "usage_by_operand_index", None)
        if not isinstance(usage_by_operand_index, Mapping):
            raise _refuse("row-aligned runtime usage mapping is malformed")
        normalized_usage_indices: set[int] = set()
        for raw_index, usage in usage_by_operand_index.items():
            if (
                isinstance(raw_index, bool)
                or not isinstance(raw_index, int)
                or raw_index not in reservation_indices
                or not isinstance(usage, WorkareaUsage)
            ):
                raise _refuse("row-aligned runtime usage mapping is malformed")
            generation_id = _uuid(
                reservations[reservation_indices.index(raw_index)].generation_id,
                field="generation_id",
            )
            if normalized_usages.get(generation_id) != usage:
                raise _refuse("row-aligned runtime usage mapping is malformed")
            normalized_usage_indices.add(raw_index)
        if normalized_usage_indices != set(reservation_indices):
            raise _refuse("row-aligned runtime usage mapping is incomplete")
    return tuple(normalized_reservations), normalized_usages, reservation_indices


def _validated_child_scope(
    draft, *, expected_model_id, parent_tenant, parent_project_id,
    parent_user_identity, parent_protocol, parent_client_kind,
):
    child_payload = draft.validate()
    child_model_id = _uuid_text(draft.model_id, field="child model_id")
    prepared_model_id = _uuid_text(expected_model_id, field="expected child model_id")
    if child_model_id != prepared_model_id:
        raise _refuse("child receipt model scope does not match its prepared operand")
    if str(draft.tenant_id) != parent_tenant:
        raise _refuse("child receipt tenant scope does not match the parent")
    child_project_id = _uuid(draft.project_id, field="child project_id")
    if child_project_id != parent_project_id:
        raise _refuse("child receipt project scope does not match the parent")
    if str(draft.user_identity) != parent_user_identity:
        raise _refuse("child receipt user identity does not match the parent")
    if str(draft.protocol) != parent_protocol:
        raise _refuse("child receipt protocol does not match the parent")
    draft_client_kind = str(draft.client_kind) if draft.client_kind is not None else None
    if draft_client_kind != parent_client_kind:
        raise _refuse("child receipt client identity does not match the parent")

    return child_payload


def _validated_child_security(child_payload, draft_persona_id):
    security = child_payload.get("security")
    if not isinstance(security, Mapping):
        raise _refuse("child security evidence is malformed")
    if security.get("persona_id") != draft_persona_id:
        raise _refuse("child security persona does not match its identity")
    if not isinstance(security.get("default_filters"), Mapping):
        raise _refuse("child default-filter evidence is malformed")
    rule_ids = security.get("rule_ids")
    if not isinstance(rule_ids, list) or any(
        not isinstance(value, str) for value in rule_ids
    ):
        raise _refuse("child rule evidence is malformed")
    if "policy_hash" not in security or (
        security["policy_hash"] is not None
        and not isinstance(security["policy_hash"], str)
    ):
        raise _refuse("child policy evidence is malformed")
    return security


def _child_entry(
    *,
    index: int,
    prepared: PreparedSemanticOperand,
    evidence: Any,
    parent_tenant: str,
    parent_project_id: uuid.UUID,
    parent_user_identity: str,
    parent_protocol: str,
    parent_client_kind: str | None,
) -> tuple[dict[str, Any], str, int, int]:
    draft = getattr(evidence, "receipt_draft", None)
    if not isinstance(draft, ExecutionReceiptDraft):
        raise _refuse(f"child {index} does not contain an ExecutionReceiptDraft")
    child_payload = _validated_child_scope(
        draft, expected_model_id=prepared.model_id, parent_tenant=parent_tenant,
        parent_project_id=parent_project_id, parent_user_identity=parent_user_identity,
        parent_protocol=parent_protocol, parent_client_kind=parent_client_kind,
    )
    if _contains_key(child_payload, "children"):
        raise _refuse("nested child receipt lists are not accepted")
    child_route = child_payload.get("route")
    if isinstance(child_route, Mapping) and child_route.get("type") == "composite":
        raise _refuse("nested composite child receipts are not accepted")
    child_model_id = _uuid_text(draft.model_id, field="child model_id")
    child_project_id = _uuid(draft.project_id, field="child project_id")
    evidence_persona_id = _optional_uuid_text(
        getattr(getattr(evidence, "persona", None), "id", None),
        field="child persona_id",
    )
    if evidence_persona_id != _optional_uuid_text(draft.persona_id, field="child persona_id"):
        raise _refuse("child evidence persona identity does not match its receipt draft")
    draft_persona_id = _optional_uuid_text(
        draft.persona_id,
        field="child persona_id",
    )
    step_id = _child_step_id(evidence, child_payload)

    observation = child_payload.get("observation")
    if not isinstance(observation, Mapping):
        raise _refuse("child observation evidence is malformed")
    child_elapsed = _nonnegative_int(
        observation.get("elapsed_ms"),
        field=f"child {index} elapsed_ms",
    )
    child_bytes = _nonnegative_int(
        observation.get("bytes_processed"),
        field=f"child {index} bytes_processed",
    )
    evidence_elapsed = getattr(evidence, "elapsed_ms", None)
    if evidence_elapsed is not None and _nonnegative_int(
        evidence_elapsed,
        field=f"child {index} evidence elapsed_ms",
    ) != child_elapsed:
        raise _refuse(f"child {index} elapsed evidence disagrees with its receipt")
    evidence_bytes = getattr(evidence, "bytes_processed", None)
    if evidence_bytes is not None and _nonnegative_int(
        evidence_bytes,
        field=f"child {index} evidence bytes_processed",
    ) != child_bytes:
        raise _refuse(f"child {index} byte evidence disagrees with its receipt")
    _validated_child_security(child_payload, draft_persona_id)
    operand_hash = str(getattr(prepared, "operand_hash", ""))
    if len(operand_hash) != 64 or any(char not in "0123456789abcdef" for char in operand_hash):
        raise _refuse(f"operand {index} canonical hash is malformed")
    operand_ids = getattr(prepared, "operand_ids", None)
    if not isinstance(operand_ids, tuple) or not operand_ids:
        raise _refuse(f"operand {index} identity list is malformed")
    typed_operand_ids = [_uuid_text(value, field=f"operand {index} id") for value in operand_ids]
    identity = {
        "tenant_id": parent_tenant,
        "project_id": str(child_project_id),
        "model_id": child_model_id,
        "user_identity": str(draft.user_identity),
        "protocol": str(draft.protocol),
        "client_kind": parent_client_kind,
        "persona_id": draft_persona_id,
        "receipt_id": _optional_uuid_text(draft.receipt_id, field="child receipt_id"),
    }
    return (
        {
            "operand_index": index,
            "operand_ids": typed_operand_ids,
            "model_id": child_model_id,
            "measure_id": _uuid_text(prepared.measure_id, field=f"operand {index} measure_id"),
            "operand_hash": operand_hash,
            "step_id": step_id,
            "identity": identity,
            "payload": child_payload,
        },
        step_id,
        child_elapsed,
        child_bytes,
    )


def build_parent_composite_receipt_draft(
    *,
    program: PreparedSemanticProgram,
    runtime: ScalarOperandRuntimeResult | RowAlignedRuntimeResult,
    parent_logical_query: Any,
    tenant_id: str,
    user_identity: str,
    client_kind: str | None,
    root_persona: Any | None,
    total_elapsed_ms: int,
    request_id: Any,
    semantic_program_id: Any | None = None,
    parent_step_id: Any | None = None,
    receipt_id: Any | None = None,
    result_rows_returned: int | None = None,
) -> ExecutionReceiptDraft:
    """Create and validate one redacted parent receipt draft.

    The runtime result's output value is intentionally never read.  It remains
    available to the execute response caller while this draft records only the
    declared output column and the evidence needed for later retrieval.
    """
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise _refuse("tenant identity is required")
    if not isinstance(user_identity, str) or not user_identity.strip():
        raise _refuse("user identity is required")
    protocol = getattr(parent_logical_query, "protocol", None)
    if not isinstance(protocol, str) or not protocol.strip():
        raise _refuse("parent protocol is required")
    protocol = protocol.strip()
    if client_kind is not None and not isinstance(client_kind, str):
        raise _refuse("client identity must be text or NULL")
    client_kind = client_kind.strip() if isinstance(client_kind, str) else None
    request_uuid = _uuid(request_id, field="request_id")
    parent_step_uuid = _uuid(parent_step_id or uuid.uuid4(), field="parent step_id")
    parent_receipt_uuid = (
        _uuid(receipt_id, field="receipt_id") if receipt_id is not None else None
    )
    total_elapsed = _nonnegative_int(total_elapsed_ms, field="total_elapsed_ms")

    selected = getattr(program, "selected", None)
    model = getattr(selected, "model", None)
    model_id = _uuid(getattr(model, "id", None), field="selected model_id")
    project_id = _uuid(getattr(model, "project_id", None), field="selected project_id")
    deployed_version_id = _uuid(
        getattr(model, "deployed_version_id", None),
        field="selected deployed_version_id",
    )
    parent_model_id = _uuid(
        getattr(parent_logical_query, "model_id", None),
        field="parent model_id",
    )
    if parent_model_id != model_id:
        raise _refuse("parent logical query model does not match the selected model")

    declaration = getattr(selected, "semantic_program", None)
    wrapper = getattr(selected, "declaration", None)
    if not isinstance(declaration, Mapping) or not isinstance(wrapper, Mapping):
        raise _refuse("selected semantic-program declaration is malformed")
    declared_program_id = _uuid(wrapper.get("id"), field="semantic_program_id")
    if semantic_program_id is not None and _uuid(
        semantic_program_id,
        field="semantic_program_id",
    ) != declared_program_id:
        raise _refuse("semantic-program selector does not match the pinned declaration")
    program_id = str(declared_program_id)
    program_hash = _canonical_program_hash(declaration)
    home_composites = wrapper.get("composite_measures") or []
    home_measure_evidence: list[dict[str, Any]] = []
    for home_composite in home_composites:
        home_id = _uuid(home_composite.get("id"), field="home measure id")
        home_measure = next(
            (measure for measure in selected.shape.measures
             if str(getattr(measure, "id", "")) == str(home_id)),
            None,
        )
        if home_measure is None:
            raise _refuse("composite home measure is unavailable")
        from src.receipts import _measure_evidence
        home_measure_evidence.append(_measure_evidence(home_measure))
    output_shape = declaration["output"]["shape"]
    output_column, output_descriptors = _runtime_output(runtime)
    combine_operator = getattr(program, "combine_operator", None)
    if combine_operator not in SUPPORTED_NUMERIC_OPERATORS | {"ref", "const"}:
        raise _refuse("the parent combine operator is not an executable numeric operator")
    parent_limit = getattr(parent_logical_query, "limit", None)
    parent_offset = getattr(parent_logical_query, "offset", None)
    for field, value in (("limit", parent_limit), ("offset", parent_offset)):
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0
        ):
            raise _refuse(f"parent request {field} must be a non-negative integer")
    if result_rows_returned is None:
        reported_rows_returned = (
            len(getattr(runtime, "rows", ()))
            if output_shape == "row_aligned"
            else 1
        )
    else:
        reported_rows_returned = _nonnegative_int(
            result_rows_returned,
            field="result_rows_returned",
        )
        if output_shape == "row_aligned" and reported_rows_returned != len(
            getattr(runtime, "rows", ())
        ):
            raise _refuse("result row count does not match the final row set")
    reservations, usages, reservation_indices = _validate_runtime_state(
        program,
        runtime,
        request_uuid,
        project_id,
        tenant_id,
    )
    operands = program.operands
    reservation_by_operand_index = {
        operand_index: reservations[position]
        for position, operand_index in enumerate(reservation_indices)
    }
    evidence = getattr(runtime, "evidence", None)
    if not isinstance(evidence, tuple) or len(evidence) != len(operands):
        raise _refuse("child evidence count does not match distinct prepared operands")
    staging_elapsed = _nonnegative_int(
        getattr(runtime, "staging_elapsed_ms", None),
        field="runtime staging_elapsed_ms",
    )
    combine_elapsed = _nonnegative_int(
        getattr(runtime, "combine_elapsed_ms", None),
        field="runtime combine_elapsed_ms",
    )

    operand_descriptions: list[dict[str, Any]] = []
    child_entries: list[dict[str, Any]] = []
    non_conformed_entries: list[dict[str, Any]] = []
    child_steps: list[dict[str, Any]] = []
    child_step_ids: set[str] = set()
    source_elapsed = 0
    source_bytes = 0
    for index, (prepared, child_evidence) in enumerate(zip(operands, evidence, strict=True)):
        canonical_description = getattr(prepared, "canonical_description", None)
        if not isinstance(canonical_description, Mapping):
            raise _refuse(f"operand {index} canonical description is malformed")
        try:
            description = json.loads(
                json.dumps(
                    dict(canonical_description),
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                    allow_nan=False,
                )
            )
        except (TypeError, ValueError) as exc:
            raise _refuse(f"operand {index} canonical description is not JSON-safe") from exc
        operand_hash = str(getattr(prepared, "operand_hash", ""))
        if len(operand_hash) != 64 or any(
            char not in "0123456789abcdef" for char in operand_hash
        ):
            raise _refuse(f"operand {index} canonical hash is malformed")
        operand_entry = {
            "operand_ids": [
                _uuid_text(value, field=f"operand {index} id")
                for value in (getattr(prepared, "operand_ids", ()) or ())
            ],
            "model_id": _uuid_text(prepared.model_id, field=f"operand {index} model_id"),
            "fact_group_id": _uuid_text(
                prepared.fact_group_id,
                field=f"operand {index} fact_group_id",
            ),
            "measure_id": _uuid_text(
                prepared.measure_id,
                field=f"operand {index} measure_id",
            ),
            "measure_name": str(prepared.measure_name),
            "aggregation": str(prepared.aggregation),
            "canonical_description": description,
            "operand_hash": operand_hash,
        }
        if output_shape == "row_aligned" and bool(
            getattr(prepared, "non_conformed", False)
        ):
            persona_id = _persona_identity(getattr(prepared, "persona", None))
            operand_entry.update(persona_id=persona_id)
        operand_descriptions.append(operand_entry)
        if output_shape == "row_aligned" and bool(
            getattr(prepared, "non_conformed", False)
        ):
            if child_evidence is not None:
                raise _refuse(
                    f"row-aligned non-conformed operand {index} must not have child evidence"
                )
            operand_ids = getattr(prepared, "operand_ids", None)
            if not isinstance(operand_ids, tuple) or not operand_ids:
                raise _refuse(f"operand {index} identity list is malformed")
            non_conformed_entries.append(
                {
                    "operand_index": index,
                    "operand_ids": [
                        _uuid_text(value, field=f"operand {index} id")
                        for value in operand_ids
                    ],
                    "model_id": _uuid_text(
                        prepared.model_id,
                        field=f"operand {index} model_id",
                    ),
                    "fact_group_id": _uuid_text(
                        prepared.fact_group_id,
                        field=f"operand {index} fact_group_id",
                    ),
                    "measure_id": _uuid_text(
                        prepared.measure_id,
                        field=f"operand {index} measure_id",
                    ),
                    "persona_id": persona_id,
                    "operand_hash": operand_hash,
                    "reason": "NON_CONFORMED_OPERAND",
                }
            )
            continue
        reservation = reservation_by_operand_index.get(index)
        if reservation is None:
            raise _refuse(f"operand {index} has no runtime reservation")
        child_entry, step_id, elapsed, bytes_processed = _child_entry(
            index=index,
            prepared=prepared,
            evidence=child_evidence,
            parent_tenant=tenant_id,
            parent_project_id=project_id,
            parent_user_identity=user_identity,
            parent_protocol=protocol,
            parent_client_kind=client_kind,
        )
        if step_id in child_step_ids or step_id == str(parent_step_uuid):
            raise _refuse("child step identity is duplicated or equals the parent step")
        child_step_ids.add(step_id)
        child_entries.append(child_entry)
        source_elapsed += elapsed
        source_bytes += bytes_processed
        child_steps.append(
            {
                "operand_index": index,
                "step_id": step_id,
                "status": "succeeded",
                "elapsed_ms": elapsed,
                "bytes_processed": bytes_processed,
                "generation_id": str(reservation.generation_id),
                "origin_step_id": str(reservation.origin_step_id),
            }
        )
        if str(reservation.origin_step_id) != step_id:
            raise _refuse("generation origin does not match its child receipt step")

    if source_elapsed + staging_elapsed + combine_elapsed > total_elapsed:
        raise _refuse("source, staging, and combine durations exceed total duration")

    generations = []
    for position, reservation in enumerate(reservations):
        index = reservation_indices[position]
        usage = usages[_uuid(reservation.generation_id, field="generation_id")]
        generations.append(
            {
                "operand_index": index,
                "generation_id": str(reservation.generation_id),
                "origin_step_id": str(reservation.origin_step_id),
                "row_count": usage.row_count,
                "byte_count": usage.byte_count,
            }
        )

    root_persona_id = _persona_identity(root_persona)
    default_filters = getattr(root_persona, "default_filters", None)
    if default_filters is None:
        default_filters = {}
    if not isinstance(default_filters, Mapping):
        raise _refuse("root persona default filters are malformed")
    selected_security: dict[str, Any] | None = None
    selected_group_security: dict[str, dict[str, Any]] = {}
    group_policy_fields = {"rule_ids", "policy_hash", "retained_result_scope"}
    expected_default_filters = _json_safe(
        default_filters,
        field="security.default_filters",
    )
    for child_entry in child_entries:
        if child_entry["model_id"] != str(model_id):
            continue
        security = child_entry["payload"].get("security")
        if not isinstance(security, Mapping):
            raise _refuse("selected-model child security evidence is malformed")
        normalized_security = _json_safe(
            dict(security),
            field="selected-model child security",
        )
        if not isinstance(normalized_security, dict):
            raise _refuse("selected-model child security evidence is malformed")
        if normalized_security.get("persona_id") != root_persona_id:
            raise _refuse("selected-model child persona does not match the parent")
        if normalized_security.get("default_filters") != expected_default_filters:
            raise _refuse(
                "selected-model child default filters do not match the parent"
            )
        rule_ids = normalized_security.get("rule_ids")
        if not isinstance(rule_ids, list) or any(
            not isinstance(value, str) for value in rule_ids
        ):
            raise _refuse("selected-model child rule evidence is malformed")
        if "policy_hash" not in normalized_security or (
            normalized_security["policy_hash"] is not None
            and not isinstance(normalized_security["policy_hash"], str)
        ):
            raise _refuse("selected-model child policy evidence is malformed")
        group_id = _uuid_text(operands[child_entry["operand_index"]].fact_group_id, field="child fact_group_id")
        previous = selected_group_security.get(group_id)
        if previous is not None and previous != normalized_security:
            raise _refuse("selected-model child security evidence disagrees within its fact group")
        selected_group_security[group_id] = normalized_security
        if selected_security is None:
            selected_security = normalized_security
        elif {
            key: value for key, value in selected_security.items() if key not in group_policy_fields
        } != {
            key: value for key, value in normalized_security.items() if key not in group_policy_fields
        }:
            raise _refuse("selected-model child security evidence disagrees")
    if selected_security is not None and len(selected_group_security) > 1:
        selected_security = dict(selected_security)
        selected_security["rule_ids"] = sorted({
            rule for security in selected_group_security.values() for rule in security["rule_ids"]
        })
        # Parent diagnostics summarize the already-bound group policies. Each
        # child retains its own exact proof and is authorized independently.
        selected_security["policy_hash"] = hashlib.sha256(json.dumps([
            {"fact_group_id": group, "rule_ids": security["rule_ids"], "policy_hash": security["policy_hash"]}
            for group, security in sorted(selected_group_security.items())
        ], sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16] if any(
            security["policy_hash"] is not None for security in selected_group_security.values()
        ) else None
    if selected_security is None and output_shape == "row_aligned" and not home_composites:
        # A non-conformed root operand is still prepared through the ordinary
        # security seam but has no child receipt. Preserve its pinned live
        # security identity on the parent so retrieval cannot skip root auth.
        root_candidates = [
            operand
            for operand in operands
            if _uuid_text(operand.model_id, field="operand model_id") == str(model_id)
        ]
        if len(root_candidates) != 1:
            raise _refuse("the selected model must have one prepared root operand")
        root = root_candidates[0]
        root_persona_id = _persona_identity(root_persona)
        root_decision = getattr(root, "decision", None)
        compiled = getattr(root_decision, "security_compiled", None)
        root_rules = [
            str(rule.get("rule_id"))
            for rule in (getattr(root_decision, "security_rules_applied", None) or [])
            if isinstance(rule, Mapping) and rule.get("rule_id")
        ]
        selected_security = {
            "persona_id": root_persona_id,
            "rule_ids": sorted(set(root_rules)),
            "policy_hash": getattr(compiled, "policy_hash", None)
            if getattr(compiled, "active_rule_ids", ())
            else None,
            "default_filters": expected_default_filters,
            "bypass_row_security": bool(
                getattr(root_persona, "bypass_row_security", False)
            ),
            "includes_hidden_columns": bool(
                getattr(root_persona, "includes_hidden_columns", False)
            ),
        }
    if home_composites:
        # This is a log of the home measure and executed children. There was
        # no home SQL execution from which to invent RLS/default-filter proof.
        selected_security = {"persona_id": root_persona_id}
    if selected_security is None:
        raise _refuse("the selected model has no child security evidence")
    selected_security = dict(selected_security)
    selected_security["retained_result_scope"] = composite_retained_result_scope_fingerprint(
        program, root_persona,
    )
    parent_fingerprint = getattr(parent_logical_query, "query_fingerprint", None)
    if not isinstance(parent_fingerprint, str) or not parent_fingerprint.strip():
        raise _refuse("parent query fingerprint is required")
    parent_fingerprint = parent_fingerprint.strip()
    alignment_by_semantic_key = {
        str(item.semantic_key).strip().casefold(): item
        for item in (
            getattr(program, "filter_alignment", ())
            or getattr(program, "output_alignment", ()) or ()
        )
        if getattr(item, "semantic_key", None)
    }
    parent_filters = []
    for index, item in enumerate(getattr(parent_logical_query, "filters", ()) or ()):
        dimension_name = getattr(item, "dimension_name", None)
        operator = getattr(item, "operator", None)
        if not isinstance(dimension_name, str) or not isinstance(operator, str):
            raise _refuse(f"parent filter {index} is malformed")
        aligned = alignment_by_semantic_key.get(dimension_name.strip().casefold())
        if aligned is None:
            raise _refuse(
                f"parent filter {index} does not identify a pinned alignment key"
            )
        # Stamp the shared identity. Child Dimension UUIDs live on operand
        # bindings; the parent model must not invent root Dimension rows for
        # project-level conformed names (Phase 3 review M5).
        parent_filters.append({
            "dimension_name": dimension_name,
            "operator": operator,
            "value": _json_safe(
                getattr(item, "value", None),
                field=f"request.filters[{index}].value",
            ),
            "like_escape": getattr(item, "like_escape", None),
            "conformed_dimension_id": _uuid_text(
                aligned.conformed_dimension_id,
                field=f"request.filters[{index}].conformed_dimension_id",
            ),
        })
    result_stage = getattr(program, "result_stage", None)
    if result_stage is not None:
        # A calculated column, a threshold and an order are recorded as the
        # result stage. The request is recorded as the plain governed figures
        # the stage read, also one that is not shown: that is what a later
        # permission check of this record binds.
        parent_logical_query = result_stage.plain_query
    parent_select_expressions = []
    for item in getattr(parent_logical_query, "select_expressions", ()) or ():
        if getattr(item, "classification", None) == "literal":
            continue
        parent_select_expressions.append({
            "alias": getattr(item, "alias", None),
            "classification": getattr(item, "classification", None),
            "agg_function": getattr(item, "agg_function", None),
            "inner_column": getattr(item, "inner_column", None),
        })
    parent_order_by = [
        [str(name), str(direction)]
        for name, direction in (
            getattr(program, "parent_order_by", ())
            or getattr(parent_logical_query, "order_by", ()) or ()
        )
    ]
    payload: dict[str, Any] = {
        "schema_version": 1,
        "scope": {
            "tenant_id": tenant_id,
            "project_id": str(project_id),
            "model_id": str(model_id),
        },
        "binding": {
            "deployed_version_id": str(deployed_version_id),
            "deploy_epoch": getattr(model, "deploy_epoch", None),
            "measures": home_measure_evidence,
            "filter_measures": [],
            "dimensions": [],
            "filter_dimensions": [],
            "grain": [],
            "where_dimensions": [],
            "where_dimension_ids": [],
            "derived_expressions": [],
            "semantic_program_id": program_id,
            "semantic_program_hash": program_hash,
            **({"composite_definition_hash": program_hash} if home_composites else {}),
            "output": {"shape": output_shape, "columns": output_descriptors}
            | (
                {
                    "alignment": [
                        {
                            "conformed_dimension_id": _uuid_text(
                                item.conformed_dimension_id,
                                field=f"output alignment {index} conformed_dimension_id",
                            ),
                            "grain_rank": item.grain_rank,
                            "semantic_key": item.semantic_key,
                            "data_type": item.key_data_type,
                        }
                        for index, item in enumerate(program.output_alignment)
                    ]
                }
                if output_shape == "row_aligned"
                else {}
            ),
            "combine_operator": str(program.combine_operator),
            "operands": operand_descriptions,
        },
        "security": selected_security,
        "request": {
            **({"result_stage": result_stage.receipt()} if result_stage is not None else {}),
            "protocol": protocol,
            "fingerprint": parent_fingerprint,
            "measure_names": list(getattr(parent_logical_query, "requested_measures", ()) or ()),
            "dimension_names": list(getattr(parent_logical_query, "requested_dimensions", ()) or ()),
            "filters": parent_filters,
            "measure_filters": [],
            "select_expressions": parent_select_expressions,
            "resolved_parameters": _json_safe(
                dict(getattr(parent_logical_query, "resolved_parameters", {}) or {}),
                field="request.resolved_parameters",
            ),
            "has_unresolvable_where": bool(
                getattr(parent_logical_query, "has_unresolvable_where", False)
            ),
            # Bug-10562: the same marker every ordinary receipt carries
            # (receipts.py); a receipt without it is purged as pre-Bug-10462.
            "has_complex_sql": bool(getattr(parent_logical_query, "has_complex_sql", False)),
            "grain": list(getattr(parent_logical_query, "grain", ()) or ()),
            "order_by": parent_order_by,
            "order_nulls_first": list(getattr(program, "parent_nulls_first", ()) or ()),
            "order_coalesce": list(getattr(program, "parent_order_coalesce", ()) or ()),
            "limit": parent_limit,
            "offset": parent_offset,
            "semantic_program_id": program_id,
            "request_id": str(request_uuid),
        },
        "route": {
            "type": "composite",
            "kind": "local_composite",
            "cache_status": None,
            "origin_receipt_id": None,
            "aggregate_id": None,
            "pocket_id": None,
            "reason_sha256": None,
            "rewritten_query_sha256": None,
        },
            "observation": {
            "step": {
                "step_id": str(parent_step_uuid),
                "kind": "composite",
                "status": "succeeded",
                "source_observation_ids": [],
                "materialization_generation": None,
            },
            "child_steps": child_steps,
            "generations": generations,
            "elapsed_ms": total_elapsed,
            "total_elapsed_ms": total_elapsed,
            "source_elapsed_ms": source_elapsed,
            "staging_elapsed_ms": staging_elapsed,
            "combine_elapsed_ms": combine_elapsed,
            "rows_returned": reported_rows_returned,
            "bytes_processed": source_bytes,
            "columns": (
                [
                    item.public_label
                    for item in (
                        getattr(program, "parent_projections", ()) or ()
                    )
                ]
                if output_shape == "row_aligned"
                and getattr(program, "parent_projections", ())
                else list(
                    getattr(runtime, "columns", (output_column.name,))
                    if output_shape == "row_aligned"
                    else [output_column.name]
                )
            ),
            "source": None,
            "materialization_generation": None,
            "origin": None,
        },
        "children": child_entries,
    }
    if output_shape == "row_aligned":
        payload["observation"]["non_conformed_operands"] = non_conformed_entries
    draft = ExecutionReceiptDraft(
        tenant_id=tenant_id,
        project_id=project_id,
        model_id=model_id,
        user_identity=user_identity,
        protocol=protocol,
        client_kind=client_kind,
        persona_id=uuid.UUID(root_persona_id) if root_persona_id else None,
        receipt_id=parent_receipt_uuid,
        payload=payload,
    )
    return replace(draft, payload=draft.validate())


_complex_child_receipts: ContextVar[list[tuple[str, str] | None] | None] = ContextVar(
    "complex_child_receipts", default=None,
)


@contextmanager
def capture_complex_child_receipts():
    observations: list[tuple[str, str] | None] = []
    token = _complex_child_receipts.set(observations)
    try:
        yield observations
    finally:
        _complex_child_receipts.reset(token)


def observe_complex_child_receipt(receipt) -> None:
    """Freeze written audit evidence inside the child's request-local context."""
    observations = _complex_child_receipts.get()
    if observations is None:
        return
    observation = None
    if receipt is not None:
        draft = ExecutionReceiptDraft(
            tenant_id=receipt.tenant_id, project_id=receipt.project_id, model_id=receipt.model_id,
            user_identity=receipt.user_identity, protocol=receipt.protocol,
            client_kind=receipt.client_kind, persona_id=receipt.persona_id, payload=receipt.payload,
        )
        payload = draft.validate()
        observation = (str(receipt.receipt_id), json.dumps(draft.canonical_identity(payload)))
    observations.append(observation)


def build_complex_parent_origin(
    *, parts, observations, model, tenant_id, user_identity, protocol, client_kind, persona, columns,
):
    """Build observational provenance from actual written children, never an access grant."""
    if len(parts) != len(observations):
        raise _refuse("complex part observations do not match executed parts")
    project_id = _uuid(model.project_id, field="parent project_id")
    model_id = _uuid_text(model.id, field="parent model_id")
    version_id = _uuid_text(model.deployed_version_id, field="parent deployed_version_id")
    epoch = _nonnegative_int(model.deploy_epoch, field="parent deploy_epoch")
    children = []
    for index, (part, observation) in enumerate(zip(parts, observations, strict=True)):
        if observation is None:
            if part.receipt_id is not None:
                raise _refuse("a complex child receipt was not captured")
            children.append({"part_index": index, "identity": {"receipt_id": None}, "payload": None})
            continue
        receipt_id, canonical = observation
        if _uuid_text(part.receipt_id, field="part receipt_id") != receipt_id:
            raise _refuse("a complex child receipt locator disagrees with its response")
        record = json.loads(canonical)
        draft = ExecutionReceiptDraft(
            tenant_id=record["tenant_id"], project_id=_uuid(record["project_id"], field="child project_id"),
            model_id=_uuid(record["model_id"], field="child model_id"),
            user_identity=record["user_identity"], protocol=record["protocol"],
            client_kind=record["client_kind"], persona_id=(
                _uuid(record["persona_id"], field="child persona_id") if record["persona_id"] else None
            ), payload=record["payload"], receipt_id=_uuid(receipt_id, field="child receipt_id"),
        )
        payload = _validated_child_scope(
            draft, expected_model_id=model_id, parent_tenant=tenant_id, parent_project_id=project_id,
            parent_user_identity=user_identity, parent_protocol=protocol, parent_client_kind=client_kind,
        )
        binding = payload["binding"]
        if (binding.get("deployed_version_id"), binding.get("deploy_epoch")) != (version_id, epoch):
            raise _refuse("complex child deployment does not match the parent")
        if (part.executed_deployed_version_id, part.executed_deploy_epoch) != (version_id, epoch):
            raise _refuse("complex child response deployment disagrees with its receipt")
        if draft.persona_id != getattr(persona, "id", None):
            raise _refuse("complex child persona does not match the parent")
        _validated_child_security(payload, _persona_identity(persona))
        step_id = _uuid_text(payload["observation"]["step"]["step_id"], field="child step_id")
        children.append({
            "part_index": index, "step_id": step_id,
            "identity": {**{key: value for key, value in record.items() if key != "payload"},
                         "receipt_id": receipt_id},
            "payload": payload,
        })
    bindings = [child["payload"]["binding"] if child["payload"] else None for child in children]
    policies = [child["payload"]["security"]["policy_hash"] if child["payload"] else None
                for child in children]
    return {
        "kind": "complex_sql", "children": children,
        "binding_fingerprint": receipt_content_hash(bindings) if all(b is not None for b in bindings) else None,
        "policy_hash": receipt_content_hash(policies) if all(p is not None for p in policies) else None,
        "output_positions": [{"position": i, "name": name} for i, name in enumerate(columns)],
    }


__all__ = [
    "build_parent_composite_receipt_draft", "build_complex_parent_origin",
    "capture_complex_child_receipts", "observe_complex_child_receipt",
]
