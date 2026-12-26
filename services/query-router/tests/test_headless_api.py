"""Tests for the headless REST API (Block K, reworked in B10).

Covers:
- Query endpoint executes through the REAL shared pipeline
  (``routes.execute_with_observation``) with only the executor function
  and persistence/audit sinks mocked (F-027-01 regression: the old suite
  patched the endpoint's own seam and never crossed into routes.py).
- QueryLog written for every headless query; QueryMissLog on source
  routes (F-030-01).
- Persona resolution + allow-list gate on the query path and metadata
  endpoints (F-027-05).
- project_id validation (F-027-09).
- Canonical filter contract incl. aliases and strict 422s (F-027-03 /
  F-027-04 / F-027-10).
- Metadata endpoints, rate limiter, auth.
"""
from __future__ import annotations

import types
import uuid
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException
from jose import jwt

from shared.config.settings import get_settings

_settings = get_settings()

TEST_TENANT = "test-tenant"
TEST_MODEL_ID = str(uuid.uuid4())
NOW = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


def _mint(role: str = "member", *, user="user@example.com", tenant=TEST_TENANT) -> str:
    payload = {
        "sub": user,
        "account_id": str(uuid.uuid4()),
        "tenant_id": tenant,
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        "role": role,
    }
    return jwt.encode(
        payload, _settings.JWT_SECRET_KEY, algorithm=_settings.JWT_ALGORITHM
    )


def _auth_headers(**identity) -> dict:
    return {"Authorization": f"Bearer {_mint(**identity)}"}


def _mint_embed(model_ids, capability="query") -> str:
    """Mint an embed token. ``model_ids`` may be a list (incl. empty) or None.

    An explicit empty list is a deliberately zero-scoped credential (F-027-14):
    it must enumerate NO models. ``None`` omits the claim entirely (unscoped).
    """
    payload = {
        "sub": "embed@example.com",
        "tenant_id": TEST_TENANT,
        "aud": "embed",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        "capabilities": [capability],
    }
    if model_ids is not None:
        payload["model_ids"] = model_ids
    return jwt.encode(
        payload, _settings.JWT_SECRET_KEY, algorithm=_settings.JWT_ALGORITHM
    )


def _embed_headers(model_ids, capability="query") -> dict:
    return {"Authorization": f"Bearer {_mint_embed(model_ids, capability)}"}


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setattr("shared.auth.middleware.require_active_tenant", AsyncMock())
    from src.main import app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as ac:
        yield ac


@pytest.fixture(autouse=True)
def _allow_project_access(monkeypatch):
    monkeypatch.setattr(
        "src.api.headless.load_authorized_model",
        AsyncMock(side_effect=lambda *_args, **_kwargs: _make_model()),
    )
    monkeypatch.setattr(
        "src.api._sql_disclosure.effective_binding_role",
        AsyncMock(return_value="viewer"),
    )
    # Bug-10522: these route tests stub the binder and router over a mock
    # session; the governed FactGroup selection needs a real deployed shape
    # and is proven on real PostgreSQL (test_phase3_composite_scalar_real_postgres).
    monkeypatch.setattr(
        'src.api.governed_query.select_governed_fact_group',
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "src.api.headless.ensure_project_model_access",
        AsyncMock(return_value=None),
    )


def _make_model():
    return types.SimpleNamespace(
        id=uuid.UUID(TEST_MODEL_ID),
        project_id=uuid.uuid4(),
        slug="test-model",
        display_name="Test Model",
        description="A test model",
        deployed_version_id=uuid.uuid4(),
    )


def _make_measure(name: str, default_agg: str = "sum"):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        display_name=name.replace("_", " ").title(),
        description=f"Measure {name}",
        format=None,
        default_agg=default_agg,
        variant_kind=None,
        model_id=uuid.UUID(TEST_MODEL_ID),
        source_column_id=uuid.uuid4(),
        is_additive=True,
    )


def _make_dimension(name: str, is_time_dim: bool = False):
    # NOTE: mirrors the real Dimension ORM — it has NO data_type
    # attribute. The listing endpoint joins ModelColumn for the type
    # (regression guard: a stub carrying data_type masked a live
    # AttributeError 500 on /models/{id}/dimensions).
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        display_name=name.replace("_", " ").title(),
        description=f"Dimension {name}",
        is_time_dim=is_time_dim,
        model_id=uuid.UUID(TEST_MODEL_ID),
        source_column_id=uuid.uuid4(),
    )


def _mock_tenant_db():
    db = AsyncMock()
    db.add = MagicMock()
    return db


def _async_gen(db):
    async def _gen(*args, **kwargs):
        yield db
    return _gen


def _make_bound(model=None):
    bound = MagicMock()
    bound.model = model or _make_model()
    bound.resolved_measures = [_make_measure("revenue")]
    bound.resolved_dimensions = [_make_dimension("region")]
    bound.resolved_dimensions_by_name = {d.name: d for d in bound.resolved_dimensions}
    bound.deployed_shape = None
    bound.dim_type_by_name = {"region": "text"}
    bound.resolved_filters = []
    bound.resolved_filter_dimensions_by_name = {}
    bound.resolved_measure_filters = []
    bound.where_referenced_dimensions = []
    bound.logical_query.has_complex_sql = False
    bound.logical_query.protocol = "headless"
    bound.logical_query.query_fingerprint = "f" * 64
    bound.logical_query.raw_query = ""
    bound.logical_query.requested_measures = ["revenue"]
    bound.logical_query.requested_dimensions = ["region"]
    bound.logical_query.measure_filters = []
    bound.logical_query.select_expressions = []
    bound.logical_query.resolved_parameters = {}
    return bound


def _make_decision(route_type: str = "source"):
    decision = MagicMock()
    decision.route_type = route_type
    decision.rewritten_query = "SELECT 1"
    decision.aggregate_id = None
    decision.pocket_id = None
    decision.pending_hit_credit = None
    decision.reason = "no aggregate matched"
    decision.aggregate_skipped_reasons = None
    return decision


class _Pipeline:
    """Patches for the routes-level shared pipeline: only the executor
    function and persistence/audit sinks are mocked, so headless requests
    flow through the real ``execute_with_observation`` /
    ``record_query_success`` code (F-027-01 / F-030-01 seam)."""

    def __init__(self, rows=None, columns=None):
        self.source = types.SimpleNamespace(
            id=uuid.uuid4(),
            source_type="postgres",
            project_connection_id=uuid.uuid4(),
        )
        self.execute = AsyncMock(
            return_value=(rows or [], 0, columns or [], self.source)
        )
        self.receipt_id = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        self.write_receipt = AsyncMock(
            return_value=types.SimpleNamespace(receipt_id=self.receipt_id)
        )
        self.log_query = AsyncMock()
        self.log_query_miss = AsyncMock()
        self.log_query_failure = AsyncMock()
        self.audit = AsyncMock()

    def patches(self):
        return [
            patch("src.api.routed_execution.execute_routed_query", self.execute),
            patch("shared.db.runtime.write_execution_receipt", self.write_receipt),
            patch('src.logging.query_logger.log_query', self.log_query),
            patch("src.logging.query_logger.log_query_miss", self.log_query_miss),
            patch('src.logging.query_logger.log_query_failure', self.log_query_failure),
            patch("shared.audit.logger.audit", self.audit),
        ]


def _headless_patches(
    stack: ExitStack,
    *,
    bound,
    decision=None,
    persona=None,
    rows=None,
    columns=None,
    db=None,
) -> _Pipeline:
    pipeline = _Pipeline(rows=rows, columns=columns)
    stack.enter_context(
        patch("src.api.headless.get_tenant_db", _async_gen(db or _mock_tenant_db()))
    )
    stack.enter_context(
        patch(
            "src.api.headless.resolve_execution_persona",
            AsyncMock(return_value=persona),
        )
    )
    stack.enter_context(
        patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound))
    )
    stack.enter_context(
        patch(
            "src.api.headless.route_query",
            AsyncMock(return_value=decision or _make_decision()),
        )
    )
    for p in pipeline.patches():
        stack.enter_context(p)
    return pipeline


