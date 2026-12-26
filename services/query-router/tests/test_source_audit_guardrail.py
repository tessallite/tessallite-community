"""Source audit guard rail + single-execution-gateway tests.

F-014-02 / Bug-7984: routed user-query physical I/O flows through the SINGLE
public shared gateway ``shared.source_executor.execute_routed_query``. The
query-router no longer holds its own connector executor classes or opens driver
connections. These tests verify:

1. The dispatcher tags routed SQL centrally for ALL dialects (F-027-11).
2. The dispatcher delegates to the shared gateway and preserves the
   ``(rows, bytes, columns)`` contract.
3. A placeholder/unconfigured connection is rejected before any connect.
4. Every routed execution produces a ``[SOURCE_AUDIT]`` trace.
5. Producer-derived guard: no connector driver is imported directly by the
   query-router execution package (the single-gateway invariant).
6. ``[SOURCE_AUDIT]`` redaction behaviour (Bug-7174).
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from src.execution.dispatcher import _ROUTED_MARKER, _tag_routed
from shared.security.credential_crypto import encrypt_json


# ---------------------------------------------------------------------------
# F-027-11 — central dispatcher tagging (all dialects)
# ---------------------------------------------------------------------------


def test_dispatcher_tag_injects_routed_comment():
    sql = "SELECT 1 FROM bigquery_table"
    tagged = _tag_routed(sql)
    assert tagged.startswith(_ROUTED_MARKER)
    assert sql in tagged


def test_dispatcher_tag_idempotent():
    once = _tag_routed("SELECT 1")
    assert _tag_routed(once) == once


def test_dispatcher_tag_idempotent_with_leading_whitespace():
    sql = f"   {_ROUTED_MARKER} SELECT 1"
    assert _tag_routed(sql) == sql


# ---------------------------------------------------------------------------
# F-014-02 — the dispatcher delegates to the shared execution gateway,
# preserving the (rows, bytes, columns) contract, and passes tagged SQL.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_on_connection_delegates_to_shared_gateway(monkeypatch):
    import src.execution.dispatcher as disp

    seen: dict[str, object] = {}

    async def _fake_routed(conn, sql, *, tenant_session=None, tenant_slug=None, max_rows=None, max_bytes=None):
        seen["sql"] = sql
        seen["max_rows"] = max_rows
        seen["max_bytes"] = max_bytes
        return ([{"a": 1}], 42, ["a"])

    monkeypatch.setattr(disp, "execute_routed_query", _fake_routed)

    class _Conn:
        connection_type = "bigquery"
        config = {}

    rows, byts, cols = await disp.execute_on_connection("SELECT 1", _Conn(), db=None)
    assert (rows, byts, cols) == ([{"a": 1}], 42, ["a"])
    # SQL reached the gateway carrying the routed marker.
    assert str(seen["sql"]).startswith(_ROUTED_MARKER)
    # The result.max_rows cap is threaded to the gateway (enforced there).
    assert isinstance(seen["max_rows"], int)
    # Bug-10603: so is the in-memory byte cap (result.max_source_bytes).
    assert isinstance(seen["max_bytes"], int) and seen["max_bytes"] > 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_timeout,system_timeout,expected_timeout,model_rows,expected_rows",
    [(5, 340, 5, 4, 4), (None, 340, 340, None, 100), (450, 120, 450, 200, 200)],
)
async def test_model_query_limits_reach_source_and_unset_inherits_system(
    monkeypatch, model_timeout, system_timeout, expected_timeout, model_rows, expected_rows,
):
    """The model's own limits take precedence over the system snapshot."""
    import src.execution.dispatcher as disp
    from shared.config.resolver import clear_cache

    model_id = uuid4()
    project_id = uuid4()
    configured = {"query.statement_timeout_seconds": model_timeout, "result.max_rows": model_rows}

    async def read_setting(statement):
        key = statement.compile().params["key_1"]
        return SimpleNamespace(scalar_one_or_none=lambda: configured[key])

    tenant_db = SimpleNamespace(info={}, execute=read_setting)
    snapshot = disp.system_snapshot_get
    defaults = {"query.statement_timeout_seconds": system_timeout, "result.max_rows": 100}
    monkeypatch.setattr(disp, "system_snapshot_get", lambda key: defaults[key] if key in defaults else snapshot(key))
    assert not hasattr(disp, "SystemSessionLocal")

    calls = []

    async def source_call(conn, sql, **kwargs):
        calls.append(kwargs)
        return ([{"a": 1}], 0, ["a"])

    monkeypatch.setattr(disp, "execute_routed_query", source_call)
    conn = SimpleNamespace(project_id=project_id)
    clear_cache()
    try:
        assert await disp.execute_on_connection(
            "SELECT 1", conn, tenant_db, model_id=model_id,
        ) == ([{"a": 1}], 0, ["a"])
        assert calls[-1]["statement_timeout_seconds"] == expected_timeout
        assert calls[-1]["max_rows"] == expected_rows
        # A later background/no-model call keeps the existing system snapshot.
        await disp.execute_on_connection("SELECT 1", conn, tenant_db)
        assert "statement_timeout_seconds" not in calls[-1]
        assert calls[-1]["max_rows"] == 100
    finally:
        clear_cache()


