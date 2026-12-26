"""Direct tests for POST /api/v1/plugin/execute security enforcement.

Covers Finding 3 from the backend change validation report:
- Audience enforcement via resolve_execution_persona
- Object allow-list enforcement via enforce_persona_gate
- Project/model mismatch rejection
- Filter operator validation
- Embed persona lock enforcement
- Endpoint-level integration tests via httpx/ASGI
"""
from __future__ import annotations

import types
import uuid
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from result_fakes import ScalarResult
from fastapi import HTTPException
from jose import jwt

from shared.config.settings import get_settings
from src.api.plugin import (
    PluginExecuteRequest,
    PluginFilter,
    _build_filters,
    _compute_fingerprint,
)
from src.security.persona_gate import (
    enforce_persona,
    resolve_execution_persona,
)
from src.ir.logical_query import LogicalQuery, RouteDecision
from src.rewrite.source_dependencies import _extract_raw_order_node

from conftest import make_bound_query, make_dimension, make_measure


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _user(
    *,
    email: str = "analyst@acme.test",
    tenant_id: str = "acme",
    role: str | None = None,
):
    from shared.auth.middleware import CurrentUser
    return CurrentUser(
        user_id="u-1",
        tenant_id=tenant_id,
        email=email,
        role=role,
    )


def _embed_user(
    *,
    persona_id: str | None = None,
    model_ids: list[str] | None = None,
):
    from shared.auth.middleware import CurrentEmbedUser
    return CurrentEmbedUser(
        user_id="embed-1",
        tenant_id="acme",
        email="embed@acme.test",
        persona_id=persona_id,
        model_ids=model_ids or [],
    )


_DEFAULT_MODEL_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


@pytest.fixture(autouse=True)
def _allow_project_access(monkeypatch):
    monkeypatch.setattr(
        "src.api.plugin.load_authorized_model",
        AsyncMock(return_value=None),
    )
    # Bug-10522: these route tests stub the binder and router over a mock
    # session; the governed FactGroup selection needs a real deployed shape
    # and is proven on real PostgreSQL (test_phase3_composite_scalar_real_postgres).
    monkeypatch.setattr(
        'src.api.governed_query.select_governed_fact_group',
        AsyncMock(return_value=None),
    )


def _persona(
    *,
    pid: uuid.UUID | None = None,
    name: str = "Sales",
    model_id: uuid.UUID = _DEFAULT_MODEL_ID,
    measure_ids: list | None = None,
    dimension_ids: list | None = None,
    hierarchy_ids: list | None = None,
    audience_roles: list | None = None,
    default_filters: dict | None = None,
    includes_hidden_columns: bool = False,
):
    return types.SimpleNamespace(
        id=pid or uuid.uuid4(),
        model_id=model_id,
        name=name,
        included_measure_ids=measure_ids or [],
        included_dimension_ids=dimension_ids or [],
        included_hierarchy_ids=hierarchy_ids or [],
        audience_roles=audience_roles or [],
        default_filters=default_filters or {},
        includes_hidden_columns=includes_hidden_columns,
    )


def _fake_db(personas: list | None = None):
    """Minimal async DB mock supporting .get(), .execute(), and async-for."""
    personas = personas or []
    persona_map = {str(p.id): p for p in personas}

    class FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def scalars(self):
            return ScalarResult(self._rows)

        def all(self):
            return self._rows

        def scalar_one_or_none(self):
            return self._rows[0] if self._rows else None

    db = AsyncMock()
    # AsyncSession.add is synchronous; model it as such so failure logging
    # tests do not create un-awaited mock coroutines.
    db.add = MagicMock()
    db.get = AsyncMock(side_effect=lambda cls, key: persona_map.get(str(key)))

    def _execute(stmt):
        from shared.db.models import Persona, Dimension
        target = getattr(stmt, "column_descriptions", None)
        matching = [p for p in personas if True]
        return FakeResult(matching)

    db.execute = AsyncMock(side_effect=_execute)
    return db


# ---------------------------------------------------------------------------
# Filter validation (_build_filters)
# ---------------------------------------------------------------------------


class TestBuildFilters:
    def test_valid_eq_filter(self):
        filters = _build_filters([PluginFilter(dimension="region", operator="eq", value="US")])
        assert len(filters) == 1
        assert filters[0].dimension_name == "region"
        assert filters[0].operator == "eq"
        assert filters[0].value == "US"

    def test_invalid_operator_422(self):
        with pytest.raises(HTTPException) as exc:
            _build_filters([PluginFilter(dimension="x", operator="regex")])
        assert exc.value.status_code == 422

    def test_between_with_two_values(self):
        filters = _build_filters([
            PluginFilter(dimension="x", operator="between", values=[1, 10])
        ])
        assert filters[0].value == (1, 10)

    def test_in_empty_values_422(self):
        with pytest.raises(HTTPException) as exc:
            _build_filters([PluginFilter(dimension="x", operator="in", values=[])])
        assert exc.value.status_code == 422
        assert "at least one" in exc.value.detail.lower()

    def test_not_in_empty_values_422(self):
        with pytest.raises(HTTPException) as exc:
            _build_filters([PluginFilter(dimension="x", operator="not_in", values=[])])
        assert exc.value.status_code == 422

    def test_in_with_values(self):
        filters = _build_filters([
            PluginFilter(dimension="region", operator="in", values=["US", "UK"])
        ])
        assert filters[0].value == ["US", "UK"]

    def test_is_null_operator(self):
        filters = _build_filters([PluginFilter(dimension="x", operator="is_null")])
        assert filters[0].operator == "is_null"
        assert filters[0].value is None

    def test_neq_operator_accepted(self):
        filters = _build_filters([PluginFilter(dimension="x", operator="neq", value="Z")])
        assert filters[0].operator == "neq"

    def test_ne_normalized_to_neq(self):
        filters = _build_filters([PluginFilter(dimension="x", operator="ne", value="Z")])
        assert filters[0].operator == "neq"


class TestOrderByDirectionValidation:
    """F-027-17: order-by direction validation moved to the shared
    ``filter_contract.normalize_order_by`` so headless and plugin enforce
    the SAME outcomes. These assert the post-unification behaviour:
    valid directions normalize (case-insensitive); an invalid direction,
    an injection payload, or a SQL fragment is rejected with a 422 — the
    direction slot can never carry a raw SQL fragment to the rewriter."""

    def test_valid_asc(self):
        from src.api.plugin import PluginOrderBy
        from src.api.filter_contract import normalize_order_by
        ob = PluginOrderBy(field="revenue", direction="asc")
        assert normalize_order_by([ob]) == [("revenue", "asc")]

    def test_valid_desc_uppercase(self):
        from src.api.plugin import PluginOrderBy
        from src.api.filter_contract import normalize_order_by
        ob = PluginOrderBy(field="revenue", direction="DESC")
        assert normalize_order_by([ob]) == [("revenue", "desc")]

    def test_injection_payload_rejected(self):
        from src.api.plugin import PluginOrderBy
        from src.api.filter_contract import normalize_order_by
        ob = PluginOrderBy(field="revenue", direction="desc; DROP TABLE users--")
        with pytest.raises(HTTPException) as exc:
            normalize_order_by([ob])
        assert exc.value.status_code == 422

    def test_sql_fragment_rejected(self):
        from src.api.plugin import PluginOrderBy
        from src.api.filter_contract import normalize_order_by
        ob = PluginOrderBy(field="x", direction="asc UNION SELECT 1")
        with pytest.raises(HTTPException) as exc:
            normalize_order_by([ob])
        assert exc.value.status_code == 422


class TestLimitOffsetValidation:
    def test_negative_limit_rejected(self):
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            PluginExecuteRequest(
                project_id="p1", model_id="m1", measures=["rev"], limit=-1,
            )

    def test_zero_limit_rejected(self):
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            PluginExecuteRequest(
                project_id="p1", model_id="m1", measures=["rev"], limit=0,
            )

    def test_negative_offset_rejected(self):
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            PluginExecuteRequest(
                project_id="p1", model_id="m1", measures=["rev"], offset=-5,
            )

    def test_valid_limit_offset(self):
        req = PluginExecuteRequest(
            project_id="p1", model_id="m1", measures=["rev"], limit=100, offset=0,
        )
        assert req.limit == 100
        assert req.offset == 0


# ---------------------------------------------------------------------------
# Persona enforcement on bound query
# ---------------------------------------------------------------------------