def _query_body(model, **overrides) -> dict:
    body = {
        "project_id": str(model.project_id),
        "model_id": TEST_MODEL_ID,
        "measures": ["revenue"],
        "dimensions": ["region"],
    }
    body.update(overrides)
    return body


# ---------------------------------------------------------------------------
# Query endpoint tests
# ---------------------------------------------------------------------------

class TestHeadlessQuery:
    @pytest.mark.asyncio
    async def test_query_returns_columns_and_rows(self, client):
        model = _make_model()
        bound = _make_bound(model)
        mock_rows = [{"region": "US", "revenue": 1000}, {"region": "EU", "revenue": 800}]
        mock_columns = ["region", "revenue"]

        with ExitStack() as stack:
            _headless_patches(
                stack, bound=bound, rows=mock_rows, columns=mock_columns,
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["columns"] == ["region", "revenue"]
        assert len(data["rows"]) == 2
        # F-027-15: page_row_count is the returned-page count; total_rows is a
        # deprecated alias carrying the same value.
        assert data["page_row_count"] == 2
        assert data["total_rows"] == 2
        assert "query_id" in data

    @pytest.mark.asyncio
    async def test_bug_8159_column_descriptors_returned(self, client):
        """Bug-8159: the response carries typed ``column_descriptors`` — one
        per output column, order-aligned with ``columns`` — instead of only
        bare name strings. A measure column reports ``kind="measure"`` with its
        aggregation; a dimension reports ``kind="dimension"`` with its
        time-axis flag. Fails pre-fix because ``HeadlessColumnDescriptor`` and
        the ``column_descriptors`` field did not exist."""
        model = _make_model()
        bound = _make_bound(model)
        # bound: measure "revenue" (default_agg=sum), dimension "region".
        mock_rows = [{"region": "US", "revenue": 1000}]
        mock_columns = ["region", "revenue"]

        with ExitStack() as stack:
            _headless_patches(
                stack, bound=bound, rows=mock_rows, columns=mock_columns,
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        data = resp.json()
        # columns stays a bare list[str] for wire back-compat.
        assert data["columns"] == ["region", "revenue"]
        descriptors = data["column_descriptors"]
        # One descriptor per column, in the same order.
        assert [d["name"] for d in descriptors] == ["region", "revenue"]
        by_name = {d["name"]: d for d in descriptors}
        assert by_name["region"]["kind"] == "dimension"
        assert by_name["region"]["is_time_dim"] is False
        assert by_name["region"]["display_name"] == "Region"
        assert by_name["region"]["data_type"] == "text"
        assert by_name["revenue"]["kind"] == "measure"
        assert by_name["revenue"]["aggregation"] == "sum"

    @pytest.mark.parametrize(("native_type", "declared_type", "is_time_dim", "value", "wire_value"), [
        ("timestamp", "bytea", False, bytes.fromhex("0080ff"), "0080ff"),
        ("datetime2(7)", "datetime2(7)", True, datetime(2026, 1, 1), "2026-01-01T00:00:00"),
    ])
    async def test_query_describes_sql_server_dimensions(
        self, client, native_type, declared_type, is_time_dim, value, wire_value,
    ):
        model = _make_model()
        bound = _make_bound(model)
        connection_id, source_id, table_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        dimension, = bound.resolved_dimensions
        dimension.is_time_dim = is_time_dim
        bound.dim_type_by_name = {dimension.name: native_type}
        bound.deployed_shape = types.SimpleNamespace(
            columns_by_id={str(dimension.source_column_id): {"model_table_id": table_id}},
            tables_by_id={str(table_id): {"id": table_id, "source_id": source_id}},
            data_source_rows=[{
                "id": source_id, "source_type": "jdbc", "project_connection_id": connection_id,
            }],
        )
        db = _mock_tenant_db()
        db.execute.return_value = MagicMock()
        db.execute.return_value.all.return_value = [(connection_id, "sqlserver")]
        with ExitStack() as stack:
            _headless_patches(
                stack, bound=bound, db=db,
                rows=[{"region": value, "revenue": 8}], columns=["region", "revenue"],
            )
            response = await client.post("/api/v1/headless/query", json=_query_body(model), headers=_auth_headers())

        assert response.status_code == 200, response.text
        result = response.json()
        assert result["rows"] == [{"region": wire_value, "revenue": 8}]
        dimension_descriptor, measure_descriptor = result["column_descriptors"]
        assert dimension_descriptor["kind"] == "dimension"
        assert dimension_descriptor["data_type"] == declared_type
        assert dimension_descriptor["is_time_dim"] is is_time_dim
        assert measure_descriptor["kind"] == "measure"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("returned, expect_more", [(3, True), (2, False), (1, False)])
    async def test_composed_query_reports_a_capped_page_as_incomplete(self, client, returned, expect_more):
        """T20-DEEP-AUDIT F04: the composed path asks for one row past the cap and
        reports has_more/complete from it, as the ordinary path does."""
        model = _make_model()
        rows = [{"region": f"R{i}", "revenue": i} for i in range(returned)]
        from src.api.query_contracts import ExecuteResponse

        execute = AsyncMock(return_value=(ExecuteResponse(
            rows=rows, columns=["region", "revenue"], route_type="composite",
            aggregate_id=None, execution_ms=0, bytes_processed=0, rows_returned=returned,
            part_receipt_ids=["part-a", "part-b"],
        ), None))
        with ExitStack() as stack:
            _headless_patches(stack, bound=_make_bound(model))
            stack.enter_context(patch("src.api.composed_delegation.needs_composition", AsyncMock(return_value=True)))
            stack.enter_context(patch("src.api.composed_delegation.execute_composed", execute))
            stack.enter_context(patch("src.semantic.snapshot_resolver.resolve_deployed_shape", AsyncMock(return_value=None)))
            stack.enter_context(patch("src.api.headless.load_authorized_model", AsyncMock(return_value=model)))
            resp = await client.post(
                "/api/v1/headless/query", json=_query_body(model, limit=2), headers=_auth_headers(),
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert execute.await_args.kwargs["limit"] == 3
        assert len(data["rows"]) == min(returned, 2)
        assert data["has_more"] is expect_more and data["complete"] is (not expect_more)
        # Bug-10450: every governed part answer keeps its receipt.
        assert data["part_receipt_ids"] == ["part-a", "part-b"]

    @pytest.mark.asyncio
    async def test_composed_query_id_keeps_pattern_and_escape_semantics(self, client):
        from src.api.query_contracts import ExecuteResponse

        model = _make_model()
        auth = _auth_headers()
        answer = ExecuteResponse(
            rows=[{"region": "West", "revenue": 1}], columns=["region", "revenue"],
            route_type="composite", aggregate_id=None, execution_ms=0, bytes_processed=0, rows_returned=1,
        )
        answer._result_security_scope = "same-security-scope"
        execute = AsyncMock(return_value=(answer, None))

        async def query_id(operator, value):
            body = _query_body(model, filters=[{"dimension": "region", "operator": operator, "value": value}])
            response = await client.post("/api/v1/headless/query", json=body, headers=auth)
            assert response.status_code == 200, response.text
            return response.json()["query_id"]

        with ExitStack() as stack:
            _headless_patches(stack, bound=_make_bound(model))
            stack.enter_context(patch("src.api.composed_delegation.needs_composition", AsyncMock(return_value=True)))
            stack.enter_context(patch("src.api.composed_delegation.execute_composed", execute))
            stack.enter_context(patch("src.semantic.snapshot_resolver.resolve_deployed_shape", AsyncMock(return_value=None)))
            stack.enter_context(patch("src.api.headless.load_authorized_model", AsyncMock(return_value=model)))
            contains = await query_id("contains", "West")
            like = await query_id("like", "West")
            implicit_escape = await query_id("like", "%West%")
            repeat = await query_id("contains", "West")

        assert repeat == contains
        assert len({contains, like, implicit_escape}) == 3

    @pytest.mark.asyncio
    async def test_query_id_differs_per_page_and_caller(self, client):
        """F-027-15: query_id folds in limit/offset so two pages of the same
        semantic query get distinct ids. The single-route answer is scoped to
        its caller as the composed one is (Bug-13899)."""
        model = _make_model()
        model.deploy_epoch = 1
        bound = _make_bound(model)
        bound.logical_query.composed_fact_group_id = None
        order = [{"field": "region", "direction": "asc"}]

        async def _one(body_overrides, user="user@example.com"):
            with ExitStack() as stack:
                _headless_patches(
                    stack, bound=bound,
                    rows=[{"region": "US", "revenue": 1}], columns=["region", "revenue"],
                )
                resp = await client.post(
                    "/api/v1/headless/query",
                    json=_query_body(model, order_by=order, **body_overrides),
                    headers=_auth_headers(user=user),
                )
            assert resp.status_code == 200
            return resp.json()["query_id"]

        page0 = await _one({"limit": 10, "offset": 0})
        page1 = await _one({"limit": 10, "offset": 10})
        same = await _one({"limit": 10, "offset": 0})
        other_caller = await _one({"limit": 10, "offset": 0}, user="other@example.com")
        assert page0 != page1
        assert page0 == same  # deterministic for the same page and caller
        assert other_caller != page0

    @pytest.mark.asyncio
    async def test_query_writes_query_log(self, client):
        """F-030-01: every headless query must produce a QueryLog row with
        protocol 'headless' and the JWT-derived identity."""
        model = _make_model()
        bound = _make_bound(model)

        with ExitStack() as stack:
            pipeline = _headless_patches(
                stack, bound=bound,
                rows=[{"region": "US", "revenue": 1}], columns=["region", "revenue"],
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        pipeline.log_query.assert_awaited_once()
        kwargs = pipeline.log_query.await_args.kwargs
        assert kwargs["user_identity"] == "user@example.com"
        assert kwargs["bound_query"].logical_query.protocol == "headless"
        assert kwargs["rows_returned"] == 1
        pipeline.audit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_query_tags_client_kind_headless(self, client):
        """Bug-5813: the headless endpoint must pass client_kind='headless'
        through to the observed pipeline so telemetry can distinguish
        headless queries from other sources."""
        model = _make_model()
        bound = _make_bound(model)

        with ExitStack() as stack:
            pipeline = _headless_patches(
                stack, bound=bound,
                rows=[{"region": "US", "revenue": 1}], columns=["region", "revenue"],
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        pipeline.log_query.assert_awaited_once()
        kwargs = pipeline.log_query.await_args.kwargs
        assert kwargs["client_kind"] == "headless"

    @pytest.mark.asyncio
    async def test_runtime_receipt_unavailable_still_answers_headless(self, client):
        """Bug-11321: the receipt is an internal log; the answer and the query log do not depend on it."""
        from shared.db.runtime import RuntimeDatabaseUnavailable

        model = _make_model()
        model.deployed_version_id = uuid.uuid4()
        bound = _make_bound(model)

        async def unavailable(*, draft):
            raise RuntimeDatabaseUnavailable("test runtime store unavailable")

        with ExitStack() as stack:
            decision = _make_decision()
            decision.pending_hit_credit = None
            pipeline = _headless_patches(
                stack,
                bound=bound,
                decision=decision,
                rows=[{"region": "US", "revenue": 1000}],
                columns=["region", "revenue"],
            )
            stack.enter_context(
                patch("shared.db.runtime.write_execution_receipt", side_effect=unavailable)
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200, resp.text
        assert resp.json()["rows"] == [{"region": "US", "revenue": 1000}]
        pipeline.log_query.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_source_route_writes_miss_log(self, client):
        """F-030-01: source-routed headless queries must feed the
        optimizer's QueryMissLog."""
        model = _make_model()
        bound = _make_bound(model)

        with ExitStack() as stack:
            pipeline = _headless_patches(
                stack, bound=bound, decision=_make_decision(route_type="source"),
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        pipeline.log_query_miss.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_aggregate_route_writes_no_miss_log(self, client):
        model = _make_model()
        bound = _make_bound(model)
        decision = _make_decision(route_type="aggregate")
        decision.aggregate_id = str(uuid.uuid4())

        with ExitStack() as stack:
            pipeline = _headless_patches(stack, bound=bound, decision=decision)
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        pipeline.log_query.assert_awaited_once()
        pipeline.log_query_miss.assert_not_awaited()



    @pytest.mark.asyncio
    async def test_raw_query_carries_canonical_payload(self, client):
        """B10 round-1 finding 3: headless queries must not log an empty
        raw_query. Bug-10907: the binding input is structured IR and the
        bound query retains its canonical JSON history preview."""
        import json as _json

        model = _make_model()
        bound = _make_bound(model)

        with ExitStack() as stack:
            _headless_patches(stack, bound=bound)
            mock_bind = AsyncMock(return_value=bound)
            stack.enter_context(
                patch('src.security.persona_gate.bind_query_with_persona_surface', mock_bind)
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(
                    model,
                    filters=[{
                        "dimension": "region",
                        "operator": "in",
                        "values": ["US", "DE"],
                    }],
                    limit=50,
                ),
                headers=_auth_headers(),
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
        assert payload["limit"] == 50

    @pytest.mark.asyncio
    async def test_query_with_filters(self, client):
        model = _make_model()
        bound = _make_bound(model)

        with ExitStack() as stack:
            _headless_patches(stack, bound=bound)
            mock_bind = AsyncMock(return_value=bound)
            stack.enter_context(
                patch('src.security.persona_gate.bind_query_with_persona_surface', mock_bind)
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(
                    model,
                    filters=[
                        {"dimension": "region", "operator": "eq", "value": "US"},
                        {"dimension": "year", "operator": "between", "values": [2020, 2025]},
                    ],
                ),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        logical_query = mock_bind.call_args[0][0]
        assert len(logical_query.filters) == 2
        assert logical_query.filters[0].dimension_name == "region"
        assert logical_query.filters[0].operator == "eq"
        assert logical_query.filters[0].value == "US"
        assert logical_query.filters[1].operator == "between"
        assert logical_query.filters[1].value == (2020, 2025)

    @pytest.mark.asyncio
    async def test_ne_alias_normalized_to_neq(self, client):
        """F-027-04 regression: 'ne' must reach the rewriter as 'neq',
        never as an unknown operator that silently inverts to equality."""
        model = _make_model()
        bound = _make_bound(model)

        with ExitStack() as stack:
            _headless_patches(stack, bound=bound)
            mock_bind = AsyncMock(return_value=bound)
            stack.enter_context(
                patch('src.security.persona_gate.bind_query_with_persona_surface', mock_bind)
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(
                    model,
                    filters=[{"dimension": "region", "operator": "ne", "value": "US"}],
                ),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        logical_query = mock_bind.call_args[0][0]
        assert logical_query.filters[0].operator == "neq"

    @pytest.mark.asyncio
    async def test_degenerate_in_filter_422(self, client):
        """F-027-10: empty in/not_in lists are a 422, not a silent 1=0."""
        model = _make_model()
        with patch("src.api.headless.get_tenant_db", _async_gen(_mock_tenant_db())):
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(
                    model,
                    filters=[{"dimension": "region", "operator": "in", "values": []}],
                ),
                headers=_auth_headers(),
            )
        assert resp.status_code == 422
        assert "at least one" in resp.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operator", ["between", "inDateRange"])
    async def test_range_with_one_bound_is_a_typed_refusal(self, client, operator):
        model = _make_model()
        with ExitStack() as stack:
            pipeline = _headless_patches(stack, bound=_make_bound(model))
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(
                    model,
                    filters=[{"dimension": "region", "operator": operator, "values": ["EU"]}],
                ),
                headers=_auth_headers(),
            )
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["error_type"] == "invalid_between_bounds"
        assert "exactly two bounds" in detail["message"]
        pipeline.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_project_mismatch_returns_403(self, client):
        """F-027-09: project_id is validated against the bound model."""
        model = _make_model()
        bound = _make_bound(model)

        with ExitStack() as stack:
            _headless_patches(stack, bound=bound)
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model, project_id=str(uuid.uuid4())),
                headers=_auth_headers(),
            )

        assert resp.status_code == 403
        assert "project" in resp.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_non_uuid_model_id_returns_400(self, client):
        # Bug-6381: a malformed (non-UUID) model_id must return a clean 400 at
        # the boundary, not a 500 from the downstream UUID parse in
        # shared.auth.project_access._as_uuid. The guard fires before any DB
        # work, so no pipeline patches are needed.
        model = _make_model()
        resp = await client.post(
            "/api/v1/headless/query",
            json=_query_body(model, model_id="not-a-uuid"),
            headers=_auth_headers(),
        )
        assert resp.status_code == 400
        assert "model_id" in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_non_uuid_project_id_returns_400(self, client):
        # Bug-6381: same guard for a malformed project_id.
        model = _make_model()
        resp = await client.post(
            "/api/v1/headless/query",
            json=_query_body(model, project_id="12345"),
            headers=_auth_headers(),
        )
        assert resp.status_code == 400
        assert "project_id" in resp.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("composed", [False, True])
    async def test_query_binding_refusal_returns_422(self, client, composed):
        from src.ir.logical_query import SemanticBindingError, UnsupportedComposedQueryError

        error = (UnsupportedComposedQueryError("No common fact group") if composed
                 else SemanticBindingError("Measure 'xyz' not found"))

        model = _make_model()
        with (
            patch("src.api.headless.get_tenant_db", _async_gen(_mock_tenant_db())),
            patch(
                "src.api.headless.resolve_execution_persona",
                AsyncMock(return_value=None),
            ),
            patch(
                'src.security.persona_gate.bind_query_with_persona_surface',
                AsyncMock(side_effect=error),
            ),
        ):
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model, measures=["xyz"]),
                headers=_auth_headers(),
            )

        assert resp.status_code == 422
        assert resp.json()["detail"] == (
            {"message": str(error), "error_type": "composed_query_unsupported"} if composed else str(error)
        )

    @pytest.mark.asyncio
    async def test_query_requires_at_least_one_measure(self, client):
        model = _make_model()
        with patch("src.api.headless.get_tenant_db", _async_gen(_mock_tenant_db())):
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model, measures=[]),
                headers=_auth_headers(),
            )

        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_query_pagination(self, client):
        """A later page needs an order every page repeats (Bug-13900): offset
        without order_by is refused, and a given order is completed with the
        requested dimensions so tied sort values fall the same way on each page."""
        model = _make_model()
        bound = _make_bound(model)

        with ExitStack() as stack:
            _headless_patches(stack, bound=bound)
            mock_bind = AsyncMock(return_value=bound)
            stack.enter_context(
                patch('src.security.persona_gate.bind_query_with_persona_surface', mock_bind)
            )
            unordered = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model, limit=10, offset=20),
                headers=_auth_headers(),
            )
            assert unordered.status_code == 422, unordered.text
            assert "offset needs order_by" in unordered.json()["detail"]
            mock_bind.assert_not_awaited()
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(
                    model, dimensions=["region", "channel"], limit=10, offset=20,
                    order_by=[{"field": "revenue", "direction": "desc"},
                              {"field": "channel", "direction": "desc"}],
                ),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        logical_query = mock_bind.call_args[0][0]
        # Bug-7998 / F-027-02: the endpoint fetches effective_limit + 1 rows
        # internally to detect truncation, so the LogicalQuery LIMIT is 11
        # for a requested limit of 10. The extra probe row is trimmed before
        # the response (see the completeness tests below).
        assert logical_query.limit == 11
        assert logical_query.offset == 20
        assert logical_query.order_by == [("revenue", "desc"), ("channel", "desc"), ("region", "asc")]

    @pytest.mark.asyncio
    async def test_query_unsupported_filter_operator(self, client):
        model = _make_model()
        with patch("src.api.headless.get_tenant_db", _async_gen(_mock_tenant_db())):
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(
                    model,
                    filters=[{"dimension": "x", "operator": "REGEX", "value": ".*"}],
                ),
                headers=_auth_headers(),
            )

        assert resp.status_code == 422
        assert "REGEX" in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_order_by_injection_returns_422(self, client):
        model = _make_model()
        with patch("src.api.headless.get_tenant_db", _async_gen(_mock_tenant_db())):
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(
                    model,
                    order_by=[{"field": "revenue", "direction": "desc; DROP TABLE users--"}],
                ),
                headers=_auth_headers(),
            )
        assert resp.status_code == 422
        assert "direction" in resp.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_order_by_union_injection_returns_422(self, client):
        model = _make_model()
        with patch("src.api.headless.get_tenant_db", _async_gen(_mock_tenant_db())):
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(
                    model,
                    order_by=[{"field": "x", "direction": "asc UNION SELECT 1"}],
                ),
                headers=_auth_headers(),
            )
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# F-027-01 / Bug-7997: strict request schema — unknown fields rejected
# ---------------------------------------------------------------------------

