"""Bug-7043: JDBC catalogue metadata must not be STALE after CLS reconfiguration.

Lane 15.2 deliberately replaces the gateway CLS closure with the router's
star-bind verdict. The fixture below supplies that verdict; these tests still
exercise the JDBC catalogue refresh and invalidation boundary.

After a persona's column-level security restrictions change, an already-open
JDBC connection must reflect the updated restrictions in its catalogue (the
in-memory SQLite database that answers information_schema / pg_catalog queries).

This test verifies that:
  1. A catalogue built with CLS restrictions omits the restricted columns.
  2. When CLS restrictions change (column becomes restricted mid-connection),
     the catalogue refresh mechanism picks up the change and the restricted
     column disappears from the catalogue.
  3. Conversely, when a restriction is lifted, the column reappears.
  4. The default TTL of 0 causes a refresh on every catalogue query (fail-closed).
  5. A non-zero TTL delays the refresh until the TTL expires.
"""
import sys
import struct
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src import router_client
from src.jdbc.catalogue import CatalogueDB


MODEL_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
PROJECT_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

# Source columns (pre-CLS)
SOURCE_COLUMN_ID_REGION = "sc-region"
SOURCE_COLUMN_ID_PRODUCT = "sc-product"
SOURCE_COLUMN_ID_SECRET = "sc-secret"

DIMENSIONS = [
    {
        "id": "d1", "name": "Region", "data_type": "text",
        "source_column_id": SOURCE_COLUMN_ID_REGION,
    },
    {
        "id": "d2", "name": "Product", "data_type": "text",
        "source_column_id": SOURCE_COLUMN_ID_PRODUCT,
    },
    {
        "id": "d3", "name": "SecretDim", "data_type": "text",
        "source_column_id": SOURCE_COLUMN_ID_SECRET,
    },
]

MEASURES = [
    {"id": "m1", "name": "Revenue", "default_agg": "sum", "source_column_id": "sc-rev"},
]


def _make_persona(*, restricted_column_ids=None):
    """Build a persona dict with optional CLS-restricted source column IDs."""
    return {
        "id": "p1",
        "slug": "eu_analyst",
        "includes_hidden_columns": False,
        "included_measure_ids": [],
        "included_dimension_ids": [],
        "restricted_column_ids": restricted_column_ids or [],
        "catalogue_policy_revision": "restricted" if restricted_column_ids else "open",
    }


def _patch_clients(monkeypatch, *, persona, policy_visible=True, revision_available=True):
    """Monkeypatch HTTP client calls for fetch_model_metadata."""
    model = {
        "id": MODEL_ID,
        "project_id": PROJECT_ID,
        "project_slug": "public",
        "slug": "sales",
        "deployed_version_id": None,
    }

    async def _list_models(tenant_slug, jwt_token):
        return [model]

    async def _measures(mid, tenant_slug, jwt_token, project_id=""):
        return MEASURES

    async def _dimensions(mid, tenant_slug, jwt_token, project_id=""):
        return DIMENSIONS

    async def _personas(mid, tenant_slug, jwt_token, project_id="", *, require_available=False, **kwargs):
        visible = persona if policy_visible else {**persona, "restricted_column_ids": None}
        return [visible if revision_available else {**visible, "catalogue_policy_revision": None}]

    async def _snapshot(mid, tenant_slug, jwt_token, project_id=""):
        return {"columns": [], "tables": []}

    async def _kpis(mid, tenant_slug, jwt_token, project_id="", **kwargs):
        return []

    async def _field_surface(mid, jwt_token, *, persona_id=None, **kwargs):
        blocked = set(persona["restricted_column_ids"]) if persona_id else set()
        dimensions = [d for d in DIMENSIONS if d["source_column_id"] not in blocked]
        return {
            "measures": {m["id"] for m in MEASURES},
            "dimensions": {d["id"] for d in dimensions},
            "hierarchies": set(),
            "jdbc_fields": {"dimensions": dimensions, "measures": MEASURES},
        }

    # Bug-10225: the CLS validator also re-reads the deployed version through
    # the project model list (Bug-10158). Unstubbed, that call went to the
    # network, the version read as unknown, and the validator fell through.
    async def _project_models(project_id, tenant_slug, jwt_token):
        return [{
            **model, "deployed_version_id": "v1", "deploy_epoch": 1,
            "security_epoch": int(bool(persona["restricted_column_ids"])),
        }]

    async def _details(*_args, **_kwargs):
        return []

    monkeypatch.setattr(router_client, "list_all_models_for_tenant", _list_models)
    monkeypatch.setattr(router_client, "list_models_for_project", _project_models)
    monkeypatch.setattr(router_client, "get_deployed_named_queries", _details)
    monkeypatch.setattr(router_client, "get_model_measures", _measures)
    monkeypatch.setattr(router_client, "get_model_dimensions", _dimensions)
    monkeypatch.setattr(router_client, "get_model_personas", _personas)
    monkeypatch.setattr(router_client, "get_model_snapshot", _snapshot)
    monkeypatch.setattr(router_client, "get_model_kpis", _kpis)
    monkeypatch.setattr(router_client, "get_model_field_surface", _field_surface)


def _catalogue_column_names(table_columns: dict, relation: str) -> set[str]:
    """Extract column names from a table_columns dict for a given relation."""
    return {col["name"] for col in table_columns.get(relation, [])}


def _catalogue_column_names_from_db(
    cat: CatalogueDB, relation: str = "sales_eu_analyst",
) -> set[str]:
    """Query the CatalogueDB for column names in a specific relation."""
    result = cat.execute(
        "SELECT column_name FROM information_schema.columns "
        f"WHERE table_name = '{relation}'"
    )
    if result is None:
        return set()
    _cols, rows = result
    return {row[0] for row in rows if row[0] is not None}


