"""Tests for Block E — Data Quality Rules."""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.main import app
from src.auth.middleware import CurrentUser, get_current_user
from .conftest import (
    TEST_TENANT,
    TEST_USER_ID,
    TEST_PROJECT_ID,
    TEST_MODEL_ID,
    NOW,
    async_gen_from,
    make_mock_db,
    routed_execute,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def auth_modeler():
    user = CurrentUser(user_id=TEST_USER_ID, tenant_id=TEST_TENANT, email=TEST_USER_ID)
    app.dependency_overrides[get_current_user] = lambda: user
    yield user
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
async def modeler_client(auth_modeler):
    import httpx
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        yield ac


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_model():
    return types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)


def _make_rule(rule_id: uuid.UUID | None = None):
    rid = rule_id or uuid.uuid4()
    return types.SimpleNamespace(
        id=rid,
        model_id=TEST_MODEL_ID,
        name="test-rule",
        target_type="column",
        target_id=uuid.uuid4(),
        rule_type="not_null",
        rule_config=None,
        severity="warn",
        is_enabled=True,
        block_on_failure=False,
        last_checked_at=None,
        last_violation_count=None,
        created_at=NOW,
        updated_at=NOW,
    )


# ---------------------------------------------------------------------------
# E.1 — CRUD API tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_rule_returns_201(modeler_client):
    """Bug-13104: a declared, owned column accepts the rule and returns 201."""
    rule_id = uuid.uuid4()
    target_id = uuid.uuid4()
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=_make_model())
    mock_db.execute.return_value.one_or_none.return_value = ("orders", "order_id", None, "integer")
    # A column rule needs exactly one plain dimension backed by that column.
    target_id = uuid.uuid4()
    mock_db.execute.return_value.scalars.return_value.all.return_value = [types.SimpleNamespace(
        name="order_id", source_column_id=target_id, calc_expression=None,
        user_defined_attribute_id=None,
    )]

    mock_db.add = MagicMock()

    async def _refresh(obj):
        obj.id = rule_id
        obj.created_at = NOW
        obj.updated_at = NOW
        obj.last_checked_at = None
        obj.last_violation_count = None

    mock_db.refresh = AsyncMock(side_effect=_refresh)

    with patch("src.api.data_quality.get_tenant_db", async_gen_from(mock_db)), patch(
        "src.api.data_quality.check_new_rule", new=AsyncMock(return_value=None),
    ):
        resp = await modeler_client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/data-quality-rules",
            json={
                "name": "no-nulls",
                "target_type": "column",
                "target_id": str(target_id),
                "rule_type": "not_null",
                "severity": "warn",
            },
        )

    assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
async def test_list_rules_returns_200(modeler_client):
    """A redacted count remains unavailable without reporting a failed check."""
    rule = _make_rule()
    rule.last_checked_at = NOW
    rule.last_violation_count = 17
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=_make_model())

    result = MagicMock()
    result.scalars.return_value.all.return_value = [rule]
    mock_db.execute = AsyncMock(return_value=result)

    with patch("src.api.data_quality.get_tenant_db", async_gen_from(mock_db)):
        resp = await modeler_client.get(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/data-quality-rules"
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert isinstance(body, list)
    assert len(body) == 1
    assert body[0]["name"] == "test-rule"
    assert body[0]["last_checked_at"] is not None
    assert body[0]["last_violation_count"] is None
    assert body[0]["last_check_error"] is None


@pytest.mark.asyncio
async def test_delete_rule_returns_204(modeler_client):
    """DELETE /data-quality-rules/{id} returns 204."""
    rule_id = uuid.uuid4()
    rule = _make_rule(rule_id)

    mock_db = make_mock_db()

    def _get_dispatch(cls, pk):
        if hasattr(cls, "__tablename__") and cls.__tablename__ == "models":
            return _make_model()
        if hasattr(cls, "__tablename__") and cls.__tablename__ == "data_quality_rules":
            return rule if pk == rule_id else None
        return None

    mock_db.get = AsyncMock(side_effect=_get_dispatch)

    with patch("src.api.data_quality.get_tenant_db", async_gen_from(mock_db)):
        resp = await modeler_client.delete(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/data-quality-rules/{rule_id}"
        )

    assert resp.status_code == 204, resp.text


@pytest.mark.asyncio
async def test_create_rule_invalid_type_returns_422(modeler_client):
    """Creating a rule with invalid rule_type returns 422."""
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=_make_model())

    with patch("src.api.data_quality.get_tenant_db", async_gen_from(mock_db)):
        resp = await modeler_client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/data-quality-rules",
            json={
                "name": "bad-rule",
                "target_type": "column",
                "target_id": str(uuid.uuid4()),
                "rule_type": "invalid_type",
                "severity": "warn",
            },
        )

    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# E.2 — Validator unit tests
# ---------------------------------------------------------------------------





# ---------------------------------------------------------------------------
# E.3 — Manual validate API test
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# E.4 — Violation history API test
# ---------------------------------------------------------------------------