class TestHeadlessStrictSchema:
    @pytest.mark.asyncio
    async def test_misspelled_dimensions_field_rejected_422(self, client):
        """Bug-7997: a misspelled optional field (``dimentions``) must be a
        422 naming the field, NOT silently dropped into a grand-total query.
        The live report saw ``dimentions`` return a one-row grand total 200."""
        model = _make_model()
        body = _query_body(model)
        # Misspell the dimensions field; supply a valid dimensions too so the
        # ONLY defect under test is the unknown extra field.
        body["dimentions"] = ["country_code"]
        resp = await client.post(
            "/api/v1/headless/query",
            json=body,
            headers=_auth_headers(),
        )
        assert resp.status_code == 422
        assert "dimentions" in resp.text

    @pytest.mark.asyncio
    async def test_misspelled_persona_field_rejected_422(self, client):
        model = _make_model()
        body = _query_body(model)
        body["persona"] = "some-id"  # correct field is persona_id
        resp = await client.post(
            "/api/v1/headless/query",
            json=body,
            headers=_auth_headers(),
        )
        assert resp.status_code == 422
        assert "persona" in resp.text

    @pytest.mark.asyncio
    async def test_unknown_filter_property_rejected_422(self, client):
        """A misspelled property INSIDE a filter object is also rejected —
        SemanticFilter is strict, so an ``operatr`` typo cannot silently fall
        through to the default 'eq'."""
        model = _make_model()
        resp = await client.post(
            "/api/v1/headless/query",
            json=_query_body(
                model,
                filters=[{"dimension": "region", "operatr": "neq", "value": "US"}],
            ),
            headers=_auth_headers(),
        )
        assert resp.status_code == 422
        assert "operatr" in resp.text

    @pytest.mark.asyncio
    async def test_unknown_order_by_property_rejected_422(self, client):
        model = _make_model()
        resp = await client.post(
            "/api/v1/headless/query",
            json=_query_body(
                model,
                order_by=[{"field": "revenue", "dir": "desc"}],
            ),
            headers=_auth_headers(),
        )
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# F-027-02 / Bug-7998: explicit completeness / truncation contract
# ---------------------------------------------------------------------------

