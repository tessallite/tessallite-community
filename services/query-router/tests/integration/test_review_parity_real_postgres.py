"""F1/F2/F4: real PostgreSQL witnesses for artifact parity refusals."""
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from shared.connection_behaviour import (
    AVERAGE, AVERAGE_PROBE_VERSION, TEXT, TIME_ZONE, PROFILE_CONFIG_KEY,
    PROFILE_VERSION, families_that_differ, normalise, probes_for,
)

pytestmark = pytest.mark.real_connection_parity


def _connection(results):
    return SimpleNamespace(id=uuid4(), config={PROFILE_CONFIG_KEY: {
        "version": PROFILE_VERSION, "results": results,
        "family_versions": {AVERAGE: AVERAGE_PROBE_VERSION},
    }})


@pytest.mark.asyncio
async def test_f1_f2_f4_real_postgres_seasons_cast_and_float_cancellation():
    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not url:
        pytest.skip("Requires disposable PostgreSQL provisioned by run-like-ci query-router")
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            profiles = {}
            for zone in ("UTC", "Europe/London"):
                await conn.execute(text("SELECT set_config('TimeZone', :zone, false)"), {"zone": zone})
                profiles[zone] = {}
                for probe in probes_for("postgresql"):
                    if probe.family == TIME_ZONE:
                        rows = (await conn.execute(text(probe.sql))).mappings().all()
                        profiles[zone][probe.key] = normalise(rows)
            utc, london = profiles["UTC"], profiles["Europe/London"]
            assert utc["date_of_late_utc"] == london["date_of_late_utc"] == "2024-01-31"
            assert utc["date_of_late_utc_summer"] == "2024-07-31"
            assert london["date_of_late_utc_summer"] == "2024-08-01"
            assert utc["month_of_late_utc_summer"] == "2024-07-01"
            assert london["month_of_late_utc_summer"] == "2024-08-01"
            assert families_that_differ(_connection(utc), _connection(london), {TIME_ZONE}) == [TIME_ZONE]
            # PostgreSQL rounds this exact cast; truncating it as SQL Server
            # does is a different answer, not an acceptable precision loss.
            assert (await conn.execute(text("SELECT CAST(-2.5 AS INTEGER)"))).scalar_one() == -3
            assert (await conn.execute(text("SELECT CAST(TRUNC(-2.5) AS INTEGER)"))).scalar_one() == -2
            values = "(VALUES (1, 0, 1e16::float8), (2, 1, 1::float8), (3, 0, -1e16::float8)) AS t(ord, g, x)"
            source_avg = (await conn.execute(text(f"SELECT AVG(x) FROM (SELECT x FROM {values} ORDER BY ord) AS s"))).scalar_one()
            rolled_avg = (await conn.execute(text(f"SELECT SUM(s) / SUM(c) FROM (SELECT SUM(x) AS s, COUNT(*) AS c FROM {values} GROUP BY g) AS a"))).scalar_one()
            assert source_avg == 0
            assert rolled_avg == pytest.approx(1 / 3)
            same = _connection({})
            assert families_that_differ(same, same, {AVERAGE}, average_kinds={"float"}) == [AVERAGE]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bug12400_ramadan_transition_changes_source_and_pocket_date_buckets():
    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not url:
        pytest.skip("Requires disposable PostgreSQL provisioned by run-like-ci query-router")
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            profiles, buckets = {}, {}
            for zone in ("Africa/Casablanca", "Africa/Algiers"):
                await conn.execute(text("SELECT set_config('TimeZone', :zone, false)"), {"zone": zone})
                profiles[zone] = {}
                for probe in probes_for("postgresql"):
                    if probe.family == TIME_ZONE:
                        profiles[zone][probe.key] = normalise((await conn.execute(text(probe.sql))).mappings().all())
                buckets[zone] = str((await conn.execute(text(
                    "SELECT CAST(CAST('2024-03-31 23:30:00+00' AS TIMESTAMPTZ) AS DATE)"
                ))).scalar_one())
            source, pocket = profiles.values()
            # The old seasonal evidence really agrees on these two databases.
            assert all(source[k] == pocket[k] for k in source if k != "time_zone_calendar_2024")
            assert buckets == {"Africa/Casablanca": "2024-03-31", "Africa/Algiers": "2024-04-01"}
            assert families_that_differ(_connection(source), _connection(pocket), {TIME_ZONE}) == [TIME_ZONE]
            from src.routing.cross_connection_parity import parity_refusal
            from unittest.mock import AsyncMock, patch
            bound = SimpleNamespace(
                resolved_measures=[], resolved_dimensions=[], resolved_filters=[],
                dim_type_by_name={"event_ts": "timestamptz"},
                logical_query=SimpleNamespace(time_period_grains=[("month", "event_ts")]),
            )
            with patch("src.routing.cross_connection_parity.artifact_connections", AsyncMock(
                return_value=(_connection(source), _connection(pocket)),
            )):
                assert "time-sensitive" in await parity_refusal(bound, SimpleNamespace(), None, artifact_kind="pocket")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_old_overflow_profile_does_not_block_other_measured_families():
    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not url:
        pytest.skip("Requires disposable PostgreSQL provisioned by run-like-ci query-router")
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            value = (await conn.execute(text(
                "SELECT SUM(x) FROM (VALUES (9223372036854775807::BIGINT), (1::BIGINT)) AS t(x)"
            ))).scalar_one()
            assert str(value) == "9223372036854775808"
            source = {
                probe.key: normalise((await conn.execute(text(probe.sql))).mappings().all())
                for probe in probes_for("postgresql") if probe.family == TEXT
            }
            source["bigint_sum_overflow"] = "raises_on_overflow"
            target = {**source, "bigint_sum_overflow": str(value)}
            assert families_that_differ(_connection(source), _connection(target), {TEXT}) == []
            target["case_eq"] = "1"
            assert families_that_differ(_connection(source), _connection(target), {TEXT}) == [TEXT]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bug12402_case_sensitive_and_insensitive_text_aggregates_refuse_parity(monkeypatch):
    url = os.environ.get('TESSALLITE_VERSIONING_DB_URL')
    if not url:
        pytest.skip('Requires disposable PostgreSQL provisioned by run-like-ci query-router')
    from src.routing.cross_connection_parity import parity_refusal
    from unittest.mock import AsyncMock
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            # Transaction-local object on this runner's disposable database.
            collation = 'bug12402_' + uuid4().hex
            await conn.execute(text(
                f'CREATE COLLATION "{collation}" (provider = icu, locale = \'und-u-ks-level2\', deterministic = false)'
            ))
            profiles = []
            for name in ('C', collation):
                result = (await conn.execute(text(
                    f'SELECT MIN(x COLLATE "{name}"), MAX(x COLLATE "{name}"), '
                    f'(SELECT COUNT(DISTINCT y COLLATE "{name}") '
                    "FROM (VALUES ('a'), ('A'), ('B'), ('b')) AS d(y)) "
                    "FROM (VALUES ('a'), ('B')) AS t(x)"
                ))).one()
                profiles.append(result)
            assert profiles[0] == ('B', 'a', 4)
            assert profiles[1] == ('a', 'B', 2)
            from test_cross_connection_parity import CASE_SENSITIVE, CASE_INSENSITIVE, _avg_bound, _TypedDb, _artifact, _conn, SOURCE_ID, TARGET_CONN_ID
            source, target = _conn(SOURCE_ID, CASE_SENSITIVE), _conn(TARGET_CONN_ID, CASE_INSENSITIVE)
            monkeypatch.setattr('src.routing.cross_connection_parity.artifact_connections', AsyncMock(return_value=(source, target)))
            for stat in ('min', 'max', 'count_distinct'):
                bound, measure, _ = _avg_bound('text')
                measure.default_agg = stat
                assert 'text fields qty' in await parity_refusal(
                    bound, _artifact(), _TypedDb(target, measure, 'text'), artifact_kind='pocket',
                )
            await conn.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('artifact_kind', ['aggregate', 'pocket'])
