"""Tests for KPI snapshot API endpoints."""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from .result_fakes import FakeScalarResult
from shared.db.models import Model, ModelColumn

from src.auth.middleware import CurrentUser, get_current_user
from src.kpi_evaluator import EvaluationContext
from src.main import app

from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    TEST_TENANT,
    TEST_USER_ID,
    async_gen_from,
    make_mock_db,
    make_model,
)

# F-017-12: shim caller_has_role to the token-role decision for these mocked-db
# unit tests (see conftest.kpi_effective_role).
pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("kpi_effective_role")]

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/kpis"


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["snapshots", "snapshots/latest", "trend-series"])
async def test_a3_visible_kpi_history_refuses_persona_scoped_values(client, suffix):
    """Model-wide stored rows are not proven equivalent to live persona policy."""
    app.dependency_overrides[get_current_user] = lambda: _make_user(role="viewer")
    db = make_mock_db()
    kpi = _kpi()
    db.get = _history_get(kpi)
    old = _snapshot(kpi_id=kpi.id)
    old.snapshot_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
    db.execute = AsyncMock(return_value=_ScalarResult([old]))
    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(
                return_value=types.SimpleNamespace(
                    id=uuid.uuid4(), included_measure_ids=None, included_dimension_ids=None,
                    default_filters={"Region": "West"},
                )
            )),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                return_value=({kpi.id: kpi}, [], None),
            )),
            patch("src.api.kpis._kpi_binds_for_persona", new=AsyncMock(
                return_value=True,
            )),
        ):
            response = await client.get(f"{PREFIX}/{kpi.id}/{suffix}")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert response.status_code == 409
    assert "narrowed access" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["snapshots", "snapshots/latest", "trend-series"])
async def test_a3_invisible_kpi_history_is_404(client, suffix):
    """Bug-10379 keeps the KPI visibility decision as the history gate."""
    app.dependency_overrides[get_current_user] = lambda: _make_user(role="viewer")
    db = make_mock_db()
    db.get = _history_get(None)
    try:
        with patch("src.api.kpis.get_tenant_db", async_gen_from(db)):
            response = await client.get(f"{PREFIX}/{uuid.uuid4()}/{suffix}")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["snapshots", "snapshots/latest", "trend-series"])
