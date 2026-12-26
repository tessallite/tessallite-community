"""Behavioural guard for the gateway's lifespan shutdown.

Owner ruling (Bug-8438): wait X seconds after the stop signal, then force-close,
flushing the source pools first. uvicorn's grace covers HTTP only, so the gateway
gives open JDBC sessions what is left of the same X, counted from the signal,
stops accepting new JDBC connections at the signal, then flushes the pools and
runs the remaining cleanup best effort.

Execution scope: isolated (no DB, no live services). The REAL JDBC listener
(``start_jdbc_server``) with REAL client connections, driven through the REAL
``lifespan``; only the session body is replaced. Each test runs on the standard
loop and on uvloop, the loop uvicorn picks in production (Bug-18670).
"""
from __future__ import annotations

import asyncio
import signal
import time

import pytest

from shared.config.shutdown_budget import CLEANUP_SECONDS


@pytest.fixture(params=["asyncio", "uvloop"])
def event_loop_policy(request):
    if request.param == "uvloop":
        import uvloop

        return uvloop.EventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


def _plain_listener(monkeypatch, gw):
    # These tests are about shutdown, not TLS: an environment that enables
    # XMLA TLS without certificates must not decide them (Bug-13139).
    monkeypatch.setattr(gw.settings, "GATEWAY_XMLA_TLS_ENABLED", False)


def _patch_lifespan(monkeypatch, handler, order):
    import src.main as gw
    import src.jdbc.server as jdbc
    import shared.source_pool as sp
    import src.dax.session_store as store

    async def _close_all_pools():
        order.append("pools")

    async def _flush():
        order.append("flush")

    async def _start_sessions():
        order.append("sessions recovered")

    holder = {}
    real_start = jdbc.start_jdbc_server

    async def _start():
        holder["server"] = await real_start()
        return holder["server"]

    _plain_listener(monkeypatch, gw)
    monkeypatch.setattr(jdbc.settings, "JDBC_PORT", 0, raising=False)
    monkeypatch.setattr(jdbc.settings, "GATEWAY_SSL_ENABLED", False, raising=False)
    monkeypatch.setattr(jdbc.PGWireServer, "handle_client", lambda self, r, w: handler(r, w))
    monkeypatch.setattr(gw, "refresh_system_snapshot", lambda **_: asyncio.sleep(0))
    monkeypatch.setattr(gw, "start_jdbc_server", _start)
    monkeypatch.setattr(sp, "close_all_pools", _close_all_pools)
    monkeypatch.setattr(store, "stop", _flush)
    monkeypatch.setattr(store, "start", _start_sessions)
    return gw, holder


async def _open_session(server, started):
    port = server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"hello")
    await writer.drain()
    await asyncio.wait_for(started.wait(), timeout=5)
    return writer


@pytest.mark.asyncio
async def test_a_jdbc_session_finishing_inside_the_grace_completes_before_the_flush(monkeypatch):
    monkeypatch.setenv("TESSALLITE_SHUTDOWN_GRACE_SECONDS", "5")
    order: list[str] = []
    started = asyncio.Event()

    async def _query(reader, writer):
        started.set()
        await asyncio.sleep(0.5)  # a JDBC query that finishes on its own
        order.append("jdbc session done")
        writer.close()

    gw, holder = _patch_lifespan(monkeypatch, _query, order)
    async with gw.lifespan(gw.app):
        client = await _open_session(holder["server"], started)
        start = time.monotonic()
    elapsed = time.monotonic() - start

    assert order == ["sessions recovered", "jdbc session done", "pools", "flush"], order
    assert elapsed < 2, f"shutdown waited {elapsed:.2f}s for a session that ended at 0.5s"
    client.close()


@pytest.mark.asyncio
async def test_a_stuck_jdbc_session_is_cut_at_the_grace_then_pools_flush_first(monkeypatch):
    monkeypatch.setenv("TESSALLITE_SHUTDOWN_GRACE_SECONDS", "1")
    order: list[str] = []
    started = asyncio.Event()

    async def _stuck(reader, writer):
        started.set()
        await asyncio.sleep(3600)  # a JDBC client mid-query at shutdown

    gw, holder = _patch_lifespan(monkeypatch, _stuck, order)
    async with gw.lifespan(gw.app):
        client = await _open_session(holder["server"], started)
        start = time.monotonic()
    elapsed = time.monotonic() - start

    assert order == ["sessions recovered", "pools", "flush"], order
    assert 0.9 <= elapsed <= 1 + CLEANUP_SECONDS + 0.5, (
        f"shutdown took {elapsed:.2f}s; a stuck JDBC session gets the 1 s grace, "
        f"then pools flush and the cleanup fits {CLEANUP_SECONDS}s")
    client.close()


@pytest.mark.asyncio
async def test_a_refused_session_store_start_stops_the_gateway_before_any_listener(monkeypatch):
    """Guards Bug-18569: a session file that cannot be cleaned stops startup."""
    import src.dax.session_store as store

    order: list[str] = []
    gw, holder = _patch_lifespan(monkeypatch, None, order)

    async def _refuse():
        raise RuntimeError("session file not rewritten")

    monkeypatch.setattr(store, "start", _refuse)
    with pytest.raises(RuntimeError, match="session file not rewritten"):
        async with gw.lifespan(gw.app):
            pass
    assert "server" not in holder, "no JDBC listener opens before the session file is clean"


def test_the_stop_signal_time_is_recorded_and_uvicorn_still_receives_it():
    from src.stop_signal import StopSignal

    received: list[int] = []
    previous = signal.signal(signal.SIGTERM, lambda signum, frame: received.append(signum))
    loop = asyncio.new_event_loop()
    stopped: list[bool] = []
    watcher = StopSignal()
    try:
        watcher.watch(loop, lambda: stopped.append(True))
        assert watcher.seconds_left(10) == 10  # no signal yet: the whole grace
        signal.raise_signal(signal.SIGTERM)
        loop.run_until_complete(asyncio.sleep(0))
        assert received == [signal.SIGTERM], "the handler before ours (uvicorn's) must still run"
        assert stopped == [True], "stop accepting JDBC connections at the signal"
        time.sleep(0.3)
        assert 9.5 <= watcher.seconds_left(10) <= 9.8, "the grace counts from the signal"
    finally:
        watcher.restore()
        signal.signal(signal.SIGTERM, previous)
        loop.close()


def test_gateway_uvicorn_uses_the_shutdown_grace(monkeypatch):
    import src.main as gw

    _plain_listener(monkeypatch, gw)
    monkeypatch.setenv("TESSALLITE_SHUTDOWN_GRACE_SECONDS", "17")
    assert gw.build_uvicorn_kwargs()["timeout_graceful_shutdown"] == 17