# ---------------------------------------------------------------------------
# Test 1: CLS restriction hides column from catalogue
# ---------------------------------------------------------------------------
async def test_cls_restriction_hides_column_from_catalogue(monkeypatch):
    """When a persona has restricted_column_ids, those columns must not
    appear in the catalogue metadata (neither in fetch_model_metadata's
    column dict nor in the CatalogueDB's information_schema).
    """
    persona = _make_persona(restricted_column_ids=[SOURCE_COLUMN_ID_SECRET])
    _patch_clients(monkeypatch, persona=persona)

    result = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    table_columns = result[1]

    # The persona relation is "sales_eu_analyst"
    persona_cols = _catalogue_column_names(table_columns, "sales_eu_analyst")
    assert "Region" in persona_cols, "unrestricted column missing"
    assert "Product" in persona_cols, "unrestricted column missing"
    assert "SecretDim" not in persona_cols, (
        "CLS-restricted column still visible in persona catalogue"
    )

    # Build a CatalogueDB and verify the restricted column is absent from SQL queries
    cat = CatalogueDB(
        model_names=list(table_columns.keys()),
        table_columns=table_columns,
        tenant_slug="acme",
    )
    try:
        sql_cols = _catalogue_column_names_from_db(cat)
        assert "SecretDim" not in sql_cols, (
            "CLS-restricted column visible in CatalogueDB SQL query"
        )
    finally:
        cat.close()


# ---------------------------------------------------------------------------
# Test 2: CLS tightening mid-connection causes catalogue refresh (TTL=0)
# ---------------------------------------------------------------------------
async def test_cls_tighten_refreshes_catalogue_ttl_zero(monkeypatch):
    """Bug-7043 core test: after CLS restricts a column mid-connection,
    the next catalogue query (with TTL=0) must NOT list that column.

    Simulates the _refresh_catalogue_if_stale flow by calling
    fetch_model_metadata twice with different persona configurations,
    building CatalogueDB instances, and checking the column sets.
    """
    # Phase 1: initial connection, no CLS restriction on SecretDim
    persona_unrestricted = _make_persona(restricted_column_ids=[])
    _patch_clients(monkeypatch, persona=persona_unrestricted)

    result1 = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    table_columns1 = result1[1]

    persona_cols1 = _catalogue_column_names(table_columns1, "sales_eu_analyst")
    assert "SecretDim" in persona_cols1, (
        "SecretDim should be visible before CLS restriction"
    )

    cat1 = CatalogueDB(
        model_names=list(table_columns1.keys()),
        table_columns=table_columns1,
        tenant_slug="acme",
    )
    try:
        sql_cols1 = _catalogue_column_names_from_db(cat1)
        assert "SecretDim" in sql_cols1, (
            "SecretDim should be in CatalogueDB before CLS restriction"
        )
    finally:
        cat1.close()

    # Phase 2: CLS tightened — SecretDim now restricted
    persona_restricted = _make_persona(
        restricted_column_ids=[SOURCE_COLUMN_ID_SECRET],
    )
    _patch_clients(monkeypatch, persona=persona_restricted)

    result2 = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    table_columns2 = result2[1]

    persona_cols2 = _catalogue_column_names(table_columns2, "sales_eu_analyst")
    assert "SecretDim" not in persona_cols2, (
        "Bug-7043: CLS-restricted column still visible after tightening"
    )

    # Rebuild the catalogue as _refresh_catalogue_if_stale would
    cat2 = CatalogueDB(
        model_names=list(table_columns2.keys()),
        table_columns=table_columns2,
        tenant_slug="acme",
    )
    try:
        sql_cols2 = _catalogue_column_names_from_db(cat2)
        assert "SecretDim" not in sql_cols2, (
            "Bug-7043: CLS-restricted column still in CatalogueDB after rebuild"
        )
    finally:
        cat2.close()


# ---------------------------------------------------------------------------
# Test 3: CLS loosening mid-connection restores column
# ---------------------------------------------------------------------------
async def test_cls_loosen_restores_column(monkeypatch):
    """When a CLS restriction is removed, the column must reappear in the
    catalogue after a refresh.
    """
    # Phase 1: SecretDim restricted
    persona_restricted = _make_persona(
        restricted_column_ids=[SOURCE_COLUMN_ID_SECRET],
    )
    _patch_clients(monkeypatch, persona=persona_restricted)

    result1 = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    persona_cols1 = _catalogue_column_names(result1[1], "sales_eu_analyst")
    assert "SecretDim" not in persona_cols1

    # Phase 2: restriction lifted
    persona_unrestricted = _make_persona(restricted_column_ids=[])
    _patch_clients(monkeypatch, persona=persona_unrestricted)

    result2 = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    persona_cols2 = _catalogue_column_names(result2[1], "sales_eu_analyst")
    assert "SecretDim" in persona_cols2, (
        "Column should reappear after CLS restriction is lifted"
    )


# ---------------------------------------------------------------------------
# Test 4: CatalogueDB change detection (column set comparison)
# ---------------------------------------------------------------------------
async def test_catalogue_change_detection(monkeypatch):
    """The refresh logic compares model_names and table_columns to decide
    whether a rebuild is needed. Verify that different CLS configurations
    produce different table_columns dicts.
    """
    # Unrestricted
    persona_unrestricted = _make_persona(restricted_column_ids=[])
    _patch_clients(monkeypatch, persona=persona_unrestricted)
    result_unr = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    cols_unr = result_unr[1]

    # Restricted
    persona_restricted = _make_persona(
        restricted_column_ids=[SOURCE_COLUMN_ID_SECRET],
    )
    _patch_clients(monkeypatch, persona=persona_restricted)
    result_res = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    cols_res = result_res[1]

    # The column dicts must differ so the refresh logic detects the change
    assert cols_unr != cols_res, (
        "table_columns should differ when CLS restrictions change"
    )

    # Specifically, the persona relation column count should differ
    eu_unr = cols_unr.get("sales_eu_analyst", [])
    eu_res = cols_res.get("sales_eu_analyst", [])
    assert len(eu_unr) > len(eu_res), (
        "Restricted persona should have fewer columns"
    )