class TestHeadlessCompleteness:
    @pytest.mark.asyncio
    async def test_complete_result_reports_complete_true(self, client):
        """A result at or under the cap reports complete=true, has_more=false,
        and the effective row_limit."""
        model = _make_model()
        bound = _make_bound(model)
        rows = [{"region": "US", "revenue": 1}, {"region": "EU", "revenue": 2}]

        with ExitStack() as stack:
            _headless_patches(
                stack, bound=bound, rows=rows, columns=["region", "revenue"],
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model, limit=10),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["complete"] is True
        assert data["has_more"] is False
        assert data["row_limit"] == 10
        assert data["page_row_count"] == 2

    @pytest.mark.asyncio
    async def test_capped_result_reports_complete_false_and_trims_probe(self, client):
        """Bug-7998: when the source returns effective_limit + 1 rows (the
        probe row), the response must report complete=false + has_more=true
        and trim the page back to exactly the requested limit — a capped
        extract is never presented as the whole dataset."""
        model = _make_model()
        bound = _make_bound(model)
        # limit=3 -> probe_limit=4 -> source returns 4 rows.
        rows = [{"region": r, "revenue": i} for i, r in enumerate(["US", "EU", "GB", "FR"])]

        with ExitStack() as stack:
            _headless_patches(
                stack, bound=bound, rows=rows, columns=["region", "revenue"],
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model, limit=3),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["has_more"] is True
        assert data["complete"] is False
        assert data["row_limit"] == 3
        # Probe row trimmed: exactly the requested limit is returned.
        assert data["page_row_count"] == 3
        assert len(data["rows"]) == 3

    @pytest.mark.asyncio
    async def test_probe_limit_is_effective_limit_plus_one(self, client):
        """The LIMIT handed to the engine is effective_limit + 1 so the
        extra row can be detected (the engine is not modified — only the
        LogicalQuery.limit data field the handler already owns)."""
        model = _make_model()
        bound = _make_bound(model)

        with ExitStack() as stack:
            _headless_patches(stack, bound=bound)
            mock_bind = AsyncMock(return_value=bound)
            stack.enter_context(
                patch('src.security.persona_gate.bind_query_with_persona_surface', mock_bind)
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model, limit=100),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        lq = mock_bind.call_args[0][0]
        assert lq.limit == 101