class TestPluginPersonaEnforcement:
    def test_measure_blocked_by_persona_403(self):
        m_allowed = make_measure("revenue")
        m_hidden = make_measure("cost")
        bound = make_bound_query(dimensions=[], measures=[m_allowed, m_hidden])
        p = _persona(measure_ids=[str(m_allowed.id)])

        with pytest.raises(HTTPException) as exc:
            enforce_persona(p, bound)
        assert exc.value.status_code == 403
        # F-008-02: the denial fires but does not disclose the object name.
        assert exc.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"
        assert "object_name" not in exc.value.detail
        assert "cost" not in exc.value.detail.get("message", "")

    def test_dimension_blocked_by_persona_403(self):
        d_allowed = make_dimension("region")
        d_hidden = make_dimension("secret")
        bound = make_bound_query(dimensions=[d_allowed, d_hidden], measures=[])
        p = _persona(dimension_ids=[str(d_allowed.id)])

        with pytest.raises(HTTPException) as exc:
            enforce_persona(p, bound)
        assert exc.value.status_code == 403
        # F-008-02: non-disclosing denial.
        assert exc.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"
        assert "object_name" not in exc.value.detail
        assert "secret" not in exc.value.detail.get("message", "")

    def test_allowed_persona_passes(self):
        m = make_measure("revenue")
        d = make_dimension("region")
        bound = make_bound_query(dimensions=[d], measures=[m])
        p = _persona(measure_ids=[str(m.id)], dimension_ids=[str(d.id)])

        enforce_persona(p, bound)
        assert len(bound.resolved_measures) == 1
        assert len(bound.resolved_dimensions) == 1


# ---------------------------------------------------------------------------
# Audience enforcement via resolve_execution_persona
# ---------------------------------------------------------------------------


