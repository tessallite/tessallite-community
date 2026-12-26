"""Scope admission for JDBC statements before routing or source execution."""
import pytest
from fastapi import HTTPException, Request
from starlette.datastructures import Headers

from shared.auth.middleware import CurrentUser
from shared.middleware.internal_bypass import internal_request_headers
from src.api.execute_routes import execute_query
from src.api.governed_query import validate_jdbc_relation_scopes
from src.api.query_contracts import ExecuteRequest


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,first_persona", [
    ("SELECT amount FROM sales_eu UNION ALL SELECT amount FROM sales_apac", "eu"),
    ("SELECT amount FROM sales_apac UNION ALL SELECT amount FROM sales_eu", "apac"),
    ("WITH report AS (SELECT amount FROM sales_apac) "
     "SELECT eu.amount FROM sales_eu eu JOIN report r ON eu.amount = r.amount", "eu"),
    ("SELECT eu.amount FROM sales_eu eu "
     "JOIN archived_sales old ON eu.amount = old.amount", "eu"),
])
async def test_jdbc_refuses_a_statement_without_one_consistent_scope(sql, first_persona):
    body = ExecuteRequest(
        model_id="sales", persona_id=first_persona, protocol="jdbc", raw_query=sql,
        jdbc_relation_scopes={
            "sales_eu": ("sales", "eu", False),
            "sales_apac": ("sales", "apac", False),
            "archived_sales": ("archive", "eu", False),
        },
    )
    request = Request({"type": "http", "headers": Headers(internal_request_headers()).raw})
    user = CurrentUser(user_id="analyst", tenant_id="tenant", email="analyst@example.com", role="viewer")
    with pytest.raises(HTTPException) as refused:
        await execute_query(body, request, current_user=user)
    assert refused.value.status_code == 422
    assert refused.value.detail["sqlstate"] == "0A000"


def test_cte_names_do_not_select_a_catalogue_persona():
    body = ExecuteRequest(
        model_id="sales", persona_id="eu", protocol="jdbc",
        raw_query="WITH sales_apac AS (SELECT amount FROM sales_eu) SELECT amount FROM sales_apac",
        jdbc_relation_scopes={
            "sales_eu": ("sales", "eu", False), "sales_apac": ("sales", "apac", False),
        },
    )
    validate_jdbc_relation_scopes(body, trusted_gateway=True)
    with pytest.raises(HTTPException) as refused:
        validate_jdbc_relation_scopes(body, trusted_gateway=False)
    assert refused.value.status_code == 403


@pytest.mark.asyncio
async def test_jdbc_field_surface_carries_the_declared_measure_type(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from src.api import field_surface

    last_order = SimpleNamespace(
        id=uuid4(), name="last_order", display_name="Last order",
        description=None, display_folder=None, source_column_id=uuid4(),
        user_defined_attribute_id=None, data_type="date", default_agg="max",
    )
    # A composite measure is answered by name and is not part of SELECT *.
    gap = SimpleNamespace(**{
        **vars(last_order), "id": uuid4(), "name": "gap", "measure_type": "composite",
        "data_type": "numeric", "source_column_id": None,
    })
    shape = SimpleNamespace(
        user_defined_attribute_rows=[], columns_by_id={}, dimensions=[], measures=[last_order, gap],
    )
    surface = SimpleNamespace(dimensions=[], measures=[str(last_order.id), str(gap.id)])
    monkeypatch.setattr(field_surface, "deployed_table_connectors", AsyncMock(return_value={}))
    fields = await field_surface.jdbc_catalogue_fields(object(), uuid4(), shape, surface)
    assert [(field.name, field.data_type, field.is_star_column) for field in fields.measures] == [
        ("last_order", "date", True), ("gap", "numeric", False),
    ]