async def test_cross_model_history_tracks_live_grants_but_never_returns_unproven_values(client, suffix):
    """Child denial hides the KPI; child allow still cannot authorize stored history."""
    app.dependency_overrides[get_current_user] = lambda: _make_user(role="viewer")
    db = make_mock_db()
    kpi = _kpi()
    kpi.expression = "measure('CrossModelMetric')"
    kpi.kpi_type = "simple_measure"
    deployed_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID,
        deployed_version_id=uuid.uuid4(), deploy_epoch=2,
    )
    child_measure = types.SimpleNamespace(
        id=uuid.uuid4(), name="CrossModelMetric",
        measure_type="composite", semantic_program_id=uuid.uuid4(),
        cross_model_source_measure_id=uuid.uuid4(),
    )
    db.get = AsyncMock(side_effect=lambda cls, _id: kpi if cls.__name__ == "KPI" else deployed_model)
    bind = AsyncMock(side_effect=[True, False, True])
    old = _snapshot(kpi_id=kpi.id)
    db.execute = AsyncMock(side_effect=[
        _ScalarResult([]), _ScalarResult([old]),
        _ScalarResult([]), _ScalarResult([old]),
    ])
    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                return_value=({kpi.id: kpi}, [child_measure], None),
            )),
            patch("src.api.kpis._kpi_binds_for_persona", new=bind),
        ):
            allowed_before = await client.get(f"{PREFIX}/{kpi.id}/{suffix}")
            denied = await client.get(f"{PREFIX}/{kpi.id}/{suffix}")
            allowed_after = await client.get(f"{PREFIX}/{kpi.id}/{suffix}")
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert allowed_before.status_code == 409
    assert "narrowed access" in allowed_before.json()["detail"]
    assert denied.status_code == 404
    assert allowed_after.status_code == 409
    assert "narrowed access" in allowed_after.json()["detail"]
    assert all(call.kwargs["persona_id"] is None for call in bind.await_args_list)
    # The restrictive cross-model branch refuses before issuing any snapshot read.
    assert db.execute.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy_case", "role", "rule_kind", "applies_to_roles", "expected_status"),
    [
        ("matching role predicate", "viewer", "role_predicate", ["viewer"], 409),
        ("wildcard role predicate", "viewer", "role_predicate", ["*"], 409),
        ("user mapping rule", "viewer", "user_mapping", None, 409),
        ("privileged unmatched audience exemption", "tenant_admin", "role_predicate", ["viewer"], 200),
    ],
)
async def test_history_scope_uses_effective_compiled_policy(
    client, policy_case, role, rule_kind, applies_to_roles, expected_status,
):
    """Matching, wildcard and mapping policies restrict; privileged unmatched is a no-op."""
    app.dependency_overrides[get_current_user] = lambda: _make_user(role=role)
    db = make_mock_db()
    kpi = _kpi()
    db.get = _history_get(kpi)
    snapshot = _snapshot(kpi_id=kpi.id)
    region_column = ("region_code", "public.regions", "region_code", uuid.uuid4(), "text")

    async def execute(statement):
        if statement.column_descriptions[0]["entity"] is ModelColumn:
            return _ScalarResult([region_column])
        return _ScalarResult([snapshot])

    db.execute = AsyncMock(side_effect=execute)
    mapping_table_id = uuid.uuid4()
    rule = types.SimpleNamespace(
        id=uuid.uuid4(), rule_type=rule_kind, name=policy_case,
        dimension_path="region.region_code",
        predicate_expression=(
            "dimension_equals('region.region_code', 'NORTH')"
            if rule_kind == "role_predicate" else None
        ),
        applies_to_roles=applies_to_roles, attribute_source="role",
        attribute_claim_name=None, mapping_table_id=(
            mapping_table_id if rule_kind == "user_mapping" else None
        ),
        mapping_user_column="user_email", mapping_value_column="region_code",
        is_enabled=True,
    )
    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                return_value=({kpi.id: kpi}, [], None),
            )),
            patch("src.api.kpis._kpi_binds_for_persona", new=AsyncMock(return_value=True)),
            patch("src.api.row_security._resolve_model_connector", new=AsyncMock(
                return_value=("postgresql", None),
            )),
            patch("shared.security.predicate_compiler._load_rules_for_model",
                  new=AsyncMock(return_value=[rule])),
            patch("shared.security.predicate_compiler._load_mapping_table",
                  new=AsyncMock(return_value=types.SimpleNamespace(
                      id=mapping_table_id, physical_name="security.user_regions", source_id="src",
                  ))),
        ):
            response = await client.get(f"{PREFIX}/{kpi.id}/snapshots/latest")
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == expected_status, policy_case
    if expected_status == 200:
        assert response.json()["id"] == str(snapshot.id)
    else:
        assert "narrowed access" in response.json()["detail"]


@pytest.mark.asyncio
async def test_authorized_persona_bypass_preserves_history_access(client):
    app.dependency_overrides[get_current_user] = lambda: _make_user(role="viewer")
    db = make_mock_db()
    kpi = _kpi()
    db.get = _history_get(kpi)
    snapshot = _snapshot(kpi_id=kpi.id)
    db.execute = AsyncMock(return_value=_ScalarResult([snapshot]))
    persona = types.SimpleNamespace(
        id=uuid.uuid4(), bypass_row_security=True, default_filters={},
    )
    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=persona)),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                return_value=({kpi.id: kpi}, [], None),
            )),
            patch("src.api.kpis._kpi_binds_for_persona", new=AsyncMock(return_value=True)),
            patch("src.api.row_security._resolve_model_connector", new=AsyncMock()) as connector,
            patch("src.api._population_scope.compile_row_security", new=AsyncMock()) as compiler,
        ):
            response = await client.get(f"{PREFIX}/{kpi.id}/snapshots/latest")
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    assert response.json()["id"] == str(snapshot.id)
    connector.assert_not_awaited()
    compiler.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_fails_closed_when_effective_rls_compile_fails(client):
    from shared.security import RowSecurityCompileError

    app.dependency_overrides[get_current_user] = lambda: _make_user(role="viewer")
    db = make_mock_db()
    kpi = _kpi()
    db.get = _history_get(kpi)
    db.execute = AsyncMock(return_value=_ScalarResult([_snapshot(kpi_id=kpi.id)]))
    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                return_value=({kpi.id: kpi}, [], None),
            )),
            patch("src.api.kpis._kpi_binds_for_persona", new=AsyncMock(return_value=True)),
            patch("src.api.row_security._resolve_model_connector", new=AsyncMock(
                return_value=("postgresql", None),
            )),
            patch("src.api._population_scope.compile_row_security", new=AsyncMock(
                side_effect=RowSecurityCompileError("malformed policy"),
            )),
        ):
            response = await client.get(f"{PREFIX}/{kpi.id}/snapshots/latest")
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 503
    assert response.json()["detail"] == "KPI history policy proof unavailable"