# ---------------------------------------------------------------------------
# Test 5: _refresh_catalogue_if_stale integration test (handler-level)
# ---------------------------------------------------------------------------
async def test_handler_refresh_catalogue_if_stale(monkeypatch):
    """Integration test: exercise _refresh_catalogue_if_stale on a
    JDBCClientHandler with monkeypatched model metadata that changes
    between calls, verifying the catalogue is rebuilt.
    """
    # Import the handler; we need the class and its dependencies
    from src.jdbc import server as jdbc_server

    # TTL = 0 (re-validate every time). Bug-10130: the TTL now resolves through
    # _catalogue_cls_ttl (system setting -> env -> default 60), so patching
    # system_snapshot_get alone no longer controls it.
    monkeypatch.setattr("src.jdbc.server._catalogue_cls_ttl", lambda: 0)

    handler = jdbc_server.PGWireServer()
    handler._tenant_slug = "acme"
    handler._model_id = MODEL_ID
    handler._jwt_token = "fake-jwt"

    # Phase 1: set up with unrestricted persona
    persona_unrestricted = _make_persona(restricted_column_ids=[])
    _patch_clients(monkeypatch, persona=persona_unrestricted)
    result1 = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    handler._model_names = result1[0]
    handler._table_columns = result1[1]
    handler._table_model_id = result1[2]
    handler._table_descriptions = result1[3]
    handler._table_trust_meta = result1[4]
    handler._table_persona_id = result1[5]
    handler._table_include_hidden = result1[6]
    handler._table_query_name = result1[7]
    handler._table_foreign_keys = result1[8]
    handler._table_row_estimates = result1[9]
    handler._looker_relations = result1[10]
    handler._table_project_slug = result1[11]

    handler._catalogue = CatalogueDB(
        model_names=handler._model_names,
        table_columns=handler._table_columns,
        tenant_slug="acme",
    )
    handler._catalogue_built_at = time.monotonic()

    # Verify SecretDim is visible
    cols_before = _catalogue_column_names_from_db(handler._catalogue)
    assert "SecretDim" in cols_before

    # Phase 2: CLS tightened — SecretDim now restricted
    persona_restricted = _make_persona(
        restricted_column_ids=[SOURCE_COLUMN_ID_SECRET],
    )
    _patch_clients(monkeypatch, persona=persona_restricted)

    # With TTL=0, _refresh_catalogue_if_stale should re-fetch and rebuild
    await handler._refresh_catalogue_if_stale()

    # Verify SecretDim is now hidden
    cols_after = _catalogue_column_names_from_db(handler._catalogue)
    assert "SecretDim" not in cols_after, (
        "Bug-7043: CLS-restricted column still visible in catalogue "
        "after _refresh_catalogue_if_stale with TTL=0"
    )
    # Other columns still present
    assert "Region" in cols_after
    assert "Product" in cols_after
    assert "Revenue" in cols_after

    handler._catalogue.close()


# ---------------------------------------------------------------------------
# Test 6: TTL > 0 prevents refresh within window
# ---------------------------------------------------------------------------
async def test_live_policy_edit_refreshes_inside_the_catalogue_ttl(monkeypatch):
    """An already open connection drops a newly restricted field immediately."""
    from src.jdbc import server as jdbc_server

    # TTL = 3600 (1 hour)
    monkeypatch.setattr("src.jdbc.server._catalogue_cls_ttl", lambda: 3600)

    handler = jdbc_server.PGWireServer()
    handler._tenant_slug = "acme"
    handler._model_id = MODEL_ID
    handler._jwt_token = "fake-jwt"

    persona_unrestricted = _make_persona(restricted_column_ids=[])
    _patch_clients(monkeypatch, persona=persona_unrestricted)
    result1 = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    handler._model_names = result1[0]
    handler._table_columns = result1[1]
    handler._table_model_id = result1[2]
    handler._table_descriptions = result1[3]
    handler._table_trust_meta = result1[4]
    handler._table_persona_id = result1[5]
    handler._table_include_hidden = result1[6]
    handler._table_query_name = result1[7]
    handler._table_foreign_keys = result1[8]
    handler._table_row_estimates = result1[9]
    handler._looker_relations = result1[10]
    handler._table_project_slug = result1[11]

    handler._catalogue = CatalogueDB(
        model_names=handler._model_names,
        table_columns=handler._table_columns,
        tenant_slug="acme",
    )
    handler._catalogue_built_at = time.monotonic()

    handler._cls_project_id = PROJECT_ID
    revision, _, _ = await router_client.current_metadata_revision(MODEL_ID, PROJECT_ID, "acme", "jwt")
    assert revision is not None
    handler._catalogue_metadata_revision = revision

    # Tighten CLS while cached metadata is still within TTL.
    persona_restricted = _make_persona(
        restricted_column_ids=[SOURCE_COLUMN_ID_SECRET],
    )
    _patch_clients(monkeypatch, persona=persona_restricted)

    await handler._refresh_catalogue_if_stale()

    cols = _catalogue_column_names_from_db(handler._catalogue)
    assert "SecretDim" not in cols
    assert "Region" in cols

    handler._catalogue.close()


