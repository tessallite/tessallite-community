"""Bug-6025: an XMLA <Cancel> also stops the work that follows the primary query.

Before the fix only the primary query-router call was registered for Cancel
and it was unregistered as soon as it finished, so a Cancel during the
subtotal / member re-query phase found nothing and that work ran on. The
late-phase step is simulated here by a slow ``_cube_last_data_update``, which
the Execute path awaits after the primary query has returned.
"""
from __future__ import annotations

import asyncio

import pytest

from src.dax import xmla_server
from test_bug_5888_xmla_cancel import (
    _CANCEL_XML,
    _STATEMENT_XML,
    _execute_method,
    _patch_common,
)


async def _fast_execute_query(*_args, **_kwargs):
    return {"columns": ["Revenue"], "rows": [{"Revenue": 100}]}


@pytest.mark.asyncio
async def test_cancel_during_calculated_set_membership_stops_before_detail_query(monkeypatch):
    """Bug-11973: the first saved-set query is part of the cancellable Execute."""
    started = asyncio.Event()
    cancelled = []
    queries = []

    async def membership_query(*_args, **kwargs):
        queries.append(kwargs["sql"])
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    _patch_common(monkeypatch, membership_query)

    async def named_sets(*_args, **_kwargs):
        return [{"name": "TopCustomers", "list_type": "dynamic_top_n",
                 "bind_dimension": "Customer", "expression": "{}",
                 "builder_definition": {"type": "topN", "saved_query":
                     'SELECT "Customer", "Revenue" FROM "m" GROUP BY "Customer" ORDER BY "Revenue" DESC LIMIT 1'}}]

    monkeypatch.setattr(xmla_server, "get_model_named_sets", named_sets)
    statement = _STATEMENT_XML.replace(
        "ON COLUMNS FROM [m]", "ON COLUMNS, [TopCustomers] ON ROWS FROM [m]",
    )
    session_id = "sid-membership-cancel"
    task = asyncio.create_task(xmla_server._handle_execute(
        _execute_method(statement), "demo", "token", session_id,
    ))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        response = await xmla_server._handle_execute(
            _execute_method(_CANCEL_XML), "demo", "token", session_id,
        )
        assert "xml-analysis:empty" in response.body.decode()
        answer = await asyncio.wait_for(task, timeout=2)
        assert "<soap11env:Fault" in answer.body.decode()
        assert "cancelled" in answer.body.decode().lower()
        assert cancelled == [True]
        assert len(queries) == 1 and "Customer" in queries[0]
        assert session_id not in xmla_server._xmla_inflight_tasks
        assert not xmla_server._xmla_client_cancelled
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_nested_execute_preserves_outer_session_cancellation_ownership(monkeypatch):
    """An internal evaluation never replaces or releases the outer task."""
    started = asyncio.Event()

    async def slow_query(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    _patch_common(monkeypatch, slow_query)
    owner = asyncio.create_task(asyncio.Event().wait())
    session_id = "sid-nested-owner"
    xmla_server._xmla_inflight_tasks[session_id] = owner
    nested = asyncio.create_task(xmla_server._handle_execute(
        _execute_method(_STATEMENT_XML), "demo", "token", session_id, nested=True,
    ))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert xmla_server._xmla_inflight_tasks[session_id] is owner
        nested.cancel()
        with pytest.raises(asyncio.CancelledError):
            await nested
        assert xmla_server._xmla_inflight_tasks[session_id] is owner
    finally:
        nested.cancel()
        owner.cancel()
        await asyncio.gather(nested, owner, return_exceptions=True)
        xmla_server._xmla_inflight_tasks.pop(session_id, None)


def _patch_slow_late_phase(monkeypatch, started: asyncio.Event, cancelled: list[bool]):
    async def slow_late_phase(*_args, **_kwargs):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return ""

    monkeypatch.setattr(xmla_server, "_cube_last_data_update", slow_late_phase)


@pytest.mark.asyncio
async def test_cancel_during_post_primary_phase_stops_the_work(monkeypatch):
    started = asyncio.Event()
    cancelled: list[bool] = []
    _patch_common(monkeypatch, _fast_execute_query)
    _patch_slow_late_phase(monkeypatch, started, cancelled)

    session_id = "sid-6025"
    execute_task = asyncio.ensure_future(
        xmla_server._handle_execute(
            _execute_method(_STATEMENT_XML), "demo", "token", session_id,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2)

    cancel_response = await xmla_server._handle_execute(
        _execute_method(_CANCEL_XML), "demo", "token", session_id,
    )
    assert "xml-analysis:empty" in cancel_response.body.decode("utf-8")

    execute_response = await asyncio.wait_for(execute_task, timeout=2)
    body = execute_response.body.decode("utf-8")
    assert "<soap11env:Fault" in body
    assert "cancelled" in body.lower()
    assert cancelled == [True]
    assert session_id not in xmla_server._xmla_inflight_tasks
    assert not xmla_server._xmla_client_cancelled


@pytest.mark.asyncio
async def test_non_client_cancellation_still_propagates(monkeypatch):
    """A cancellation that is not a client <Cancel> (disconnect, shutdown) is
    not turned into a fault response."""
    started = asyncio.Event()
    cancelled: list[bool] = []
    _patch_common(monkeypatch, _fast_execute_query)
    _patch_slow_late_phase(monkeypatch, started, cancelled)

    execute_task = asyncio.ensure_future(
        xmla_server._handle_execute(
            _execute_method(_STATEMENT_XML), "demo", "token", "sid-6025-b",
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    execute_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await execute_task
    assert "sid-6025-b" not in xmla_server._xmla_inflight_tasks