@pytest.mark.asyncio
async def test_execute_on_connection_translates_too_large(monkeypatch):
    """A shared SourceResultTooLargeError becomes the query-router
    ResultTooLargeError so the HTTP layer's handling is unchanged."""
    import src.execution.dispatcher as disp
    from shared.source_executor import SourceResultTooLargeError
    from src.ir.logical_query import ResultTooLargeError

    async def _boom(conn, sql, *, tenant_session=None, tenant_slug=None, max_rows=None, max_bytes=None):
        raise SourceResultTooLargeError("too big")

    monkeypatch.setattr(disp, "execute_routed_query", _boom)

    class _Conn:
        connection_type = "postgresql"
        config = {}

    with pytest.raises(ResultTooLargeError):
        await disp.execute_on_connection("SELECT 1", _Conn(), db=None)


@pytest.mark.asyncio
async def test_execute_on_connection_rejects_unconfigured_before_connect():
    """A placeholder connection (config.unconfigured=True) must be rejected by
    the shared gateway's guard before any connect attempt."""
    import src.execution.dispatcher as disp
    from shared.source_executor import UnconfiguredConnectionError

    class _Conn:
        connection_type = "postgresql"
        config = {"unconfigured": True}
        display_name = "placeholder"

    with pytest.raises(UnconfiguredConnectionError):
        await disp.execute_on_connection("SELECT 1", _Conn(), db=None)


@pytest.mark.asyncio
async def test_execute_on_connection_emits_source_audit(monkeypatch, caplog):
    """Every routed execution must produce a [SOURCE_AUDIT] trace via the
    shared gateway. Patch the per-connector shared dispatch so no real driver
    is opened, but keep the gateway's guard + audit path live."""
    import shared.source_executor as se_mod

    async def _fake_pg_routed(conn_obj, sql, *, tenant_session=None, max_rows=None, tenant_slug=None, max_bytes=None):
        return ([], 0, [])

    monkeypatch.setattr(se_mod, "_execute_pg_routed", _fake_pg_routed)
    original = se_mod._SOURCE_AUDIT
    se_mod._SOURCE_AUDIT = True
    try:
        import src.execution.dispatcher as disp

        class _Conn:
            connection_type = "postgresql"
            config = {}
            # A configured connection: Bug-10551 refuses one with no stored
            # credentials before dispatch, as it should.
            encrypted_credentials = encrypt_json({"user": "u", "password": "p"})
            id = None
            project_id = None

        with caplog.at_level(logging.INFO):
            await disp.execute_on_connection("SELECT 1", _Conn(), db=None)

        assert any("[SOURCE_AUDIT]" in r.message for r in caplog.records)
    finally:
        se_mod._SOURCE_AUDIT = original


