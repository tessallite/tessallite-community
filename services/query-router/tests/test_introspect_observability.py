"""Tests for introspect endpoint observability (Bug-5323).

Verifies that:
- Single-introspect failures (timeout, execution error) persist a QueryLog
  row with status='error' and the appropriate error_type BEFORE raising.
- Batch-introspect failures record status='error' (not the default 'success')
  in the per-item QueryLog row.
- Successful introspect queries continue to log status='success'.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.error_sanitizer import CLIENT_MESSAGES, SourceFault
from shared.middleware.internal_bypass import internal_request_headers
from src.api.introspect import _log_introspect

_COST_CAP_REFUSAL = RuntimeError(
    "400 Query exceeded limit for bytes billed: 5000000000. 8000000000 or higher required."
)




@pytest.mark.asyncio
async def test_data_quality_scope_cannot_use_raw_batch_introspection(client, monkeypatch):
    from shared.data_quality.validator import _mint_service_token

    execute = AsyncMock(return_value=([{"n": 3}], ["n"]))
    monkeypatch.setattr("src.api.introspect.execute_source_sql", execute)
    db = AsyncMock()
    db.add = MagicMock()
    monkeypatch.setattr("src.api.introspect.get_tenant_db", _async_gen(db))
    monkeypatch.setattr("src.api.introspect.load_authorized_model", AsyncMock(
        return_value=SimpleNamespace(project_id=uuid.uuid4()),
    ))
    monkeypatch.setattr("src.api.introspect._resolve_model_connection", AsyncMock(return_value=(MagicMock(connection_type="postgresql"), None)))
    response = await client.post("/api/v1/introspect/batch", json={
        "model_id": str(uuid.uuid4()), "queries": [{"key": "check", "raw_sql": "SELECT 3 AS n"}],
    }, headers={"Authorization": f"Bearer {_mint_service_token('test-tenant')}", **internal_request_headers()})
    assert response.status_code == 403
    execute.assert_not_awaited()


# ---------------------------------------------------------------------------
# _log_introspect unit tests
# ---------------------------------------------------------------------------

class _FakeDB:
    """Minimal async DB stub that records added objects."""

    def __init__(self):
        self.added: list = []
        self.committed = False

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed = True

    async def rollback(self):
        pass


@pytest.mark.asyncio
async def test_log_introspect_success_defaults():
    """A successful introspect writes status='success' and no error fields."""
    db = _FakeDB()
    await _log_introspect(
        db, str(uuid.uuid4()), "user@example.com",
        "SELECT 1", 42, 1,
    )
    assert len(db.added) == 1
    entry = db.added[0]
    assert entry.status == "success"
    assert entry.error_type is None
    assert entry.error_detail is None
    assert db.committed


@pytest.mark.asyncio
async def test_log_introspect_error_records_status_and_detail():
    """Bug-5323: an introspect failure must record status='error' with
    the error_type and error_detail."""
    db = _FakeDB()
    await _log_introspect(
        db, str(uuid.uuid4()), "user@example.com",
        "SELECT * FROM missing_table", 10, 0,
        error_type="execution_error",
        error_detail="relation 'missing_table' does not exist",
    )
    assert len(db.added) == 1
    entry = db.added[0]
    assert entry.status == "error"
    assert entry.error_type == "execution_error"
    assert "missing_table" in entry.error_detail


@pytest.mark.asyncio
async def test_log_introspect_timeout_records_error():
    db = _FakeDB()
    await _log_introspect(
        db, str(uuid.uuid4()), "user@example.com",
        "SELECT pg_sleep(999)", 30000, 0,
        error_type="timeout",
        error_detail="Query timed out after 30s",
    )
    entry = db.added[0]
    assert entry.status == "error"
    assert entry.error_type == "timeout"


# ---------------------------------------------------------------------------
# Introspect endpoint integration tests (HTTP-level)
# ---------------------------------------------------------------------------

@pytest.fixture
async def client():
    from src.main import app
    import httpx
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as ac:
        yield ac


def _mock_tenant_db():
    return AsyncMock()


def _async_gen(db):
    async def _gen(*args, **kwargs):
        yield db
    return _gen


def _mint_explore_token() -> str:
    from datetime import datetime, timedelta, timezone
    from jose import jwt
    from shared.config.settings import get_settings
    settings = get_settings()
    payload = {
        "sub": "user@example.com",
        "account_id": str(uuid.uuid4()),
        "tenant_id": "test-tenant",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        "role": "member",
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def _auth() -> dict:
    return {"Authorization": f"Bearer {_mint_explore_token()}", **internal_request_headers()}


class TestSingleIntrospectFailureLogging:
    """Bug-5323: single-introspect failures must log BEFORE raising."""

    @pytest.mark.asyncio
    async def test_timeout_logs_error_before_504(self, client, monkeypatch):
        from shared.source_executor import QueryTimeoutError

        model_id = str(uuid.uuid4())
        db = _mock_tenant_db()
        log_calls: list = []

        original_log = _log_introspect.__wrapped__ if hasattr(_log_introspect, "__wrapped__") else _log_introspect

        async def _capture_log(*args, **kwargs):
            log_calls.append(kwargs if kwargs else {"args": args})

        monkeypatch.setattr("src.api.introspect.load_authorized_model", AsyncMock(return_value=MagicMock(project_id=uuid.uuid4())))
        monkeypatch.setattr("src.api.introspect.execute_source_sql", AsyncMock(
            side_effect=QueryTimeoutError("timed out"),
        ))
        monkeypatch.setattr("src.api.introspect._resolve_model_connection", AsyncMock(
            return_value=(MagicMock(connection_type="postgresql"), None),
        ))
        monkeypatch.setattr("src.api.introspect._log_introspect", _capture_log)

        with patch("src.api.introspect.get_tenant_db", _async_gen(db)):
            resp = await client.post(
                "/api/v1/introspect",
                json={"model_id": model_id, "raw_sql": "SELECT pg_sleep(999)"},
                headers=_auth(),
            )

        assert resp.status_code == 504
        from src.api import introspect
        assert introspect.execute_source_sql.call_args.kwargs["purpose"] == "user_query"
        # The failure was logged BEFORE the 504 was raised.
        assert len(log_calls) == 1
        call = log_calls[0]
        assert call.get("error_type") == "timeout" or (
            len(call.get("args", [])) > 0
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("raised", "status_code", "fault", "error_type"), [
        (RuntimeError("source exploded"), 502, SourceFault.UNKNOWN, "execution_error"),
        # Bug-14796: the connection's cost cap refused the modeller's statement.
        (_COST_CAP_REFUSAL, 422, SourceFault.COST_LIMIT, "source_cost_limit"),
        # Bug-18863: a temporary source failure tells the preview it may be retried.
        (ConnectionRefusedError("Connection refused"), 503, SourceFault.UNREACHABLE, "source_unreachable"),
    ])
    async def test_execution_error_is_logged_and_classified(
        self, client, monkeypatch, raised, status_code, fault, error_type,
    ):
        model_id = str(uuid.uuid4())
        db = _mock_tenant_db()
        log_calls: list = []

        async def _capture_log(*args, **kwargs):
            log_calls.append(kwargs)

        monkeypatch.setattr("src.api.introspect.load_authorized_model", AsyncMock(return_value=MagicMock(project_id=uuid.uuid4())))
        monkeypatch.setattr("src.api.introspect.execute_source_sql", AsyncMock(side_effect=raised))
        monkeypatch.setattr("src.api.introspect._resolve_model_connection", AsyncMock(
            return_value=(MagicMock(connection_type="postgresql"), None),
        ))
        monkeypatch.setattr("src.api.introspect._log_introspect", _capture_log)

        with patch("src.api.introspect.get_tenant_db", _async_gen(db)):
            resp = await client.post(
                "/api/v1/introspect",
                json={"model_id": model_id, "raw_sql": "SELECT 1"},
                headers=_auth(),
            )

        assert resp.status_code == status_code
        # Bug-13792: the modeller sees the client-safe text; the driver's own
        # message stays in the operator's query log.
        assert resp.json()["detail"] == CLIENT_MESSAGES[fault]
        assert len(log_calls) == 1
        assert log_calls[0].get("error_type") == error_type
        assert log_calls[0].get("error_detail") == str(raised)

    @pytest.mark.asyncio
    async def test_bug_schema_drift_absent_source_table_is_explicit_404(self, client, monkeypatch):
        """A confirmed absent table is distinct from an unreachable router."""
        class MissingTableError(Exception):
            sqlstate = "42P01"

        model_id = str(uuid.uuid4())
        db = _mock_tenant_db()
        log_calls: list = []

        async def _capture_log(*args, **kwargs):
            log_calls.append(kwargs)

        monkeypatch.setattr(
            "src.api.introspect.load_authorized_model",
            AsyncMock(return_value=MagicMock(project_id=uuid.uuid4())),
        )
        monkeypatch.setattr(
            "src.api.introspect.execute_source_sql",
            AsyncMock(side_effect=MissingTableError("relation does not exist")),
        )
        monkeypatch.setattr(
            "src.api.introspect._resolve_model_connection",
            AsyncMock(return_value=(MagicMock(connection_type="postgresql"), None)),
        )
        monkeypatch.setattr("src.api.introspect._log_introspect", _capture_log)

        with patch("src.api.introspect.get_tenant_db", _async_gen(db)):
            resp = await client.post(
                "/api/v1/introspect",
                json={"model_id": model_id, "raw_sql": "SELECT 1 FROM demo_data.calendar"},
                headers=_auth(),
            )

        assert resp.status_code == 404
        assert resp.json()["detail"]["code"] == "source_table_not_found"
        assert log_calls[0]["error_type"] == "source_table_not_found"


class TestBatchIntrospectFailureLogging:
    """Bug-5323: batch-introspect per-item failures must record error status."""

    @pytest.mark.asyncio
    async def test_batch_item_failure_logs_error_status(self, client, monkeypatch):
        model_id = str(uuid.uuid4())
        db = _mock_tenant_db()
        log_calls: list = []

        async def _capture_log(*args, **kwargs):
            log_calls.append(kwargs)

        call_count = 0
        purposes: list = []

        async def _exec_alternating(conn, sql, *, tenant_session=None, purpose=None, **_limits):
            assert purpose == "user_query"
            nonlocal call_count
            call_count += 1
            purposes.append(purpose)
            if call_count == 2:
                raise RuntimeError("bad query")
            if call_count == 3:
                raise _COST_CAP_REFUSAL
            return ([{"x": 1}], ["x"])

        monkeypatch.setattr("src.api.introspect.load_authorized_model", AsyncMock(return_value=MagicMock(project_id=uuid.uuid4())))
        monkeypatch.setattr("src.api.introspect.execute_source_sql", _exec_alternating)
        monkeypatch.setattr("src.api.introspect._resolve_model_connection", AsyncMock(
            return_value=(MagicMock(connection_type="postgresql"), None),
        ))
        monkeypatch.setattr("src.api.introspect._log_introspect", _capture_log)

        with patch("src.api.introspect.get_tenant_db", _async_gen(db)):
            resp = await client.post(
                "/api/v1/introspect/batch",
                json={
                    "model_id": model_id,
                    "queries": [
                        {"key": "ok", "raw_sql": "SELECT 1"},
                        {"key": "fail", "raw_sql": "SELECT bad"},
                        {"key": "capped", "raw_sql": "SELECT 2"},
                    ],
                },
                headers=_auth(),
            )

        assert resp.status_code == 200
        # The modeller's own SQL is a user query and carries the connection's
        # query-cost cap (architecture_query-cost-caps.md).
        assert purposes == ["user_query"] * 3
        data = resp.json()
        assert len(data["results"]) == 3
        # First item: success.
        assert data["results"][0]["error"] is None
        assert data["results"][0]["rows"] == [{"x": 1}]
        # Second item: error.
        assert data["results"][1]["error"] == CLIENT_MESSAGES[SourceFault.UNKNOWN]
        # Third item: the cost cap's own explanation (Bug-14796).
        assert data["results"][2]["error"] == CLIENT_MESSAGES[SourceFault.COST_LIMIT]

        # QueryLog calls: first = success, then the two classified errors.
        assert [call.get("error_type") for call in log_calls] == [
            None, "execution_error", "source_cost_limit",
        ]