@pytest.mark.asyncio
async def test_kpi_history_is_404_when_persona_explain_refuses(client):
    """Owner's 14.4b verdict gates the KPI and all of its history as one unit."""
    app.dependency_overrides[get_current_user] = lambda: _make_user(role="viewer")
    db = make_mock_db()
    kpi = _kpi()
    db.get = _history_get(kpi)
    try:
        with (
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(
                return_value=types.SimpleNamespace(id=uuid.uuid4()),
            )),
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                return_value=({kpi.id: kpi}, [], None),
            )),
            patch("src.api.kpis._kpi_binds_for_persona", new=AsyncMock(
                return_value=False,
            )),
        ):
            response = await client.get(f"{PREFIX}/{kpi.id}/snapshots")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert response.status_code == 404


class _ScalarResult:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return FakeScalarResult(self._items)

    def all(self):
        return list(self._items)

    def first(self):
        return self._items[0] if self._items else None


def _kpi(
    *,
    kpi_id: uuid.UUID | None = None,
    name: str = "Test KPI",
    snapshot_frequency: str | None = "0 23 * * *",
    certification_status: str = "certified",
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=kpi_id or uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        name=name,
        certification_status=certification_status,
        snapshot_frequency=snapshot_frequency,
        is_deployed=True,
    )


def _history_get(kpi):
    """Canonical parent model and a published live KPI for history authorization."""
    model = make_model()
    model.deployed_version_id = uuid.uuid4()
    return AsyncMock(
        return_value=kpi,
        side_effect=lambda cls, _id: model if cls is Model else kpi,
    )


def _snapshot(
    *,
    kpi_id: uuid.UUID,
    snapshot_id: uuid.UUID | None = None,
    value: float | None = 42.5,
    target: float | None = 50.0,
    status: int | None = 1,
    status_label: str | None = "On Track",
    trend_pct: float | None = 5.2,
    hours_ago: int = 0,
) -> types.SimpleNamespace:
    from decimal import Decimal
    return types.SimpleNamespace(
        id=snapshot_id or uuid.uuid4(),
        kpi_id=kpi_id,
        snapshot_at=datetime(2026, 6, 1, 23 - hours_ago, 0, 0, tzinfo=timezone.utc),
        value=Decimal(str(value)) if value is not None else None,
        target=Decimal(str(target)) if target is not None else None,
        status=status,
        status_label=status_label,
        trend_pct=Decimal(str(trend_pct)) if trend_pct is not None else None,
        filters_applied=None,
        evaluation_ms=120,
        created_at=NOW,
    )


def _make_user(role: str | None = None, email: str = TEST_USER_ID) -> CurrentUser:
    return CurrentUser(
        user_id=email, tenant_id=TEST_TENANT, email=email, role=role,
    )


@pytest.mark.asyncio
async def test_live_value_withholds_unproved_global_history_and_composite_bounds():
    from src.api import kpis as api
    from src.kpi_composite import ChildScore

    kpi = _kpi()
    kpi.trend_sparkline_periods = 12
    kpi.presentation_meta = {}
    ctx = EvaluationContext(
        kpi_id=kpi.id, kpi_name=kpi.name, trend_period="month",
        target_type="static", target_value=200,
    )
    snapshot = _snapshot(kpi_id=kpi.id, value=1_000_000)
    db = make_mock_db()
    db.execute = AsyncMock(return_value=_ScalarResult([snapshot]))
    actor_token = api._kpi_history_actor.set(_make_user(role="viewer"))
    verdicts_token = api._kpi_history_verdicts.set({})
    try:
        with patch("src.api.kpis._kpi_history_scope_is_full", new=AsyncMock(return_value=False)):
            narrowed = await api._finalize_kpi_response(
                kpi, ctx, db, 100, 200, model_id=TEST_MODEL_ID,
            )
            child = ChildScore(kpi_id=str(kpi.id), kpi_name=kpi.name,
                               raw_value=100, target=200, weight=1)
            await api._apply_snapshot_bounds_for_min_max(
                db, [child], [kpi], "min_max", None, None,
                effective_persona_id=None,
            )
        assert narrowed.value == 100
        assert narrowed.trend_series is None
        assert narrowed.trend_pct is None
        assert child.bound_min is None and child.bound_max is None
        db.execute.assert_not_awaited()
    finally:
        api._kpi_history_verdicts.reset(verdicts_token)
        api._kpi_history_actor.reset(actor_token)