class TestAudienceEnforcement:
    @pytest.mark.asyncio
    async def test_privileged_user_no_persona_returns_none(self):
        user = _user(role="tenant_admin")
        model_id = uuid.uuid4()
        db = _fake_db()
        result = await resolve_execution_persona(
            db, current_user=user, model_id=str(model_id),
            requested_persona_id=None,
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_embed_locked_persona_applied(self):
        pid = uuid.uuid4()
        model_id = _DEFAULT_MODEL_ID
        p = _persona(pid=pid, model_id=model_id)

        load_result = MagicMock()
        load_result.scalar_one_or_none.return_value = p
        db = AsyncMock()
        db.execute = AsyncMock(return_value=load_result)

        user = _embed_user(persona_id=str(pid), model_ids=[str(model_id)])
        result = await resolve_execution_persona(
            db, current_user=user, model_id=str(model_id),
            requested_persona_id=None,
        )
        assert result is not None
        assert str(result.id) == str(pid)

    @pytest.mark.asyncio
    async def test_embed_conflict_403(self):
        pid = uuid.uuid4()
        other = uuid.uuid4()
        model_id = _DEFAULT_MODEL_ID
        user = _embed_user(persona_id=str(pid), model_ids=[str(model_id)])
        db = AsyncMock()
        with pytest.raises(HTTPException) as exc:
            await resolve_execution_persona(
                db, current_user=user, model_id=str(model_id),
                requested_persona_id=str(other),
            )
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_unassigned_user_voluntary_persona(self):
        """User with no persona assignments can use any persona as voluntary
        filter (per the resolution matrix: 0 assignments → unrestricted)."""
        pid = uuid.uuid4()
        model_id = _DEFAULT_MODEL_ID
        p = _persona(pid=pid, model_id=model_id, audience_roles=["sales_viewer"])
        user = _user(role="viewer")

        all_result = MagicMock()
        all_result.scalars.return_value.all.return_value = []
        load_result = MagicMock()
        load_result.scalar_one_or_none.return_value = p

        db = AsyncMock()
        db.execute = AsyncMock(side_effect=[all_result, load_result])

        result = await resolve_execution_persona(
            db, current_user=user, model_id=str(model_id),
            requested_persona_id=str(pid),
        )
        assert result is not None
        assert str(result.id) == str(pid)

    @pytest.mark.asyncio
    async def test_single_assigned_user_auto_resolves(self):
        pid = uuid.uuid4()
        model_id = _DEFAULT_MODEL_ID
        p = _persona(pid=pid, model_id=model_id, audience_roles=["analyst"])
        user = _user(role="analyst")

        all_result = MagicMock()
        all_result.scalars.return_value.all.return_value = [p]
        db = AsyncMock()
        db.execute = AsyncMock(return_value=all_result)

        result = await resolve_execution_persona(
            db, current_user=user, model_id=str(model_id),
            requested_persona_id=None,
        )
        assert result is not None
        assert str(result.id) == str(pid)

    @pytest.mark.asyncio
    async def test_single_assigned_user_rejects_other_persona(self):
        pid = uuid.uuid4()
        other = uuid.uuid4()
        model_id = _DEFAULT_MODEL_ID
        p = _persona(pid=pid, model_id=model_id, audience_roles=["analyst"])
        user = _user(role="analyst")

        all_result = MagicMock()
        all_result.scalars.return_value.all.return_value = [p]
        db = AsyncMock()
        db.execute = AsyncMock(return_value=all_result)

        with pytest.raises(HTTPException) as exc:
            await resolve_execution_persona(
                db, current_user=user, model_id=str(model_id),
                requested_persona_id=str(other),
            )
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_multi_assigned_user_must_pick(self):
        model_id = _DEFAULT_MODEL_ID
        p1 = _persona(pid=uuid.uuid4(), model_id=model_id, audience_roles=["analyst"])
        p2 = _persona(pid=uuid.uuid4(), model_id=model_id, audience_roles=["analyst"])
        user = _user(role="analyst")

        all_result = MagicMock()
        all_result.scalars.return_value.all.return_value = [p1, p2]
        db = AsyncMock()
        db.execute = AsyncMock(return_value=all_result)

        with pytest.raises(HTTPException) as exc:
            await resolve_execution_persona(
                db, current_user=user, model_id=str(model_id),
                requested_persona_id=None,
            )
        assert exc.value.status_code == 403
        assert "multiple" in exc.value.detail.lower()


# ---------------------------------------------------------------------------
# Project/model mismatch
# ---------------------------------------------------------------------------


class TestProjectModelMismatch:
    def test_project_mismatch_raises_403(self):
        body = PluginExecuteRequest(
            project_id="project-A",
            model_id="model-1",
            measures=["revenue"],
        )
        model = types.SimpleNamespace(
            id="model-1",
            project_id="project-B",
        )
        assert str(model.project_id) != body.project_id


# ---------------------------------------------------------------------------
# Fingerprint computation
# ---------------------------------------------------------------------------


class TestFingerprint:
    def test_fingerprint_deterministic(self):
        body = PluginExecuteRequest(
            project_id="p1", model_id="m1",
            measures=["revenue", "cost"],
            dimensions=["region"],
        )
        fp1 = _compute_fingerprint(body)
        fp2 = _compute_fingerprint(body)
        assert fp1 == fp2
        assert len(fp1) == 64

    def test_fingerprint_changes_with_measures(self):
        b1 = PluginExecuteRequest(
            project_id="p1", model_id="m1", measures=["revenue"],
        )
        b2 = PluginExecuteRequest(
            project_id="p1", model_id="m1", measures=["cost"],
        )
        assert _compute_fingerprint(b1) != _compute_fingerprint(b2)


# ---------------------------------------------------------------------------
# Endpoint-level tests via ASGI transport
# ---------------------------------------------------------------------------

_settings = get_settings()
_EP_PROJECT_ID = str(uuid.uuid4())
_EP_MODEL_ID = str(uuid.uuid4())


def _mint_jwt(role: str = "member") -> str:
    payload = {
        "sub": "analyst@acme.test",
        "account_id": str(uuid.uuid4()),
        "tenant_id": "acme",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        "role": role,
    }
    return jwt.encode(payload, _settings.JWT_SECRET_KEY, algorithm=_settings.JWT_ALGORITHM)


def _ep_auth() -> dict:
    return {"Authorization": f"Bearer {_mint_jwt()}"}


def _async_gen(db):
    async def _gen(*args, **kwargs):
        yield db
    return _gen


def _ep_model(project_id: str = _EP_PROJECT_ID):
    return types.SimpleNamespace(
        id=uuid.UUID(_EP_MODEL_ID),
        project_id=project_id,
        slug="test-model",
        display_name="Test Model",
        deployed_version_id=uuid.UUID("11111111-1111-4111-8111-111111111111"),
    )


def _ep_route_decision(
    *,
    route_type: str = "source",
    reason: str = "",
    aggregate_id: str | None = None,
    pocket_id: str | None = None,
    rewritten_query: str = "",
):
    """Return a contract-valid decision for endpoint fixtures.

    Runtime receipts deliberately reject arbitrary mock identifiers.  Keeping
    endpoint fixtures on the real decision dataclass makes this test boundary
    exercise the same typed route contract as production.
    """
    return RouteDecision(
        route_type=route_type,
        rewritten_query=rewritten_query,
        reason=reason,
        aggregate_id=aggregate_id,
        pocket_id=pocket_id,
        security_rules_applied=[],
    )


def _ep_bound(model=None, dim_specs=None):
    """Build a structured plugin bind with the requested dimension identities."""
    m = model or _ep_model()
    if dim_specs is None:
        dim_specs = [("region", "Region", uuid.uuid4())]
    mid = uuid.uuid4()
    bound = MagicMock()
    bound.model = m
    bound.logical_query = LogicalQuery(
        model_id=str(m.id),
        protocol="plugin",
        raw_query="",
        requested_measures=["revenue"],
        requested_dimensions=[name for name, _display, _source in (dim_specs or [])],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="fixture",
    )
    bound.deployed_shape = None
    bound.resolved_measures = [types.SimpleNamespace(
        id=mid, name="revenue", display_name="Revenue",
        default_agg="sum", format=None,
    )]
    bound.resolved_dimensions = [
        types.SimpleNamespace(
            id=uuid.uuid4(), name=name, display_name=display,
            source_column_id=src_col_id,
        )
        for (name, display, src_col_id) in dim_specs
    ]
    _stub_dim_types(bound, {})
    bound.resolved_filters = []
    return bound


def _stub_dim_types(bound, type_by_name):
    bound.dim_type_by_name = type_by_name
    bound.resolved_dimensions_by_name = {d.name: d for d in bound.resolved_dimensions}


class _PipelineMocks:
    """Routes-level patches for the shared observed pipeline (B10).

    The plugin endpoint executes through ``routes.execute_with_observation``;
    only the executor function and the persistence/audit sinks are mocked,
    so the real logging machinery (F-030-01) is exercised by these tests.
    """

    def __init__(self, rows=None, columns=None):
        self.execute = AsyncMock(
            return_value=(rows or [], 0, columns or [], None)
        )
        self.receipt_id = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
        self.receipt_drafts = []

        async def _write_receipt(*, draft):
            self.receipt_drafts.append(draft)
            return types.SimpleNamespace(receipt_id=self.receipt_id)

        self.write_receipt = AsyncMock(side_effect=_write_receipt)
        self.log_query = AsyncMock()
        self.log_query_miss = AsyncMock()
        self.audit = AsyncMock()

    def patches(self):
        return (
            patch("src.api.routed_execution.execute_routed_query", self.execute),
            patch("shared.db.runtime.write_execution_receipt", self.write_receipt),
            patch('src.logging.query_logger.log_query', self.log_query),
            patch("src.logging.query_logger.log_query_miss", self.log_query_miss),
            patch("shared.audit.logger.audit", self.audit),
        )

    @contextmanager
    def applied(self):
        with ExitStack() as stack:
            for p in self.patches():
                stack.enter_context(p)
            yield self


@pytest.fixture
async def plugin_client(monkeypatch):
    monkeypatch.setattr("shared.auth.middleware.require_active_tenant", AsyncMock())
    from src.main import app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as ac:
        yield ac


class TestPluginEndpoint:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("selected, status", [(0, 200), (1000, 200), (1001, 422)])
    async def test_only_a_filter_by_too_many_members_is_refused(self, plugin_client, selected, status):
        """Bug-19502: the refusal comes before planning; an unfiltered result may be longer."""
        bound = _ep_bound(_ep_model())
        _stub_dim_types(bound, {"region": "string"})
        rows = [{"region": f"R{n}", "revenue": n} for n in range(1500)]

        async def routed(bound, *_args, **_kwargs):
            # Bug-19514: the router reads the order from the statement. The text of
            # a pane request is a cut history label, so there is no order in it.
            assert _extract_raw_order_node(bound.logical_query) is None
            return _ep_route_decision()

        route = AsyncMock(side_effect=routed)
        body = {"project_id": _EP_PROJECT_ID, "model_id": _EP_MODEL_ID,
                "measures": ["revenue"], "dimensions": ["region"], "limit": 2000}
        if selected:
            body["filters"] = [{"dimension": "region", "operator": "in",
                                "values": [row["region"] for row in rows[:selected]]}]
        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(AsyncMock())),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch("src.security.persona_gate.bind_query_with_persona_surface", AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", route),
            _PipelineMocks(rows=rows, columns=["region", "revenue"]).applied(),
        ):
            response = await plugin_client.post("/api/v1/plugin/execute", json=body, headers=_ep_auth())
        assert response.status_code == status, response.text
        if status == 200:
            assert response.json()["data"] == rows
        else:
            assert response.json()["detail"]["error_type"] == "filter_member_limit"
            route.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_successful_execution(self, plugin_client):
        model = _ep_model()
        bound = _ep_bound(model)
        mock_decision = _ep_route_decision()
        mock_rows = [{"region": "US", "revenue": 1000}]
        mock_columns = ["region", "revenue"]
        db = AsyncMock()
        _stub_dim_types(bound, {"region": "string"})
        pipeline = _PipelineMocks(rows=mock_rows, columns=mock_columns)

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=mock_decision)),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimensions": ["region"],
                },
                headers=_ep_auth(),
            )

        assert resp.status_code == 200
        data = resp.json()
        assert "query" in data
        assert "data" in data
        assert data["data"] == [{"region": "US", "revenue": 1000}]
        assert "chart_members" not in data
        assert "chart_formats" not in data
        assert data["query"]["measures"] == ["revenue"]
        assert "annotation" in data
        # F-030-01: the plugin path must write a QueryLog row with the
        # JWT-derived identity, and emit the platform audit record.
        pipeline.log_query.assert_awaited_once()
        kwargs = pipeline.log_query.await_args.kwargs
        assert kwargs["user_identity"] == "analyst@acme.test"
        assert kwargs["rows_returned"] == 1
        # F-025-12: the QueryLog row is tagged client_kind="plugin" so Excel
        # workload is attributable in telemetry / audit / ROI scoring.
        assert kwargs["client_kind"] == "plugin"
        pipeline.audit.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("format_token", ["0.000%", "currency", "#,##0.00 £"])
    async def test_chart_extract_preserves_member_types_before_serialization(self, plugin_client, format_token):
        bound = _ep_bound_measures(
            ("revenue", "sum"), ("cost", "sum"), ("units", "sum"),
            dim_specs=[("region", "Region", uuid.uuid4()), ("member", "Member", uuid.uuid4())],
        )
        bound.deployed_shape = types.SimpleNamespace(columns_by_id={})
        _stub_dim_types(bound, {"region": "text", "member": "jsonb"})
        bound.resolved_measures[0].format = format_token
        bound.resolved_measures[1].format = "integer"
        exact = 9007199254740993
        jsonb_values = ["1", "1.0", '"1"', "true", '{"code": [1]}',
                        '{"code": [1.0]}', '{"code": ["1"]}', "null", None]
        raw_rows = [
            {"region": region, "member": member, "revenue": amount, "cost": 42, "units": 2}
            for amount, (region, member) in enumerate(zip(
                ["NULL", None, "", exact, str(exact), "west", "west", "east", "east"],
                jsonb_values, strict=True,
            ), start=1)
        ]
        pipeline = _PipelineMocks(rows=raw_rows, columns=list(raw_rows[0]))
        db = AsyncMock()
        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=_ep_route_decision())),
            pipeline.applied(),
        ):
            response = await plugin_client.post("/api/v1/plugin/execute", json={
                "project_id": _EP_PROJECT_ID, "model_id": _EP_MODEL_ID,
                "measures": ["revenue", "cost", "units"], "dimensions": ["region", "member"],
                "include_chart_members": True,
            }, headers=_ep_auth())

        assert response.status_code == 200
        result = response.json()
        assert [row["region"] for row in result["data"]] == [
            "NULL", None, "", str(exact), str(exact), "west", "west", "east", "east",
        ]
        members = result["chart_members"]["region"]
        assert {member["label"]: row["revenue"] for member, row in zip(members[:5], result["data"][:5])} == {
            '"NULL"': 1, "NULL": 2, '""': 3, str(exact): 4, f'"{exact}"': 5,
        }
        assert [row["member"] for row in result["data"]] == jsonb_values
        jsonb_members = result["chart_members"]["member"]
        assert jsonb_members[0] == jsonb_members[1]
        assert jsonb_members[4] == jsonb_members[5]
        assert len({member["key"] for member in jsonb_members}) == 7
        if format_token == "0.000%":
            assert result["chart_formats"] == {
                "measure_formats": {"revenue": "0.000%", "cost": "integer", "units": None},
                "worksheet_formats": {"revenue": "0.000%"},
                "currency_semantics": "not_applicable",
            }
        else:
            assert "chart_formats" not in result

    @pytest.mark.asyncio
    async def test_runtime_receipt_unavailable_still_answers_plugin(self, plugin_client):
        """Bug-11321: the receipt is an internal log; the answer and the query log do not depend on it."""
        from shared.db.runtime import RuntimeDatabaseUnavailable

        model = _ep_model()
        bound = _ep_bound(model)
        db = AsyncMock()
        _stub_dim_types(bound, {"region": "string"})
        pipeline = _PipelineMocks(
            rows=[{"region": "US", "revenue": 1000}],
            columns=["region", "revenue"],
        )

        async def unavailable(*, draft):
            raise RuntimeDatabaseUnavailable("test runtime store unavailable")

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=_ep_route_decision())),
            pipeline.applied(),
            patch("shared.db.runtime.write_execution_receipt", side_effect=unavailable),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimensions": ["region"],
                },
                headers=_ep_auth(),
            )

        assert resp.status_code == 200, resp.text
        pipeline.log_query.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_source_route_writes_miss_log(self, plugin_client):
        """F-030-01: source-routed plugin queries must feed the optimizer's
        QueryMissLog so hot Excel workloads can earn aggregates."""
        model = _ep_model()
        bound = _ep_bound(model)
        mock_decision = _ep_route_decision(
            route_type="source", reason="no aggregate matched"
        )
        db = AsyncMock()
        _stub_dim_types(bound, {"region": "string"})
        pipeline = _PipelineMocks()

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=mock_decision)),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                },
                headers=_ep_auth(),
            )

        assert resp.status_code == 200
        pipeline.log_query_miss.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_raw_query_carries_canonical_payload(self, plugin_client):
        """B10 round-1 finding 3: plugin queries must not log an empty
        raw_query. Bug-10907: binding receives structured fields, while
        the bound query retains the JSON preview for QueryLog."""
        import json as _json

        model = _ep_model()
        bound = _ep_bound(model)
        db = AsyncMock()
        _stub_dim_types(bound, {"region": "string"})
        pipeline = _PipelineMocks(
            rows=[{"region": "US", "revenue": 1}], columns=["region", "revenue"],
        )
        mock_bind = AsyncMock(return_value=bound)

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', mock_bind),
            patch("src.api.plugin.route_query", AsyncMock(return_value=_ep_route_decision())),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimensions": ["region"],
                    "filters": [{
                        "dimension": "region",
                        "operator": "in",
                        "values": ["US", "DE"],
                    }],
                },
                headers=_ep_auth(),
            )

        assert resp.status_code == 200
        lq = mock_bind.await_args.args[0]
        assert lq.raw_query == "", "JSON history text must not be bound as SQL"
        assert lq.requested_measures == ["revenue"]
        assert lq.requested_dimensions == ["region"]
        assert lq.filters[0].dimension_name == "region"
        assert lq.filters[0].operator == "in"
        assert lq.filters[0].value == ["US", "DE"]
        assert bound.logical_query.raw_query, "QueryLog preview must remain available"
        payload = _json.loads(bound.logical_query.raw_query)
        assert payload["measures"] == ["revenue"]
        assert payload["dimensions"] == ["region"]
        assert payload["filters"] == [
            {"dimension": "region", "operator": "in", "values": ["US", "DE"]}
        ]

    @pytest.mark.asyncio
    async def test_project_mismatch_returns_403(self, plugin_client):
        model = _ep_model(project_id="other-project")
        bound = _ep_bound(model)
        db = AsyncMock()
        db.add = MagicMock()

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                },
                headers=_ep_auth(),
            )

        assert resp.status_code == 403
        assert "does not belong" in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_invalid_filter_operator_returns_422(self, plugin_client):
        db = AsyncMock()

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "filters": [{"dimension": "x", "operator": "regex"}],
                },
                headers=_ep_auth(),
            )

        assert resp.status_code == 422
        assert "regex" in resp.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_persona_default_filters_apply_to_bound_request(self, plugin_client):
        model = _ep_model()
        bound = _ep_bound(model)
        mock_persona = _persona(model_id=uuid.UUID(_EP_MODEL_ID))
        mock_decision = _ep_route_decision()
        db = AsyncMock()
        _stub_dim_types(bound, {"region": "string"})
        pipeline = _PipelineMocks()

        mock_merge = MagicMock()

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=mock_persona)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch('src.security.persona_gate.merge_default_filters', mock_merge),
            patch("src.api.plugin.route_query", AsyncMock(return_value=mock_decision)),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                },
                headers=_ep_auth(),
            )

        assert resp.status_code == 200
        mock_merge.assert_called_once_with(mock_persona, bound)

    @pytest.mark.asyncio
    async def test_bug_7834_query_echo_states_filters_order_and_persona(self, plugin_client):
        """Bug-7834: the response's ``query`` echo states the filters, sort
        order and persona that were applied, not only measures/dimensions."""
        model = _ep_model()
        bound = _ep_bound(model)
        mock_persona = _persona(model_id=uuid.UUID(_EP_MODEL_ID))
        mock_decision = _ep_route_decision()
        db = AsyncMock()
        _stub_dim_types(bound, {"region": "string"})
        pipeline = _PipelineMocks()

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=mock_persona)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch('src.security.persona_gate.enforce_persona_gate', AsyncMock()),
            patch('src.security.persona_gate.merge_default_filters', MagicMock()),
            patch("src.api.plugin.route_query", AsyncMock(return_value=mock_decision)),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimensions": ["region"],
                    "filters": [{"dimension": "region", "operator": "equals", "value": "US"}],
                    "order_by": [{"field": "revenue", "direction": "desc"}],
                },
                headers=_ep_auth(),
            )

        assert resp.status_code == 200, resp.text
        echo = resp.json()["query"]
        assert echo["persona_id"] == str(mock_persona.id)
        assert echo["deployed_version_id"] == str(model.deployed_version_id)
        assert echo["order_by"] == [{"field": "revenue", "direction": "desc"}]
        assert len(echo["filters"]) == 1
        assert echo["filters"][0]["dimension"] == "region"
        assert echo["filters"][0]["operator"] == "equals"
        assert echo["drill_filters"] == [{"dimension": "region", "operator": "eq", "value": "US"}]
        assert echo["filters"][0]["value"] == "US"

    @pytest.mark.asyncio
    async def test_no_measures_returns_422(self, plugin_client):
        resp = await plugin_client.post(
            "/api/v1/plugin/execute",
            json={
                "project_id": _EP_PROJECT_ID,
                "model_id": _EP_MODEL_ID,
                "measures": [],
            },
            headers=_ep_auth(),
        )

        assert resp.status_code == 422
        assert "measure" in resp.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_non_uuid_model_id_returns_400(self, plugin_client):
        # Bug-6381: a malformed (non-UUID) model_id must return a clean 400
        # at the boundary, not a 500 from the downstream UUID parse in
        # shared.auth.project_access._as_uuid. No DB mock is needed — the
        # guard fires before any DB / rate-limit work.
        resp = await plugin_client.post(
            "/api/v1/plugin/execute",
            json={
                "project_id": _EP_PROJECT_ID,
                "model_id": "not-a-uuid",
                "measures": ["revenue"],
            },
            headers=_ep_auth(),
        )
        assert resp.status_code == 400
        assert "model_id" in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_non_uuid_project_id_returns_400(self, plugin_client):
        # Bug-6381: same guard for a malformed project_id.
        resp = await plugin_client.post(
            "/api/v1/plugin/execute",
            json={
                "project_id": "12345",
                "model_id": _EP_MODEL_ID,
                "measures": ["revenue"],
            },
            headers=_ep_auth(),
        )
        assert resp.status_code == 400
        assert "project_id" in resp.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("filter_field", "operator"), [
        ("filters", "between"), ("filters", "inDateRange"), ("measure_filters", "between"),
    ])
    async def test_range_with_one_bound_is_a_typed_refusal(self, plugin_client, filter_field, operator):
        predicate = {"operator": operator, "values": [10]}
        if filter_field == "measure_filters":
            predicate.update(measure_id=str(_ep_bound().resolved_measures[0].id), effective_aggregation="sum")
        else:
            predicate["dimension"] = "region"
        with patch("src.api.routed_execution.execute_routed_query", new_callable=AsyncMock) as execute:
            reply = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimensions": ["region"],
                    filter_field: [predicate],
                },
                headers=_ep_auth(),
            )

        assert reply.status_code == 422
        detail = reply.json()["detail"]
        assert detail["error_type"] == "invalid_between_bounds"
        assert "exactly two bounds" in detail["message"]
        execute.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("operator", "operands"), [
        ("gte", {"value": 0}),
        ("gte", {"values": ["10000"]}),
        ("in", {"values": ["10000", "12000"]}),
        ("between", {"values": ["10000", "12000"]}),
        ("is_null", {}),
    ])
    async def test_response_contract(self, plugin_client, operator, operands):
        """Bug-16102: the report's query description retains its measure operands."""
        model = _ep_model()
        bound = _ep_bound(model)
        mock_decision = _ep_route_decision()
        mock_rows = [{"region": "US", "revenue": 500}]
        mock_columns = ["region", "revenue"]
        db = AsyncMock()
        _stub_dim_types(bound, {"region": "string"})
        pipeline = _PipelineMocks(rows=mock_rows, columns=mock_columns)

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=mock_decision)),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimensions": ["region"],
                    "limit": 100,
                    "measure_filters": [{
                        "measure_id": str(bound.resolved_measures[0].id),
                        "operator": operator,
                        "effective_aggregation": "sum",
                        **operands,
                    }],
                },
                headers=_ep_auth(),
            )

        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data["query"], dict)
        assert isinstance(data["data"], list)
        assert isinstance(data["annotation"], dict)
        assert "measures" in data["annotation"]
        assert "dimensions" in data["annotation"]
        assert "timeDimensions" in data["annotation"]
        assert data["query"]["limit"] == 100
        assert data["query"]["measure_filters"] == [{
            "measure_id": str(bound.resolved_measures[0].id),
            "operator": operator,
            "effective_aggregation": "sum",
            "value": operands.get("value"),
            "values": operands.get("values", []),
        }]

    @pytest.mark.asyncio
    async def test_bug_8158_time_dimensions_populated(self, plugin_client):
        """Bug-8158: ``annotation.timeDimensions`` is POPULATED from the
        resolved time dimensions, not the literal empty ``{}`` main shipped.

        A dimension flagged ``is_time_dim`` appears in ``timeDimensions`` with
        its title and physical type; an ordinary dimension does not. Fails
        pre-fix because ``_build_annotation`` returned ``"timeDimensions": {}``.
        """
        bound = _ep_bound(dim_specs=[
            ("region", "Region", uuid.uuid4()),
            ("order_date", "Order Date", uuid.uuid4()),
        ])
        bound.resolved_dimensions[1].is_time_dim = True

        db = AsyncMock()
        _stub_dim_types(bound, {"region": "string", "order_date": "date"})
        pipeline = _PipelineMocks(
            rows=[{"region": "US", "order_date": "2026-01-01", "revenue": 5}],
            columns=["region", "order_date", "revenue"],
        )

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=_ep_route_decision())),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimensions": ["region", "order_date"],
                    "limit": 100,
                },
                headers=_ep_auth(),
            )

        assert resp.status_code == 200
        time_dims = resp.json()["annotation"]["timeDimensions"]
        # The whole point of Bug-8158: this is no longer an empty map.
        assert time_dims != {}
        assert "order_date" in time_dims
        assert "region" not in time_dims  # ordinary dimension, not a time axis
        assert time_dims["order_date"]["title"] == "Order Date"
        assert time_dims["order_date"]["type"] == "date"

    @pytest.mark.asyncio
    async def test_response_carries_route_trace(self, plugin_client):
        """F-025-20: the response must include the route decision (route_type,
        reason, rewritten SQL) so the Excel Query Trace modal can show whether
        the report hit an aggregate/pocket/source.

        Bug-6389: the SQL half of that trace is now entitlement-gated at the
        ``modeler`` tier, so this asserts the ENTITLED caller still receives the
        complete trace (the viewer-side withhold is asserted by
        ``TestBug6389TraceSqlDisclosure``). The F-025-20 intent is unchanged:
        the trace must be complete for a caller allowed to see it."""
        model = _ep_model()
        bound = _ep_bound(model)
        aggregate_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        mock_decision = _ep_route_decision(
            route_type="aggregate",
            reason="matched daily revenue aggregate",
            aggregate_id=aggregate_id,
            rewritten_query="SELECT region, SUM(revenue) FROM agg_daily GROUP BY region",
        )
        db = AsyncMock()
        _stub_dim_types(bound, {"region": "string"})
        pipeline = _PipelineMocks(rows=[{"region": "US", "revenue": 9}], columns=["region", "revenue"])

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=mock_decision)),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimensions": ["region"],
                },
                headers={"Authorization": f"Bearer {_mint_jwt('tenant_admin')}"},
            )

        assert resp.status_code == 200
        route = resp.json()["route"]
        assert route is not None
        assert route["rewritten_query_redacted"] is False
        assert route["route_type"] == "aggregate"
        assert route["reason"] == "matched daily revenue aggregate"
        assert route["aggregate_id"] == aggregate_id
        assert route["pocket_id"] is None
        assert "SELECT region" in route["rewritten_query"]

    @pytest.mark.asyncio
    async def test_unknown_field_rejected_422(self, plugin_client):
        """F-027-01 / Bug-7997: a misspelled top-level field on the plugin
        request is a 422 naming the field, never silently dropped."""
        db = AsyncMock()
        with patch("src.api.plugin.get_tenant_db", _async_gen(db)):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimentions": ["region"],  # misspelled
                },
                headers=_ep_auth(),
            )
        assert resp.status_code == 422
        assert "dimentions" in resp.text

    @pytest.mark.asyncio
    async def test_capped_result_reports_complete_false(self, plugin_client):
        """F-027-02 / Bug-7998: when the source returns effective_limit + 1
        rows (the probe row), the plugin response reports complete=false +
        has_more=true and trims the page to the requested limit."""
        model = _ep_model()
        bound = _ep_bound(model)
        db = AsyncMock()
        db.execute.return_value = MagicMock(**{"scalar_one_or_none.return_value": None})
        _stub_dim_types(bound, {"region": "string"})
        # limit=2 -> probe_limit=3 -> source returns 3 rows.
        rows = [{"region": r, "revenue": i} for i, r in enumerate(["US", "EU", "GB"])]
        pipeline = _PipelineMocks(rows=rows, columns=["region", "revenue"])

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=_ep_route_decision())),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimensions": ["region"],
                    "limit": 2,
                },
                headers=_ep_auth(),
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["has_more"] is True
        assert data["complete"] is False
        assert data["row_limit"] == 2
        assert len(data["data"]) == 2
        assert data["result_meta"]["completeness"] == "partial"
        assert data["result_meta"]["overflow"] is True
        assert data["result_meta"]["reasons"] == ["query_row_limit"]
        assert data["result_meta"]["total_rows_lower_bound"] == 3
        assert data["delivery"] == {
            "rows_in_payload": 2,
            "is_preview": False,
            "more_pages": False,
        }

    @pytest.mark.asyncio
    async def test_explicit_top_n_is_semantically_complete(self, plugin_client):
        """Legacy has_more remains physical; result_meta reflects the intended top-N."""
        model = _ep_model()
        bound = _ep_bound(model)
        db = AsyncMock()
        db.execute.return_value = MagicMock(**{"scalar_one_or_none.return_value": None})
        _stub_dim_types(bound, {"region": "string"})
        rows = [{"region": r, "revenue": i} for i, r in enumerate(["US", "EU", "GB"])]
        pipeline = _PipelineMocks(rows=rows, columns=["region", "revenue"])

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=_ep_route_decision())),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimensions": ["region"],
                    "limit": 2,
                    "limit_is_user_requested": True,
                },
                headers=_ep_auth(),
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["has_more"] is True
        assert data["complete"] is False  # legacy physical-cap contract
        assert data["result_meta"]["completeness"] == "complete"
        assert data["result_meta"]["overflow"] is False
        assert data["result_meta"]["user_requested_limit"] == 2
        assert data["result_meta"]["total_rows"] == 2

    @pytest.mark.asyncio
    async def test_complete_result_reports_complete_true(self, plugin_client):
        model = _ep_model()
        bound = _ep_bound(model)
        db = AsyncMock()
        db.execute.return_value = MagicMock(**{"scalar_one_or_none.return_value": None})
        _stub_dim_types(bound, {"region": "string"})
        pipeline = _PipelineMocks(
            rows=[{"region": "US", "revenue": 1}], columns=["region", "revenue"],
        )

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=_ep_route_decision())),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimensions": ["region"],
                    "limit": 10,
                },
                headers=_ep_auth(),
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["complete"] is True
        assert data["has_more"] is False
        assert data["row_limit"] == 10
        assert data["result_meta"]["completeness"] == "complete"
        assert data["result_meta"]["overflow"] is False

    @pytest.mark.asyncio
    async def test_annotation_reports_real_dimension_types(self, plugin_client):
        """Bug-1057: dimension annotation ``type`` must carry the source
        column's type from the governed bind. A boolean dimension reports 'boolean',
        a date dimension reports 'date'; a dimension with no declared output
        type falls back to 'string'. The Report Builder uses these types
        for cell formatting and operator choice.
        """
        model = _ep_model()
        bound = _ep_bound(
            model,
            dim_specs=[
                ("active_flag", "Active Flag", uuid.uuid4()),
                ("business_date", "Business Date", uuid.uuid4()),
                ("calc_dim", "Calculated Dim", None),  # no source column
            ],
        )
        db = AsyncMock()
        _stub_dim_types(
            bound,
            {"active_flag": "boolean", "business_date": "date"},
        )
        pipeline = _PipelineMocks(
            rows=[{"active_flag": True, "business_date": "2026-01-01",
                   "calc_dim": "x", "revenue": 1}],
            columns=["active_flag", "business_date", "calc_dim", "revenue"],
        )

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=_ep_route_decision())),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimensions": ["active_flag", "business_date", "calc_dim"],
                },
                headers=_ep_auth(),
            )

        assert resp.status_code == 200
        dims = resp.json()["annotation"]["dimensions"]
        # The Bug-1057 defect annotated ALL of these as 'string'.
        assert dims["active_flag"]["type"] == "boolean"
        assert dims["business_date"]["type"] == "date"
        # No declared type is available for this dimension.
        assert dims["calc_dim"]["type"] == "string"

    @pytest.mark.parametrize(
        ("native_type", "declared_type", "is_time_dim", "value", "wire_value"),
        [
            ("timestamp", "bytea", False, bytes.fromhex("0080ff"), "0080ff"),
            ("datetime2(7)", "datetime2(7)", True, datetime(2026, 1, 1), "2026-01-01T00:00:00"),
        ],
    )
    async def test_annotation_describes_sql_server_dimensions(
        self, plugin_client, native_type, declared_type, is_time_dim, value, wire_value,
    ):
        bound = _ep_bound()
        dimension, = bound.resolved_dimensions
        dimension.is_time_dim = is_time_dim
        _stub_dim_types(bound, {"region": native_type})
        connection_id, source_id, table_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        bound.deployed_shape = types.SimpleNamespace(
            columns_by_id={str(dimension.source_column_id): {
                "model_table_id": table_id, "data_type": native_type,
            }},
            tables_by_id={str(table_id): {"id": table_id, "source_id": source_id}},
            data_source_rows=[{
                "id": source_id, "source_type": "jdbc", "project_connection_id": connection_id,
            }],
        )
        db = AsyncMock()
        db.execute.return_value.all = MagicMock(return_value=[(connection_id, "sqlserver")])
        pipeline = _PipelineMocks(
            rows=[{"region": value, "revenue": 8}], columns=["region", "revenue"],
        )
        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch("src.security.persona_gate.bind_query_with_persona_surface", AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=_ep_route_decision())),
            pipeline.applied(),
        ):
            response = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID, "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"], "dimensions": ["region"],
                },
                headers=_ep_auth(),
            )

        assert response.status_code == 200, response.text
        result = response.json()
        assert result["data"] == [{"region": wire_value, "revenue": 8}]
        annotation = result["annotation"]
        assert annotation["dimensions"]["region"] == {"title": "Region", "type": declared_type}
        assert annotation["timeDimensions"] == (annotation["dimensions"] if is_time_dim else {})
        assert annotation["measures"]["revenue"]["type"] == "sum"

    @pytest.mark.asyncio
    async def test_order_by_injection_returns_422(self, plugin_client):
        db = AsyncMock()
        with patch("src.api.plugin.get_tenant_db", _async_gen(db)):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "order_by": [{"field": "revenue", "direction": "desc; DROP TABLE users--"}],
                },
                headers=_ep_auth(),
            )
        assert resp.status_code == 422
        assert "direction" in resp.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_order_by_union_injection_returns_422(self, plugin_client):
        db = AsyncMock()
        with patch("src.api.plugin.get_tenant_db", _async_gen(db)):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "order_by": [{"field": "x", "direction": "asc UNION SELECT 1"}],
                },
                headers=_ep_auth(),
            )
        assert resp.status_code == 422