# ---------------------------------------------------------------------------
# Persona enforcement on the query path (F-027-05)
# ---------------------------------------------------------------------------

class TestHeadlessPersonaEnforcement:
    @pytest.mark.asyncio
    async def test_persona_and_default_filters_reach_routing(self, client):
        model = _make_model()
        bound = _make_bound(model)
        persona = types.SimpleNamespace(
            id=uuid.uuid4(),
            name="Sales",
            included_measure_ids=[],
            included_dimension_ids=[],
            included_hierarchy_ids=[],
            default_filters={},
        )
        mock_merge = MagicMock(return_value=[])

        with ExitStack() as stack:
            _headless_patches(stack, bound=bound, persona=persona)
            stack.enter_context(
                patch('src.security.persona_gate.merge_default_filters', mock_merge)
            )
            mock_route = AsyncMock(return_value=_make_decision())
            stack.enter_context(patch("src.api.headless.route_query", mock_route))
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model, persona_id=str(persona.id)),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        mock_merge.assert_called_once()
        # Persona must reach the router so CLS/RLS closures see it.
        assert mock_route.await_args.kwargs.get("persona") is persona

    @pytest.mark.asyncio
    async def test_persona_denial_propagates_403(self, client):
        from fastapi import HTTPException

        model = _make_model()
        bound = _make_bound(model)
        persona = types.SimpleNamespace(id=uuid.uuid4(), name="Sales")

        with ExitStack() as stack:
            _headless_patches(stack, bound=bound, persona=persona)
            stack.enter_context(
                patch(
                    'src.security.persona_gate.bind_query_with_persona_surface',
                    AsyncMock(side_effect=HTTPException(
                        status_code=403,
                        detail={"error_code": "PERSONA_OBJECT_NOT_INCLUDED"},
                    )),
                )
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model),
                headers=_auth_headers(),
            )

        assert resp.status_code == 403

    @pytest.mark.asyncio
    async def test_persona_resolution_403_blocks_query(self, client):
        """Multi-assigned user without a pick is rejected by the resolver
        — the headless path must not bypass the audience matrix."""
        from fastapi import HTTPException

        model = _make_model()
        with (
            patch("src.api.headless.get_tenant_db", _async_gen(_mock_tenant_db())),
            patch(
                "src.api.headless.resolve_execution_persona",
                AsyncMock(side_effect=HTTPException(
                    status_code=403,
                    detail="You have multiple personas assigned — please select one",
                )),
            ),
        ):
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model),
                headers=_auth_headers(),
            )
        assert resp.status_code == 403



# ---------------------------------------------------------------------------
# Metadata endpoint tests
# ---------------------------------------------------------------------------

def _no_persona():
    return patch(
        "src.api.headless.resolve_execution_persona", AsyncMock(return_value=None)
    )