@pytest.mark.asyncio
async def test_live_value_keeps_history_when_current_scope_is_full():
    from src.api import kpis as api

    kpi = _kpi()
    kpi.trend_sparkline_periods = 12
    ctx = EvaluationContext(
        kpi_id=kpi.id, kpi_name=kpi.name, trend_period="month",
        target_type="static", target_value=200,
    )
    db = make_mock_db()
    db.execute = AsyncMock(return_value=_ScalarResult([
        _snapshot(kpi_id=kpi.id, value=1_000_000),
    ]))
    db.scalar = AsyncMock(return_value=None)
    actor_token = api._kpi_history_actor.set(_make_user(role="viewer"))
    verdicts_token = api._kpi_history_verdicts.set({})
    try:
        with patch("src.api.kpis._kpi_history_scope_is_full", new=AsyncMock(return_value=True)):
            full = await api._finalize_kpi_response(
                kpi, ctx, db, 100, 200, model_id=TEST_MODEL_ID,
            )
        assert full.value == 100
        assert [point.value for point in full.trend_series] == [1_000_000]
        assert full.trend_pct is None
        db.execute.assert_awaited_once()
    finally:
        api._kpi_history_verdicts.reset(verdicts_token)
        api._kpi_history_actor.reset(actor_token)


# ---------------------------------------------------------------------------
# list_kpi_snapshots tests
# ---------------------------------------------------------------------------


class TestListKpiSnapshots:
    @pytest.fixture(autouse=True)
    def setup_auth(self):
        user = _make_user(role="viewer")
        app.dependency_overrides[get_current_user] = lambda: user
        # Bug-10379 removes the independent cutoff; visibility is checked by the route.
        with (
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                side_effect=lambda db, _model: (
                    {db.get.return_value.id: db.get.return_value}, [], None,
                ),
            )),
            patch("src.api.kpis._kpi_binds_for_persona", new=AsyncMock(return_value=True)),
            patch("src.api.kpis._kpi_history_rls_narrows", new=AsyncMock(return_value=False)),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
        ):
            yield
        app.dependency_overrides.pop(get_current_user, None)

    @pytest.mark.asyncio
    async def test_list_snapshots_returns_results(self, client):
        db = make_mock_db()
        kpi = _kpi()
        db.get = _history_get(kpi)

        snap1 = _snapshot(kpi_id=kpi.id, hours_ago=0)
        snap2 = _snapshot(kpi_id=kpi.id, hours_ago=1)
        db.execute = AsyncMock(return_value=_ScalarResult([snap1, snap2]))

        with patch("src.api.kpis.get_tenant_db", async_gen_from(db)):
            resp = await client.get(f"{PREFIX}/{kpi.id}/snapshots")

        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 2
        assert data[0]["kpi_id"] == str(kpi.id)
        assert data[0]["value"] == 42.5
        assert data[0]["target"] == 50.0
        assert data[0]["status"] == 1
        assert data[0]["status_label"] == "On Track"
        assert data[0]["trend_pct"] == 5.2
        assert data[0]["evaluation_ms"] == 120

    @pytest.mark.asyncio
    async def test_list_snapshots_empty(self, client):
        db = make_mock_db()
        kpi = _kpi()
        db.get = _history_get(kpi)
        db.execute = AsyncMock(return_value=_ScalarResult([]))

        with patch("src.api.kpis.get_tenant_db", async_gen_from(db)):
            resp = await client.get(f"{PREFIX}/{kpi.id}/snapshots")

        assert resp.status_code == 200
        assert resp.json() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("query", [
        "snapshots?limit=-1", "snapshots?limit=0", "snapshots?offset=-1",
        "trend-series?periods=0", "trend-series?periods=-5",
    ])
    async def test_history_paging_outside_its_range_is_refused(self, client, query):
        """Bug-14199: a negative or empty page is a request error, not a query."""
        db = make_mock_db()
        kpi = _kpi()
        db.get = _history_get(kpi)
        db.execute = AsyncMock(return_value=_ScalarResult([]))

        with patch("src.api.kpis.get_tenant_db", async_gen_from(db)):
            resp = await client.get(f"{PREFIX}/{kpi.id}/{query}")

        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_list_snapshots_kpi_not_found(self, client):
        db = make_mock_db()
        db.get = _history_get(None)

        fake_id = uuid.uuid4()
        with patch("src.api.kpis.get_tenant_db", async_gen_from(db)):
            resp = await client.get(f"{PREFIX}/{fake_id}/snapshots")

        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_list_snapshots_wrong_model(self, client):
        db = make_mock_db()
        # KPI belongs to a different model
        kpi = _kpi()
        kpi.model_id = uuid.uuid4()
        db.get = _history_get(kpi)

        with patch("src.api.kpis.get_tenant_db", async_gen_from(db)):
            resp = await client.get(f"{PREFIX}/{kpi.id}/snapshots")

        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_list_snapshots_with_null_values(self, client):
        db = make_mock_db()
        kpi = _kpi()
        db.get = _history_get(kpi)

        snap = _snapshot(
            kpi_id=kpi.id, value=None, target=None,
            status=None, status_label=None, trend_pct=None,
        )
        db.execute = AsyncMock(return_value=_ScalarResult([snap]))

        with patch("src.api.kpis.get_tenant_db", async_gen_from(db)):
            resp = await client.get(f"{PREFIX}/{kpi.id}/snapshots")

        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["value"] is None
        assert data[0]["target"] is None
        assert data[0]["trend_pct"] is None