@pytest.mark.parametrize('custom_collation', [True, False])
async def test_bug12476_imported_deployed_default_marker_requires_source_certification(
    tenant_schema_pool, artifact_kind, custom_collation,
):
    """A forged marker in a deployed version is never trusted; real discovery decides."""
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from shared.db.models import Project, ProjectConnection, ModelColumn, ModelVersion, DataTarget
    from shared.db.model_write_lock_guard import model_write_lock_exempt
    from shared.model_snapshot.rehydrator import import_model_snapshot
    from shared.model_snapshot.serialiser import SNAPSHOT_SCHEMA_VERSION, snapshot_model
    from shared.security.credential_crypto import encrypt_json
    from src.routing.cross_connection_parity import parity_refusal
    from src.semantic.snapshot_resolver import _build_shape
    from test_cross_connection_parity import CASE_SENSITIVE

    url = os.environ.get('TESSALLITE_VERSIONING_DB_URL')
    if not url:
        pytest.skip('Requires disposable PostgreSQL from run-like-ci query-router')
    engine = create_async_engine(url)
    physical_schema = 'collation_' + uuid4().hex
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{physical_schema}"'))
            await conn.execute(text(f'CREATE COLLATION "{physical_schema}".custom_ci '
                                    "(provider = icu, locale = 'und-u-ks-level2', deterministic = false)"))
            collation = f' COLLATE "{physical_schema}".custom_ci' if custom_collation else ''
            await conn.execute(text(f'CREATE TABLE "{physical_schema}".sales (region text{collation})'))
            await conn.execute(text(f'INSERT INTO "{physical_schema}".sales VALUES (\'East\'), (\'east\')'))
            assert (await conn.execute(text(f'SELECT COUNT(DISTINCT region) FROM "{physical_schema}".sales'))).scalar_one() == (1 if custom_collation else 2)
        async with tenant_schema_pool.schema(url) as metadata_schema:
            metadata_engine = create_async_engine(url, connect_args={'server_settings': {'search_path': metadata_schema}})
            try:
                async with async_sessionmaker(metadata_engine, expire_on_commit=False, info={"tenant_id": metadata_schema})() as db:
                    project_id, source_conn, target_conn = [uuid4() for _ in range(3)]
                    endpoint = make_url(url)
                    credentials = encrypt_json({'host': endpoint.host, 'port': endpoint.port or 5432,
                                                'database': endpoint.database, 'user': endpoint.username,
                                                'password': endpoint.password})
                    config = {PROFILE_CONFIG_KEY: {'version': PROFILE_VERSION, 'results': CASE_SENSITIVE}}
                    db.add(Project(id=project_id, slug='proof', display_name='Proof'))
                    await db.flush()
                    for ident in (source_conn, target_conn):
                        db.add(ProjectConnection(id=ident, project_id=project_id, display_name=str(ident),
                                                 connection_type='postgresql', encrypted_credentials=credentials, config=config))
                    await db.flush()
                    old_model, source_id, table_id, column_id, dim_id, group_id = [str(uuid4()) for _ in range(6)]
                    snapshot = {
                        'schema_version': SNAPSHOT_SCHEMA_VERSION,
                        'model': {'id': old_model, 'slug': 'forged', 'display_name': 'Forged'},
                        'data_sources': [{'id': source_id, 'model_id': old_model, 'display_name': 'Source',
                                          'source_type': 'postgresql', 'project_connection_id': str(source_conn)}],
                        'tables': [{'id': table_id, 'model_id': old_model, 'source_id': source_id,
                                    'physical_name': f'{physical_schema}.sales', 'alias': 'sales', 'display_name': 'Sales', 'table_type': 'fact'}],
                        'fact_groups': [{'id': group_id, 'model_id': old_model, 'name': 'Fact', 'slug': 'fact',
                            'table_bindings': [{'id': str(uuid4()), 'fact_group_id': group_id, 'model_table_id': table_id}]}],
                        'columns': [{'id': column_id, 'model_table_id': table_id, 'column_name': 'region',
                                     'data_type': 'text', 'source_collation': '__database_default__'}],
                        'dimensions': [{'id': dim_id, 'model_id': old_model, 'name': 'region', 'source_column_id': column_id}],
                    }
                    model, _ = await import_model_snapshot(snapshot, db, project_id=project_id,
                        target_slug='forged', target_display_name='Forged',
                        connection_mapping={str(source_conn): str(source_conn)}, is_admin=False)
                    await db.commit()
                    async with model_write_lock_exempt(db, 'test: publish imported snapshot to serving pointer'):
                        published = await snapshot_model(model.id, db)
                        # An import no longer keeps the marker; a version deployed before that still has it.
                        assert published['columns'][0]['source_collation'] == '__unknown__'
                        published['columns'][0]['source_collation'] = '__database_default__'
                        version = ModelVersion(model_id=model.id, version_number=1, snapshot_json=published, created_by='test')
                        db.add(version)
                        target = DataTarget(model_id=model.id, project_connection_id=target_conn,
                                            target_type='postgresql', display_name='Target', config={})
                        db.add(target)
                        await db.flush()
                        model.deployed_version_id = version.id
                        model.deploy_epoch = 1
                        await db.commit()
                    shape = _build_shape(model.id, published)
                    dimension = shape.dimensions[0]
                    bound = SimpleNamespace(model=model, deployed_shape=shape,
                        resolved_dimensions=[dimension], resolved_dimensions_by_name={'region': dimension},
                        dim_type_by_name={'region': 'text'}, resolved_measures=[], resolved_filters=[],
                        logical_query=SimpleNamespace(order_by=[]))
                    artifact = SimpleNamespace(model_id=model.id, target_id=target.id)
                    reason = await parity_refusal(bound, artifact, db, artifact_kind=artifact_kind)
                    assert (reason is not None) is custom_collation
                    if custom_collation:
                        assert 'own column collation' in reason
                    # A draft edit cannot certify the published physical column.
                    async with model_write_lock_exempt(db, 'test: draft metadata edit'):
                        live_column = await db.get(ModelColumn, dimension.source_column_id)
                        live_column.source_collation = '__database_default__'
                        await db.commit()
                    assert await parity_refusal(bound, artifact, db, artifact_kind=artifact_kind) == reason
            finally:
                await metadata_engine.dispose()
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{physical_schema}" CASCADE'))
        await engine.dispose()