class TestHeadlessMetadata:
    @pytest.fixture(autouse=True)
    def _published_models(self, monkeypatch):
        async def resolve(model, _db):
            return types.SimpleNamespace(model_row={
                "display_name": model.display_name, "description": model.description,
            })

        monkeypatch.setattr("src.api.headless.require_deployed_shape", resolve)

    @pytest.mark.asyncio
    async def test_list_models(self, client):
        models = [_make_model()]
        db = _mock_tenant_db()
        result_mock = MagicMock()
        result_mock.scalars.return_value.all.return_value = models
        db.execute = AsyncMock(return_value=result_mock)

        with patch("src.api.headless.get_tenant_db", _async_gen(db)):
            resp = await client.get(
                "/api/v1/headless/models",
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["slug"] == "test-model"
        assert data[0]["display_name"] == "Test Model"
        # Bug-5973: deployed field is present and True for deployed models.
        assert data[0]["deployed"] is True

    @pytest.mark.asyncio
    async def test_list_models_reads_bindings_once_not_per_model(self, client, monkeypatch):
        """Bug-6388: a non-admin caller's bindings are read in ONE query, and
        the real access rule still filters the list (model binding wins,
        project binding applies to its own project only)."""
        from shared.auth import project_access

        monkeypatch.setattr(
            "src.api.headless.ensure_project_model_access",
            project_access.ensure_project_model_access,
        )
        shared_project = uuid.uuid4()
        bound_a, bound_b, other = _make_model(), _make_model(), _make_model()
        bound_a.id, bound_b.id, other.id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        bound_a.project_id = bound_b.project_id = shared_project
        bindings = [types.SimpleNamespace(
            user_identity="user@example.com", project_id=shared_project,
            model_id=None, role="viewer",
        )]
        models_result, bindings_result = MagicMock(), MagicMock()
        models_result.scalars.return_value.all.return_value = [bound_a, bound_b, other]
        bindings_result.scalars.return_value.all.return_value = bindings
        db = _mock_tenant_db()
        db.execute = AsyncMock(side_effect=[models_result, bindings_result])

        with patch("src.api.headless.get_tenant_db", _async_gen(db)):
            resp = await client.get("/api/v1/headless/models", headers=_auth_headers())

        assert resp.status_code == 200
        assert {m["id"] for m in resp.json()} == {str(bound_a.id), str(bound_b.id)}
        assert db.execute.await_count == 2  # models + bindings, whatever N is

    @pytest.mark.asyncio
    async def test_list_models_excludes_undeployed(self, client):
        """Bug-5973 / F-027-04: undeployed models must NOT appear in the
        headless /models listing — querying them returns 409, so listing
        them in a discovery endpoint is misleading for headless clients."""
        deployed_model = _make_model()
        undeployed_model = types.SimpleNamespace(
            id=uuid.uuid4(),
            project_id=deployed_model.project_id,
            slug="draft-model",
            display_name="Draft Model",
            description="Not deployed yet",
            deployed_version_id=None,
        )
        db = _mock_tenant_db()
        result_mock = MagicMock()
        result_mock.scalars.return_value.all.return_value = [
            deployed_model, undeployed_model,
        ]
        db.execute = AsyncMock(return_value=result_mock)

        with patch("src.api.headless.get_tenant_db", _async_gen(db)):
            resp = await client.get(
                "/api/v1/headless/models",
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1, (
            "Only deployed models should be returned"
        )
        assert data[0]["slug"] == "test-model"

    @pytest.mark.asyncio
    async def test_list_models_embed_empty_scope_lists_nothing(self, client):
        """F-027-14: an embed token scoped to ``model_ids: []`` (explicitly
        zero models) must enumerate NO models — fail-closed. The former
        truthiness guard treated the empty list as unrestricted and leaked
        every model's id/slug/description."""
        models = [_make_model()]
        db = _mock_tenant_db()
        result_mock = MagicMock()
        result_mock.scalars.return_value.all.return_value = models
        db.execute = AsyncMock(return_value=result_mock)

        with patch("src.api.headless.get_tenant_db", _async_gen(db)):
            resp = await client.get(
                "/api/v1/headless/models",
                headers=_embed_headers([], "explore"),
            )

        assert resp.status_code == 200
        assert resp.json() == []

    @pytest.mark.asyncio
    async def test_list_models_embed_in_scope_listed(self, client):
        """An embed token scoped to a model lists exactly that model."""
        model = _make_model()
        db = _mock_tenant_db()
        result_mock = MagicMock()
        result_mock.scalars.return_value.all.return_value = [model]
        db.execute = AsyncMock(return_value=result_mock)

        with patch("src.api.headless.get_tenant_db", _async_gen(db)):
            resp = await client.get(
                "/api/v1/headless/models",
                headers=_embed_headers([TEST_MODEL_ID], "explore"),
            )

        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["id"] == TEST_MODEL_ID

    @pytest.mark.asyncio
    async def test_list_models_embed_unset_scope_unrestricted(self, client):
        """No ``model_ids`` claim at all (None) keeps the unrestricted meaning —
        the embed token lists every model."""
        model = _make_model()
        db = _mock_tenant_db()
        result_mock = MagicMock()
        result_mock.scalars.return_value.all.return_value = [model]
        db.execute = AsyncMock(return_value=result_mock)

        with patch("src.api.headless.get_tenant_db", _async_gen(db)):
            resp = await client.get(
                "/api/v1/headless/models",
                headers=_embed_headers(None, "explore"),
            )

        assert resp.status_code == 200
        assert len(resp.json()) == 1

    @pytest.mark.asyncio
    async def test_measures_404_for_missing_model(self, client):
        db = _mock_tenant_db()
        result_mock = MagicMock()
        result_mock.scalars.return_value.all.return_value = []
        db.execute = AsyncMock(return_value=result_mock)
        db.get = AsyncMock(return_value=None)

        from shared.auth.project_access import load_authorized_model

        with (
            patch("src.api.headless.get_tenant_db", _async_gen(db)),
            patch("src.api.headless.load_authorized_model", load_authorized_model),
        ):
            resp = await client.get(
                f"/api/v1/headless/models/{uuid.uuid4()}/measures",
                headers=_auth_headers(),
            )

        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Rate limiter test
# ---------------------------------------------------------------------------

class TestHeadlessRateLimit:
    @pytest.mark.asyncio
    async def test_query_routes_share_the_authenticated_users_allowance(self, client, monkeypatch):
        monkeypatch.setattr(_settings, "HEADLESS_RATE_LIMIT", 1)
        model = _make_model()
        bound = _make_bound(model)
        measure, dimension = _make_measure("revenue"), _make_dimension("region")
        shape = types.SimpleNamespace(
            model_row={"display_name": model.display_name},
            measures=[measure], dimensions=[dimension], columns_by_id={},
            hierarchy_rows=[], join_rows=[],
        )
        surface = types.SimpleNamespace(
            measures=[str(measure.id)], dimensions=[str(dimension.id)],
            hierarchies=[], columns=[],
        )
        db = _mock_tenant_db()
        result = MagicMock()
        result.scalars.return_value.all.return_value = [model]
        db.execute = AsyncMock(return_value=result)
        monkeypatch.setattr("src.api.headless.require_deployed_shape", AsyncMock(return_value=shape))
        monkeypatch.setattr("src.api.headless._bound_metadata", AsyncMock(return_value=(shape, surface)))

        catalogue = "/api/v1/headless/models"
        query = {"model_id": TEST_MODEL_ID, "raw_query": "SELECT 1"}
        requests = {
            "/api/v1/execute": query,
            "/api/v1/explain": query,
            "/api/v1/validate": query,
            "/api/v1/discover/members": {"model_id": TEST_MODEL_ID, "dimension_name": "region"},
            "/api/v1/headless/query": _query_body(model),
            "/api/v1/plugin/execute": _query_body(model),
            f"/api/v1/measures/{TEST_MODEL_ID}/drill-through": {"grouping_levels": []},
        }

        with ExitStack() as stack:
            _headless_patches(
                stack, bound=bound, db=db,
                rows=[{"region": "EU", "revenue": 10}], columns=["region", "revenue"],
            )
            auth = _auth_headers()
            browsing = [
                catalogue, f"{catalogue}/{model.id}?project_id={model.project_id}",
                *(f"{catalogue}/{model.id}/{kind}" for kind in ("measures", "dimensions", "hierarchies", "joins")),
            ]
            for path in browsing:
                reply = await client.get(path, headers=auth)
                assert reply.status_code == 200, (path, reply.text)

            reply = await client.post("/api/v1/headless/query", json=_query_body(model), headers=auth)
            assert reply.status_code == 200, reply.text
            assert reply.json()["rows"] == [{"region": "EU", "revenue": 10}]
            assert reply.headers["X-RateLimit-Remaining"] == "0"

            from prometheus_client import REGISTRY

            metric = "tessallite_rate_limit_rejections_total"
            before = REGISTRY.get_sample_value(metric)
            for route, body in requests.items():
                refused = await client.post(route, json=body, headers=auth)
                assert refused.status_code == 429, (route, refused.text)
                assert int(refused.headers["Retry-After"]) > 0
                assert refused.headers["X-RateLimit-Remaining"] == "0"
            assert REGISTRY.get_sample_value(metric) == before + len(requests)

            for identity in ({"user": "other@example.com"}, {"tenant": "another-tenant"}):
                reply = await client.post(
                    "/api/v1/headless/query", json=_query_body(model), headers=_auth_headers(**identity),
                )
                assert reply.status_code == 200, reply.text

            refused = await client.get(
                f"{catalogue}/{model.id}/measures", headers=_embed_headers([], "explore"),
            )
            assert refused.status_code == 403

    @pytest.mark.asyncio
    async def test_gateway_continuations_require_signed_admission_for_the_callers_bearer(self, client, monkeypatch):
        from shared.middleware.internal_bypass import (
            GATEWAY_QUERY_ADMISSION_HEADER, gateway_query_admission_headers, internal_request_headers,
        )
        from src.api import routes

        monkeypatch.setattr(_settings, "HEADLESS_RATE_LIMIT", 1)
        user = "gateway-reader@example.com"
        model = _make_model()
        bound = _make_bound(model)
        auth = _auth_headers(user=user)
        proof = gateway_query_admission_headers(auth["Authorization"])
        result = routes.ExecuteResponse(
            rows=[{"answer": 1}], columns=["answer"], rows_returned=1,
            route_type="source", aggregate_id=None, execution_ms=1, bytes_processed=0,
        )

        async def query_part(*args, **kwargs):
            assert kwargs["current_user"].user_id == user
            return result

        async def member_part(*args, **kwargs):
            assert kwargs["current_user"].user_id == user
            return routes.DiscoverMembersResponse(members=[{"value": "EU"}], levels=[])

        monkeypatch.setattr("shared.db.session.get_tenant_db", _async_gen(_mock_tenant_db()))
        monkeypatch.setattr("shared.auth.project_access.load_authorized_model", AsyncMock(return_value=model))
        monkeypatch.setattr("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None))
        monkeypatch.setattr("src.api.query_execution._handle_execute", query_part)
        monkeypatch.setattr("src.api.discover_members._handle_discover_members", member_part)
        monkeypatch.setattr("src.api.shared_member_execute._conformed_member_domain", AsyncMock(return_value=None))
        query = {"model_id": str(model.id), "raw_query": "SELECT 1", "protocol": "jdbc"}
        members = {"model_id": str(model.id), "dimension_name": "region"}

        for _ in range(2):
            reply = await client.post("/api/v1/execute", json=query, headers={**auth, **proof})
            assert reply.status_code == 200, reply.text
            assert reply.json()["rows"] == [{"answer": 1}]
        reply = await client.post("/api/v1/discover/members", json=members, headers={**auth, **proof})
        assert reply.status_code == 200, reply.text
        assert reply.json()["members"] == [{"value": "EU"}]

        with ExitStack() as stack:
            _headless_patches(stack, bound=bound)
            reply = await client.post("/api/v1/headless/query", json=_query_body(model), headers=auth)
        assert reply.status_code == 200, reply.text

        other_proof = gateway_query_admission_headers(_auth_headers(user="other-reader@example.com")["Authorization"])
        for marker in ({}, {GATEWAY_QUERY_ADMISSION_HEADER: "invalid"}, internal_request_headers(), other_proof):
            refused = await client.post("/api/v1/execute", json=query, headers={**auth, **marker})
            assert refused.status_code == 429, refused.text

# ---------------------------------------------------------------------------
# Row security / principal tests
# ---------------------------------------------------------------------------

class TestHeadlessRowSecurity:
    @pytest.mark.asyncio
    async def test_principal_passed_to_route_query(self, client):
        """The headless endpoint must build a Principal from the JWT and pass
        it to route_query so that compile_row_security fires."""
        model = _make_model()
        bound = _make_bound(model)

        captured = {}

        async def _capture_route_query(bound, db, *, principal=None, persona=None, **_kw):
            captured["principal"] = principal
            return _make_decision()

        with ExitStack() as stack:
            _headless_patches(stack, bound=bound)
            stack.enter_context(
                patch("src.api.headless.route_query", _capture_route_query)
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        principal = captured.get("principal")
        assert principal is not None, "route_query must receive a Principal"
        assert principal.user_identity == "user@example.com"

    @pytest.mark.asyncio
    async def test_principal_carries_role(self, client):
        """Principal roles must reflect the JWT role claim."""
        model = _make_model()
        bound = _make_bound(model)

        captured = {}

        async def _capture(bound, db, *, principal=None, persona=None, **_kw):
            captured["principal"] = principal
            return _make_decision()

        admin_token = _mint(role="tenant_admin")
        with ExitStack() as stack:
            _headless_patches(stack, bound=bound)
            stack.enter_context(patch("src.api.headless.route_query", _capture))
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model),
                headers={"Authorization": f"Bearer {admin_token}"},
            )

        assert resp.status_code == 200
        principal = captured["principal"]
        assert "tenant_admin" in principal.roles


class TestHeadlessAuth:
    @pytest.mark.asyncio
    async def test_query_only_embed_cannot_discover_metadata(self, client):
        model_path = f"/api/v1/headless/models/{TEST_MODEL_ID}"
        urls = ["/api/v1/headless/models", f"{model_path}?project_id={uuid.uuid4()}"]
        urls.extend(f"{model_path}/{family}" for family in ("measures", "dimensions", "hierarchies", "joins"))
        for url in urls:
            response = await client.get(url, headers=_embed_headers(None, "query"))
            assert response.status_code == 403
            assert response.json()["detail"] == "Embed token does not grant 'explore' capability"

    @pytest.mark.asyncio
    async def test_explore_only_embed_cannot_execute_headless_query(self, client):
        response = await client.post("/api/v1/headless/query", headers=_embed_headers(None, "explore"), json={})
        assert response.status_code == 403
        assert response.json()["detail"] == "Embed token does not grant 'query' capability"

    @pytest.mark.asyncio
    async def test_rejects_unauthenticated(self, client):
        resp = await client.get("/api/v1/headless/models")
        assert resp.status_code in (401, 403)

    @pytest.mark.asyncio
    async def test_rejects_no_token_on_query(self, client):
        resp = await client.post(
            "/api/v1/headless/query",
            json={
                "project_id": str(uuid.uuid4()),
                "model_id": TEST_MODEL_ID,
                "measures": ["revenue"],
            },
        )
        assert resp.status_code in (401, 403)


# ---------------------------------------------------------------------------
# Project-RBAC DENIAL tests (Bug-5304)
# These override the autouse _allow_project_access fixture to verify that
# load_authorized_model / ensure_project_model_access denial surfaces as
# 403 on the headless measures, dimensions, and models endpoints.
# ---------------------------------------------------------------------------

class TestHeadlessRBACDenial:
    @pytest.mark.asyncio
    async def test_measures_denied_by_load_authorized_model(self, client, monkeypatch):
        """load_authorized_model raises 403 -> GET /models/{id}/measures returns 403."""
        monkeypatch.setattr(
            "src.api.headless.load_authorized_model",
            AsyncMock(side_effect=HTTPException(
                status_code=403,
                detail="Insufficient project role",
            )),
        )
        db = _mock_tenant_db()
        with patch("src.api.headless.get_tenant_db", _async_gen(db)):
            resp = await client.get(
                f"/api/v1/headless/models/{TEST_MODEL_ID}/measures",
                headers=_auth_headers(),
            )
        assert resp.status_code == 403
        assert "project" in resp.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_dimensions_denied_by_load_authorized_model(self, client, monkeypatch):
        """load_authorized_model raises 403 -> GET /models/{id}/dimensions returns 403."""
        monkeypatch.setattr(
            "src.api.headless.load_authorized_model",
            AsyncMock(side_effect=HTTPException(
                status_code=403,
                detail="Insufficient project role",
            )),
        )
        db = _mock_tenant_db()
        with patch("src.api.headless.get_tenant_db", _async_gen(db)):
            resp = await client.get(
                f"/api/v1/headless/models/{TEST_MODEL_ID}/dimensions",
                headers=_auth_headers(),
            )
        assert resp.status_code == 403

    @pytest.mark.asyncio
    async def test_models_denied_by_ensure_project_model_access(self, client, monkeypatch):
        """ensure_project_model_access raises 403 for every model ->
        GET /models returns an empty list (not a 403 — list endpoint
        filters rather than rejects)."""
        model = _make_model()
        db = _mock_tenant_db()
        result_mock = MagicMock()
        result_mock.scalars.return_value.all.return_value = [model]
        db.execute = AsyncMock(return_value=result_mock)

        monkeypatch.setattr(
            "src.api.headless.ensure_project_model_access",
            AsyncMock(side_effect=HTTPException(
                status_code=403, detail="No access",
            )),
        )
        with patch("src.api.headless.get_tenant_db", _async_gen(db)):
            resp = await client.get(
                "/api/v1/headless/models",
                headers=_auth_headers(),
            )
        assert resp.status_code == 200
        assert resp.json() == [], (
            "Models the caller has no project binding for must be filtered out"
        )

    @pytest.mark.asyncio
    async def test_query_denied_by_load_authorized_model(self, client, monkeypatch):
        """load_authorized_model raises 403 -> POST /query returns 403."""
        monkeypatch.setattr(
            "src.api.headless.load_authorized_model",
            AsyncMock(side_effect=HTTPException(
                status_code=403,
                detail="Insufficient project role",
            )),
        )
        model = _make_model()
        db = _mock_tenant_db()
        with patch("src.api.headless.get_tenant_db", _async_gen(db)):
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model),
                headers=_auth_headers(),
            )
        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Bug-7409: headless response carries route visibility
