"""Raw BigQuery introspection uses the shared row/byte admission policy.

The fake result is a generator that records yielded rows, proving rejection
happens while iterating rather than after constructing a complete Python list.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from unittest.mock import AsyncMock, MagicMock

from shared import source_executor as se


class _Rows:
    schema = [SimpleNamespace(name="value")]

    def __init__(self, values):
        self.values = values
        self.yielded = 0

    def __iter__(self):
        for value in self.values:
            self.yielded += 1
            yield {"value": value}


async def _run_bq(monkeypatch, result, *, max_rows, max_bytes):
    monkeypatch.setattr(se, "_get_source_timeout", lambda: 30)
    job = SimpleNamespace(result=lambda **_bounds: result)
    client = SimpleNamespace(close=lambda: None)
    async def submit(*_args, **_kwargs):
        return client, job
    async def wait(*_args, **_kwargs):
        return None
    async def cleanup(awaitable, *_args, **_kwargs):
        if hasattr(awaitable, "__await__"):
            return await awaitable
        return None
    monkeypatch.setattr(se, "_bq_submit_owned", submit)
    monkeypatch.setattr(se, "_bq_wait_or_cancel", wait)
    monkeypatch.setattr(se, "_finish_source_cleanup", cleanup)
    conn = SimpleNamespace()
    return await se._execute_bq(
        conn, "SELECT value", max_rows=max_rows, max_bytes=max_bytes,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("values,limit", [(["a", "b"], 3), (["a", "b"], 2)])
async def test_bq_raw_result_below_or_at_row_limit_is_returned(monkeypatch, values, limit):
    result = _Rows(values)
    rows, columns = await _run_bq(
        monkeypatch, result, max_rows=limit, max_bytes=10_000,
    )
    assert len(rows) == len(values)
    assert columns == ["value"]
    assert result.yielded == len(values)


@pytest.mark.asyncio
async def test_bq_raw_result_above_row_limit_is_rejected_during_iteration(monkeypatch):
    result = _Rows(["a", "b", "c", "must-not-be-read"])
    with pytest.raises(se.SourceResultTooLargeError, match="exceeds 2 rows"):
        await _run_bq(monkeypatch, result, max_rows=2, max_bytes=10_000)
    assert result.yielded == 3  # one probe row proves overflow; no fourth read


@pytest.mark.asyncio
@pytest.mark.parametrize("payload,over", [("x" * 40, False), ("x" * 41, False), ("x" * 42, True)])
async def test_bq_raw_result_byte_limit_is_applied_while_iterating(monkeypatch, payload, over):
    result = _Rows([payload])
    if over:
        with pytest.raises(se.SourceResultTooLargeError, match="bytes in memory"):
            await _run_bq(monkeypatch, result, max_rows=10, max_bytes=57)
        assert result.yielded == 1
    else:
        rows, _ = await _run_bq(
            monkeypatch, result, max_rows=10, max_bytes=57,
        )
        assert len(rows) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
async def test_single_and_batch_raw_bq_introspection_pass_shared_limits(monkeypatch, batch):
    from src.api import introspect as api

    conn = SimpleNamespace(connection_type="bigquery")
    db = MagicMock()
    user = SimpleNamespace(tenant_id="tenant", email="modeller@example.test", account_id=None)
    async def db_gen(_tenant):
        yield db
    monkeypatch.setattr(api, "enforce_model_scope", lambda *_args: None)
    monkeypatch.setattr(api, "get_tenant_db", db_gen)
    monkeypatch.setattr(api, "load_authorized_model", AsyncMock(return_value=SimpleNamespace(project_id="p")))
    monkeypatch.setattr(api, "_resolve_model_connection", AsyncMock(return_value=(conn, None)))
    monkeypatch.setattr(api, "system_snapshot_get", lambda key: {
        "result.max_rows": 7, "result.max_source_bytes": 700,
    }[key])
    execute = AsyncMock(return_value=([{"value": 1}], ["value"]))
    monkeypatch.setattr(api, "execute_source_sql", execute)
    monkeypatch.setattr(api, "_log_introspect", AsyncMock())
    model_id = "00000000-0000-0000-0000-000000000001"
    if batch:
        body = api.IntrospectBatchRequest(model_id=model_id, queries=[
            api.IntrospectBatchItem(key="one", raw_sql="SELECT 1"),
        ])
        await api.introspect_batch(body=body, current_user=user)
    else:
        body = api.IntrospectRequest(model_id=model_id, raw_sql="SELECT 1")
        await api.introspect_query(body=body, current_user=user)
    assert execute.await_args.kwargs["max_rows"] == 7
    assert execute.await_args.kwargs["max_bytes"] == 700


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("limit_kind", ["rows", "bytes"])
async def test_introspection_overflow_is_a_size_error(monkeypatch, batch, limit_kind):
    """Bug-12234/F003: real BQ bounded reads keep their endpoint classification."""
    from fastapi import HTTPException
    from src.api import introspect as api

    conn = SimpleNamespace(connection_type="bigquery")
    user = SimpleNamespace(tenant_id="tenant", email="modeller@example.test", account_id=None)
    db = MagicMock()
    async def db_gen(_tenant):
        yield db
    monkeypatch.setattr(api, "enforce_model_scope", lambda *_args: None)
    monkeypatch.setattr(api, "get_tenant_db", db_gen)
    monkeypatch.setattr(api, "load_authorized_model", AsyncMock(return_value=SimpleNamespace(project_id="p")))
    monkeypatch.setattr(api, "_resolve_model_connection", AsyncMock(return_value=(conn, None)))
    limits = {"result.max_rows": 2, "result.max_source_bytes": 57 if limit_kind == "bytes" else 10_000}
    monkeypatch.setattr(api, "system_snapshot_get", limits.__getitem__)
    result = _Rows(["x" * 42, "unread"] if limit_kind == "bytes" else ["a", "b", "c", "unread"])
    async def execute(_conn, sql, **kwargs):
        if sql == "SELECT 1":
            return ([{"value": 1}], ["value"])
        return await _run_bq(monkeypatch, result, max_rows=kwargs["max_rows"], max_bytes=kwargs["max_bytes"])
    monkeypatch.setattr(api, "execute_source_sql", execute)
    logged = AsyncMock()
    monkeypatch.setattr(api, "_log_introspect", logged)
    model_id = "00000000-0000-0000-0000-000000000001"
    if batch:
        response = await api.introspect_batch(api.IntrospectBatchRequest(
            model_id=model_id, queries=[
                api.IntrospectBatchItem(key="large", raw_sql="SELECT value"),
                api.IntrospectBatchItem(key="ok", raw_sql="SELECT 1"),
            ],
        ), current_user=user)
        assert response.results[0].error is not None
        assert response.results[0].rows == []
        assert response.results[1].error is None
        assert response.results[1].rows == [{"value": 1}]
        assert logged.await_args_list[1].kwargs["error_type"] is None
    else:
        with pytest.raises(HTTPException) as caught:
            await api.introspect_query(api.IntrospectRequest(model_id=model_id, raw_sql="SELECT value"), current_user=user)
        assert caught.value.status_code == 413
    failure = logged.await_args_list[0]
    assert failure.kwargs["error_type"] == "result_too_large"
    assert failure.args[-1] == 0
    assert "exceeds" in failure.kwargs["error_detail"]
    assert result.yielded == (1 if limit_kind == "bytes" else 3)
