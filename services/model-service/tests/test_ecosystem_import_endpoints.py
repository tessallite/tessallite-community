"""Endpoint-level guards for the ecosystem import lane (Lane D).

Covers:
  - Bug-7622: digit-leading / symbol-only entity names must not 500. The mapper
    now emits a BI-safe slug; a residual invalid slug is surfaced as 422, never
    an uncaught 500.
  - Bug-7309: dry_run=true returns the parse/loss report WITHOUT persisting —
    the import's checks run in a transaction that is rolled back, nothing is
    committed (models_created=0).
  - Bug-7291-family (no partial state): a mid-import failure must not leave
    committed models. Because commit is the last step and the session
    auto-rolls-back on any exception, commit() is never reached and no partial
    state is persisted.
"""
from __future__ import annotations

import base64
import io
import struct
import textwrap
import uuid
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import yaml

from src.main import app
from shared.auth.middleware import CurrentUser, require_tenant_admin
from shared.importers.dbt_mapper import MapResult

from .conftest import TEST_PROJECT_ID, TEST_TENANT, async_gen_from, make_mock_db, make_project

pytestmark = pytest.mark.unit

DBT_PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/import"
YAML_PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/import/yaml"
YAML_EXPORT_PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/export/yaml"


# ---------------------------------------------------------------------------
# Admin auth + demo-lock / cap bypass
# ---------------------------------------------------------------------------

def _admin_user() -> CurrentUser:
    return CurrentUser(
        user_id="admin@t.test",
        tenant_id=TEST_TENANT,
        email="admin@t.test",
        role="tenant_admin",
    )


@pytest.fixture
def admin_client():
    app.dependency_overrides[require_tenant_admin] = _admin_user
    try:
        with patch(
            "src.licensing_guard.enforce_demo_source_locked", AsyncMock()
        ), patch(
            "src.api.dbt_import.enforce_demo_source_locked", AsyncMock()
        ), patch(
            "src.api.cube_import.enforce_demo_source_locked", AsyncMock()
        ), patch(
            "src.api.atscale_import.enforce_demo_source_locked", AsyncMock()
        ), patch(
            "src.api.yaml_export.enforce_demo_source_locked", AsyncMock()
        ), patch(
            # Cube, dbt and AtScale persist through one shared path (Lane 9).
            "src.api._file_import_persist.enforce_import_model_cap", new_callable=AsyncMock
        ):
            yield
    finally:
        app.dependency_overrides.pop(require_tenant_admin, None)


