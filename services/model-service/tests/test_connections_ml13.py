"""ML13 (unit 014) business-outcome tests for the connections layer.

Covers the behaviour changes made in batch ML13:

- F-014-09: large unnamed high-cardinality dimensions are classified
  ``dim_detail`` instead of being mislabelled ``fact`` on row count alone.
- F-014-10: ``ConnectionUpdate.connection_type`` is validated; a connector
  type change replaces credentials rather than merging stale keys.
- F-014-17: an explicit clear sentinel removes a stored credential field, while
  a blank value still means "keep stored value".
- F-014-14: the profile request body is a typed model rejecting malformed
  entries with a validation error rather than a bare KeyError.

Pure-function / schema tests: no FastAPI app, no DB.
"""
from __future__ import annotations

import pytest

from src.api.connections import (
    CREDENTIAL_CLEAR_SENTINEL,
    CREDENTIAL_EMPTY_SENTINEL,
    _classify_table,
    _merge_credentials,
)


@pytest.mark.parametrize(
    "stored_driver, credential_patch, config, expected_driver, expected_tls",
    [
        ("ODBC Driver 17 for SQL Server", {"driver": "__CLEAR__"},
         {"driver": "ODBC Driver 18 for SQL Server"}, "ODBC Driver 18 for SQL Server", "yes"),
        ("ODBC Driver 17 for SQL Server", {"driver": "__CLEAR__"},
         {}, "ODBC Driver 18 for SQL Server", "yes"),
        ("FreeTDS", {}, {"driver": "ODBC Driver 18 for SQL Server"}, "FreeTDS", None),
    ],
)
def test_sqlserver_edit_preserves_password_and_resolves_driver(
    stored_driver, credential_patch, config, expected_driver, expected_tls,
):
    """Bug-18300, Bug-14593, Bug-18301: clearing the override restores bundled driver and TLS defaults."""
    from shared.source_executor import _build_sqlserver_dsn

    stored = {"driver": stored_driver, "password": "retained"}
    patch = {"host": "db", "port": 1433, "database": "sales", "username": "reader", **credential_patch}
    merged = _merge_credentials(stored, patch)
    assert merged["password"] == "retained"
    if credential_patch:
        assert "driver" not in merged
    dsn = _build_sqlserver_dsn(merged, {**config, "trust_server_certificate": True})
    assert f"DRIVER={{{expected_driver}}}" in dsn
    assert "TrustServerCertificate=yes" in dsn
    if expected_tls is None:
        assert "Encrypt=" not in dsn
    else:
        assert f"Encrypt={expected_tls}" in dsn


def _col(name, dtype, distinct=None):
    return {
        "column_name": name,
        "data_type": dtype,
        "is_nullable": True,
        "approx_distinct": distinct,
    }


# ---------------------------------------------------------------------------
# F-014-09: dim_detail reachable for a large, high-cardinality, unnamed dim
# ---------------------------------------------------------------------------

def test_large_unnamed_text_dimension_is_dim_detail_not_fact():
    """The review's trace T4: a 50k-row `customers` table, all-text columns,
    name/email/street near-unique. Previously scored +1.8 -> fact. It must now
    be recognised as dim_detail because the positive score was driven only by
    row count, with no composition fact evidence."""
    columns = [
        dict(_col("customer_id", "bigint", 50_000), is_primary_key=True),  # key (excluded from card avg)
        _col("name", "varchar", 48_000),
        _col("email", "varchar", 48_000),
        _col("street", "varchar", 48_000),
        _col("city", "varchar", 900),
        _col("segment", "varchar", 5),
    ]
    assert _classify_table("customers", columns, 50_000) == "dim_detail"


def test_fact_shaped_table_stays_fact_even_when_large():
    """A fact-shaped table (numeric measures, high-cardinality numerics) must
    remain fact — the dim_detail re-check only fires when composition is <= 0.
    Bug-10643: the table name plays no part."""
    columns = [
        _col("order_id", "bigint", 50_000),
        _col("customer_id", "bigint", 5_000),
        _col("order_date", "timestamp", 365),
        _col("amount", "numeric", 45_000),
        _col("status", "varchar", 5),
    ]
    assert _classify_table("orders", columns, 50_000) == "fact"