async def test_cancel_request_stops_a_pending_revision_check(monkeypatch):
    """A CancelRequest stops a catalogue statement while live policy is being read."""
    import asyncio

    from src.jdbc import server as jdbc_server

    handler = await _handler_with_baseline(
        monkeypatch, _make_persona(restricted_column_ids=[]),
    )
    monkeypatch.setattr(jdbc_server, "_catalogue_cls_ttl", lambda: 60)
    live_revision = router_client.current_metadata_revision
    reading, release = asyncio.Event(), asyncio.Event()

    async def paused_revision(*args, **kwargs):
        reading.set()
        await release.wait()
        return await live_revision(*args, **kwargs)

    refreshed, executed = [], []

    async def counted_fetch(*args, **kwargs):
        refreshed.append(1)
        return await router_client.fetch_model_metadata(*args, **kwargs)

    catalogue_execute = handler._catalogue.execute

    def counted_execute(*args, **kwargs):
        executed.append(1)
        return catalogue_execute(*args, **kwargs)

    monkeypatch.setattr(router_client, "current_metadata_revision", paused_revision)
    monkeypatch.setattr(jdbc_server, "fetch_model_metadata", counted_fetch)
    monkeypatch.setattr(handler._catalogue, "execute", counted_execute)
    key = (handler._pid, handler._cancel_secret)
    try:
        running = asyncio.create_task(handler._execute_for_extended(_CATALOGUE_SQL))
        await asyncio.wait_for(reading.wait(), 5)
        handler._cancel_request({"pid": handler._pid, "secret": handler._cancel_secret})
        _cols, _rows, err = await asyncio.wait_for(running, 5)

        assert err is not None and err[1] == "57014"
        assert refreshed == [] and executed == []
        assert key not in jdbc_server._inflight_tasks

        release.set()
        _cols, rows, err = await handler._execute_for_extended(_CATALOGUE_SQL)
        assert err is None and rows
        assert executed == [1]
    finally:
        release.set()
        handler._catalogue.close()


# ---------------------------------------------------------------------------
# Test 7: TTL expiry triggers refresh
# ---------------------------------------------------------------------------
async def test_handler_ttl_expiry_triggers_refresh(monkeypatch):
    """When the TTL expires, the catalogue should refresh."""
    from src.jdbc import server as jdbc_server

    # Bug-10130: the TTL resolves through _catalogue_cls_ttl now.
    monkeypatch.setattr("src.jdbc.server._catalogue_cls_ttl", lambda: 1)

    handler = jdbc_server.PGWireServer()
    handler._tenant_slug = "acme"
    handler._model_id = MODEL_ID
    handler._jwt_token = "fake-jwt"

    persona_unrestricted = _make_persona(restricted_column_ids=[])
    _patch_clients(monkeypatch, persona=persona_unrestricted)
    result1 = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    handler._model_names = result1[0]
    handler._table_columns = result1[1]
    handler._table_model_id = result1[2]
    handler._table_descriptions = result1[3]
    handler._table_trust_meta = result1[4]
    handler._table_persona_id = result1[5]
    handler._table_include_hidden = result1[6]
    handler._table_query_name = result1[7]
    handler._table_foreign_keys = result1[8]
    handler._table_row_estimates = result1[9]
    handler._looker_relations = result1[10]
    handler._table_project_slug = result1[11]

    handler._catalogue = CatalogueDB(
        model_names=handler._model_names,
        table_columns=handler._table_columns,
        tenant_slug="acme",
    )
    # Set catalogue_built_at to 2 seconds ago (past TTL of 1s)
    handler._catalogue_built_at = time.monotonic() - 2.0

    # Now tighten CLS
    persona_restricted = _make_persona(
        restricted_column_ids=[SOURCE_COLUMN_ID_SECRET],
    )
    _patch_clients(monkeypatch, persona=persona_restricted)

    # TTL expired, so refresh should happen
    await handler._refresh_catalogue_if_stale()

    cols = _catalogue_column_names_from_db(handler._catalogue)
    assert "SecretDim" not in cols, (
        "TTL expired — CLS-restricted column should be hidden after refresh"
    )
    assert "Region" in cols
    assert "Product" in cols

    handler._catalogue.close()


# ---------------------------------------------------------------------------
# Test 8: fetch failure is fail-closed (keeps prior restrictions)
# ---------------------------------------------------------------------------
async def test_refresh_failure_is_fail_closed(monkeypatch):
    """When fetch_model_metadata fails during refresh, the existing
    catalogue (with whatever CLS was last applied) should be retained.
    The stale catalogue is already CLS-filtered from its last build,
    so keeping it is fail-closed.
    """
    from src.jdbc import server as jdbc_server

    monkeypatch.setattr("src.jdbc.server._catalogue_cls_ttl", lambda: 0)

    handler = jdbc_server.PGWireServer()
    handler._tenant_slug = "acme"
    handler._model_id = MODEL_ID
    handler._jwt_token = "fake-jwt"

    # Build with SecretDim restricted
    persona_restricted = _make_persona(
        restricted_column_ids=[SOURCE_COLUMN_ID_SECRET],
    )
    _patch_clients(monkeypatch, persona=persona_restricted)
    result1 = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    handler._model_names = result1[0]
    handler._table_columns = result1[1]
    handler._table_model_id = result1[2]
    handler._table_descriptions = result1[3]
    handler._table_trust_meta = result1[4]
    handler._table_persona_id = result1[5]
    handler._table_include_hidden = result1[6]
    handler._table_query_name = result1[7]
    handler._table_foreign_keys = result1[8]
    handler._table_row_estimates = result1[9]
    handler._looker_relations = result1[10]
    handler._table_project_slug = result1[11]

    handler._catalogue = CatalogueDB(
        model_names=handler._model_names,
        table_columns=handler._table_columns,
        tenant_slug="acme",
    )
    handler._catalogue_built_at = time.monotonic()

    # Now make fetch_model_metadata raise an error
    async def _failing_fetch(*args, **kwargs):
        raise ConnectionError("model-service down")

    monkeypatch.setattr(
        "src.jdbc.server.fetch_model_metadata", _failing_fetch,
    )

    # The refresh should fail gracefully, keeping the existing catalogue
    await handler._refresh_catalogue_if_stale()

    # SecretDim should STILL be hidden (the previous CLS-filtered catalogue is kept)
    cols = _catalogue_column_names_from_db(handler._catalogue)
    assert "SecretDim" not in cols, (
        "Fetch failure should keep prior CLS restrictions (fail-closed)"
    )
    assert "Region" in cols

    handler._catalogue.close()