async def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("unused_first", [True, False])
@pytest.mark.parametrize("table_source", ["same_source", "same_connection", "different_connection", "missing_source"])
async def test_bug10837_yaml_export_uses_referenced_table_connection(admin_client, unused_first, table_source):
    """An unused source must not change where exported tables are imported."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from shared.model_snapshot.yaml_deserialiser import parse_model_yaml
    from .result_fakes import FakeResult

    used_connection, unused_connection = uuid.uuid4(), uuid.uuid4()
    used_source, unused_source = str(uuid.uuid4()), str(uuid.uuid4())
    sources = [
        {"id": unused_source, "project_connection_id": str(unused_connection)},
        {"id": used_source, "project_connection_id": str(used_connection)},
    ]
    if not unused_first:
        sources.reverse()
    second_source = used_source
    if table_source == "same_connection":
        second_source = str(uuid.uuid4())
        sources.append({"id": second_source, "project_connection_id": str(used_connection)})
    elif table_source == "different_connection":
        second_source = unused_source
    elif table_source == "missing_source":
        second_source = str(uuid.uuid4())
    snapshot = {
        "model": {"slug": "orders"},
        "data_sources": sources,
        "tables": [{"id": str(uuid.uuid4()), "alias": "orders",
                    "physical_name": "public.orders", "source_id": used_source},
                   {"id": str(uuid.uuid4()), "alias": "customers",
                    "physical_name": "public.customers", "source_id": second_source}],
    }
    db = AsyncMock()
    db.get.return_value = SimpleNamespace(id=TEST_PROJECT_ID, slug="demo", display_name="Demo")
    db.execute.side_effect = [
        FakeResult([
            SimpleNamespace(id=used_connection, display_name="Reporting", connection_type="postgresql"),
            SimpleNamespace(id=unused_connection, display_name="Unused", connection_type="postgresql"),
        ]),
        FakeResult([SimpleNamespace(id=uuid.uuid4(), slug="orders")]),
    ]

    @asynccontextmanager
    async def read_session(_tenant):
        yield db

    with patch("src.api.yaml_export.consistent_read_session", read_session), patch(
        "src.api.yaml_export.snapshot_model", new=AsyncMock(return_value=snapshot)
    ):
        async with await _client() as client:
            response = await client.post(YAML_EXPORT_PREFIX)
    assert response.status_code == 200, response.text
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        if table_source in {"different_connection", "missing_source"}:
            failure, = yaml.safe_load(archive.read("project.yaml"))["export_failures"]
            expected = "multiple connections" if table_source == "different_connection" else "unresolved table source"
            assert failure["model"] == "orders"
            assert failure["code"] == "yaml_source_binding_unsupported"
            assert expected in failure["message"]
            assert "models/orders.yaml" not in archive.namelist()
            return
        restored = parse_model_yaml(archive.read("models/orders.yaml").decode())
    assert restored["connection_name"] == "Reporting"
    assert {table["physical_name"] for table in restored["tables"]} == {"public.orders", "public.customers"}
    assert all(table["source_id"] == restored["data_sources"][0]["id"] for table in restored["tables"])


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [False, True])
async def test_yaml_export_isolates_an_unrepresentable_model(admin_client, complete):
    """Guard for Bug-14776. A failed export leaves other models downloadable."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    def rows(items):
        result = MagicMock()
        result.scalars.return_value.all.return_value = items
        return result

    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(
        id=TEST_PROJECT_ID, slug="demo", display_name="Demo",
    ))
    db.execute = AsyncMock(side_effect=[rows([]), rows([
        SimpleNamespace(id=uuid.uuid4(), slug="orders"),
        SimpleNamespace(id=uuid.uuid4(), slug="customers"),
    ])])
    snapshot = {
        "model": {"slug": "orders"},
        "hierarchies": [{
            "name": "Transaction period", "type": "explicit",
            "date_config": {
                "source_attribute_id": str(uuid.uuid4()),
                "source_attribute_source": "user_defined_attribute",
            },
            "levels": [],
        }],
    }
    if complete:
        table_id, column_id = str(uuid.uuid4()), str(uuid.uuid4())
        snapshot["tables"] = [{"id": table_id, "alias": "orders", "physical_name": "orders"}]
        snapshot["columns"] = [{"id": column_id, "model_table_id": table_id, "column_name": "order_date", "data_type": "date"}]
        snapshot["user_defined_attributes"] = [{
            "id": snapshot["hierarchies"][0]["date_config"]["source_attribute_id"],
            "table_id": table_id, "name": "effective_date", "expression": 'CAST("order_date" AS DATE)',
            "output_data_type": "date", "validated": True,
        }]

    @asynccontextmanager
    async def read_session(_tenant):
        yield db

    with (
        patch("src.api.yaml_export.consistent_read_session", read_session),
        patch("src.api.yaml_export.snapshot_model", new=AsyncMock(
            side_effect=[snapshot, {"model": {"slug": "customers"}}],
        )),
    ):
        async with await _client() as client:
            response = await client.post(YAML_EXPORT_PREFIX)

    assert response.status_code == 200
    from shared.model_snapshot.yaml_deserialiser import parse_model_yaml

    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert parse_model_yaml(archive.read("models/customers.yaml").decode())["model"]["slug"] == "customers"
        if not complete:
            assert response.headers["X-Tessallite-Export-Failed-Models"] == "1"
            assert "models/orders.yaml" not in archive.namelist()
            failure, = yaml.safe_load(archive.read("project.yaml"))["export_failures"]
            assert failure["code"] == "yaml_period_date_unsupported"
            assert "calculated period date" in failure["message"]
            return
        assert "user_defined_attributes" not in response.headers.get("X-Tessallite-Export-Omitted-Sections", "")
        restored = parse_model_yaml(archive.read("models/orders.yaml").decode())
    attribute = restored["user_defined_attributes"][0]
    assert attribute["expression"] == 'CAST("order_date" AS DATE)'
    assert restored["hierarchies"][0]["date_config"]["source_attribute_id"] == attribute["id"]
    assert len(restored["uda_column_refs"]) == 1