def test_numeric_heavy_large_table_stays_fact():
    """Composition evidence (numeric ratio, dates) keeps a genuine fact table
    classified as fact even without a name hint."""
    columns = [
        _col("metric_a", "numeric", 9_000),
        _col("metric_b", "numeric", 9_000),
        _col("metric_c", "numeric", 9_000),
        _col("event_ts", "timestamp", 8_000),
        _col("created_ts", "timestamp", 8_000),
    ]
    assert _classify_table("telemetry_stream", columns, 200_000) == "fact"


def test_low_cardinality_large_dimension_is_dim_aggregate():
    """Large but low-cardinality (most values repeat) -> dim_aggregate, not
    dim_detail (the avg cardinality ratio stays low)."""
    columns = [
        _col("region", "varchar", 8),
        _col("country", "varchar", 50),
        _col("segment", "varchar", 5),
    ]
    assert _classify_table("geo_lookup", columns, 20_000) == "dim_aggregate"


# ---------------------------------------------------------------------------
# F-014-17 / F-014-10: credential merge semantics
# ---------------------------------------------------------------------------

def test_blank_value_keeps_stored_credential():
    existing = {"host": "db", "password": "secret"}
    merged = _merge_credentials(existing, {"password": ""})
    assert merged["password"] == "secret"
    assert merged["host"] == "db"


def test_none_value_keeps_stored_credential():
    existing = {"host": "db", "password": "secret"}
    merged = _merge_credentials(existing, {"password": None})
    assert merged["password"] == "secret"


def test_new_value_overwrites_stored_credential():
    existing = {"host": "db", "password": "old"}
    merged = _merge_credentials(existing, {"password": "new"})
    assert merged["password"] == "new"


def test_clear_sentinel_removes_stored_credential():
    """F-014-17: there was previously no way to wipe a stored secret."""
    existing = {"host": "db", "password": "secret"}
    merged = _merge_credentials(existing, {"password": CREDENTIAL_CLEAR_SENTINEL})
    assert "password" not in merged
    assert merged["host"] == "db"


def test_clear_sentinel_on_absent_key_is_noop():
    merged = _merge_credentials({"host": "db"}, {"password": CREDENTIAL_CLEAR_SENTINEL})
    assert merged == {"host": "db"}


# ---------------------------------------------------------------------------
# Bug-7162: an explicitly EMPTY credential coordinate must be storable
# ---------------------------------------------------------------------------

def test_empty_sentinel_sets_stored_credential_to_empty_string():
    """Bug-7162: ``""`` means "keep stored", so blanking a non-secret
    coordinate (e.g. dropping an explicit Snowflake role so the account default
    applies) was unreachable. The sentinel makes it explicit."""
    existing = {"host": "db", "role": "ANALYST"}
    merged = _merge_credentials(existing, {"role": CREDENTIAL_EMPTY_SENTINEL})
    assert merged["role"] == ""
    assert merged["host"] == "db"


def test_empty_sentinel_differs_from_clear_sentinel():
    """Bug-7162: "present but empty" and "absent" are distinct states; the two
    sentinels must not collapse into each other."""
    existing = {"schema": "public"}
    emptied = _merge_credentials(existing, {"schema": CREDENTIAL_EMPTY_SENTINEL})
    cleared = _merge_credentials(existing, {"schema": CREDENTIAL_CLEAR_SENTINEL})
    assert emptied == {"schema": ""}
    assert cleared == {}


def test_empty_sentinel_on_absent_key_adds_empty_value():
    merged = _merge_credentials({"host": "db"}, {"schema": CREDENTIAL_EMPTY_SENTINEL})
    assert merged == {"host": "db", "schema": ""}


def test_blank_string_still_means_keep_stored_value():
    """Bug-7162 must not change the default: an omitted/blank field in the edit
    dialog still means "unchanged", so users need not retype the password."""
    merged = _merge_credentials({"password": "secret"}, {"password": ""})
    assert merged["password"] == "secret"