# ---------------------------------------------------------------------------
# Test 9: persona-drop guard rejects partial snapshots (fail-closed)
# ---------------------------------------------------------------------------
async def test_persona_drop_guard_rejects_partial_snapshot(monkeypatch):
    """A failed persona listing cannot replace the prior scoped catalogue."""
    from src.jdbc import server as jdbc_server

    monkeypatch.setattr("src.jdbc.server._catalogue_cls_ttl", lambda: 0)

    handler = jdbc_server.PGWireServer()
    handler._tenant_slug = "acme"
    handler._model_id = MODEL_ID
    handler._jwt_token = "fake-jwt"

    # Phase 1: build with a persona that restricts SecretDim
    persona_restricted = _make_persona(
        restricted_column_ids=[SOURCE_COLUMN_ID_SECRET],
    )
    _patch_clients(monkeypatch, persona=persona_restricted)
    result1 = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    handler._model_names = result1[0]
    handler._table_columns = result1[1]
    handler._table_model_id = result1[2]
    handler._table_descriptions = result1[3]
    handler._table_trust_meta = result1[4]
    handler._table_persona_id = result1[5]
    handler._table_include_hidden = result1[6]
    handler._table_query_name = result1[7]
    handler._table_foreign_keys = result1[8]
    handler._table_row_estimates = result1[9]
    handler._looker_relations = result1[10]
    handler._table_project_slug = result1[11]

    handler._catalogue = CatalogueDB(
        model_names=handler._model_names,
        table_columns=handler._table_columns,
        tenant_slug="acme",
    )
    handler._catalogue_built_at = time.monotonic()

    # Verify the persona relation exists with SecretDim hidden
    assert "sales_eu_analyst" in handler._model_names
    persona_cols = _catalogue_column_names(handler._table_columns, "sales_eu_analyst")
    assert "SecretDim" not in persona_cols

    model = {
        "id": MODEL_ID,
        "project_id": PROJECT_ID,
        "project_slug": "public",
        "slug": "sales",
        "deployed_version_id": None,
    }

    async def _list_models(tenant_slug, jwt_token):
        return [model]

    async def _measures(mid, tenant_slug, jwt_token, project_id=""):
        return MEASURES

    async def _dimensions(mid, tenant_slug, jwt_token, project_id=""):
        return DIMENSIONS

    async def _no_personas(mid, tenant_slug, jwt_token, project_id="", *, require_available=False):
        raise RuntimeError("Persona catalogue unavailable")

    async def _snapshot(mid, tenant_slug, jwt_token, project_id=""):
        return {"columns": [], "tables": []}

    async def _kpis(mid, tenant_slug, jwt_token, project_id="", **kwargs):
        return []

    monkeypatch.setattr(router_client, "list_all_models_for_tenant", _list_models)
    monkeypatch.setattr(router_client, "get_model_measures", _measures)
    monkeypatch.setattr(router_client, "get_model_dimensions", _dimensions)
    monkeypatch.setattr(router_client, "get_model_personas", _no_personas)
    monkeypatch.setattr(router_client, "get_model_snapshot", _snapshot)
    monkeypatch.setattr(router_client, "get_model_kpis", _kpis)

    # The refresh should detect the persona drop and keep the prior catalogue
    await handler._refresh_catalogue_if_stale()

    # The catalogue should still be the old one with SecretDim hidden
    cols = _catalogue_column_names_from_db(handler._catalogue)
    assert "SecretDim" not in cols, (
        "Persona-drop guard should have rejected the partial snapshot; "
        "SecretDim is now visible in the catalogue (fail-open)"
    )
    assert "Region" in cols

    handler._catalogue.close()


# ---------------------------------------------------------------------------
# SOL-LAT-001: classify before refreshing, so an ordinary model query does not
# reload the whole tenant catalogue on the hot path. These tests are also the
# mutation proof of the fix: pre-fix BOTH seams called _refresh_catalogue_if_stale
# unconditionally, so the "refresh NOT awaited for a model query" assertions
# below fail against pre-fix code for the right reason.
# ---------------------------------------------------------------------------


async def _handler_with_catalogue(monkeypatch):
    """Build a PGWireServer with a real, unrestricted CatalogueDB (SOL-LAT-001)."""
    from src.jdbc import server as jdbc_server

    monkeypatch.setattr("src.jdbc.server._catalogue_cls_ttl", lambda: 0)
    handler = jdbc_server.PGWireServer()
    handler._tenant_slug = "acme"
    handler._model_id = MODEL_ID
    handler._jwt_token = "fake-jwt"

    _patch_clients(monkeypatch, persona=_make_persona(restricted_column_ids=[]))
    meta = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    (
        handler._model_names, handler._table_columns, handler._table_model_id,
        handler._table_descriptions, handler._table_trust_meta,
        handler._table_persona_id, handler._table_include_hidden,
        handler._table_query_name, handler._table_foreign_keys,
        handler._table_row_estimates, handler._looker_relations,
        handler._table_project_slug,
    ) = meta
    handler._catalogue = CatalogueDB(
        model_names=handler._model_names,
        table_columns=handler._table_columns,
        tenant_slug="acme",
    )
    handler._catalogue_built_at = time.monotonic()
    return handler


_MODEL_SQL = "SELECT * FROM sales_eu_analyst"
_CATALOGUE_SQL = "SELECT table_name FROM information_schema.tables"