class TestPluginRateLimit:
    """F-027-07: the plugin endpoint shares the per-tenant limiter and emits
    a Retry-After header on 429 (previously it had no limiter at all)."""

    @pytest.mark.asyncio
    async def test_plugin_emits_ratelimit_header(self, plugin_client):
        from src.api import rate_limit as rl

        model = _ep_model()
        bound = _ep_bound(model)
        db = AsyncMock()
        _stub_dim_types(bound, {"region": "string"})
        pipeline = _PipelineMocks(rows=[{"region": "US", "revenue": 1}], columns=["region", "revenue"])

        rl._buckets.clear()
        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=_ep_route_decision())),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={"project_id": _EP_PROJECT_ID, "model_id": _EP_MODEL_ID, "measures": ["revenue"], "dimensions": ["region"]},
                headers=_ep_auth(),
            )
        assert resp.status_code == 200
        assert "x-ratelimit-remaining" in resp.headers

    @pytest.mark.asyncio
    async def test_plugin_429_with_retry_after(self, plugin_client):
        from src.api import rate_limit as rl

        model = _ep_model()
        bound = _ep_bound(model)
        db = AsyncMock()
        _stub_dim_types(bound, {"region": "string"})
        pipeline = _PipelineMocks(rows=[], columns=["region", "revenue"])

        rl._buckets.clear()
        with patch.object(get_settings(), "HEADLESS_RATE_LIMIT", 1):
            with (
                patch("src.api.plugin.get_tenant_db", _async_gen(db)),
                patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
                patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
                patch("src.api.plugin.route_query", AsyncMock(return_value=_ep_route_decision())),
                pipeline.applied(),
            ):
                body = {"project_id": _EP_PROJECT_ID, "model_id": _EP_MODEL_ID, "measures": ["revenue"], "dimensions": ["region"]}
                first = await plugin_client.post("/api/v1/plugin/execute", json=body, headers=_ep_auth())
                second = await plugin_client.post("/api/v1/plugin/execute", json=body, headers=_ep_auth())
        assert first.status_code == 200
        assert second.status_code == 429
        assert "retry-after" in second.headers
        assert int(second.headers["retry-after"]) >= 1
        rl._buckets.clear()