def _upload(content: str, filename: str = "models.yml") -> dict:
    return {"file": (filename, content.encode("utf-8"), "application/x-yaml")}


def _zip_upload(files: dict[str, str | bytes], filename: str = "bundle.zip") -> dict:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return {"file": (filename, buf.getvalue(), "application/zip")}


# A dbt semantic model whose NAME is digit-leading — the Bug-7622 trigger.
_DIGIT_LEADING_DBT = textwrap.dedent("""\
    semantic_models:
      - name: "123orders"
        model: ref('orders')
        measures:
          - name: revenue
            agg: sum
            expr: amount
""")

_VALID_DBT = textwrap.dedent("""\
    semantic_models:
      - name: orders
        model: ref('orders')
        measures:
          - name: revenue
            agg: sum
            expr: amount
""")


# ---------------------------------------------------------------------------
# Bug-7622 — digit-leading name must not 500
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_dbt_digit_leading_name_does_not_500(admin_client):
    """The digit-leading model name maps to a BI-safe slug (``_123orders``);
    the import succeeds (2xx), never a 500 from validate_bi_safe_slug, and
    the created model is audited (Bug-14211)."""
    db = make_mock_db()
    db.get = AsyncMock(return_value=make_project())
    inserted_model = MagicMock(id=uuid.uuid4(), slug="_123orders")

    with patch("src.api.dbt_import.get_tenant_db", async_gen_from(db)), patch(
        "src.api._file_import_persist.insert_model_with_slug_retry",
        AsyncMock(return_value=(inserted_model, "_123orders")),
    ), patch(
        "src.api._file_import_persist.rehydrate_into_live", new_callable=AsyncMock
    ), patch(
        "src.api._file_import_persist.seed_technical_persona", new_callable=AsyncMock
    ), patch(
        "src.api._file_import_persist.prepare_snapshot_for_import",
        lambda snap, new_model_id: (dict(snap), []),
    ):
        async with await _client() as ac:
            resp = await ac.post(
                f"{DBT_PREFIX}/dbt", files=_upload(_DIGIT_LEADING_DBT)
            )

    assert resp.status_code == 200, resp.text
    assert resp.json()["model_names"] == ["_123orders"]
    db.commit.assert_awaited()
    from shared.db.models import AuditEvent

    audit_rows = [c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], AuditEvent)]
    assert [(row.action, row.target_type, row.detail["format"]) for row in audit_rows] == [
        ("model.import", "model", "dbt"),
    ]


@pytest.mark.asyncio
async def test_dbt_invalid_slug_is_422_not_500(admin_client):
    """Safety net: if insert_model_with_slug_retry still raises ValueError for a
    residual non-BI-safe slug, the endpoint returns a clean 422 and never
    commits (no partial state)."""
    db = make_mock_db()
    db.get = AsyncMock(return_value=make_project())

    with patch("src.api.dbt_import.get_tenant_db", async_gen_from(db)), patch(
        "src.api._file_import_persist.insert_model_with_slug_retry",
        AsyncMock(side_effect=ValueError("Model slug '1x' is not BI-safe.")),
    ), patch(
        "src.api._file_import_persist.rehydrate_into_live", new_callable=AsyncMock
    ), patch(
        "src.api._file_import_persist.prepare_snapshot_for_import",
        lambda snap, new_model_id: (dict(snap), []),
    ):
        async with await _client() as ac:
            resp = await ac.post(f"{DBT_PREFIX}/dbt", files=_upload(_VALID_DBT))

    assert resp.status_code == 422, resp.text
    assert "not BI-safe" in resp.text
    # No partial state: commit was never reached.
    db.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# Bug-8139 — malformed YAML in a project-bundle .zip upload must be a clean