async def test_references_catalogue_classifies_model_vs_catalogue(monkeypatch):
    """The public classifier must send model queries away from the catalogue
    (so they do not trigger a refresh) while keeping real catalogue queries,
    FROM-less metadata probes, and unparseable metadata SQL on the catalogue
    path. Preserves F-001-03 (a catalogue token inside a model-query literal
    must not hijack routing)."""
    handler = await _handler_with_catalogue(monkeypatch)
    cat = handler._catalogue
    try:
        # Ordinary model queries → NOT a catalogue query → no refresh.
        assert cat.references_catalogue(_MODEL_SQL) is False
        assert cat.references_catalogue(
            "SELECT region, sum(revenue) FROM sales_eu_analyst GROUP BY region"
        ) is False
        # F-001-03: a catalogue token living in a STRING LITERAL of a model
        # query must not be misrouted to the catalogue.
        assert cat.references_catalogue(
            "SELECT * FROM sales_eu_analyst WHERE region = 'pg_class'"
        ) is False

        # Real catalogue queries → catalogue path.
        assert cat.references_catalogue(_CATALOGUE_SQL) is True
        assert cat.references_catalogue("SELECT * FROM pg_catalog.pg_class") is True
        # FROM-less metadata probe (regex matched, no table refs) → catalogue.
        assert cat.references_catalogue("SELECT version()") is True

        # Conservative parse-fail: a catalogue-token statement sqlglot cannot
        # parse must stay on the security-safe catalogue path, not be forwarded.
        with patch("src.jdbc.catalogue.sqlglot.parse", side_effect=ValueError("boom")):
            assert cat.references_catalogue(
                "SELECT table_name FROM information_schema.tables WHERE ((("
            ) is True
    finally:
        cat.close()


async def test_simple_query_seam_refreshes_only_for_catalogue_sql(monkeypatch):
    """_handle_query (simple protocol) must refresh the catalogue ONLY for a
    real catalogue query, and forward an ordinary model query without a
    tenant-metadata reload. Pre-fix this seam refreshed unconditionally."""
    handler = await _handler_with_catalogue(monkeypatch)
    writer = MagicMock()  # Bug-8188: synchronous write, async drain
    writer.drain = AsyncMock()
    try:
        with (
            patch.object(handler, "_refresh_catalogue_if_stale", new=AsyncMock()) as refresh,
            patch.object(handler, "_handle_user_query", new=AsyncMock()) as forward,
        ):
            # Model query: no refresh, forwarded to the router.
            await handler._handle_query(_MODEL_SQL, writer)
            refresh.assert_not_awaited()
            forward.assert_awaited_once()

            # Catalogue query: refresh runs, not forwarded (catalogue serves it).
            refresh.reset_mock()
            forward.reset_mock()
            await handler._handle_query(_CATALOGUE_SQL, writer)
            refresh.assert_awaited_once()
            forward.assert_not_awaited()
    finally:
        handler._catalogue.close()


async def test_extended_query_seam_refreshes_only_for_catalogue_sql(monkeypatch):
    """_execute_for_extended (extended protocol) must refresh the catalogue
    ONLY for a real catalogue query. Both seams duplicate the boundary, so both
    are covered. Pre-fix this seam refreshed unconditionally."""
    handler = await _handler_with_catalogue(monkeypatch)
    try:
        with (
            patch.object(handler, "_refresh_catalogue_if_stale", new=AsyncMock()) as refresh,
            # The model-query branch (execute returns None) falls through to
            # session revalidation + router dispatch, both of which make HTTP
            # calls. Short-circuit them: the refresh gate runs first, which is
            # all this test asserts. Resolving to no model returns a clean
            # 42703 before any router dispatch.
            patch.object(handler, "_revalidate_session", new=AsyncMock()),
            patch.object(
                handler, "_resolve_model_id_and_variant",
                new=lambda *_a, **_kw: (None, False, None),
            ),
        ):
            await handler._execute_for_extended(_MODEL_SQL)
            refresh.assert_not_awaited()

            # Catalogue query: execute serves it from SQLite and returns before
            # any dispatch, so no network short-circuit is needed here.
            refresh.reset_mock()
            await handler._execute_for_extended(_CATALOGUE_SQL)
            refresh.assert_awaited_once()
    finally:
        handler._catalogue.close()


# ---------------------------------------------------------------------------
# Bug-10130 — catalogue CLS TTL resolution
#
# The TTL used to default to 0, which meant every statement re-ran the full
# metadata fan-out (8 model-service calls, ~1.8s each). DBeaver's connection
# test issues dozens of metadata statements, so a connection test took minutes.
# The default is now 60s and is overridable per deployment.
#
# What the TTL bounds is METADATA ONLY: query-router enforcement stays live, so
# a restricted column's data is refused throughout the window. The tests above
# still pin the security behaviour itself at TTL 0 and TTL 1.
# ---------------------------------------------------------------------------


def test_catalogue_cls_ttl_defaults_to_60(monkeypatch):
    """An unconfigured deployment gets 60s, not the old per-statement 0."""
    from src.jdbc import server as jdbc_server

    assert jdbc_server._DEFAULT_CATALOGUE_CLS_TTL == 60
    monkeypatch.setattr(
        jdbc_server.settings, "GATEWAY_CATALOGUE_CLS_TTL", 60, raising=False
    )
    assert jdbc_server._catalogue_cls_ttl() == 60


def test_catalogue_cls_ttl_is_overridable(monkeypatch):
    """GATEWAY_CATALOGUE_CLS_TTL overrides the default, including back to 0.

    0 restores per-statement revalidation for a deployment that will not accept
    even a metadata-only staleness window.
    """
    from src.jdbc import server as jdbc_server

    monkeypatch.setattr(
        jdbc_server.settings, "GATEWAY_CATALOGUE_CLS_TTL", 5, raising=False
    )
    assert jdbc_server._catalogue_cls_ttl() == 5

    monkeypatch.setattr(
        jdbc_server.settings, "GATEWAY_CATALOGUE_CLS_TTL", 0, raising=False
    )
    assert jdbc_server._catalogue_cls_ttl() == 0


# ---------------------------------------------------------------------------
# Bug-10130 — the cheap CLS validator
#
# The refresh used to run a full metadata fan-out (8 model-service calls,
# ~1.8s) on every catalogue request at TTL 0. It now first reads the personas
# alone and fingerprints their visibility-relevant state; an unchanged
# fingerprint means there is nothing for the refresh to change.
#
# These tests pin BOTH halves of that claim. The skip is worthless if it can
# also skip a real CLS tightening, so the second test is the important one.
# ---------------------------------------------------------------------------


