"""Bug-7446: scratchpad _validate_expression must enforce a single
*scalar* expression boundary — not just a single-statement boundary.

Covers:
  - Valid scalar expressions pass.
  - UNION, subqueries, multi-statement inputs are rejected.
  - sqlglot parse errors are rejected.
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from src.api.scratchpad_measures import _validate_expression

pytestmark = pytest.mark.unit


class TestValidateExpressionScalarBoundary:
    def test_simple_arithmetic_accepted(self):
        _validate_expression("1 + 2")

    def test_function_call_accepted(self):
        _validate_expression("ROUND(price * 1.1, 2)")

    def test_column_reference_accepted(self):
        _validate_expression("amount * 0.9")

    def test_case_expression_accepted(self):
        _validate_expression("CASE WHEN x > 0 THEN 1 ELSE 0 END")

    def test_aggregate_function_accepted(self):
        _validate_expression("SUM(amount)")

    def test_byte_literal_save_is_refused_with_guidance(self):
        """Bug-13382: scratchpad saves use the shared byte-literal refusal."""
        with pytest.raises(HTTPException) as caught:
            _validate_expression("b'abc'")
        assert caught.value.status_code == 400
        assert "Byte literals are not supported" in caught.value.detail

    def test_postgres_text_to_bytea_cast_is_accepted(self):
        """Bug-13382: an authored text cast remains a valid scalar expression."""
        _validate_expression("CAST(E'x' AS BYTEA)")

    def test_union_rejected(self):
        """Bug-7446: ``1 UNION SELECT 2`` wraps to one AST but is not scalar."""
        with pytest.raises(HTTPException) as exc_info:
            _validate_expression("1 UNION SELECT 2")
        assert exc_info.value.status_code == 400
        assert "scalar" in exc_info.value.detail.lower() or "set operation" in exc_info.value.detail.lower()

    def test_subquery_rejected(self):
        """Bug-7446: ``(SELECT MAX(secret) FROM other)`` is a subquery."""
        with pytest.raises(HTTPException) as exc_info:
            _validate_expression("(SELECT MAX(secret) FROM other)")
        assert exc_info.value.status_code == 400

    def test_multi_statement_rejected(self):
        with pytest.raises(HTTPException) as exc_info:
            _validate_expression("1; SELECT 2")
        assert exc_info.value.status_code == 400

    def test_malformed_sql_rejected(self):
        with pytest.raises(HTTPException) as exc_info:
            _validate_expression("SELECT FROM WHERE")
        assert exc_info.value.status_code == 400

    def test_intersect_rejected(self):
        with pytest.raises(HTTPException) as exc_info:
            _validate_expression("1 INTERSECT SELECT 2")
        assert exc_info.value.status_code == 400

    def test_correlated_subquery_rejected(self):
        with pytest.raises(HTTPException) as exc_info:
            _validate_expression("(SELECT COUNT(*) FROM t WHERE t.id = 1)")
        assert exc_info.value.status_code == 400

    @pytest.mark.parametrize(
        "expression",
        [
            'SUM("update") + SUM("union")',
            "SUM(CASE WHEN status = 'UPDATE' AND region = 'UNION' THEN amount ELSE 0 END)",
            "SUM(CASE WHEN note = 'a; -- /* (b' THEN amount ELSE 0 END)",
        ],
    )
    def test_quoted_identifiers_and_keyword_string_literals_accepted(self, expression):
        _validate_expression(expression)

    @pytest.mark.parametrize(
        "expression",
        [
            "",
            "   ",
            "1 FROM other",
            "1 WHERE 1 = 1",
            "1, 2",
            "SUM(a); DROP TABLE t",
            "DROP TABLE orders",
            "INSERT INTO t VALUES (1)",
            "DELETE FROM t",
            "SUM(a",
            "SUM(a))",
            "SUM(a) -- comment",
            "/* comment */ SUM(a)",
            "-- only a comment",
        ],
    )
    def test_clauses_comments_empty_and_dml_rejected(self, expression):
        with pytest.raises(HTTPException) as exc_info:
            _validate_expression(expression)
        assert exc_info.value.status_code == 400

@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("verdict,status", [
    ({"ok": True}, None), ({"ok": False, "errors": ["Excluded"]}, 400),
    ({}, 503), ([True], 503), ({"ok": 1}, 503), ("not JSON", 503),
])
async def test_model_validation_requires_an_explicit_verdict(verdict, status, scoped):
    """Bug-14189. Saving requires a definitive binding verdict in every scope."""
    import json
    from unittest.mock import patch
    from uuid import uuid4
    import httpx
    from src.api.scratchpad_measures import _validate_expression_against_model

    model, persona, group, foreign, fp, fg = [str(uuid4()) for _ in range(6)]
    seen = []
    def respond(request):
        seen.append(request)
        return httpx.Response(200, text=verdict) if isinstance(verdict, str) else httpx.Response(200, json=verdict)
    real_client = httpx.AsyncClient
    def client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(respond))
    with patch("src.api.scratchpad_measures.httpx.AsyncClient", client):
        scope = {"fact_group_id": group, "model_personas": {foreign: fp},
                 "model_fact_groups": {foreign: fg}, "_field_surface": {"internal": "not transported"}}
        call = _validate_expression_against_model(
            model, "sales", "SUM(amount)", "caller",
            persona_id=persona if scoped else None, query_scope=scope if scoped else None,
        )
        if status:
            with pytest.raises(HTTPException) as refused:
                await call
            assert refused.value.status_code == status
        else:
            await call
    request = seen[0]
    body = json.loads(request.content)
    assert request.url.path == "/api/v1/validate"
    assert request.headers["authorization"] == "Bearer caller"
    assert body["model_id"] == model
    if scoped:
        assert body["persona_id"] == persona
        assert body["fact_group_id"] == group
        assert body["model_personas"] == {foreign: fp}
        assert body["model_fact_groups"] == {foreign: fg}
    else:
        assert "persona_id" not in body and "fact_group_id" not in body
    assert "_field_surface" not in body


@pytest.mark.parametrize("create", [False, True])
def test_scratchpad_save_values_accept_a_custom_format_and_refuse_bad_fields(create):
    """Bug-14189. Both save bodies check the fields before writing to storage."""
    from pydantic import ValidationError
    from src.api.scratchpad_measures import ScratchpadCreate, ScratchpadUpdate

    body = ScratchpadCreate if create else ScratchpadUpdate
    fields = {"name": "  Margin  ", "expression": "1 + 2", "format": "#,##0.00"}
    assert body(**fields).name == "Margin"
    assert body(**fields).format == "#,##0.00"
    for field, value in (("name", " "), ("name", "x" * 256), ("format", " "), ("format", "0" * 256)):
        with pytest.raises(ValidationError, match=field):
            body(**{**fields, field: value})


@pytest.mark.asyncio
async def test_metadata_only_scoped_update_rebinds_before_any_persisted_change():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch
    from uuid import uuid4
    import httpx
    from src.api import scratchpad_measures as api
    from .conftest import make_mock_db, async_gen_from

    project, model, measure, persona, group = [uuid4() for _ in range(5)]
    row = SimpleNamespace(id=measure, model_id=model, created_by="reader", name="margin",
        display_name=None, expression="SUM(cost)")
    db = make_mock_db()
    db.get = AsyncMock(return_value=row)
    seen = []
    def respond(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": False, "errors": ["Outside selected group"]})
    real_client = httpx.AsyncClient
    def client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(respond))
    with (
        patch("src.api.scratchpad_measures.httpx.AsyncClient", client),
        patch("src.api.scratchpad_measures.get_tenant_db", async_gen_from(db)),
        patch("src.api.scratchpad_measures.ensure_model_in_project",
              AsyncMock(return_value=SimpleNamespace(slug="sales"))),
    ):
        with pytest.raises(HTTPException) as refused:
            await api.update_scratchpad_measure(project, model, measure,
                api.ScratchpadUpdate(display_name="renamed"),
                SimpleNamespace(tenant_id="tenant", email="reader", raw_token="caller"),
                persona_id=persona, query_scope={"fact_group_id": str(group)})
    assert refused.value.status_code == 400
    assert row.display_name is None
    db.commit.assert_not_awaited()
    db.refresh.assert_not_awaited()
    import json
    assert json.loads(seen[0].content)["fact_group_id"] == str(group)

@pytest.mark.asyncio
async def test_create_http_bridge_checks_current_deployment_before_expression_write():
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch
    from uuid import uuid4
    import httpx
    from src.auth.middleware import CurrentUser, get_current_user
    from src.main import app
    from .conftest import TEST_MODEL_ID, TEST_PROJECT_ID, TEST_TENANT, TEST_USER_ID, make_mock_db, async_gen_from

    persona, group, foreign, fp, fg, version = [str(uuid4()) for _ in range(6)]
    user = CurrentUser(user_id=TEST_USER_ID, tenant_id=TEST_TENANT, email=TEST_USER_ID, raw_token="caller")
    app.dependency_overrides[get_current_user] = lambda: user
    surface = {"model_id": str(TEST_MODEL_ID), "deployed_version_id": version, "persona_id": persona,
        "fact_group_id": group, "measures": [], "dimensions": [], "hierarchies": [],
        "columns": [], "user_defined_attributes": [], "targets": []}
    seen = []
    def respond(request):
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=surface)
        assert request.url.path == "/api/v1/validate"
        body = json.loads(request.content)
        assert body["persona_id"] == persona
        assert body["fact_group_id"] == group
        assert body["model_personas"] == {foreign: fp}
        assert body["model_fact_groups"] == {foreign: fg}
        assert "_field_surface" not in body
        return httpx.Response(200, json={"ok": False, "errors": ["Outside selected group"]})
    real_client = httpx.AsyncClient
    def router_client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(respond))
    db = make_mock_db()
    url = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/scratchpad-measures"
    params = {"persona_id": persona, "fact_group_id": group, "model_persona": f"{foreign}:{fp}",
        "model_fact_group": f"{foreign}:{fg}", "expected_deployed_version_id": version}
    try:
        async with real_client(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            with (
                patch("src.api.scratchpad_measures.httpx.AsyncClient", router_client),
                patch("src.api.scratchpad_measures.get_tenant_db", async_gen_from(db)),
                patch("src.api.scratchpad_measures.ensure_model_in_project",
                      AsyncMock(return_value=SimpleNamespace(slug="sales"))),
            ):
                response = await client.post(url, params=params, json={"name": "margin", "expression": "SUM(amount)"})
                assert response.status_code == 400
                assert "Outside selected group" in response.json()["detail"]
                db.add.assert_not_called()
                db.commit.assert_not_awaited()
                surface["deployed_version_id"] = str(uuid4())
                seen.clear()
                response = await client.post(url, params=params, json={"name": "margin", "expression": "SUM(amount)"})
                assert response.status_code == 409
                assert all(request.method == "GET" for request in seen)
                db.commit.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(get_current_user, None)