# 422 naming the bad line, never an uncaught yaml.YAMLError -> 500.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_yaml_bundle_malformed_project_yaml_is_422_not_500(admin_client):
    """Bug-8139: POST /projects/{p}/import/yaml with a project.yaml containing
    a literal-tab syntax error must return HTTP 422 naming the offending
    line, not an uncaught 500.

    Pre-fix, ``yaml.safe_load`` in ``parse_project_yaml``
    (shared/model_snapshot/yaml_deserialiser.py) had no try/except around
    it: the raw ``yaml.scanner.ScannerError`` propagated past this
    endpoint's ``except YamlImportError`` handler (it never matched, since
    a bare ``yaml.YAMLError`` is not a ``YamlImportError``) straight to
    FastAPI's default handler -- an uncaught-exception 500, even though a
    malformed bundle is client input, not a server fault. No tenant DB
    session is needed for this assertion: the parse (and its rejection)
    happens before ``get_tenant_db`` is ever opened.
    """
    async with await _client() as ac:
        resp = await ac.post(
            YAML_PREFIX,
            files=_zip_upload({
                "project.yaml": "project:\n\tname: x\n",
                "notes.yaml": b"\xff",
            }),
        )

    assert resp.status_code == 422, resp.text
    errors = resp.json()["detail"]["errors"]
    assert any("line 2" in e for e in errors), errors


# ---------------------------------------------------------------------------
# Bug-7309 — dry_run persists nothing
# ---------------------------------------------------------------------------

_VALID_CUBE = textwrap.dedent("""\
    cubes:
      - name: orders
        sql_table: public.orders
        measures:
          - name: total
            type: sum
            sql: amount
        dimensions:
          - name: region
            type: string
            sql: region
""")


@pytest.mark.asyncio
@pytest.mark.parametrize("route, content", [("dbt", _VALID_DBT), ("cube", _VALID_CUBE)])
async def test_dry_run_reports_the_checked_import_and_persists_nothing(admin_client, route, content):
    """Bug-14757, Bug-14754: the preview runs the import in a rolled-back
    transaction and reports the slug the model would receive."""
    db = make_mock_db()
    db.get = AsyncMock(return_value=make_project())
    rehydrate = AsyncMock()

    with patch(f"src.api.{route}_import.get_tenant_db", async_gen_from(db)), patch(
        "src.api._file_import_persist.insert_model_with_slug_retry",
        AsyncMock(return_value=(MagicMock(), "orders_2")),
    ), patch(
        "src.api._file_import_persist.rehydrate_into_live", rehydrate
    ), patch(
        "src.api._file_import_persist.seed_technical_persona", new_callable=AsyncMock
    ), patch(
        "src.api._file_import_persist.prepare_snapshot_for_import",
        lambda snap, new_model_id: (dict(snap), []),
    ):
        async with await _client() as ac:
            resp = await ac.post(
                f"{DBT_PREFIX}/{route}?dry_run=true", files=_upload(content)
            )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["models_created"] == 0
    assert body["models_parsed"] == 1
    assert body["model_names"] == ["orders_2"]
    rehydrate.assert_awaited_once()
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route, filename, zipped", [
    ("dbt", "models.yml", False),
    ("cube", "model/orders.yml", True),
    ("atscale", "models/orders.yml", True),
    ("yaml", "project.yaml", True),
    ("yaml", "models/orders.yml", True),
], ids=["dbt", "cube", "atscale", "yaml-project", "yaml-model"])
async def test_file_that_is_not_utf8_is_refused_with_a_message(admin_client, route, filename, zipped):
    """Bug-14755, Bug-18050: every file import reads uploads through one reader; a
    Windows-encoded file is a 422 naming the file, never a server error."""
    content = "name: café\n".encode("cp1252")
    if zipped:
        files = {"project.yaml": "project: {name: p}"} if route == "yaml" else {}
        files[filename] = content
        upload = _zip_upload(files)
    else:
        upload = {"file": (filename, content, "application/x-yaml")}

    async with await _client() as ac:
        resp = await ac.post(f"{DBT_PREFIX}/{route}", files=upload)

    assert resp.status_code == 422, resp.text
    assert f"File '{filename}' is not UTF-8 text" in resp.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", ["true", "false"], ids=["preview", "import"])