async def _handler_with_baseline(monkeypatch, persona, *, policy_visible=True):
    """A handler with an established catalogue and any available fingerprint."""
    from src.jdbc import server as jdbc_server

    monkeypatch.setattr("src.jdbc.server._catalogue_cls_ttl", lambda: 0)
    handler = jdbc_server.PGWireServer()
    handler._tenant_slug = "acme"
    handler._model_id = MODEL_ID
    handler._jwt_token = "fake-jwt"
    handler._cls_project_id = PROJECT_ID

    _patch_clients(monkeypatch, persona=persona, policy_visible=policy_visible)
    result = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    (
        handler._model_names, handler._table_columns, handler._table_model_id,
        handler._table_descriptions, handler._table_trust_meta,
        handler._table_persona_id, handler._table_include_hidden,
        handler._table_query_name, handler._table_foreign_keys,
        handler._table_row_estimates, handler._looker_relations,
        handler._table_project_slug,
    ) = result

    handler._catalogue = CatalogueDB(
        model_names=handler._model_names,
        table_columns=handler._table_columns,
        tenant_slug="acme",
    )
    handler._catalogue_built_at = time.monotonic()
    # One real refresh establishes the fingerprint baseline. Before this the
    # fingerprint is None, which deliberately forces the full path.
    await handler._refresh_catalogue_if_stale()
    assert handler._catalogue_cls_fingerprint is not None
    return handler


@pytest.mark.parametrize("refresh_fails", [False, True], ids=["tightened", "unavailable"])
async def test_parse_rechecks_parameter_fields_when_catalogue_expires(monkeypatch, refresh_fails):
    """A new Parse needs successful revalidation before using expired model types."""
    from src.jdbc import protocol, server as jdbc_server

    monkeypatch.setitem(DIMENSIONS[2], "data_type", "integer")
    handler = await _handler_with_baseline(
        monkeypatch, _make_persona(restricted_column_ids=[]),
    )
    monkeypatch.setattr(jdbc_server, "_catalogue_cls_ttl", lambda: 60)
    sql = "SELECT Region FROM sales_eu_analyst WHERE SecretDim = $1"
    parse = ("P", b"\x00" + sql.encode() + b"\x00" + struct.pack("!H", 0))
    frames = [parse, ("D", b"S\x00"), ("S", b"")] * 3 + [("X", b"")]
    index = 0

    async def unavailable(*_args, **_kwargs):
        raise RuntimeError("metadata refresh interrupted")

    async def read_message(_reader):
        nonlocal index
        if index == 3:
            handler._catalogue_built_at -= 60
            _patch_clients(
                monkeypatch,
                persona=_make_persona(restricted_column_ids=[SOURCE_COLUMN_ID_SECRET]),
            )
            if refresh_fails:
                monkeypatch.setattr(jdbc_server, "fetch_model_metadata", unavailable)
        frame = frames[index]
        index += 1
        return frame

    class Writer:
        payload = b""

        def write(self, data):
            self.payload += data

        async def drain(self):
            pass

    monkeypatch.setattr(protocol, "read_message", read_message)
    writer = Writer()
    try:
        await handler._query_loop(None, writer)
        param_types = []
        pos = 0
        while pos < len(writer.payload):
            kind = chr(writer.payload[pos])
            length = struct.unpack_from("!I", writer.payload, pos + 1)[0]
            body = writer.payload[pos + 5:pos + 1 + length]
            if kind == "t":
                param_types.append(struct.unpack_from("!I", body, 2)[0])
            assert kind != "E", body
            pos += length + 1
        assert param_types == [protocol.OID_INT4, protocol.OID_TEXT, protocol.OID_TEXT]
        if not refresh_fails:
            assert "SecretDim" not in _catalogue_column_names(
                handler._table_columns, "sales_eu_analyst",
            )
    finally:
        handler._catalogue.close()


@pytest.mark.parametrize("policy_visible", [True, False], ids=["modeller", "viewer"])
async def test_cls_validator_skips_the_fan_out_when_personas_are_unchanged(
    monkeypatch, policy_visible,
):
    """Unchanged personas must not trigger the metadata fan-out."""
    persona = _make_persona(restricted_column_ids=[])
    handler = await _handler_with_baseline(monkeypatch, persona, policy_visible=policy_visible)
    try:
        calls = []

        async def _counting_fetch(*a, **kw):
            calls.append(1)
            raise AssertionError("fan-out must be skipped when CLS is unchanged")

        monkeypatch.setattr(
            "src.jdbc.server.fetch_model_metadata", _counting_fetch
        )

        await handler._refresh_catalogue_if_stale()
        await handler._refresh_catalogue_if_stale()

        assert calls == [], "validator did not short-circuit the fan-out"
        # The catalogue is untouched and still correct.
        assert "SecretDim" in _catalogue_column_names_from_db(handler._catalogue)
    finally:
        handler._catalogue.close()


