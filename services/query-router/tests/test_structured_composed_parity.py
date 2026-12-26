"""Structured clients (Excel add-in, headless) reach the same composition answers
as /execute (T20-A6: Bug-10450, Bug-10451)."""
from __future__ import annotations

import types
from unittest.mock import AsyncMock, patch

import pytest

from src.api import composed_delegation
from src.composition.semantic_program import _SUPPORTED_AGGREGATIONS
from src.ir.logical_query import LogicalQuery


def test_structured_rendering_covers_every_aggregation_the_engine_composes():
    assert set(composed_delegation._AGGREGATES) == set(_SUPPORTED_AGGREGATIONS)


def test_count_distinct_renders_as_count_distinct_never_count():
    sql = composed_delegation.render_semantic_sql(
        model_slug="m", measures=[("unique_customers", "count_distinct"), ("rows", "count")],
        dimensions=["region"], filters=[],
    )
    assert 'COUNT(DISTINCT "unique_customers") AS "unique_customers"' in sql
    assert 'COUNT("rows") AS "rows"' in sql


@pytest.mark.asyncio
async def test_a_mixed_scalar_total_is_classified_by_the_main_entry_first():
    older = AsyncMock(side_effect=AssertionError("older resolver must not decide first"))
    query = LogicalQuery(
        model_id="m", protocol="plugin", raw_query='{"measures":["sales"]}', requested_measures=["sales"],
        requested_dimensions=[], filters=[], grain=[], order_by=[], limit=None, offset=None, query_fingerprint="f",
    )
    with (
        patch.object(composed_delegation, "scalar_total_has_composite", AsyncMock(return_value=True)),
        patch.object(composed_delegation, "resolve_ordinary_composite_measure_program", older),
        patch.object(composed_delegation, "resolve_ordinary_separate_group_composition", older),
    ):
        assert await composed_delegation.needs_composition(object(), "m", query) is True
    older.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("dimensions, expect_limit", [([], False), (["region"], True)])
async def test_only_grouped_requests_carry_the_probe_limit(dimensions, expect_limit, scoped):
    import src.api.query_execution as qr_query_execution

    from src.api import routes

    captured = {}

    async def handle(request, _db, **_kw):
        captured["sql"] = request.raw_query
        captured["scope"] = (request.fact_group_id, request.model_fact_groups, request.model_personas)
        return types.SimpleNamespace(rows=[], receipt_id=None, part_receipt_ids=None)

    shape = types.SimpleNamespace(measures=[
        types.SimpleNamespace(name="variance", measure_type="composite", default_agg="sum"),
        types.SimpleNamespace(name="sales", measure_type="standard", default_agg="sum"),
    ])
    user = types.SimpleNamespace(tenant_id="t", email="u@example.com")
    with (
        patch.object(qr_query_execution, "_handle_execute", new=handle),
        patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
        patch("src.security.Principal.from_current_user",
              return_value=types.SimpleNamespace(user_identity="u@example.com")),
    ):
        await composed_delegation.execute_composed(
            object(), model=types.SimpleNamespace(id="m", slug="m"), shape=shape, persona_id=None,
            measures=["variance", "sales"], dimensions=dimensions, filters=[],
            order_by=[], limit=101, offset=None, current_user=user, client_kind="plugin",
            **({"fact_group_id": "home-group", "model_fact_groups": {"operand": "published-group"},
                "model_personas": {"operand": "current-persona"}} if scoped else {}),
        )
    assert ("LIMIT 101" in captured["sql"]) is expect_limit
    assert captured["scope"] == (("home-group", {"operand": "published-group"},
        {"operand": "current-persona"}) if scoped else (None, None, None))


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [True, False])
async def test_an_aggregation_the_engine_cannot_compose_is_a_typed_refusal(available):
    """Bug-14085: a quantile measure beside a composite is refused in words, not with HTTP 500."""
    from fastapi import HTTPException

    import src.api.query_execution as qr_query_execution
    from src.api import routes

    shape = types.SimpleNamespace(measures=[
        types.SimpleNamespace(name="variance", measure_type="composite", default_agg="sum"),
        types.SimpleNamespace(name="median_price", measure_type="standard", default_agg="p50"),
    ])
    handle = AsyncMock(side_effect=AssertionError("nothing is executed for a refused request"))
    denial = HTTPException(403, detail={"error_code": "OBJECT_NOT_AVAILABLE"})
    bind = AsyncMock(side_effect=None if available else denial)
    with (
        patch.object(qr_query_execution, "_handle_execute", new=handle),
        patch("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None)),
        patch("src.api.governed_query.bind_composition_fields", bind),
        pytest.raises(HTTPException) as refused,
    ):
        await composed_delegation.execute_composed(
            object(), model=types.SimpleNamespace(id="m", slug="m"), shape=shape, persona_id=None,
            measures=["variance", "median_price"], dimensions=["region"], filters=[],
            order_by=[], limit=101, offset=None,
            current_user=types.SimpleNamespace(tenant_id="t", email="u@example.com"),
            client_kind="plugin",
        )
    if available:
        assert refused.value.status_code == 422
        assert refused.value.detail["error_type"] == "composed_query_unsupported"
        assert "median_price" in refused.value.detail["message"]
    else:
        assert refused.value.detail == denial.detail
        assert refused.value.status_code == 403
    handle.assert_not_awaited()


@pytest.mark.asyncio
async def test_side_by_side_totals_explain_an_unavailable_comparison(monkeypatch):
    """Bug-14128: keep the comparison explanation through the independent totals path."""
    import src.api.query_execution as qr_query_execution
    from src.api import routes
    from src.api._sql_disclosure import project_route_diagnostics
    from src.rewrite.period_operations import UNPROVEN_COUNTERPART_NOTE

    request = routes.ExecuteRequest(
        model_id="report", protocol="jdbc",
        raw_query="SELECT SUM(variance) AS variance, SUM(prior) AS prior FROM report",
    )
    comparison = routes.ExecuteResponse(
        rows=[{"prior": None}], columns=["prior"], route_type="source", aggregate_id=None,
        execution_ms=1, bytes_processed=0, rows_returned=1, comparison_unavailable=True,
        reason="Private route diagnostic",
    )
    variance = routes.ExecuteResponse(
        rows=[{"variance": 7}], columns=["variance"], route_type="composite", aggregate_id=None,
        execution_ms=1, bytes_processed=0, rows_returned=1,
    )
    monkeypatch.setattr(qr_query_execution, "_handle_execute", AsyncMock(side_effect=[variance, comparison]))

    answer = await routes._execute_independent_totals(
        request, routes._parse(request), None, user_identity="viewer@example.test",
        principal=None, current_user=None, service_scope_verified=False,
        persona_id=None, persona=None, tenant_id="tenant",
    )

    assert answer.rows == [{"variance": 7, "prior": None}]
    assert answer.reason.count(UNPROVEN_COUNTERPART_NOTE) == 1
    reason = project_route_diagnostics(answer, [], entitled=False)["reason"]
    assert reason.count(UNPROVEN_COUNTERPART_NOTE) == 1
    assert "Private route diagnostic" not in reason