@pytest.mark.parametrize("route, upload, path", [
    ("dbt", _upload("semantic_models: null", "orders.yml"), "semantic_models"),
    ("dbt", _zip_upload({"orders.yml": "semantic_models: null"}), "semantic_models"),
    ("cube", _upload("cubes: [{name: orders, sql_table: public.orders, measures: [false]}]", "orders.yml"),
     "measures[0]"),
    ("cube", _zip_upload({"orders.yml": "cubes: [{name: orders, measures: [false]}]"}), "measures[0]"),
    ("atscale", _zip_upload({"orders.yml": "object_type: dataset\nunique_name: orders\ntable: orders\ncolumns: [false]"}), "columns[0]"),
], ids=["dbt-yaml", "dbt-zip", "cube-yaml", "cube-zip", "atscale-zip"])
async def test_malformed_structure_refuses_without_opening_db(admin_client, dry_run, route, upload, path):
    with patch(f"src.api.{route}_import.get_tenant_db") as tenant_db:
        async with await _client() as ac:
            resp = await ac.post(f"{DBT_PREFIX}/{route}?dry_run={dry_run}", files=upload)

    assert resp.status_code == 422, resp.text
    assert any("orders.yml" in error and path in error for error in resp.json()["detail"]["errors"])
    tenant_db.assert_not_called()


# A ZIP containing one YAML member protected with ordinary ZipCrypto.
_ENCRYPTED_ZIP = (
    "UEsDBBQAAQAAAAAAIQAwZ8OjOgAAAC4AAAAMAAAAcHJvamVjdC55YW1sbzlOQiLHIT/+p+7+u5Po1exM5LIY"
    "nCkCZkWmU+UU0+tifIF2PLWpMdUBRH+iBqPx1TC85fS3XuQqDlBLAQIUAxQAAQAAAAAAIQAwZ8OjOgAAAC4A"
    "AAAMAAAAAAAAAAAAAACAAQAAAABwcm9qZWN0LnlhbWxQSwUGAAAAAAEAAQA6AAAAZAAAAAAA"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["dbt", "cube", "atscale", "yaml"])
async def test_encrypted_yaml_member_gets_a_typed_refusal(admin_client, route):
    upload = {"file": ("encrypted.zip", base64.b64decode(_ENCRYPTED_ZIP), "application/zip")}
    async with await _client() as ac:
        resp = await ac.post(f"{DBT_PREFIX}/{route}", files=upload)

    assert resp.status_code == 400, resp.text
    assert "project.yaml" in resp.json()["detail"]
    assert "unencrypted ZIP" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_member_with_unsupported_compression_gets_a_typed_refusal(admin_client):
    filename, content, media_type = _zip_upload({"orders.yml": _VALID_CUBE})["file"]
    archive = bytearray(content)
    # Set the compression method in both the local and central ZIP headers.
    struct.pack_into("<H", archive, 8, 999)
    struct.pack_into("<H", archive, archive.index(b"PK\x01\x02") + 10, 999)
    async with await _client() as ac:
        resp = await ac.post(f"{DBT_PREFIX}/cube", files={"file": (filename, bytes(archive), media_type)})

    assert resp.status_code == 400, resp.text
    assert "Cannot read 'orders.yml'" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_archive_with_a_damaged_yaml_member_is_refused(admin_client):
    """Bug-14755: the upload reader also handles archive errors while reading a member."""
    filename, archive, media_type = _zip_upload({"orders.yml": _VALID_CUBE})["file"]
    content = _VALID_CUBE.encode("utf-8")
    damaged = archive.replace(content, b" " + content[1:], 1)

    async with await _client() as ac:
        resp = await ac.post(f"{DBT_PREFIX}/cube", files={"file": (filename, damaged, media_type)})

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Invalid zip file"