async def test_open_connection_rebuilds_named_query_types_for_new_generation(
    monkeypatch,
):
    handler = await _handler_with_baseline(
        monkeypatch, _make_persona(restricted_column_ids=[]),
    )
    from src.router_client import build_named_query_relation_columns

    def columns(physical_type):
        return build_named_query_relation_columns({
            "output_columns": [{"name": "amount", "type": "number"}],
            "artifact_column_types": {"amount": physical_type},
        })

    handler._model_names.append("@figures")
    handler._table_columns["@figures"] = columns("float8")
    handler._table_model_id["@figures"] = MODEL_ID
    handler._table_persona_id["@figures"] = None
    handler._catalogue.close()
    handler._catalogue = handler._new_catalogue(True)
    handler._catalogue_metadata_revision = (MODEL_ID, "v1", "run-1")

    async def revision(*_args):
        return (MODEL_ID, "v1", "run-2"), None, None

    async def refreshed(*_args, **_kwargs):
        return (
            list(handler._model_names),
            {**handler._table_columns, "@figures": columns("NUMERIC(24,6)")},
            dict(handler._table_model_id), dict(handler._table_descriptions),
            dict(handler._table_trust_meta), dict(handler._table_persona_id),
            dict(handler._table_include_hidden), dict(handler._table_query_name),
            dict(handler._table_foreign_keys), dict(handler._table_row_estimates),
            set(handler._looker_relations), dict(handler._table_project_slug),
        )

    monkeypatch.setattr(router_client, "current_metadata_revision", revision)
    monkeypatch.setattr("src.jdbc.server.fetch_model_metadata", refreshed)
    try:
        sql = (
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name = '@figures' AND column_name = 'amount'"
        )
        assert handler._catalogue.execute(sql)[1] == [["double precision"]]
        await handler._refresh_catalogue_if_stale()
        assert handler._catalogue.execute(sql)[1] == [["numeric"]]
        assert handler._catalogue_metadata_revision == (MODEL_ID, "v1", "run-2")
    finally:
        handler._catalogue.close()


@pytest.mark.parametrize("policy_visible", [True, False])
async def test_cls_validator_still_catches_a_tightened_persona(monkeypatch, policy_visible):
    """A real CLS tightening must still be applied on the next request.

    This is the security assertion: the validator may only skip work when
    nothing changed, never when a column just became restricted.
    """
    persona_open = _make_persona(restricted_column_ids=[])
    handler = await _handler_with_baseline(monkeypatch, persona_open, policy_visible=policy_visible)
    try:
        assert "SecretDim" in _catalogue_column_names_from_db(handler._catalogue)

        # CLS tightened mid-connection.
        persona_restricted = _make_persona(
            restricted_column_ids=[SOURCE_COLUMN_ID_SECRET],
        )
        _patch_clients(monkeypatch, persona=persona_restricted, policy_visible=policy_visible)

        await handler._refresh_catalogue_if_stale()

        cols = _catalogue_column_names_from_db(handler._catalogue)
        assert "SecretDim" not in cols, (
            "Bug-10130: the CLS validator skipped a REAL restriction change"
        )
        assert "Region" in cols, "unrestricted columns must survive the refresh"
    finally:
        handler._catalogue.close()


@pytest.mark.parametrize("validator_fails", [True, False], ids=["request-failed", "revision-missing"])
async def test_cls_validator_failure_falls_through_to_the_full_refresh(
    monkeypatch, validator_fails,
):
    """A validator that cannot be computed must not be read as "unchanged"."""
    persona_open = _make_persona(restricted_column_ids=[])
    handler = await _handler_with_baseline(monkeypatch, persona_open)
    try:
        async def _boom(*a, **kw):
            raise RuntimeError("model-service unreachable")

        if validator_fails:
            monkeypatch.setattr(
                "src.jdbc.server.PGWireServer._persona_cls_fingerprint", _boom
            )
        # CLS tightened while the validator is broken.
        _patch_clients(
            monkeypatch,
            persona=_make_persona(
                restricted_column_ids=[SOURCE_COLUMN_ID_SECRET]
            ),
            policy_visible=False,
            revision_available=False,
        )

        await handler._refresh_catalogue_if_stale()

        assert "SecretDim" not in _catalogue_column_names_from_db(
            handler._catalogue
        ), "a failed validator must fall through to the full refresh"
    finally:
        handler._catalogue.close()


# ---------------------------------------------------------------------------
# Bug-8187: a failing CLS refresh must not keep serving the field list forever
# ---------------------------------------------------------------------------
async def _failing_refresh_handler(monkeypatch):
    handler = await _handler_with_baseline(
        monkeypatch, _make_persona(restricted_column_ids=[]),
    )
    handler._lazy_catalogue = True
    handler._metadata_pending = False
    handler._deferred_columns = {}

    async def _down(*a, **kw):
        raise ConnectionError("model-service down")

    monkeypatch.setattr("src.jdbc.server.PGWireServer._persona_cls_fingerprint", _down)
    monkeypatch.setattr("src.jdbc.server.fetch_model_metadata", _down)
    # The live revision read is the check that lets a warm catalogue be reused.
    monkeypatch.setattr(router_client, "current_metadata_revision", _down)
    return handler


_CATALOGUE_SQL = "SELECT relname FROM pg_catalog.pg_class"


async def test_failed_refresh_past_the_ttl_refuses_catalogue_reads(monkeypatch):
    from src.jdbc import server as jdbc_server

    live_revision = router_client.current_metadata_revision
    handler = await _failing_refresh_handler(monkeypatch)
    try:
        with pytest.raises(jdbc_server._MetadataIncomplete) as exc:
            await handler._ensure_metadata(_CATALOGUE_SQL, None)
        assert exc.value.sqlstate == "57P03"

        # The source recovers: the next catalogue read refreshes and is served.
        monkeypatch.setattr(
            "src.jdbc.server.fetch_model_metadata", router_client.fetch_model_metadata,
        )
        monkeypatch.setattr(router_client, "current_metadata_revision", live_revision)
        await handler._ensure_metadata(_CATALOGUE_SQL, None)
        assert handler._catalogue_refresh_failed_since is None
    finally:
        handler._catalogue.close()


async def test_first_failed_refresh_refuses_even_inside_the_ttl(monkeypatch):
    """A warm catalogue requires current policy before sending its fields."""
    from src.jdbc import server as jdbc_server

    handler = await _failing_refresh_handler(monkeypatch)
    try:
        monkeypatch.setattr("src.jdbc.server._catalogue_cls_ttl", lambda: 60)
        handler._catalogue_built_at = time.monotonic()
        with pytest.raises(jdbc_server._MetadataIncomplete):
            await handler._ensure_metadata(_CATALOGUE_SQL, None)
    finally:
        handler._catalogue.close()
