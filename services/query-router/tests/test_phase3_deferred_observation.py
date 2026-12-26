"""P3-C1 caller-owned observation seam tests."""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import uuid

import pytest

from src.api import routes
from src.ir.logical_query import RouteDecision

import shared.db.runtime as qr_runtime
import src.api.query_observation as qr_query_observation
import src.api.query_success_log as qr_query_success_log
import src.api.routed_execution as qr_routed_execution


def _bound():
    model_id = uuid.uuid4()
    project_id = uuid.uuid4()
    return SimpleNamespace(
        model=SimpleNamespace(
            id=model_id,
            project_id=project_id,
            display_name="Sales",
            deployed_version_id=uuid.uuid4(),
            project=None,
        ),
        logical_query=SimpleNamespace(
            protocol="jdbc",
            query_fingerprint="bound-fingerprint",
            requested_measures=["amount"],
            requested_dimensions=[],
            filters=[],
            grain=[],
            order_by=[],
            limit=1,
            offset=None,
            resolved_parameters={},
            select_expressions=[],
            measure_filters=[],
            has_unresolvable_where=False,
        ),
        resolved_measures=[],
        resolved_dimensions=[],
        resolved_filters=[],
        resolved_filter_dimensions_by_name={},
        deployed_shape=None,
        where_referenced_dimensions=set(),
        bound_derived_expressions=[],
    )


def _decision():
    return RouteDecision(
        route_type="source",
        rewritten_query='SELECT SUM("amount") AS "value" FROM "sales"',
        reason="source route",
        pending_hit_credit=object(),
        security_rules_applied=[{"rule_id": "rule-1"}],
    )


@pytest.mark.asyncio
async def test_deferred_observation_skips_receipt_success_and_hit_credit():
    bound = _bound()
    decision = _decision()
    source = SimpleNamespace(id=uuid.uuid4(), source_type="postgresql")
    execute = AsyncMock(
        return_value=([{"value": Decimal("12.3400")}], 91, ["value"], source)
    )
    receipt_writer = AsyncMock()
    hit_credit = AsyncMock()
    runtime_writer = AsyncMock()
    db = AsyncMock()
    with (
        patch.object(qr_routed_execution, "execute_routed_query", new=execute),
        patch.object(qr_query_success_log, "record_query_success", new=receipt_writer),
        patch('src.routing.aggregate_matcher.record_aggregate_hit', new=hit_credit),
        patch.object(qr_runtime, "write_execution_receipt", new=runtime_writer),
    ):
        result = await routes.execute_with_observation(
            bound=bound,
            decision=decision,
            db=db,
            user_identity="analyst@example.com",
            tenant_id="tenant-1",
            deferred=True,
        )

    assert result[0] == [{"value": Decimal("12.3400")}]
    assert isinstance(result[0][0]["value"], Decimal)
    execute.assert_awaited_once_with(bound, decision, db)
    assert decision.route_type == "source"
    receipt_writer.assert_not_awaited()
    hit_credit.assert_not_awaited()
    runtime_writer.assert_not_awaited()


@pytest.mark.asyncio
async def test_ordinary_observation_keeps_one_receipt_and_hit_credit():
    bound = _bound()
    decision = _decision()
    source = SimpleNamespace(id=uuid.uuid4(), source_type="postgresql")
    execute = AsyncMock(return_value=([{"value": None}], 17, ["value"], source))
    receipt_writer = AsyncMock()
    hit_credit = AsyncMock()
    db = AsyncMock()
    with (
        patch.object(qr_routed_execution, "execute_routed_query", new=execute),
        patch.object(qr_query_success_log, "record_query_success", new=receipt_writer),
        patch('src.routing.aggregate_matcher.record_aggregate_hit', new=hit_credit),
    ):
        result = await routes.execute_with_observation(
            bound=bound,
            decision=decision,
            db=db,
            user_identity="analyst@example.com",
            tenant_id="tenant-1",
        )

    assert result[0] == [{"value": None}]
    assert decision.route_type == "source"
    receipt_writer.assert_awaited_once()
    hit_credit.assert_awaited_once_with(decision.pending_hit_credit, db)


@pytest.mark.asyncio
async def test_deferred_wrapper_returns_typed_evidence_without_rows_in_receipt():
    bound = _bound()
    decision = _decision()
    source = SimpleNamespace(id=uuid.uuid4(), source_type="postgresql")
    db = AsyncMock()
    with patch.object(
        qr_query_observation,
        "execute_with_observation",
        new=AsyncMock(
            return_value=([{"value": Decimal("7.125")}, {"value": None}], 33, ["value"], source, 4, decision)
        ),
    ) as observed:
        evidence = await routes.execute_deferred_observation(
            bound=bound,
            decision=decision,
            db=db,
            user_identity="analyst@example.com",
            tenant_id="tenant-1",
            client_kind="agent",
        )

    observed.assert_awaited_once()
    assert observed.call_args.kwargs["deferred"] is True
    assert evidence.rows == ({"value": Decimal("7.125")}, {"value": None})
    assert isinstance(evidence.rows[0]["value"], Decimal)
    assert evidence.receipt_draft.validate()["observation"]["rows_returned"] == 2
    assert "rows" not in evidence.receipt_draft.validate()
    assert "result_rows" not in evidence.receipt_draft.validate()
    assert evidence.decision.step_id