# ---------------------------------------------------------------------------
# F-014-10: ConnectionUpdate validation
# ---------------------------------------------------------------------------

def test_connection_update_rejects_jdbc():
    from shared.schemas.pydantic_models import ConnectionUpdate
    with pytest.raises(ValueError):
        ConnectionUpdate(connection_type="jdbc")


def test_connection_update_rejects_unknown_type():
    from shared.schemas.pydantic_models import ConnectionUpdate
    with pytest.raises(ValueError):
        ConnectionUpdate(connection_type="oracle")


def test_connection_update_accepts_known_type():
    from shared.schemas.pydantic_models import ConnectionUpdate
    assert ConnectionUpdate(connection_type="snowflake").connection_type == "snowflake"


def test_connection_update_allows_none_connection_type():
    """A PATCH that does not touch connection_type must validate."""
    from shared.schemas.pydantic_models import ConnectionUpdate
    body = ConnectionUpdate(display_name="renamed")
    assert body.connection_type is None


# ---------------------------------------------------------------------------
# F-014-14: typed profile request body
# ---------------------------------------------------------------------------

def test_profile_request_rejects_entry_without_table():
    from shared.schemas.pydantic_models import ProfileTablesRequest
    with pytest.raises(ValueError):
        ProfileTablesRequest(tables=[{"schema": "public"}])


def test_profile_request_defaults_schema_to_public():
    from shared.schemas.pydantic_models import ProfileTablesRequest
    req = ProfileTablesRequest(tables=[{"table": "orders"}])
    assert req.tables[0].schema_ == "public"
    assert req.tables[0].table == "orders"


def test_profile_request_accepts_schema_alias():
    from shared.schemas.pydantic_models import ProfileTablesRequest
    req = ProfileTablesRequest(tables=[{"schema": "sales", "table": "orders"}])
    assert req.tables[0].schema_ == "sales"


@pytest.mark.parametrize("config, expected", [
    ({}, 12345),
    ({"bq_max_bytes_billed": None}, None),
    ({"bq_max_bytes_billed": 99}, 99),
])
@pytest.mark.asyncio
async def test_new_bigquery_connection_persists_only_the_creation_seed(monkeypatch, config, expected):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4
    from shared.config.settings import get_settings
    from shared.schemas.domains.tenants_projects import ConnectionCreate
    from src.api import connections

    monkeypatch.setattr(get_settings(), "DEFAULT_CONNECTION_BQ_MAX_BYTES_BILLED", 12345)
    db = SimpleNamespace(
        add=MagicMock(), flush=AsyncMock(), commit=AsyncMock(), refresh=AsyncMock(),
    )
    async def sessions(_tenant):
        yield db
    monkeypatch.setattr(connections, "get_tenant_db", sessions)
    monkeypatch.setattr(connections, "_encrypt", lambda _: b"test-credentials")
    monkeypatch.setattr(connections, "audit_required", AsyncMock())
    monkeypatch.setattr(connections, "_to_response", lambda row: row)
    body = ConnectionCreate(
        display_name="BigQuery", connection_type="bigquery", credentials={}, config=config,
    )
    row = await connections.create_connection(
        uuid4(), body, SimpleNamespace(tenant_id="isolated", email="admin@example.invalid"),
    )
    assert db.add.call_args.args[0] is row
    assert row.config["bq_max_bytes_billed"] == expected
    assert body.config == config
    db.commit.assert_awaited_once()


@pytest.mark.parametrize("connector", ["bigquery", "postgresql"])
@pytest.mark.parametrize("seed", [0, 12345])
def test_connection_cap_seed_does_not_modify_input_or_other_connectors(monkeypatch, connector, seed):
    from shared.config.settings import get_settings
    from shared.config.source_db import seed_new_connection_cost_cap
    monkeypatch.setattr(get_settings(), "DEFAULT_CONNECTION_BQ_MAX_BYTES_BILLED", seed)
    original = {"schema": "source"}
    result = seed_new_connection_cost_cap(connector, original)
    assert original == {"schema": "source"}
    assert result.get("bq_max_bytes_billed") == (seed if seed and connector == "bigquery" else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["viewer", "modeler"])