@pytest.mark.asyncio
async def test_bug8141_dbt_warning_response_is_structured(admin_client):
    """Bug-8141: the API boundary converts legacy mapper detail to a stable record."""
    mapped = MapResult(
        bundle={
            "models": [],
            "project": {"slug": "dbt-import", "display_name": "dbt Import"},
        },
        warnings=["A dbt measure was imported as disabled; review it."],
    )

    db = make_mock_db()
    db.get = AsyncMock(return_value=make_project())
    with patch(
        "src.api.dbt_import.map_dbt_to_tessallite",
        return_value=mapped,
    ), patch("src.api.dbt_import.get_tenant_db", async_gen_from(db)):
        async with await _client() as ac:
            resp = await ac.post(
                f"{DBT_PREFIX}/dbt?dry_run=true", files=_upload(_VALID_DBT)
            )

    assert resp.status_code == 200, resp.text
    warning = resp.json()["warnings"][0]
    assert warning["code"] == "legacy.warning"
    assert warning["source"] == "dbt"
    assert warning["element"] is None
    assert warning["action"] == "review"
    assert warning["params"] == {}
    assert warning["detail"] == "A dbt measure was imported as disabled; review it."


@pytest.mark.asyncio
async def test_cube_upload_with_only_custom_sql_returns_warning_without_writing(admin_client):
    cube_yaml = textwrap.dedent("""\
        cubes:
          - name: production_orders
            sql: SELECT * FROM orders WHERE NOT is_test
    """)
    fake_db = make_mock_db()
    fake_db.get.return_value = object()
    with patch("src.api.cube_import.get_tenant_db", async_gen_from(fake_db)):
        async with await _client() as ac:
            resp = await ac.post(
                f"{DBT_PREFIX}/cube?model_name=Production", files=_upload(cube_yaml),
            )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["models_created"] == 0
    assert body["model_names"] == []
    warning, = body["warnings"]
    assert warning["severity"] == "error"
    assert warning["params"] == {"cube": "production_orders"}
    fake_db.add.assert_not_called()
    fake_db.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# Bug-10257 (round-4 R4-04) — YAML import warnings keep their structure
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("admission", [
    "selected", "named", "missing_name", "unmatched", "foreign", "structure", "malformed",
    "unresolved_type", "incompatible_key_type",
])
async def test_yaml_import_reports_losses_and_requires_a_known_destination(admin_client, admission):
    """Guard for Bug-14015, Bug-14575, Bug-14586, Bug-14753, Bug-14754, Bug-17875 and Bug-17877."""
    from contextlib import asynccontextmanager

    from shared.model_snapshot.rehydrator import OneFactViolationError, SnapshotSchemaError
    from shared.model_snapshot.slug_utils import insert_model_with_slug_retry

    reporting, selected = uuid.uuid4(), uuid.uuid4()
    doc = {
        "model": {"name": "orders", "connection": "Reporting" if admission == "named" else "Export source"},
        "tables": [{
            "name": "orders", "source_table": "public.orders", "role": "fact",
            "columns": [{"name": "amount", "type": "number", "nullable": False}],
        }],
        "measures": [{"name": "buyers", "aggregation": "count_distinct", "table": "orders", "column": "buyer"}],
        "hierarchies": [{
            "name": "Order calendar", "type": "date", "calendar": "standard",
            "period_date": "orders.order_date",
            "levels": [{
                "name": "Month", "column": "orders.month_key", "grain": "month",
                "key_encoding": "year_month_integer",
            }],
        }],
        "not_exported": ["Row security rules were not exported.", "Business glossary entries were not exported."],
    }
    if admission == "missing_name":
        del doc["model"]["connection"]
    chosen = {
        "selected": selected, "foreign": uuid.uuid4(), "structure": selected, "malformed": selected,
        "unresolved_type": selected, "incompatible_key_type": selected,
    }.get(admission)

    def _rows(rows):
        result = MagicMock()
        result.all.return_value = rows
        return result

    existing_slugs = [("orders",)] if admission == "selected" else []
    db = make_mock_db()
    db.get.return_value = make_project()
    db.execute.side_effect = [_rows([(reporting, "Reporting"), (selected, "Test Source")]), _rows(existing_slugs)]

    @asynccontextmanager
    async def _exempt(*_args, **_kwargs):
        yield

    rehydrate = AsyncMock(side_effect={
        "structure": OneFactViolationError("Unrelated facts"),
        "malformed": SnapshotSchemaError("An alias has the wrong source table"),
    }.get(admission))
    month_type = "character varying" if admission == "incompatible_key_type" else "integer"
    catalogue = [
        {"column_name": "buyer", "data_type": "character varying"},
        {"column_name": "order_date", "data_type": "date"},
        {"column_name": "month_key", "data_type": month_type},
    ]
    if admission != "unresolved_type":
        catalogue.append({"column_name": "amount", "data_type": "numeric"})
    discover = AsyncMock(return_value=catalogue)
    insert_model = AsyncMock(wraps=insert_model_with_slug_retry)
    with (
        patch("src.api.yaml_export.get_tenant_db", async_gen_from(db)),
        patch("src.api.yaml_export._connection_introspect_via_router", discover),
        patch("src.api.yaml_export.forward_token", return_value="fixture-token"),
        patch("src.api.yaml_export.enforce_import_model_cap", new_callable=AsyncMock),
        patch("src.api.yaml_export.insert_model_with_slug_retry", insert_model),
        patch("src.api.yaml_export.rehydrate_into_live", rehydrate),
        patch("src.api.yaml_export.seed_technical_persona", new_callable=AsyncMock),
        patch("src.api.yaml_export.model_write_lock_exempt", _exempt),
    ):
        async with await _client() as client:
            resp = await client.post(
                YAML_PREFIX,
                files=_zip_upload({"project.yaml": "project: {name: p}", "models/orders.yaml": yaml.safe_dump(doc)}),
                data={"connection_id": str(chosen)} if chosen else {},
            )

    if admission not in {"selected", "named"}:
        assert resp.status_code == 422, resp.text
        expected_error = {
            "missing_name": "YAML_CONNECTION_REQUIRED",
            "unmatched": "YAML_CONNECTION_REQUIRED",
            "foreign": "YAML_CONNECTION_INVALID",
            "structure": "YAML_FACT_STRUCTURE_INVALID",
            "malformed": "YAML_STRUCTURE_INVALID",
            "unresolved_type": "YAML_COLUMN_TYPES_REQUIRED",
            "incompatible_key_type": "YAML_STRUCTURE_INVALID",
        }[admission]
        detail = resp.json()["detail"]
        assert detail["error_code"] == expected_error
        if admission == "unresolved_type":
            assert "orders.amount" in detail["message"]
        if admission == "incompatible_key_type":
            assert "Hierarchy 'Order calendar' level 'Month'" in detail["message"]
            assert "year_month_integer" in detail["message"]
            assert "character varying" in detail["message"]
        db.commit.assert_not_awaited()
        if admission not in {"structure", "malformed"}:
            insert_model.assert_not_awaited()
            rehydrate.assert_not_awaited()
        if admission in {"missing_name", "unmatched", "foreign"}:
            discover.assert_not_awaited()
        return

    assert resp.status_code == 200, resp.text
    persisted = rehydrate.await_args.args[1]
    expected_connection = str(selected if admission == "selected" else reporting)
    assert persisted["data_sources"][0]["project_connection_id"] == expected_connection
    columns = {column["column_name"]: column for column in persisted["columns"]}
    assert columns["buyer"]["data_type"] == "character varying"
    assert columns["amount"]["data_type"] == "numeric"
    assert columns["amount"]["is_nullable"] is False
    assert columns["month_key"]["data_type"] == "integer"
    hierarchy, = persisted["hierarchies"]
    level, = hierarchy["levels"]
    assert level["key_attribute_id"] == columns["month_key"]["id"]
    assert level["key_encoding"] == "year_month_integer"
    assert hierarchy["date_config"]["source_attribute_id"] == columns["order_date"]["id"]
    expected_slug = "orders_2" if admission == "selected" else "orders"
    body = resp.json()
    assert body["model_names"] == [expected_slug]
    assert body["models_parsed"] == body["models_created"] == 1
    assert persisted["model"]["slug"] == expected_slug
    db.commit.assert_awaited_once()
    warnings = body["warnings"]
    losses = [warning for warning in warnings if warning["code"] == "yaml_import.declared_loss"]
    assert [warning["params"] for warning in losses] == [
        {"model": "orders", "loss": loss} for loss in doc["not_exported"]
    ]
    bound = next(warning for warning in warnings if warning["code"] == "yaml_import.sources_auto_bound")
    assert bound["severity"] == "info"
    if admission == "selected":
        replacement = next(warning for warning in warnings if warning["code"] == "yaml_import.connection_selected")
        assert replacement["params"] == {"model": "orders", "requested": "Export source", "connection": "Test Source"}