# ---------------------------------------------------------------------------
# get_latest_kpi_snapshot tests
# ---------------------------------------------------------------------------


class TestGetLatestKpiSnapshot:
    @pytest.fixture(autouse=True)
    def setup_auth(self):
        user = _make_user(role="viewer")
        app.dependency_overrides[get_current_user] = lambda: user
        # Bug-10379 removes the independent cutoff; visibility is checked by the route.
        with (
            patch("src.api.kpis._kpi_visibility_rows", new=AsyncMock(
                side_effect=lambda db, _model: (
                    {db.get.return_value.id: db.get.return_value}, [], None,
                ),
            )),
            patch("src.api.kpis._kpi_binds_for_persona", new=AsyncMock(return_value=True)),
            patch("src.api.kpis._kpi_history_rls_narrows", new=AsyncMock(return_value=False)),
            patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)),
        ):
            yield
        app.dependency_overrides.pop(get_current_user, None)

    @pytest.mark.asyncio
    async def test_latest_snapshot_exists(self, client):
        db = make_mock_db()
        kpi = _kpi()
        db.get = _history_get(kpi)

        snap = _snapshot(kpi_id=kpi.id)
        db.execute = AsyncMock(return_value=_ScalarResult([snap]))

        with patch("src.api.kpis.get_tenant_db", async_gen_from(db)):
            resp = await client.get(f"{PREFIX}/{kpi.id}/snapshots/latest")

        assert resp.status_code == 200
        data = resp.json()
        assert data["kpi_id"] == str(kpi.id)
        assert data["value"] == 42.5

    @pytest.mark.asyncio
    async def test_latest_snapshot_none(self, client):
        db = make_mock_db()
        kpi = _kpi()
        db.get = _history_get(kpi)
        db.execute = AsyncMock(return_value=_ScalarResult([]))

        with patch("src.api.kpis.get_tenant_db", async_gen_from(db)):
            resp = await client.get(f"{PREFIX}/{kpi.id}/snapshots/latest")

        assert resp.status_code == 200
        assert resp.json() is None

    @pytest.mark.asyncio
    async def test_latest_snapshot_kpi_not_found(self, client):
        db = make_mock_db()
        db.get = _history_get(None)

        fake_id = uuid.uuid4()
        with patch("src.api.kpis.get_tenant_db", async_gen_from(db)):
            resp = await client.get(f"{PREFIX}/{fake_id}/snapshots/latest")

        assert resp.status_code == 404