@pytest.mark.asyncio
async def test_routed_source_audit_attributes_tenant(monkeypatch, caplog):
    """Bug-8039/8041: the routed user-query [SOURCE_AUDIT] record must attribute
    the touch to the canonical TENANT derived from the tenant-bound session — a
    project UUID is not enough because it can collide across tenants."""
    import types

    import shared.source_executor as se_mod

    seen = {}

    async def _fake_pg_routed(conn_obj, sql, *, tenant_session=None, max_rows=None, tenant_slug=None, max_bytes=None):
        seen["tenant_slug"] = tenant_slug
        return ([], 0, [])

    monkeypatch.setattr(se_mod, "_execute_pg_routed", _fake_pg_routed)
    original = se_mod._SOURCE_AUDIT
    se_mod._SOURCE_AUDIT = True
    try:
        import src.execution.dispatcher as disp

        class _Conn:
            connection_type = "postgresql"
            config = {}
            # A configured connection: Bug-10551 refuses one with no stored
            # credentials before dispatch, as it should.
            encrypted_credentials = encrypt_json({"user": "u", "password": "p"})
            id = "conn-1"
            project_id = "proj-1"

        # A tenant-bound session carries the slug in session.info['tenant_id'].
        fake_db = types.SimpleNamespace(info={"tenant_id": "acme-demo"})
        with caplog.at_level(logging.INFO):
            await disp.execute_on_connection("SELECT 1", _Conn(), db=fake_db)

        assert seen["tenant_slug"] == "acme-demo", "tenant slug must reach the executor"
        assert any(
            "[SOURCE_AUDIT]" in r.message and "tenant=acme-demo" in r.message
            for r in caplog.records
        ), "routed audit record must carry tenant=<slug>"
    finally:
        se_mod._SOURCE_AUDIT = original


# ---------------------------------------------------------------------------
# F-014-02 producer-derived guard: the single-gateway invariant.
# ---------------------------------------------------------------------------


def test_no_connector_driver_imported_in_query_router_execution():
    """The query-router execution package must NOT import any source-database
    driver directly; all physical I/O goes through the shared gateway. This
    fails if a per-connector executor (opening asyncpg/bigquery/pyhive/etc.) is
    reintroduced outside the sanctioned shared dialect layer."""
    import pathlib

    exec_dir = pathlib.Path(__file__).resolve().parents[1] / "src" / "execution"
    driver_tokens = (
        "import asyncpg",
        "from google.cloud import bigquery",
        "import snowflake.connector",
        "from pyhive import hive",
        "import aioodbc",
    )
    offenders: list[str] = []
    for py in exec_dir.glob("*.py"):
        text = py.read_text(encoding="utf-8")
        for tok in driver_tokens:
            if tok in text:
                offenders.append(f"{py.name}: {tok}")
    assert not offenders, (
        "query-router execution package opened a connector driver directly; "
        "route all physical I/O through shared.source_executor.execute_routed_query "
        f"instead: {offenders}"
    )


# ---------------------------------------------------------------------------
# [SOURCE_AUDIT] logging + redaction (Bug-7174)
# ---------------------------------------------------------------------------


@pytest.fixture()
def _enable_source_audit():
    import shared.source_executor as mod
    original = mod._SOURCE_AUDIT
    mod._SOURCE_AUDIT = True
    yield
    mod._SOURCE_AUDIT = original


@pytest.fixture()
def _disable_source_audit():
    import shared.source_executor as mod
    original = mod._SOURCE_AUDIT
    mod._SOURCE_AUDIT = False
    yield
    mod._SOURCE_AUDIT = original


def test_audit_log_emits_when_enabled(_enable_source_audit, caplog):
    from shared.source_executor import _audit_log

    with caplog.at_level(logging.INFO):
        _audit_log("execute_source_sql", "SELECT 1 FROM test_table")

    assert any("[SOURCE_AUDIT]" in record.message for record in caplog.records)
    assert any("execute_source_sql" in record.message for record in caplog.records)


def test_audit_log_silent_when_disabled(_disable_source_audit, caplog):
    from shared.source_executor import _audit_log

    with caplog.at_level(logging.INFO):
        _audit_log("execute_source_sql", "SELECT 1 FROM test_table")

    assert not any("[SOURCE_AUDIT]" in record.message for record in caplog.records)


