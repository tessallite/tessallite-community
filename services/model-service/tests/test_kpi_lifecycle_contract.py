"""Bug-8890: _KpiLifecycle external-mutation contract guard.

The ``_KpiLifecycle`` test helper (integration/test_kpi_wizard_types_evaluate)
defers save+deploy until the first evaluation so a test that builds several
KPIs only publishes once. ``mark_dirty()`` lets a test record an external
mutation (e.g. a PATCH) so the next evaluation knows to republish.

Calling ``mark_dirty()`` before any KPI has been declared through the factory
is a test bug: there is nothing meaningful to publish, and the resulting deploy
would re-snapshot an unchanged model for no reason.

This file is a pure unit test for the class contract — no live services needed.
"""
from __future__ import annotations

import uuid

import pytest

# The class under test lives inside the integration module.  Import it
# directly — it has no dependency on the live profile fixtures.
from tests.integration.test_kpi_wizard_types_evaluate import _KpiLifecycle


def test_mark_dirty_without_declaration_is_rejected():
    """mark_dirty before any KPI is created must raise."""
    lc = _KpiLifecycle(
        headers={"Authorization": "Bearer dummy"},
        kpis_url="http://localhost:8001/kpis",
        project_id=uuid.uuid4(),
        model_id=uuid.uuid4(),
    )
    with pytest.raises(RuntimeError, match="mark_dirty.*before any KPI was declared"):
        lc.mark_dirty()


# ---------------------------------------------------------------------------
# Bug-9062: the module-scope JDBC handle must survive an idle server-side close.
# ---------------------------------------------------------------------------

class _FakeCursor:
    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql):
        self._conn.executed.append(sql)
        if self._conn.dead:
            import psycopg2
            raise psycopg2.OperationalError("server closed the connection unexpectedly")

    def fetchone(self):
        return (self._conn.value,)

    def close(self):
        pass


class _FakeConn:
    """psycopg2 after an idle server-side close: ``closed`` still reads 0."""

    def __init__(self, *, dead, value):
        self.dead, self.value, self.closed = dead, value, 0
        self.executed: list[str] = []

    def cursor(self):
        return _FakeCursor(self)

    def close(self):
        self.closed = 1


def test_scalar_reconnects_after_an_idle_server_side_close(monkeypatch):
    from tests.integration import test_kpi_wizard_types_evaluate as mod

    dead = _FakeConn(dead=True, value=None)
    fresh = _FakeConn(dead=False, value=42)
    handles = iter([dead, fresh])
    wrapper = mod._ReconnectingJdbc()
    monkeypatch.setattr(wrapper, "_connect", lambda: next(handles))

    assert mod._scalar(wrapper, "SELECT 1") == 42.0
    assert dead.executed == ["SELECT 1"] and fresh.executed == ["SELECT 1"]
    assert dead.closed == 1, "the dead handle must be discarded"


def test_scalar_does_not_retry_a_query_error(monkeypatch):
    """Only a connection-level failure is retried; a SQL error surfaces once."""
    from tests.integration import test_kpi_wizard_types_evaluate as mod

    class _Boom(_FakeConn):
        def cursor(self):
            conn = self

            class _C(_FakeCursor):
                def execute(self, sql):
                    conn.executed.append(sql)
                    raise ValueError("syntax error at or near FROM")
            return _C(self)

    conn = _Boom(dead=False, value=None)
    wrapper = mod._ReconnectingJdbc()
    monkeypatch.setattr(wrapper, "_connect", lambda: conn)
    with pytest.raises(ValueError, match="syntax error"):
        mod._scalar(wrapper, "SELECT FROM")
    assert conn.executed == ["SELECT FROM"]
