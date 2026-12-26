"""Bug-10548: a JDBC connection's relation listing no longer takes ~6 s cold.

Live (2026-10-01, demo stack, 6 deployed models): ``fetch_model_metadata``
sent 30 model-service requests at once and took 5.9-8.5 s; the same requests
answer in 0.9 s one after another and 0.6 s two at a time, because
model-service keeps a small ready connection set and opens and closes one
connection for every extra concurrent request. Twelve of the 30 were each
deployed model's live measure and dimension lists, which the listing then
replaced with the deployed version snapshot.

Guards: a deployed model's listing makes no live measure/dimension call; at
most ``GATEWAY_JDBC_METADATA_REQUEST_CONCURRENCY`` (default 2) requests are in
flight; a named model whose deployed snapshot cannot be fetched is reported
as unavailable, not as a model without fields.

Test escape: no test counted the listing's requests or their concurrency.
Tier: T1.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from src import router_client


@pytest.fixture(autouse=True)
def _clear_caches():
    router_client._reset_metadata_caches_for_tests()
    yield
    router_client._reset_metadata_caches_for_tests()


def _stub(monkeypatch, *, models: int, version_snapshot=None):
    calls = {"dims": 0, "measures": 0, "in_flight": 0, "peak": 0}

    async def _list(tenant_slug, jwt_token):
        return [
            {"id": f"m{i}", "slug": f"model{i}", "project_id": "p1",
             "project_slug": "project1", "deployed_version_id": f"v{i}"}
            for i in range(models)
        ], ()

    async def _call(result):
        calls["in_flight"] += 1
        calls["peak"] = max(calls["peak"], calls["in_flight"])
        try:
            await asyncio.sleep(0.01)
            return result
        finally:
            calls["in_flight"] -= 1

    async def _dims(*_a, **_k):
        calls["dims"] += 1
        return await _call([])

    async def _measures(*_a, **_k):
        calls["measures"] += 1
        return await _call([])

    async def _list_call(*_a, **_k):
        return await _call([])

    async def _surface(mid, token, **kwargs):
        from test_catalog_snapshot_pinning import bound_catalogue_fixture

        return bound_catalogue_fixture(await version_snapshot() if version_snapshot else {})

    monkeypatch.setattr(router_client, "_list_all_models_for_tenant_uncached", _list)
    monkeypatch.setattr(router_client, "get_model_dimensions", _dims)
    monkeypatch.setattr(router_client, "get_model_measures", _measures)
    monkeypatch.setattr(router_client, "get_model_personas", _list_call)
    monkeypatch.setattr(router_client, "get_model_kpis", _list_call)
    monkeypatch.setattr(router_client, "get_model_field_surface", _surface)
    monkeypatch.setattr(router_client, "get_deployed_named_queries", _list_call)
    return calls


@pytest.mark.asyncio
async def test_deployed_models_skip_live_lists_and_requests_are_bounded(monkeypatch):
    calls = _stub(monkeypatch, models=6)

    metadata = await router_client.fetch_model_metadata(
        None, "acme", "jwt", defer_field_surfaces=True,
    )

    assert sorted(metadata[0])[:2] == ["model0", "model1"]
    assert calls["dims"] == 0 and calls["measures"] == 0
    assert calls["peak"] == router_client.metadata_request_concurrency() == 2


@pytest.mark.asyncio
async def test_listing_without_scorecards_reads_kpis_only_for_inline_columns(monkeypatch):
    """Bug-17594: KPI lists are read for the relation that shows them as fields."""
    _stub(monkeypatch, models=2)
    listing = router_client._list_all_models_for_tenant_uncached
    kpi_reads = []

    async def _models(*args, **kwargs):
        rows, failed = await listing(*args, **kwargs)
        rows[0]["expose_kpis_inline"] = True
        return rows, failed

    async def _kpis(model_id, *_a, **_k):
        kpi_reads.append(model_id)
        return [{"name": "margin"}]

    monkeypatch.setattr(router_client, "_list_all_models_for_tenant_uncached", _models)
    monkeypatch.setattr(router_client, "get_model_kpis", _kpis)

    complete = await router_client.fetch_model_metadata(None, "acme", "jwt", defer_field_surfaces=True)
    assert [n for n in complete[0] if n.endswith("$KPIs")] == ["model0$KPIs", "model1$KPIs"]
    kpi_reads.clear()

    metadata = await router_client.fetch_model_metadata(
        None, "acme", "jwt", defer_field_surfaces=True, defer_derived_relations=True,
    )
    assert metadata[0] == [n for n in complete[0] if not n.endswith("$KPIs")]
    assert kpi_reads == []
    assert [c["name"] for c in await metadata[12]["model1"].load()] == []
    assert kpi_reads == []
    assert [c["name"] for c in await metadata[12]["model0"].load()] == ["[KPI] margin"]
    assert kpi_reads == ["m0"]


@pytest.mark.asyncio
async def test_listing_without_derived_relations_plans_no_named_query(monkeypatch):
    """Bug-19750: every new connection waited for the plan of each definition, twice."""
    _stub(monkeypatch, models=1)
    listing = router_client._list_all_models_for_tenant_uncached
    reads = []

    async def _models(*_a, **_k):
        rows, _failed = await listing("acme", "jwt")
        return [{**row, "deploy_epoch": 1, "security_epoch": 1} for row in rows]

    async def _named_queries(*_a, **_k):
        reads.append(1)
        return [{"id": "q", "name": "top_regions", "artifact_generation": 1}]

    monkeypatch.setattr(router_client, "list_models_for_project", _models)
    monkeypatch.setattr(router_client, "get_deployed_named_queries", _named_queries)

    async def _fetch(**kwargs):
        return (await router_client.fetch_model_metadata(
            "m0", "acme", "jwt", project_id="p1", use_cache=True, defer_field_surfaces=True, **kwargs,
        ))[0]

    question = await _fetch(defer_derived_relations=True)
    assert reads == [] and "@top_regions" not in question and "model0" in question
    # The complete listing is its own cache entry: the short one never answers for it.
    assert "@top_regions" in await _fetch() and reads


@pytest.mark.asyncio
async def test_request_bound_is_configurable(monkeypatch):
    monkeypatch.setenv("GATEWAY_JDBC_METADATA_REQUEST_CONCURRENCY", "4")
    calls = _stub(monkeypatch, models=6)

    await router_client.fetch_model_metadata(None, "acme", "jwt", defer_field_surfaces=True)

    assert calls["peak"] == 4


@pytest.mark.asyncio
async def test_named_model_without_its_deployed_snapshot_is_unavailable(monkeypatch):
    async def _fail():
        raise httpx.ReadTimeout("")

    _stub(monkeypatch, models=1, version_snapshot=_fail)

    with pytest.raises(router_client.ModelMetadataUnavailable):
        await router_client.fetch_model_metadata("m0", "acme", "jwt")


@pytest.mark.asyncio
async def test_raw_deployed_dimension_types_reach_describe_and_prepared_values(monkeypatch):
    """Bug-11030. Test escape: shape fixtures already supplied enriched types.
    Guard: real listing -> governed ID intersection -> prepared client codecs;
    no live draft lists or analytical Describe execution. Tier: T2.
    """
    import datetime as dt
    import decimal
    from contextlib import closing

    from src.jdbc.catalogue import CatalogueDB
    from test_bug9433_extended_protocol_result_shape import _GatewayFixture
    from test_bug9235_asyncpg_binary_text_params import _make_server

    declarations = [
        ("row_id", "integer", 23), ("transaction_date", "date", 1082),
        ("wall_time", "timestamp without time zone", 1114),
        ("instant", "timestamp with time zone", 1184), ("identity", "text", 25),
        ("native_id", "INT64", 20), ("native_amount", "NUMBER(38,2)", 1700),
        ("native_rate", "FLOAT64", 701), ("native_clock", "TIME(7)", 1083),
        ("native_time", "TIMESTAMP_NTZ(9)", 1114),
        ("native_instant", "TIMESTAMP_TZ(9)", 1184), ("native_flag", "bit", 16),
        ("native_bits", "bit(3)", 25),
        ("bigquery_integer", "bigint", 20), ("row_version", "bytea", 17),
        ("wide_decimal", "numeric(77,38)", 1700), ("bounded_wide", "BIGNUMERIC(50,12)", 1700),
        ("unbounded_decimal", "numeric", 1700), ("pg_bit", "bit varying", 25),
        ("bigquery_timestamp", "timestamptz", 1184), ("snowflake_integer", "numeric(38,0)", 1700),
    ]
    snapshot = {
        "dimensions": [dict(id=f"d{i}", name=name, source_column_id=f"c{i}")
                       for i, (name, _kind, _oid) in enumerate(declarations)],
        "columns": [dict(id=f"c{i}", column_name=name, data_type=kind,
                         is_nullable=i != 0, is_primary_key=i == 0)
                    for i, (name, kind, _oid) in enumerate(declarations)],
        "measures": [
            dict(id="amount", name="amount", default_agg="sum", source_column_id="amount_c"),
            dict(id="last_date", name="last_date", default_agg="max", data_type="date"),
        ],
    }
    # Legitimately enriched types take precedence; a missing physical owner
    # retains the existing conservative TEXT fallback. Neither is name-derived.
    snapshot["dimensions"] += [
        dict(id="enriched", name="enriched", data_type="varchar", source_column_id="c0"),
        dict(id="missing", name="missing", source_column_id="absent"),
        dict(id="denied", name="denied", source_column_id="c0"),
        dict(id="hidden", name="hidden", source_column_id="hidden_c"),
    ]
    snapshot["columns"].append(dict(id="hidden_c", column_name="hidden", data_type="integer", is_hidden=True))

    async def deployed_snapshot():
        return snapshot

    calls = _stub(monkeypatch, models=1, version_snapshot=deployed_snapshot)
    surface_calls = []

    async def surface(mid, token, **kwargs):
        from test_catalog_snapshot_pinning import bound_catalogue_fixture

        surface_calls.append((mid, kwargs))
        return bound_catalogue_fixture(
            snapshot, dimension_ids={f"d{i}" for i in range(len(declarations))} | {"enriched", "missing"},
        )

    monkeypatch.setattr(router_client, "get_model_field_surface", surface)
    metadata = await router_client.fetch_model_metadata("m0", "acme", "jwt", use_cache=False)
    columns = metadata[1]["model0"]
    expected = [(name, oid) for name, _kind, oid in declarations] + [
        ("enriched", 25), ("missing", 25), ("amount", 1700), ("last_date", 1082),
    ]
    assert [c["name"] for c in columns] == [name for name, _oid in expected]
    assert columns[0]["is_primary_key"] is True and columns[0]["is_nullable"] is False
    assert columns[1]["is_nullable"] is True
    assert calls["dims"] == calls["measures"] == 0
    assert surface_calls == [("m0", dict(persona_id=None, deployed_version_id="v0",
                                        include_jdbc_fields=True))]
    server = _make_server()
    server._table_columns["modelx"] = columns
    sql = "SELECT " + ", ".join(name for name, _oid in expected) + " FROM modelx"
    assert server._describe_columns_metadata_only(sql) == expected
    typed = server._type_columns_from_catalogue(sql, [name for name, _oid in expected])
    assert server._conform_result_shape(sql, expected) == (expected, None)
    assert [c["type"] for c in typed] == [c["data_type"] for c in columns]
    assert server._describe_columns_metadata_only(
        "SELECT native_flag, native_instant, native_amount FROM "
        "(SELECT native_flag, native_instant, native_amount FROM modelx) typed"
    ) == [("native_flag", 16), ("native_instant", 1184), ("native_amount", 1700)]

    max_wide = "578960446186580977117854925043439539266.34992332820282019728792003956564819967"
    row_version = bytes.fromhex("00000000000080ff")
    values = [
        7, "2026-10-08", "2026-10-08T01:30:00", "2026-10-08T00:30:00Z", "001",
        9007199254740993, "782028.00", 0.25, "09:05:22.606225",
        "2026-10-08T01:30:00", "2026-10-08T01:30:00+01:00", True, "101",
        2**63 - 1, row_version.hex(), max_wide, "12345678901234567890.012345678901", "0.125", "1",
        "2026-10-08T00:30:00Z", "10000000000000000000000000000000000000", "label", "", "12.50", "2026-10-08",
    ]
    names = [name for name, _oid in expected]
    async with _GatewayFixture(
        {"columns": names, "rows": [dict(zip(names, values)), dict.fromkeys(names)]},
        table_columns=columns,
    ) as gw:
        rows = await gw.fetch("SELECT " + ", ".join(names) + " FROM modely")
    assert tuple(rows[0]) == (
        7, dt.date(2026, 10, 8), dt.datetime(2026, 10, 8, 1, 30),
        dt.datetime(2026, 10, 8, 0, 30, tzinfo=dt.timezone.utc),
        "001", 9007199254740993, decimal.Decimal("782028.00"), 0.25,
        dt.time(9, 5, 22, 606225), dt.datetime(2026, 10, 8, 1, 30),
        dt.datetime(2026, 10, 8, 0, 30, tzinfo=dt.timezone.utc), True, "101",
        2**63 - 1, row_version, decimal.Decimal(max_wide),
        decimal.Decimal("12345678901234567890.012345678901"), decimal.Decimal("0.125"), "1",
        dt.datetime(2026, 10, 8, 0, 30, tzinfo=dt.timezone.utc),
        decimal.Decimal("10000000000000000000000000000000000000"), "label", "", decimal.Decimal("12.50"),
        dt.date(2026, 10, 8),
    )
    assert tuple(rows[1]) == (None,) * len(names)
    with closing(CatalogueDB(model_names=["modely"], table_columns={"modely": columns},
                             tenant_slug="acme")) as catalogue:
        _, catalogue_rows = catalogue.execute(
            "SELECT column_name, udt_name, numeric_precision, numeric_scale "
            "FROM information_schema.columns WHERE table_name = 'modely'"
        )
        _, type_names = catalogue.execute(
            "SELECT attname, format_type(atttypid, atttypmod) AS declaration "
            "FROM pg_attribute WHERE attrelid = 'modely'::regclass AND attnum > 0"
        )
    discovered = {name: (kind, precision, scale) for name, kind, precision, scale in catalogue_rows}
    assert {name: discovered[name] for name in names[5:13]} == {
        "native_id": ("int8", "64", "0"),
        "native_amount": ("numeric", "38", "2"),
        "native_rate": ("float8", "53", None),
        "native_clock": ("time", None, None),
        "native_time": ("timestamp", None, None),
        "native_instant": ("timestamptz", None, None),
        "native_flag": ("bool", None, None),
        "native_bits": ("text", None, None),
    }
    assert {name: discovered[name] for name in names[13:19]} == {
        "bigquery_integer": ("int8", "64", "0"),
        "row_version": ("bytea", None, None),
        "wide_decimal": ("numeric", "77", "38"),
        "bounded_wide": ("numeric", "50", "12"),
        "unbounded_decimal": ("numeric", None, None),
        "pg_bit": ("text", None, None),
    }
    assert {name: dict(type_names)[name] for name in names[13:19]} == {
        "bigquery_integer": "bigint", "row_version": "bytea",
        "wide_decimal": "numeric(77,38)", "bounded_wide": "numeric(50,12)",
        "unbounded_decimal": "numeric", "pg_bit": "text",
    }