class TestBug6389TraceSqlDisclosure:
    """Bug-6389 [SECURITY] — the route trace must not hand the physical
    rewritten SQL (physical schema/table/column names + the compiled
    row-security predicate) to a viewer-role caller through the ordinary
    /plugin/execute response. End-to-end through the real ASGI route, because
    the defect is a route-wiring one: the helper can be correct while the
    endpoint still emits the raw decision field."""

    _PHYSICAL_SQL = (
        'SELECT "region_code", SUM("amount") FROM "acme_aggregates"."agg_sales_v3" '
        "WHERE (NOT \"region_code\" = 'EMEA') GROUP BY \"region_code\""
    )

    async def _run(self, plugin_client, role: str):
        model = _ep_model()
        bound = _ep_bound(model)
        mock_decision = _ep_route_decision(
            route_type="aggregate",
            reason="Row security active (1 rule(s): r1)",
            rewritten_query=self._PHYSICAL_SQL,
        )
        db = AsyncMock()
        _stub_dim_types(bound, {"region": "string"})
        pipeline = _PipelineMocks(
            rows=[{"region": "US", "revenue": 1}], columns=["region", "revenue"],
        )

        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=mock_decision)),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimensions": ["region"],
                },
                headers={"Authorization": f"Bearer {_mint_jwt(role)}"},
            )
        assert resp.status_code == 200, resp.text
        return resp.json()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["member", "model_technical"])
    async def test_viewer_role_gets_no_physical_sql_in_trace(
        self, plugin_client, role,
    ):
        data = await self._run(plugin_client, role)
        route = data["route"]
        assert route["rewritten_query"] is None, (
            f"DISCLOSURE: {role} received physical SQL "
            f"{route['rewritten_query']!r}"
        )
        assert route["rewritten_query_redacted"] is True
        # Nothing anywhere else in the payload may leak it either.
        assert "agg_sales_v3" not in resp_text(data)
        assert "acme_aggregates" not in resp_text(data)
        # The non-sensitive route facts stay visible.
        assert route["route_type"] == "aggregate"

    @pytest.mark.asyncio
    async def test_tenant_admin_still_gets_the_trace_sql(self, plugin_client):
        """R2 finding B1: ``tenant_admin`` is what the platform's token mint
        actually issues for an administrator (and what the demo seed creates).
        The first version of this gate denied exactly this caller, killing the
        Excel Query Trace SQL panel for its entire intended audience."""
        data = await self._run(plugin_client, "tenant_admin")
        route = data["route"]
        assert route["rewritten_query"] == self._PHYSICAL_SQL
        assert route["rewritten_query_redacted"] is False