# ---------------------------------------------------------------------------

class TestHeadlessRouteVisibility:
    @pytest.mark.asyncio
    async def test_query_response_includes_route_trace(self, client):
        """Bug-7409: the headless query response must include a ``route``
        field with route_type, reason, aggregate_id, and pocket_id — a SAFE
        route summary so headless callers can see how their query was served.

        Bug-8061 / F-027-03: the route trace must NOT carry the rewritten
        physical SQL — ordinary integration credentials must not learn
        internal schema/table names or security predicates."""
        model = _make_model()
        bound = _make_bound(model)
        decision = _make_decision(route_type="source")
        # A physical rewrite that MUST NOT reach the response.
        decision.rewritten_query = 'SELECT * FROM "trgt"."43c58412260b"'

        with ExitStack() as stack:
            _headless_patches(
                stack, bound=bound, decision=decision,
                rows=[{"region": "US", "revenue": 1}],
                columns=["region", "revenue"],
            )
            resp = await client.post(
                "/api/v1/headless/query",
                json=_query_body(model),
                headers=_auth_headers(),
            )

        assert resp.status_code == 200
        data = resp.json()
        assert "route" in data
        route = data["route"]
        assert route["route_type"] == "source"
        assert "no accelerator could serve" in route["reason"]
        assert route["aggregate_id"] is None
        assert route["pocket_id"] is None
        # F-027-03: physical SQL must be redacted from the headless surface.
        assert "rewritten_query" not in route
        assert "trgt" not in resp.text
        assert "43c58412260b" not in resp.text

# ---------------------------------------------------------------------------
# Bug-8453 / R6 finding 2 — the headless denial channel must be REVERTIBLE-PROOF
#
# The R5 fix (adding ``security_rules_applied`` to HeadlessQueryResponse and
# populating it) shipped with zero coverage: reverting both lines left 236
# headless tests passing. That is the same "producer added, nothing asserts it"
# gap that let five earlier misses through in this lane. These tests live in
# THIS file deliberately -- it owns the autouse ``_allow_project_access``
# fixture that the route needs.
#
# The surface matters: /api/v1/headless/query is a customer-facing API whose
# Bug-7998 contract states, in the same payload, that the result is complete.
# A denial returning `rows: [], complete: true` with no denial channel tells an
# API consumer authoritatively that the empty set IS the whole dataset.
# ---------------------------------------------------------------------------