@pytest.mark.asyncio
async def test_violations_endpoint_returns_list(modeler_client):
    """GET /data-quality-rules/{id}/violations returns violation list."""
    rule_id = uuid.uuid4()
    rule = _make_rule(rule_id)

    violation = types.SimpleNamespace(
        id=uuid.uuid4(),
        rule_id=rule_id,
        detected_at=NOW,
        violation_count=5,
        sample_values={"values": ["NULL"]},
        aggregate_id=None,
    )

    mock_db = make_mock_db()

    def _get_dispatch(cls, pk):
        if hasattr(cls, "__tablename__") and cls.__tablename__ == "models":
            return _make_model()
        if hasattr(cls, "__tablename__") and cls.__tablename__ == "data_quality_rules":
            return rule if pk == rule_id else None
        return None

    mock_db.get = AsyncMock(side_effect=_get_dispatch)

    violations_result = MagicMock()
    violations_result.scalars.return_value.all.return_value = [violation]
    mock_db.execute = AsyncMock(return_value=violations_result)

    with patch("src.api.data_quality.get_tenant_db", async_gen_from(mock_db)), patch(
        "src.api.data_quality.visible_stored_sample_targets",
        new=AsyncMock(return_value={(rule.target_type, str(rule.target_id))}),
    ):
        resp = await modeler_client.get(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/data-quality-rules/{rule_id}/violations"
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body) == 1
    assert body[0]["violation_count"] == 5


@pytest.mark.asyncio
async def test_violations_withhold_stored_examples_without_current_scope(modeler_client):
    rule = _make_rule()
    mock_db = make_mock_db()

    async def _get(cls, pk):
        return rule if pk == rule.id else _make_model()

    mock_db.get = AsyncMock(side_effect=_get)
    with patch("src.api.data_quality.get_tenant_db", async_gen_from(mock_db)), patch(
        "src.api.data_quality.visible_stored_sample_targets",
        new=AsyncMock(return_value=set()),
    ):
        resp = await modeler_client.get(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/data-quality-rules/{rule.id}/violations"
        )
    assert resp.status_code == 200, resp.text
    assert resp.json() == []


@pytest.mark.asyncio
async def test_stored_samples_need_current_population_and_bound_target():
    from src.api._stored_samples import visible_stored_sample_targets

    model_id = uuid.uuid4()
    version_id = uuid.uuid4()
    target_id = uuid.uuid4()
    db = make_mock_db()
    db.get = AsyncMock(return_value=types.SimpleNamespace(deployed_version_id=version_id))
    persona = types.SimpleNamespace(id=uuid.uuid4(), default_filters=None,
                                    bypass_row_security=False)
    surface = {
        "model_id": str(model_id), "deployed_version_id": str(version_id),
        "persona_id": str(persona.id), "fact_group_id": None,
        "measures": [], "dimensions": [], "hierarchies": [], "columns": [],
        "user_defined_attributes": [],
        "targets": [{"kind": "column", "id": str(target_id), "status": "available"}],
    }
    connector = object()
    user = CurrentUser(user_id=TEST_USER_ID, tenant_id=TEST_TENANT, email=TEST_USER_ID)
    with patch("src.api._stored_samples.resolve_effective_persona", new=AsyncMock(return_value=persona)), patch(
        "src.api.row_security._resolve_model_connector",
        new=AsyncMock(return_value=(connector, None)),
    ), patch("src.api._population_scope.compile_row_security", new=AsyncMock(return_value=None)) as policy, patch(
        "src.api._stored_samples.bound_field_surface", new=AsyncMock(return_value=surface),
    ):
        assert await visible_stored_sample_targets(db, model_id, user) == {
            ("column", str(target_id))
        }
        policy.return_value = object()
        assert await visible_stored_sample_targets(db, model_id, user) == set()
        persona.default_filters = {"region": "North"}
        assert await visible_stored_sample_targets(db, model_id, user) == set()


def test_glossary_samples_require_one_current_bound_attachment():
    from src.api._stored_samples import entry_samples_visible
    from src.api.glossary import _entry_to_response

    target_id = uuid.uuid4()
    entry = types.SimpleNamespace(
        id=uuid.uuid4(), model_id=TEST_MODEL_ID, term="Account", definition="Account",
        context_notes=None, source="heuristic", status="approved", version=1,
        superseded_by=None, created_by=None, proposed_is_hidden=None,
        visibility="show", confidence="high", sample_values=["secret"],
        created_at=NOW, updated_at=NOW, synonyms=[], attachments=[
            types.SimpleNamespace(id=uuid.uuid4(), entry_id=uuid.uuid4(),
                                  target_type="dimension", target_id=target_id)
        ],
    )
    assert _entry_to_response(entry).sample_values is None
    assert not entry_samples_visible(entry, set())
    targets = {("dimension", str(target_id))}
    assert _entry_to_response(
        entry, sample_visible=entry_samples_visible(entry, targets),
    ).sample_values == ["secret"]
    entry.attachments = []
    assert not entry_samples_visible(entry, targets)