def test_audit_log_truncates_long_sql(_enable_source_audit, caplog):
    from shared.source_executor import _audit_log

    long_sql = "SELECT " + "x" * 200 + " FROM test_table"
    with caplog.at_level(logging.INFO):
        _audit_log("execute_source_ddl", long_sql)

    audit_records = [r for r in caplog.records if "[SOURCE_AUDIT]" in r.message]
    assert len(audit_records) == 1
    assert len(audit_records[0].message) < len(long_sql) + 100


def _audit_message(caplog, sql: str, connector: str | None) -> str:
    from shared.source_executor import _audit_log

    with caplog.at_level(logging.INFO):
        _audit_log("execute_source_sql", sql, context={"connector": connector})
    audit_records = [r for r in caplog.records if "[SOURCE_AUDIT]" in r.message]
    assert len(audit_records) == 1
    return audit_records[0].message


def test_audit_log_redacts_string_literals(_enable_source_audit, caplog):
    sql = "SELECT * FROM customers WHERE email='person@example.com' AND name='John Doe'"
    msg = _audit_message(caplog, sql, "postgresql")
    assert "person@example.com" not in msg
    assert "John Doe" not in msg
    assert "'?'" in msg


def test_audit_log_redacts_numeric_literals(_enable_source_audit, caplog):
    sql = "SELECT * FROM accounts WHERE balance > 50000 AND account_id = -3.5e10"
    msg = _audit_message(caplog, sql, "postgresql")
    assert "50000" not in msg
    assert "3.5" not in msg and "e10" not in msg


@pytest.mark.parametrize(
    "connector,sql,secret",
    [
        # A trailing backslash is not an escape in PostgreSQL: the next literal
        # still starts at its own quote.
        ("postgresql", "SELECT 1 FROM t WHERE p = 'C:\\' AND email = 'secret@corp.com'", "secret@corp.com"),
        # Double quotes delimit a string value in BigQuery, not an identifier.
        ("bigquery", 'SELECT 1 FROM ds.t WHERE email = "secret@corp.com"', "secret@corp.com"),
        ("snowflake", "SELECT 1 FROM t WHERE note = 'it\\'s secret@corp.com'", "secret@corp.com"),
        ("postgresql", "SELECT 1 FROM t WHERE x = E'secret\\'s' AND y = $tag$secret@corp.com$tag$", "secret"),
        ("postgresql", "SELECT 1 FROM t WHERE x = 1 -- secret@corp.com\nAND y = 2", "secret@corp.com"),
        ("postgresql", "SELECT 1 FROM t /* secret@corp.com */ WHERE x = 1", "secret@corp.com"),
    ],
)
def test_audit_log_never_carries_a_customer_value(
    _enable_source_audit, caplog, connector, sql, secret,
):
    """Bug-14248: literals are found by the source's own SQL tokenizer, so
    dialect quoting rules and comments cannot leak a value into the log."""
    msg = _audit_message(caplog, sql, connector)
    assert secret not in msg
    assert "FROM" in msg


@pytest.mark.parametrize(
    "connector,sql",
    [
        (None, "SELECT 1 FROM t WHERE email = 'secret@corp.com'"),
        ("redshift", "SELECT 1 FROM t WHERE p = 'C:\\' AND email = 'secret@corp.com'"),
    ],
)
def test_audit_log_withholds_a_statement_it_cannot_read(
    _enable_source_audit, caplog, connector, sql,
):
    """Bug-14248: an unknown dialect or a statement the tokenizer cannot read
    is withheld from the log rather than guessed at."""
    msg = _audit_message(caplog, sql, connector)
    assert "secret@corp.com" not in msg
    assert "<statement withheld>" in msg


def test_audit_log_keeps_the_statement_shape(_enable_source_audit, caplog):
    msg = _audit_message(caplog, "SELECT COUNT(*) FROM orders WHERE id IN (1, 2)", "postgresql")
    assert "sql=SELECT COUNT(*) FROM orders WHERE id IN (?, ?)" in msg