_DENY_ALL_RULE = {"rule_id": "__deny_all__", "rule_name": "coverage deny-all"}
_NARROWING_RULE = {"rule_id": "region-rule", "rule_name": "EMEA only"}


def _decision_with_rules(rules):
    decision = _make_decision()
    decision.security_rules_applied = rules
    return decision


async def _run_headless(client, *, rules, rows=None, columns=None):
    model = _make_model()
    bound = _make_bound(model)
    with ExitStack() as stack:
        _headless_patches(
            stack,
            bound=bound,
            decision=_decision_with_rules(rules),
            rows=rows if rows is not None else [],
            columns=columns if columns is not None else [],
        )
        resp = await client.post(
            "/api/v1/headless/query",
            json=_query_body(model),
            headers=_auth_headers(),
        )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_headless_publishes_the_deny_all_sentinel(client):
    """The producer half. Without this field an API consumer cannot tell "your
    row-security policy grants you no rows" from "there is no data" -- and the
    ``complete`` flag in the same payload actively asserts the latter."""
    body = await _run_headless(client, rules=[_DENY_ALL_RULE])
    assert body["security_rules_applied"] == ["__deny_all__"], body
    assert body["narrowed_by_row_security"] is True
    assert body["rows"] == []


@pytest.mark.asyncio
async def test_headless_publishes_a_narrowing_rule_without_the_sentinel(client):
    """A narrowing rule returns CORRECT, caller-scoped rows. It must be
    reported (so a consumer can disclose the scoping) but must NOT carry the
    deny-all sentinel, or every row-restricted user's valid result would be
    treated as a denial."""
    body = await _run_headless(
        client,
        rules=[_NARROWING_RULE],
        rows=[{"region": "EMEA", "revenue": 10}],
        columns=["region", "revenue"],
    )
    assert body["security_rules_applied"] == ["region-rule"]
    assert "__deny_all__" not in body["security_rules_applied"]
    assert body["narrowed_by_row_security"] is True
    assert body["rows"] == [{"region": "EMEA", "revenue": 10}]


@pytest.mark.asyncio
async def test_headless_reports_no_rules_when_row_security_is_inactive(client):
    """Regression guard the other way: an ordinary empty result must NOT look
    like a denial, or every genuinely-empty slice would be mis-reported as a
    permissions problem."""
    body = await _run_headless(client, rules=[])
    assert body["security_rules_applied"] == []
    assert body["narrowed_by_row_security"] is False


@pytest.mark.asyncio
async def test_headless_complete_stays_row_cap_only_under_a_denial(client):
    """R6 finding 4 -- ONE field, ONE meaning, on every surface.

    ``complete`` answers only "did the row cap withhold anything?". R5 briefly
    overloaded it here to also mean "not denied", which made the same field
    mean different things on headless and /plugin/execute and would force a
    consumer to branch per surface for one property. The denial signal is
    ``security_rules_applied``; ``complete`` must agree with ``has_more``.
    """
    body = await _run_headless(client, rules=[_DENY_ALL_RULE])
    assert body["has_more"] is False
    assert body["complete"] is True, (
        "complete must remain the inverse of has_more; the denial is reported "
        "by security_rules_applied, not by overloading the completeness flag"
    )
    assert body["security_rules_applied"] == ["__deny_all__"]


@pytest.mark.asyncio
async def test_headless_route_trace_publishes_no_redaction_flag(client):
    """``reason_redacted`` was removed with the control that was its only
    writer. A permanently-false "was this withheld" flag is false assurance,
    so the field must not come back as a decorative default."""
    model = _make_model()
    decision = _decision_with_rules([_NARROWING_RULE])
    decision.aggregate_skipped_reasons = ["model_disabled"]
    with ExitStack() as stack:
        _headless_patches(
            stack, bound=_make_bound(model), decision=decision,
            rows=[], columns=["region"],
        )
        resp = await client.post(
            "/api/v1/headless/query",
            json=_query_body(model),
            headers=_embed_headers(None),
        )
    assert resp.status_code == 200, resp.text
    route = resp.json()["route"]
    assert "reason_redacted" not in route
    assert "model is disabled" in route["reason"]
    assert "Row security applied" in route["reason"]
    assert "region-rule" not in route["reason"]


# ---------------------------------------------------------------------------
# Bug-9917: NUMERIC measures leave /headless/query as JSON NUMBERS
# ---------------------------------------------------------------------------

class TestHeadlessMeasureValuesAreNumbers:
    """Bug-9917 (same root cause as Bug-9876 on ``/plugin/execute``).

    The executor hands the endpoint ``Decimal`` values and pydantic's JSON mode
    renders a ``Decimal`` as a STRING -- ``"180442041.28"`` for one measure and
    ``"1.0E+5"`` for the next, because ``str(Decimal)`` follows the exponent.
    A headless consumer summing ``rows`` or loading a dataframe then gets a
    text column. The wire type is asserted on the RAW body text: ``resp.json()``
    would turn a JSON number back into a float and hide a quoted string.
    """

    @staticmethod
    def _raw_token(body_text: str, measure: str) -> str:
        import re
        m = re.search(rf'"{measure}"\s*:\s*("?[^,}}]*"?)', body_text)
        assert m, f"{measure!r} not present in the response body: {body_text}"
        return m.group(1)

    async def _run(self, client, rows, measures):
        model = _make_model()
        bound = _make_bound(model)
        bound.resolved_measures = [_make_measure(name) for name in measures]
        columns = ["region", *measures]
        with ExitStack() as stack:
            _headless_patches(stack, bound=bound, rows=rows, columns=columns)
            return await client.post(
                "/api/v1/headless/query",
                json=_query_body(model, measures=measures),
                headers=_auth_headers(),
            )

    @pytest.mark.asyncio
    async def test_decimal_measure_reaches_the_wire_as_a_number(self, client):
        from decimal import Decimal
        resp = await self._run(
            client,
            [{"region": "US", "base_amount": Decimal("180442041.28")}],
            ["base_amount"],
        )
        assert resp.status_code == 200, resp.text
        token = self._raw_token(resp.text, "base_amount")
        assert not token.startswith('"'), (
            f"base_amount left the boundary as TEXT ({token})"
        )
        assert resp.json()["rows"][0]["base_amount"] == pytest.approx(180442041.28)

    @pytest.mark.asyncio
    async def test_scientific_notation_decimal_reaches_the_wire_as_a_plain_number(self, client):
        from decimal import Decimal
        resp = await self._run(
            client,
            [{"region": "US", "transaction_count": Decimal("1.0E+5")}],
            ["transaction_count"],
        )
        assert resp.status_code == 200, resp.text
        token = self._raw_token(resp.text, "transaction_count")
        assert token == "100000", (
            f"transaction_count must be a plain JSON integer, got {token}"
        )

    @pytest.mark.asyncio
    async def test_dimension_values_are_not_renumbered(self, client):
        """Only measure columns are typed; a dimension value that looks numeric
        keeps the exact text the source returned (member matching). A
        whole-number member beyond 2^53 is sent as text so a JSON parser cannot
        turn it into its neighbour; a whole-number measure stays a JSON number
        (Bug-14329)."""
        from decimal import Decimal
        key = 2 ** 53 + 1
        resp = await self._run(
            client,
            [{"region": "0042", "base_amount": Decimal("1.5")},
             {"region": key, "base_amount": Decimal(key)},
             {"region": 42, "base_amount": Decimal("2")}],
            ["base_amount"],
        )
        assert resp.status_code == 200, resp.text
        rows = resp.json()["rows"]
        assert [row["region"] for row in rows] == ["0042", str(key), 42]
        assert self._raw_token(resp.text, "base_amount") == "1.5"
        assert f'"base_amount":{key}' in resp.text.replace(" ", "")