@pytest.mark.parametrize("method", ["post", "patch"])
async def test_only_admins_can_set_or_change_a_connection_cap(client, monkeypatch, role, method):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4
    from src.auth import rbac
    from src.api import connections
    from .result_fakes import FakeResult

    project_id = uuid4()
    binding = SimpleNamespace(project_id=project_id, model_id=None, role=role)
    db = SimpleNamespace(execute=AsyncMock(return_value=FakeResult([binding])))
    async def sessions(_tenant):
        yield db
    monkeypatch.setattr(rbac, "get_tenant_db", sessions)
    handler_db = MagicMock(side_effect=AssertionError("non-admin reached cap writer"))
    monkeypatch.setattr(connections, "get_tenant_db", handler_db)
    url = f"/api/v1/projects/{project_id}/connections"
    body = {"config": {"bq_max_bytes_billed": 12345}}
    if method == "post":
        body.update(display_name="BigQuery", connection_type="bigquery", credentials={})
    else:
        url += f"/{uuid4()}"
    response = await getattr(client, method)(url, json=body)
    assert response.status_code == 403
    handler_db.assert_not_called()


def test_payments_retry_repeats_governed_drill_after_empty_result(capsys):
    from types import SimpleNamespace
    from scripts import seed_acme_test_demo as payments
    from scripts.demo_seed_api import SeedError

    stored = {}
    calls = []
    projects = []
    drills = []

    def call(method, path, body=None, **kwargs):
        nonlocal stored
        calls.append(method)
        if path.endswith("/connections/c"):
            assert method == "PATCH"
            stored = _merge_credentials(stored, body["credentials"])
            return
        if path.endswith("/projects"):
            return projects
        if path.endswith("/projects/import"):
            assert not projects
            snapshot, = body["bundle"]["models"]
            assert not snapshot["source_statistics"] and not snapshot["aggregate_lifecycle_events"]
            assert snapshot["drill_through_sets"]
            projects.append({"slug": "acme-payments", "id": "p"})
            return {"project_id": "p"}
        if path.endswith("/models"):
            return [{"slug": "payments", "id": "m"}]
        if path.endswith("/sources"):
            return [{"project_connection_id": "c"}]
        if path.endswith("/connections"):
            return [{"id": "c", "display_name": "conn", "connection_type": "postgresql"}]
        if path.endswith("/versions"):
            return {"id": "v"}
        if path.endswith("/measures"):
            return [{"name": "base_amount", "id": "amount"}]
        if path.endswith("/drill-through"):
            drills.append(kwargs["base"] + path)
            return {"rows": [] if len(drills) == 1 else [[1]]}
        assert path.endswith("/deploy")

    api = SimpleNamespace(call=call)
    edge = "https://edge.invalid"
    with pytest.raises(SeedError, match="no rows"):
        payments._import_and_verify(api, "postgresql://seed:previous@source.invalid:5544/demo", edge)
    assert stored["port"] == 5544
    before = stored.copy()
    calls.clear()
    for authority in ("seed:private-input@source.invalid", "seed@source.invalid:5432",
                      "seed:@source.invalid:5432", f"seed:{CREDENTIAL_CLEAR_SENTINEL}@source.invalid:5432",
                      f"seed:{CREDENTIAL_EMPTY_SENTINEL}@source.invalid:5432"):
        with pytest.raises(ValueError) as error:
            payments._import_and_verify(api, f"postgresql://{authority}/demo", edge)
        output = capsys.readouterr()
        assert "private-input" not in output.out + output.err + str(error.value)
        assert not calls and stored == before
    payments._import_and_verify(api, "postgresql://seed:replacement@source.invalid:5432/demo", edge)
    assert (stored["port"], stored["password"]) == (5432, "replacement")
    assert drills == ["https://edge.invalid/query-router/api/v1/measures/amount/drill-through"] * 2