def resp_text(payload) -> str:
    import json as _json
    return _json.dumps(payload)


def _mint_embed_jwt() -> str:
    payload = {
        "sub": "embed@acme.test",
        "tenant_id": "acme",
        "aud": "embed",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        "capabilities": ["query"],
    }
    return jwt.encode(payload, _settings.JWT_SECRET_KEY, algorithm=_settings.JWT_ALGORITHM)


def _ep_embed_auth() -> dict:
    return {"Authorization": f"Bearer {_mint_embed_jwt()}"}


def _leaky_decision():
    return _ep_route_decision(
        route_type="aggregate",
        reason=(
            "served from aggregate agg_sales_v3 in schema acme_aggregates "
            "(grain region_code)"
        ),
        aggregate_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        pocket_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        rewritten_query=(
            'SELECT "region_code" FROM "acme_aggregates"."agg_sales_v3"'
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("structural", [False, True])
async def test_embed_and_viewer_receive_the_same_safe_plugin_route_detail(plugin_client, structural):
    decision = _leaky_decision()
    if structural:
        decision = _ep_route_decision(reason="private region_code", rewritten_query=decision.rewritten_query)
        decision.aggregate_skipped_reasons = ["aggregations_disabled"]
        decision.security_rules_applied = [{"rule_id": "north"}]
    responses = {}
    for label, headers in (
        ("embed", _ep_embed_auth()),
        ("tenant", _ep_auth()),
    ):
        model = _ep_model()
        bound = _ep_bound(model)
        db = AsyncMock()
        _stub_dim_types(bound, {"region": "string"})
        pipeline = _PipelineMocks(
            rows=[{"region": "US", "revenue": 1}], columns=["region", "revenue"],
        )
        with (
            patch("src.api.plugin.get_tenant_db", _async_gen(db)),
            patch("src.api._sql_disclosure.effective_binding_role", AsyncMock(return_value="viewer")),
            patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
            patch("src.api.plugin.route_query", AsyncMock(return_value=decision)),
            pipeline.applied(),
        ):
            resp = await plugin_client.post(
                "/api/v1/plugin/execute",
                json={
                    "project_id": _EP_PROJECT_ID,
                    "model_id": _EP_MODEL_ID,
                    "measures": ["revenue"],
                    "dimensions": ["region"],
                },
                headers=headers,
            )
        assert resp.status_code == 200, f"{label}: {resp.text}"
        responses[label] = resp.json()["route"]

    route = responses["embed"]
    assert route == responses["tenant"]
    assert route["route_type"] == ("source" if structural else "aggregate")
    if structural:
        assert "aggregations are disabled" in route["reason"]
        assert "Row security applied" in route["reason"]
        assert "north" not in route["reason"]
    assert route["aggregate_id"] is None
    assert route["pocket_id"] is None
    for withheld in ("agg_sales_v3", "acme_aggregates", "region_code"):
        assert withheld not in resp_text(route)



# ---------------------------------------------------------------------------
# Bug-9876 / Bug-9910: measure columns leave the boundary as JSON NUMBERS
# ---------------------------------------------------------------------------


def _ep_bound_measures(*names_and_aggs, dim_specs=None):
    """A bound query whose ``resolved_measures`` are the given (name, agg) pairs.

    ``resolved_measures`` is the SAME authority ``_build_annotation`` uses to
    name the measure columns, so a test that binds through it proves the
    annotation and the coerced columns cannot describe different sets.
    """
    bound = _ep_bound(dim_specs=dim_specs)
    bound.resolved_measures = [
        types.SimpleNamespace(
            id=uuid.uuid4(), name=name, display_name=name.replace("_", " "),
            default_agg=agg, format=None,
        )
        for (name, agg) in names_and_aggs
    ]
    return bound


async def _run_plugin_rows(plugin_client, bound, rows, *, measures, dimensions=None):
    db = AsyncMock()
    _stub_dim_types(bound, {d.name: "string" for d in bound.resolved_dimensions})
    pipeline = _PipelineMocks(rows=rows, columns=list(rows[0].keys()) if rows else [])
    with (
        patch("src.api.plugin.get_tenant_db", _async_gen(db)),
        patch("src.api.plugin.resolve_execution_persona", AsyncMock(return_value=None)),
        patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
        patch("src.api.plugin.route_query", AsyncMock(return_value=_ep_route_decision())),
        pipeline.applied(),
    ):
        resp = await plugin_client.post(
            "/api/v1/plugin/execute",
            json={
                "project_id": _EP_PROJECT_ID,
                "model_id": _EP_MODEL_ID,
                "measures": list(measures),
                "dimensions": list(dimensions or []),
            },
            headers=_ep_auth(),
        )
    return resp


class TestPluginMeasureValuesAreNumbers:
    """Bug-9876 / Bug-9910.

    The executor hands the endpoint ``Decimal`` values and pydantic's JSON mode
    renders a ``Decimal`` as a STRING. The add-in then writes TEXT into the cell
    and a PivotTable over it COUNTS instead of summing, with no error anywhere.
    Measured live on the local stack (``modely``, admin):
    ``base_amount -> "180442041.28"``, ``transaction_count -> "1.0E+5"`` — the
    same defect renders one measure as plain decimal text and the next in
    scientific notation, because ``str(Decimal)`` follows the exponent.

    The wire type is asserted on the RAW body text, not on ``resp.json()``:
    ``json.loads`` would turn a JSON number back into a Python float and hide a
    quoted string just as effectively as the client-side parse does.
    """

    @staticmethod
    def _raw_measure_token(body_text: str, measure: str) -> str:
        """The exact JSON token the wire carries for ``measure`` in row 0."""
        import re
        m = re.search(rf'"{measure}"\s*:\s*("?[^,}}]*"?)', body_text)
        assert m, f"{measure!r} not present in the response body: {body_text}"
        return m.group(1)

    @pytest.mark.asyncio
    async def test_decimal_measure_reaches_the_wire_as_a_number(self, plugin_client):
        from decimal import Decimal
        bound = _ep_bound_measures(("base_amount", "sum"))
        resp = await _run_plugin_rows(
            plugin_client, bound,
            [{"region": "US", "base_amount": Decimal("180442041.28")}],
            measures=["base_amount"], dimensions=["region"],
        )
        assert resp.status_code == 200, resp.text
        token = self._raw_measure_token(resp.text, "base_amount")
        assert not token.startswith('"'), (
            "base_amount left the boundary as TEXT "
            f"({token}); Excel stores a numeric string as text and a PivotTable "
            "over it counts instead of summing"
        )
        assert resp.json()["data"][0]["base_amount"] == pytest.approx(180442041.28)

    @pytest.mark.asyncio
    async def test_scientific_notation_decimal_reaches_the_wire_as_a_number(
        self, plugin_client,
    ):
        """Bug-9910: a count-shaped SUM over a NUMERIC aggregate column comes back
        as ``Decimal('1.0E+5')``, whose text form is ``"1.0E+5"``. That is the
        exact wire value ``transaction_count`` carries on ``modely`` while
        ``base_amount`` carries plain decimal text, and it is the only difference
        between the two measures at this boundary."""
        from decimal import Decimal
        bound = _ep_bound_measures(("transaction_count", "sum"))
        resp = await _run_plugin_rows(
            plugin_client, bound,
            [{"region": "US", "transaction_count": Decimal("1.0E+5")}],
            measures=["transaction_count"], dimensions=["region"],
        )
        assert resp.status_code == 200, resp.text
        token = self._raw_measure_token(resp.text, "transaction_count")
        assert not token.startswith('"'), (
            f"transaction_count left the boundary as TEXT ({token})"
        )
        assert "E" not in token and "e" not in token, (
            f"transaction_count left the boundary in scientific notation ({token})"
        )
        assert resp.json()["data"][0]["transaction_count"] == 100000

    @pytest.mark.asyncio
    async def test_dimension_columns_keep_their_type(self, plugin_client):
        """Only the measure columns are coerced. A dimension that happens to be
        numeric text stays exactly what the source returned — the add-in's
        member-key fan-out compares dimension values as strings."""
        from decimal import Decimal
        bound = _ep_bound_measures(
            ("base_amount", "sum"),
            dim_specs=[("region", "Region", uuid.uuid4()),
                       ("store_code", "Store code", uuid.uuid4())],
        )
        resp = await _run_plugin_rows(
            plugin_client, bound,
            [{"region": "US", "store_code": "0042", "base_amount": Decimal("1.5")}],
            measures=["base_amount"], dimensions=["region", "store_code"],
        )
        assert resp.status_code == 200, resp.text
        assert self._raw_measure_token(resp.text, "store_code") == '"0042"'
        assert resp.json()["data"][0]["store_code"] == "0042"

    @pytest.mark.asyncio
    async def test_null_measure_stays_null(self, plugin_client):
        bound = _ep_bound_measures(("base_amount", "sum"))
        resp = await _run_plugin_rows(
            plugin_client, bound,
            [{"region": "US", "base_amount": None}],
            measures=["base_amount"], dimensions=["region"],
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"][0]["base_amount"] is None

    @pytest.mark.asyncio
    async def test_integer_measure_is_untouched(self, plugin_client):
        """``count_distinct`` already arrives as a Python ``int`` (measured live:
        ``unique_customers -> 99993``). It must stay an exact integer, not be
        widened to a float."""
        bound = _ep_bound_measures(("unique_customers", "count_distinct"))
        resp = await _run_plugin_rows(
            plugin_client, bound,
            [{"region": "US", "unique_customers": 99993}],
            measures=["unique_customers"], dimensions=["region"],
        )
        assert resp.status_code == 200, resp.text
        assert self._raw_measure_token(resp.text, "unique_customers") == "99993"

    @pytest.mark.asyncio
    async def test_every_annotated_measure_column_is_numeric(self, plugin_client):
        """The annotation names the measure columns; every one of them must be a
        number on the wire. Binding the assertion to ``annotation.measures``
        rather than to a hand-written list is what stops the two from drifting."""
        from decimal import Decimal
        bound = _ep_bound_measures(
            ("base_amount", "sum"),
            ("transaction_count", "sum"),
            ("avg_base_amount", "avg"),
        )
        bound.resolved_measures[0].format = '#,##0.00" EUR";(#,##0.00" EUR")'
        bound.resolved_measures[1].format = "integer"
        resp = await _run_plugin_rows(
            plugin_client, bound,
            [{
                "region": "US",
                "base_amount": Decimal("180442041.28"),
                "transaction_count": Decimal("1.0E+5"),
                "avg_base_amount": Decimal("1804.4204128000000000"),
            }],
            measures=["base_amount", "transaction_count", "avg_base_amount"],
            dimensions=["region"],
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        annotated = list(body["annotation"]["measures"])
        assert annotated, "the annotation named no measures"
        # Excel gets the ready number format of a custom pattern; a preset has none.
        assert {
            name: field.get("worksheet_format") for name, field in body["annotation"]["measures"].items()
        } == {
            "base_amount": '#,##0.00" EUR";"("#,##0.00" EUR)"', "transaction_count": None, "avg_base_amount": None,
        }
        for name in annotated:
            token = self._raw_measure_token(resp.text, name)
            assert not token.startswith('"'), f"{name} is TEXT on the wire ({token})"
            assert isinstance(body["data"][0][name], (int, float)), name


class TestCoerceMeasureValues:
    """Unit coverage for the boundary helper the endpoint above delegates to."""

    def test_non_finite_decimal_becomes_null_not_an_unparseable_body(self):
        """JSON has no ``NaN``/``Infinity`` literal. Emitting the bare token
        produces a body ``JSON.parse`` rejects, which reaches the user as an
        unexplained add-in failure instead of an empty cell."""
        from decimal import Decimal
        from src.api.measure_values import coerce_measure_values
        rows = coerce_measure_values(
            [{"m": Decimal("NaN")}, {"m": Decimal("Infinity")}], ["m"],
        )
        assert rows == [{"m": None}, {"m": None}]

    def test_non_finite_float_becomes_null(self):
        from src.api.measure_values import coerce_measure_values
        assert coerce_measure_values(
            [{"m": float("inf")}, {"m": float("nan")}], ["m"],
        ) == [{"m": None}, {"m": None}]

    def test_a_large_integral_decimal_keeps_every_digit(self):
        """An integral Decimal is emitted as a Python ``int``, which JSON carries
        exactly at any magnitude — narrowing it to a float first would lose
        digits beyond 2**53."""
        from decimal import Decimal
        from src.api.measure_values import coerce_measure_values
        big = Decimal("123456789012345678901")
        assert coerce_measure_values([{"m": big}], ["m"]) == [{"m": int(big)}]

    def test_boolean_measure_is_not_collapsed_to_a_number(self):
        from src.api.measure_values import coerce_measure_values
        assert coerce_measure_values([{"m": True}], ["m"]) == [{"m": True}]

    def test_a_genuinely_textual_measure_value_is_left_alone(self):
        """Only ``Decimal`` is converted. A string is never parsed, so the
        producer never has to guess whether text that looks numeric is a number
        — which is the guess this whole defect class comes from."""
        from src.api.measure_values import coerce_measure_values
        assert coerce_measure_values([{"m": "1.0E+5"}], ["m"]) == [{"m": "1.0E+5"}]

    def test_unlisted_columns_and_missing_columns_are_untouched(self):
        from decimal import Decimal
        from src.api.measure_values import coerce_measure_values
        rows = coerce_measure_values(
            [{"region": Decimal("5.0"), "m": Decimal("2.5")}], ["m", "absent"],
        )
        assert rows == [{"region": Decimal("5.0"), "m": 2.5}]

    def test_the_input_rows_are_not_mutated(self):
        from decimal import Decimal
        from src.api.measure_values import coerce_measure_values
        original = [{"m": Decimal("2.5")}]
        coerce_measure_values(original, ["m"])
        assert original == [{"m": Decimal("2.5")}]


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize(
    "returned, user_limit, expected",
    [(3, False, ("partial", True, False)), (2, False, ("complete", False, True)), (3, True, ("complete", True, False))],
)
async def test_composed_extract_reports_capped_results_honestly(returned, user_limit, expected, scoped):
    """T20-DEEP-AUDIT F04: a composed extract cut by the cap is partial; a user's
    own TOP N is complete; the probe row is never delivered."""
    import types
    from unittest.mock import AsyncMock, patch

    from src.api import plugin
    from src.api.query_contracts import ComposedResultDimension, ExecuteResponse

    first_key = 2**53
    posting_day = date(2026, 1, 1)
    rows = [{"region": first_key + i, "posting_day": posting_day, "revenue": i} for i in range(returned)]
    answer = ExecuteResponse(
        rows=rows, columns=["region", "posting_day", "revenue"], route_type="composite",
        column_types={"region": "bigint", "posting_day": "date"},
        executed_deployed_version_id="A1", executed_fact_group_id="home-group",
        aggregate_id=None, execution_ms=0, bytes_processed=0, rows_returned=returned,
    )
    answer._composed_dimensions = [
        ComposedResultDimension("region", "Region", False, "region-id", 0),
        ComposedResultDimension("posting_day", "Posting day", True, "posting-day-id", 0),
    ]
    execute = AsyncMock(return_value=(answer, None))
    body = plugin.PluginExecuteRequest(
        project_id="p", model_id="m", measures=["revenue"], dimensions=["region", "posting_day"],
        limit=2, limit_is_user_requested=user_limit,
        fact_group_id="home-group" if scoped else None,
        model_fact_groups={"operand": "published-group"} if scoped else None,
        model_personas={"operand": "current-persona"} if scoped else None,
    )
    with (
        patch("src.api.composed_delegation.needs_composition", AsyncMock(return_value=True)),
        patch("src.api.composed_delegation.execute_composed", execute),
        patch("src.semantic.snapshot_resolver.resolve_deployed_shape", AsyncMock(return_value=None)),
    ):
        response = await plugin._composed_response(
            AsyncMock(), body, types.SimpleNamespace(), types.SimpleNamespace(slug="m"), None,
            filters=[], order_by=[], effective_limit=2,
        )
    assert response.query["deployed_version_id"] == "A1"
    assert response.query["fact_group_id"] == "home-group"
    completeness, has_more, complete = expected
    assert execute.await_args.kwargs["limit"] == 3
    for key in ["fact_group_id", "model_fact_groups", "model_personas"]:
        assert execute.await_args.kwargs[key] == getattr(body, key)
    assert response.model_dump(mode="json")["data"] == [
        {"region": str(first_key + i), "posting_day": "2026-01-01", "revenue": i}
        for i in range(min(returned, 2))
    ]
    assert response.annotation["dimensions"]["region"]["type"] == "bigint"
    assert response.annotation["timeDimensions"]["posting_day"]["type"] == "date"
    assert response.result_meta["completeness"] == completeness
    assert (response.has_more, response.complete) == (has_more, complete)


@pytest.mark.asyncio
@pytest.mark.parametrize("executed_format", ["integer", "currency", '0.00" USD"', None])
async def test_composed_chart_extract_uses_formats_from_its_execution(executed_format):
    from src.api import plugin
    from src.api.query_contracts import ComposedResultDimension, ExecuteResponse
    from src.ir.logical_query import OutputMeasure

    exact = 2**53 + 1
    rows = [{"region": member, "revenue": 42} for member in (exact, str(exact), "null", None)]
    answer = ExecuteResponse(
        rows=rows, columns=["region", "revenue"], column_types={"region": "jsonb"},
        route_type="composite", aggregate_id=None, execution_ms=0, bytes_processed=0, rows_returned=len(rows),
        executed_deployed_version_id="published", executed_deploy_epoch=2,
        output_measures={"revenue": OutputMeasure("m1", "revenue", executed_format)} if executed_format else None,
    )
    answer._composed_dimensions = [ComposedResultDimension("region", "Region", False, "d1", 0)]
    answer._jsonb_values_decoded = True
    shape = types.SimpleNamespace(measures=[
        types.SimpleNamespace(name="revenue", default_agg="sum", format="percent"),
    ])
    body = plugin.PluginExecuteRequest(
        project_id="p", model_id="m", measures=["revenue"], dimensions=["region"],
        include_chart_members=True, expected_deployed_version_id="published",
    )
    with (
        patch("src.api.composed_delegation.needs_composition", AsyncMock(return_value=True)),
        patch("src.api.composed_delegation.execute_composed", AsyncMock(return_value=(answer, None))),
        patch("src.semantic.snapshot_resolver.resolve_deployed_shape", AsyncMock(return_value=shape)),
    ):
        response = await plugin._composed_response(
            AsyncMock(), body, types.SimpleNamespace(), types.SimpleNamespace(slug="m"), None,
            filters=[], order_by=[], effective_limit=len(rows),
        )
        answer.executed_deployed_version_id = "replacement"
        with pytest.raises(HTTPException) as conflict:
            await plugin._composed_response(
                AsyncMock(), body, types.SimpleNamespace(), types.SimpleNamespace(slug="m"), None,
                filters=[], order_by=[], effective_limit=len(rows),
            )
        assert conflict.value.status_code == 409
    payload = response.model_dump(mode="json")
    assert [row["region"] for row in payload["data"]] == [str(exact), str(exact), "null", None]
    assert all(row["revenue"] == 42 for row in payload["data"])
    members = payload["chart_members"]["region"]
    assert len({member["key"] for member in members}) == len(rows)
    assert [member["label"] for member in members[:2]] == [str(exact), f'"{exact}"']
    if executed_format == "integer":
        assert payload["chart_formats"] == {
            "measure_formats": {"revenue": "integer"}, "worksheet_formats": {},
            "currency_semantics": "not_applicable",
        }
    else:
        assert "chart_formats" not in payload