@pytest.mark.asyncio
async def test_yaml_import_starts_a_fact_model_with_the_suggested_fact_groups(admin_client):
    """YAML carries no fact groups, and the rebuild refuses a model whose fact
    table has none, so every YAML model with a fact table was refused. The YAML
    import seeds the suggested groups like the dbt, Cube and AtScale imports."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from shared.semantic.graph_order import fact_anchor_violation

    tables = [
        {"id": "t-fact", "physical_name": "s.orders", "alias": "orders", "table_type": "fact"},
        {"id": "t-dim", "physical_name": "s.region", "alias": "region", "table_type": "dimension"},
    ]
    bundle = {"models": [{
        "model": {"slug": "orders", "display_name": "Orders"},
        "connection_name": "Primary", "data_sources": [], "warnings": [],
        "tables": tables, "joins": [],
    }]}
    assert fact_anchor_violation(tables, fact_groups=[]) is not None
    captured = {}

    async def _rehydrate(_model_id, snapshot, _db, **_kw):
        captured["snapshot"] = snapshot

    def _rows(rows):
        result = MagicMock()
        result.all.return_value = rows
        return result

    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id=TEST_PROJECT_ID))
    db.execute = AsyncMock(side_effect=[_rows([(uuid.uuid4(), "Primary")]), _rows([])])
    db.add = MagicMock()

    @asynccontextmanager
    async def _exempt(*_a, **_k):
        yield

    async def _tenant_db(_tenant):
        yield db

    with (
        patch("src.api.yaml_export.get_tenant_db", _tenant_db),
        patch("src.api.yaml_export.parse_project_yaml", return_value=bundle),
        patch("src.api.yaml_export.enforce_import_model_cap", new_callable=AsyncMock),
        patch(
            "src.api.yaml_export.prepare_snapshot_for_import",
            side_effect=lambda snap, new_model_id: (dict(snap), []),
        ),
        patch(
            "src.api.yaml_export.insert_model_with_slug_retry",
            new=AsyncMock(return_value=(SimpleNamespace(), "orders")),
        ),
        patch("src.api.yaml_export.rehydrate_into_live", new=_rehydrate),
        patch("src.api.yaml_export.seed_technical_persona", new_callable=AsyncMock),
        patch("src.api.yaml_export.model_write_lock_exempt", _exempt),
    ):
        async with await _client() as client:
            resp = await client.post(
                YAML_PREFIX, files=_zip_upload({"project.yaml": "name: p\n"}),
            )

    assert resp.status_code == 200, resp.text
    groups = captured["snapshot"]["fact_groups"]
    assert fact_anchor_violation(tables, fact_groups=groups) is None
    assert [b["model_table_id"] for g in groups for b in g["table_bindings"]] == ["t-fact"]


# ---------------------------------------------------------------------------
# Bug-14737: the format endpoints a modeller is not offered refuse a modeller
# ---------------------------------------------------------------------------

_MODELLER = CurrentUser(
    user_id="modeller@t.test", tenant_id=TEST_TENANT, email="modeller@t.test", role="modeler",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("override_auth", [_MODELLER], indirect=True)
@pytest.mark.parametrize("path, upload", [
    ("/import/yaml", True),
    ("/export/yaml", False),
    ("/import/dbt", True),
    ("/import/cube", True),
    ("/import/atscale", True),
    ("/import/catalog", False),
])
async def test_admin_only_formats_refuse_a_modeller(client, path, upload):
    """The import/export dialog offers these formats to tenant admins only;
    the server refuses a modeller with the same rule, before reading input."""
    url = f"/api/v1/projects/{TEST_PROJECT_ID}{path}"
    if upload:
        resp = await client.post(url, files={"file": ("bundle.zip", b"", "application/zip")})
    else:
        resp = await client.post(url, json={})
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Tenant admin access required"
