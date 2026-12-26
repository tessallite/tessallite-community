"""F-030-01 / F-105-12 / Bug-10050: query-router serving readiness.

``/health`` and ``/readiness`` require metadata **and** runtime receipt DB.
``/liveness`` stays process-only.
"""
from __future__ import annotations

import os
from unittest.mock import AsyncMock

# Settings() rejects a weak SYSTEM_ADMIN_PASSWORD from a developer .env (Bug-9309).
os.environ["SYSTEM_ADMIN_PASSWORD"] = "Cp11HealthTest1Aa"

from fastapi.testclient import TestClient

from src.main import app


def _client(
    monkeypatch,
    *,
    metadata_ok: bool = True,
    runtime_ok: bool = True,
) -> TestClient:
    async def _meta() -> tuple[bool, str]:
        return (True, "ok") if metadata_ok else (False, "connection refused")

    async def _runtime() -> tuple[bool, str]:
        return (True, "ok") if runtime_ok else (False, "runtime unavailable")

    monkeypatch.setattr("src.main._metadata_db_ready", _meta)
    monkeypatch.setattr("src.main._runtime_db_ready", _runtime)
    monkeypatch.setattr("src.main.refresh_system_snapshot", AsyncMock())
    monkeypatch.setattr("shared.core_restart.recover_owner", AsyncMock())
    monkeypatch.setattr("shared.source_pool.close_all_pools", AsyncMock())
    return TestClient(app)


def test_health_returns_503_when_metadata_db_is_down(monkeypatch) -> None:
    with _client(monkeypatch, metadata_ok=False) as client:
        resp = client.get("/health")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["service"] == "query-router"
    assert "metadata database unreachable" in body["detail"]


def test_health_returns_503_when_runtime_db_is_down(monkeypatch) -> None:
    """Bug-10050: metadata alone is not serving-ready."""
    with _client(monkeypatch, runtime_ok=False) as client:
        resp = client.get("/health")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "degraded"
    assert "runtime database unreachable" in body["detail"]


def test_liveness_stays_200_when_dependencies_are_down(monkeypatch) -> None:
    with _client(monkeypatch, metadata_ok=False, runtime_ok=False) as client:
        resp = client.get("/liveness")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_health_returns_200_when_both_dependencies_are_up(monkeypatch) -> None:
    with _client(monkeypatch) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_readiness_returns_503_when_metadata_db_is_down(monkeypatch) -> None:
    with _client(monkeypatch, metadata_ok=False) as client:
        resp = client.get("/readiness")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["service"] == "query-router"
    assert "metadata database unreachable" in body["detail"]


def test_readiness_returns_503_when_runtime_db_is_down(monkeypatch) -> None:
    with _client(monkeypatch, runtime_ok=False) as client:
        resp = client.get("/readiness")
    assert resp.status_code == 503
    assert "runtime database unreachable" in resp.json()["detail"]


def test_readiness_returns_200_when_both_dependencies_are_up(monkeypatch) -> None:
    with _client(monkeypatch) as client:
        resp = client.get("/readiness")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "service": "query-router"}
