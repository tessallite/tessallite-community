"""Typed preview boundaries through the actual router HTTP bridge."""
import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from datetime import UTC, date, datetime, time
from decimal import Decimal
import os
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode
from uuid import UUID, uuid4

import pytest
from sqlalchemy.engine import make_url

from shared.typed_member_ref import encode_member_key_token, encode_jsonb_member_key_token
from src.api import hierarchies
from src.deployed_metadata import DeployedFamily
from ._hierarchy_preview_harness import entered, get_preview, make_levels, make_resolved, preview_patches
from .conftest import TEST_MODEL_ID, make_mock_db
from .result_fakes import FakeResult


@pytest.fixture
def pg():
    import psycopg2
    from psycopg2 import sql
    from psycopg2.extras import register_default_jsonb

    raw = os.environ.get('TESSALLITE_VERSIONING_DB_URL')
    if not raw:
        pytest.skip('requires explicit disposable PostgreSQL URL')
    url = make_url(raw)
    conn = psycopg2.connect(host=url.host, port=url.port or 5432,
        dbname=url.database, user=url.username, password=url.password)
    conn.autocommit = True
    register_default_jsonb(conn, loads=lambda value: value)
    schema = 'g13_preview_' + uuid4().hex
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
            cursor.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(schema)))
        yield conn
    finally:
        try:
            with conn.cursor() as cursor:
                cursor.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(schema)))
        finally:
            conn.close()


@contextmanager
def router_http(monkeypatch, response):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append(body)
            result = response(body)
            payload = json.dumps(result, default=lambda value: (
                value.isoformat() if isinstance(value, (date, datetime, time)) else str(value)
            )).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(hierarchies.settings, 'QUERY_ROUTER_URL', f'http://127.0.0.1:{server.server_port}')
    try:
        yield calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def pg_response(conn, sql):
    with conn.cursor() as cursor:
        cursor.execute(sql)
        columns = [column.name for column in cursor.description]
        column_types = {
            1082: 'DATE', 1083: 'TIME', 1114: 'TIMESTAMP', 1184: 'TIMESTAMPTZ',
            1266: 'TIMETZ', 2950: 'UUID', 3802: 'JSONB',
        }
        return {'columns': columns,
                'column_types': {column.name: column_types.get(column.type_code, 'TEXT')
                                 for column in cursor.description},
                'rows': [dict(zip(columns, row)) for row in cursor.fetchall()]}


def route_patches(hid, *, count=3, caption_dim=None, key_types=None, deployment=None,
                  connection=None, calculated_level=None):
    levels = make_levels(count)
    if calculated_level is not None:
        levels[calculated_level].key_attribute_source = 'user_defined_attribute'
    types_by_id = dict(zip(
        (level.key_attribute_id for level in levels),
        key_types or ('JSONB',) * count,
        strict=True,
    ))

    source_id = uuid4()
    mock_db = None
    if connection is not None and deployment is None:
        mock_db = make_mock_db()
        mock_db.execute.return_value = FakeResult([(source_id, connection.connection_type)])

    async def attribute(*args, attribute_id, **kwargs):
        result = make_resolved()
        result.ref.data_type = types_by_id[attribute_id]
        result.table.source_id = source_id
        return result

    dims = ['Root', 'Parent', 'Key'][-count:]
    patches = [p for p in preview_patches(
        routed=None, persona=None, levels=levels, hierarchy_id=hid,
        level_dims=dims, resolve_attribute=attribute, mock_db=mock_db,
    ) if p.attribute not in {'_execute_via_router', '_resolve_level_caption_dimension_name'}]
    if deployment is None:
        async def level_caption(db, *, model_id, level):
            return caption_dim if level.id == levels[-1].id else None

        return patches + [
            patch.object(hierarchies, '_resolve_level_caption_dimension_name', level_caption),
        ]

    version, connector = deployment
    table_id, caption_id = str(uuid4()), str(uuid4())
    hierarchy = {
        'id': str(hid), 'model_id': str(TEST_MODEL_ID), 'name': 'Time',
        'levels': [{'hierarchy_id': str(hid), **vars(level)} for level in levels],
    }
    hierarchy['levels'][-1]['attributes'] = [{'role': 'display', 'attribute_id': caption_id,
                                             'attribute_source': 'physical_column'}]
    dimensions = [{'id': str(uuid4()), 'name': caption_dim, 'source_column_id': str(caption_id)}]
    columns, attributes = [], []
    for dim, level in zip(dims, levels, strict=True):
        attr = level.key_attribute_id
        if level.key_attribute_source == 'user_defined_attribute':
            reference = 'user_defined_attribute_id'
            attributes.append({'id': str(attr), 'table_id': table_id, 'output_data_type': types_by_id[attr]})
        else:
            reference = 'source_column_id'
            columns.append({'id': str(attr), 'model_table_id': table_id, 'data_type': types_by_id[attr]})
        dimensions.append({'id': str(uuid4()), 'name': dim, reference: str(attr)})
    catalogue = DeployedFamily(
        rows={str(hid): hierarchy}, published_at=datetime.now(UTC), deployed_version_id=version,
        snapshot={
            'columns': columns,
            'user_defined_attributes': attributes,
            'dimensions': dimensions,
            'tables': [{'id': table_id, 'source_id': str(source_id)}],
        },
        table_connectors={table_id: connector},
    )
    surface = {'hierarchies': [str(hid)], 'dimensions': [row['id'] for row in dimensions],
               'persona_id': None, 'deployed_version_id': version}
    return [p for p in patches if p.attribute != 'catalogue_surface'] + [
        patch.object(hierarchies, 'catalogue_surface', AsyncMock(return_value=surface)),
        patch.object(hierarchies, 'catalogue_snapshot', AsyncMock(return_value=catalogue)),
    ]


@pytest.mark.asyncio
async def test_exact_preview_preserves_typed_coordinate_and_sibling_ordinal(client, monkeypatch, pg):
    """Cover Bug-16722 through the existing preview API and source ordering."""
    with pg.cursor() as cursor:
        cursor.execute('CREATE TABLE modely ("Root" jsonb, "Parent" jsonb, "Key" jsonb, "Display" text)')
        cursor.execute("""
            INSERT INTO modely
            SELECT '2025'::jsonb, '9'::jsonb, to_jsonb(i), 'Day ' || i
            FROM generate_series(1, 12) AS i
        """)
        cursor.execute("""
            INSERT INTO modely VALUES
                ('2025', '9', '"12"', 'Text day'),
                ('"2025"', '9', '12', 'Other year'),
                ('2025', '"9"', '12', 'Other month'),
                ('2025', '" "', '12', 'Space key')
        """)
    hid = uuid4()
    with router_http(monkeypatch, lambda body: pg_response(pg, body['raw_query'])):
        with entered(route_patches(hid, caption_dim='Display')):
            for path, caption, ordinal in [
                ([2025, 9, 12], 'Day 12', 12),
                ([2025, 9, '12'], 'Text day', 0),
                (['2025', 9, 12], 'Other year', 0),
                ([2025, '9', 12], 'Other month', 0),
                ([2025, ' ', 12], 'Space key', 0),
            ]:
                query = urlencode({
                    'member_path': [encode_member_key_token(key) for key in path],
                    'sample_size': 10, 'include_level_counts': 'false', 'expand_level': 2,
                }, doseq=True)
                response = await get_preview(client, hid, query)
                assert response.status_code == 200, response.text
                member, = response.json()['members']
                assert member['value_path'] == path
                assert member['caption'] == caption
                assert member['member_ordinal'] == ordinal
            query = urlencode({
                'member_path': [encode_member_key_token(key) for key in [2025, 9, date(2026, 1, 12)]],
                'sample_size': 10, 'include_level_counts': 'false', 'expand_level': 2,
            }, doseq=True)
            response = await get_preview(client, hid, query)
            assert response.status_code == 200, response.text
            assert response.json()['members'] == []
            assert not response.json()['warnings']


@pytest.mark.asyncio
@pytest.mark.parametrize('key_types,path,legacy_path,wrong_path,path_types', [
    (('INTEGER', 'BOOLEAN', 'DATE'), [12, True, date(2026, 1, 12)],
     ['12', 'true', '2026-01-12'], ['12', 'true', '2026-01-12'],
     [None, None, 'date']),
    (('UUID', 'TIME', 'TIMESTAMP'),
     [UUID(int=1), time(12, 34, 56), datetime(2026, 1, 12)],
     [str(UUID(int=1)), '12:34:56', '2026-01-12 00:00:00'],
     [str(UUID(int=1)), '12:34:56', date(2026, 1, 12)],
     ['uuid', 'time', 'timestamp']),
    (('TEXT', 'BOOLEAN', 'INTEGER'), ['12', True, 12],
     ['12', 'true', '12'], [12, 1, True],
     [None, None, None]),
])
async def test_exact_preview_matches_each_declared_key_type(
    client, monkeypatch, pg, key_types, path, legacy_path, wrong_path, path_types,
):
    """Cover Bug-16736 at the root, parent and leaf through the preview API."""
    root_type, parent_type, leaf_type = key_types
    with pg.cursor() as cursor:
        cursor.execute(
            f'CREATE TABLE modely ("Root" {root_type}, "Parent" {parent_type}, "Key" {leaf_type})'
        )
        cursor.execute('INSERT INTO modely VALUES (%s, %s, %s)', legacy_path)

    hid = uuid4()
    params = {'sample_size': 10, 'include_level_counts': 'false', 'expand_level': 2}
    with router_http(monkeypatch, lambda body: pg_response(pg, body['raw_query'])), entered(
        route_patches(hid, key_types=key_types),
    ):
        query = urlencode({**params, 'ancestor_keys': legacy_path[0], 'parent_key': legacy_path[1]})
        response = await get_preview(client, hid, query)
        assert response.status_code == 200, response.text
        member, = response.json()['members']
        assert member['value_type'] == path_types[-1]

        async def exact(coordinate):
            query = urlencode({**params, 'member_path': [
                encode_member_key_token(key, force_typed=True) for key in coordinate
            ]}, doseq=True)
            response = await get_preview(client, hid, query)
            assert response.status_code == 200, response.text
            assert not response.json()['warnings']
            return response.json()['members']

        member, = await exact(path)
        expected_path = [
            key.isoformat() if isinstance(key, (date, time)) else str(key)
            if isinstance(key, UUID) else key for key in path
        ]
        assert member['value_path'] == expected_path
        assert member['value_path_types'] == path_types
        assert member['member_ordinal'] == 0
        for position, wrong_key in enumerate(wrong_path):
            wrong_coordinate = path.copy()
            wrong_coordinate[position] = wrong_key
            assert await exact(wrong_coordinate) == [], wrong_coordinate

        for typed_keys in (False, True):
            query = urlencode({
                **params,
                'ancestor_keys': encode_member_key_token(wrong_path[0], force_typed=True),
                'parent_key': encode_member_key_token(path[1]),
                'typed_keys': str(typed_keys).lower(),
            })
            response = await get_preview(client, hid, query)
            assert response.status_code == 200, response.text
            assert response.json()['members'] == []
            assert not response.json()['warnings']


@pytest.mark.asyncio
@pytest.mark.parametrize('declaration,key,connector', [
    ('timestamp(6) without time zone', datetime(2026, 1, 12, 9, 8, 12), None),
    ('timestamp(6) with time zone', datetime.fromisoformat('2026-01-12T09:08:12+05:30'), None),
    ('time(6) without time zone', time(9, 8, 12), None),
    ('time(6) with time zone', time.fromisoformat('09:08:12+05:30'), None),
    ('timestamp(6) with time zone', datetime.fromisoformat('2026-01-12T09:08:12+05:30'), 'bigquery'),
])
async def test_exact_preview_preserves_temporal_awareness(
    client, monkeypatch, pg, declaration, key, connector,
):
    """Resolve only a member with the requested temporal type and value (Bug-16744)."""
    zone = time.fromisoformat('00:00:00+05:30').tzinfo
    incompatible = key.replace(tzinfo=zone if key.utcoffset() is None else None)
    tag = 'timestamp' if isinstance(key, datetime) else 'time'
    with pg.cursor() as cursor:
        cursor.execute("SET TIME ZONE INTERVAL '+05:30' HOUR TO MINUTE")
        cursor.execute(
            f'CREATE TABLE modely ("Root" {declaration}, "Parent" {declaration}, '
            f'"Key" {declaration}, "Display" text)'
        )
        cursor.executemany('INSERT INTO modely VALUES (%s, %s, %s, %s)', [
            (key.isoformat(), key.isoformat(), key.replace(second=i).isoformat(), f'Member {i}')
            for i in range(13)
        ])
        cursor.execute('SELECT CAST("Root" AS varchar) FROM modely LIMIT 1')
        legacy_key, = cursor.fetchone()

    hid = uuid4()
    params = {'sample_size': 10, 'include_level_counts': 'false', 'expand_level': 2}
    token = encode_member_key_token(key)
    wrong = encode_member_key_token(incompatible)
    version = str(uuid4()) if connector else None
    # BigQuery's bare TIMESTAMP describes the aware domain represented by
    # PostgreSQL timestamptz at this test's source boundary.
    key_types = ('TIMESTAMP' if connector else declaration,) * 3

    def response_for(body):
        return {**pg_response(pg, body['raw_query']), 'executed_deployed_version_id': version}

    with router_http(monkeypatch, response_for), entered(
        route_patches(hid, caption_dim='Display', key_types=key_types,
                      deployment=(version, connector) if connector else None),
    ):
        async def preview(**filters):
            response = await get_preview(client, hid, urlencode({**params, **filters}, doseq=True))
            assert response.status_code == 200, response.text
            assert not response.json()['warnings']
            return response.json()['members']

        first_page = await preview(ancestor_keys=legacy_key, parent_key=legacy_key)
        assert [member['caption'] for member in first_page] == [f'Member {i}' for i in range(10)]
        member, = await preview(member_path=[token] * 3)
        assert member['value_path'] == [key.isoformat()] * 3
        assert member['value_path_types'] == [tag] * 3
        assert member['caption'] == 'Member 12'
        assert member['member_ordinal'] == 12

        for coordinate in ([wrong, token, token], [token, wrong, token], [token, token, wrong]):
            assert await preview(member_path=coordinate) == [], coordinate
        assert await preview(ancestor_keys=wrong, parent_key=token) == []
        assert await preview(ancestor_keys=token, parent_key=wrong) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('zone', [None, 'UTC', 'America/New_York'])
@pytest.mark.parametrize('deployed', [False, True])
async def test_spark_preview_round_trips_discovered_timestamp_paths(
    client, monkeypatch, zone, deployed,
):
    from cryptography.fernet import Fernet

    from shared.config.settings import get_settings
    from shared.connector_qualify import transpile_preview_sql
    from shared.security.credential_crypto import encrypt_json
    from shared.source_executor import execute_routed_query

    host = os.environ.get('ACCEPTANCE_SPARK_HOST')
    if not host:
        pytest.skip('requires the isolated Spark Thrift source')
    monkeypatch.setattr(get_settings(), 'CREDENTIAL_ENCRYPTION_KEY', Fernet.generate_key().decode())
    connector = 'hadoop_spark'
    connection = SimpleNamespace(
        id=uuid4(), connection_type=connector, config={'time_zone': zone},
        encrypted_credentials=encrypt_json({
            'host': host, 'port': int(os.environ.get('ACCEPTANCE_SPARK_PORT', '10000')),
        }),
    )
    # A private in-query fixture lets the six sessions share the native rig.
    # The last child sorts beyond the preview cap under the selected branch.
    source = """
        WITH modely AS (
            SELECT TIMESTAMP '2026-01-12T09:08:00Z' AS Root,
                   TIMESTAMP '2026-01-12T10:08:00Z' AS Parent,
                   TIMESTAMP '2026-01-12T11:08:00Z' + i * INTERVAL 1 SECOND AS Key,
                   CONCAT('Member ', i) AS Display
            FROM range(13) AS r(i)
            UNION ALL
            SELECT TIMESTAMP '2026-01-13T09:08:00Z',
                   TIMESTAMP '2026-01-12T10:08:00Z',
                   TIMESTAMP '2026-01-12T11:08:12Z', 'Other root'
            UNION ALL
            SELECT TIMESTAMP '2026-11-01T05:30:00Z', TIMESTAMP '2026-11-01T05:45:00Z',
                   TIMESTAMP '2026-11-01T05:50:00.123456Z', 'First occurrence'
            UNION ALL
            SELECT TIMESTAMP '2026-11-01T06:30:00Z', TIMESTAMP '2026-11-01T06:45:00Z',
                   TIMESTAMP '2026-11-01T06:50:00.123456Z', 'Second occurrence'
        )
    """
    version = str(uuid4()) if deployed else None

    def response_for(body):
        sql = source + transpile_preview_sql(connector, body['raw_query'])
        rows, _, _ = asyncio.run(execute_routed_query(connection, sql, member_timestamp_identity=True))
        types = dict.fromkeys(('Root', 'Parent', 'Key'), 'TIMESTAMP')
        return {'rows': rows, 'column_types': types, 'executed_deployed_version_id': version}

    hid = uuid4()
    with router_http(monkeypatch, response_for), entered(
        route_patches(hid, caption_dim='Display', key_types=('TIMESTAMP',) * 3,
                      deployment=(version, connector) if deployed else None,
                      connection=connection, calculated_level=1),
    ):
        async def preview(level, sample_size=10, **filters):
            response = await get_preview(client, hid, urlencode({
                'sample_size': sample_size, 'include_level_counts': 'false',
                'expand_level': level, **filters,
            }, doseq=True))
            assert response.status_code == 200, response.text
            assert not response.json()['warnings'], response.text
            return response.json()['members']

        def token(value):
            return encode_member_key_token(datetime.fromisoformat(value))

        root, other_root, first_overlap, second_overlap = await preview(0)
        assert root['value_type'] == other_root['value_type'] == 'timestamp'
        root_time = datetime.fromisoformat(root['value'])
        if zone == 'America/New_York':
            assert root_time.hour == 4
        assert root_time == datetime(2026, 1, 12, 9, 8, tzinfo=UTC)
        parent, = await preview(1, parent_key=token(root['value']))
        path_filters = {'ancestor_keys': token(root['value']), 'parent_key': token(parent['value'])}
        first_page = await preview(2, **path_filters)
        assert [member['caption'] for member in first_page] == [f'Member {i}' for i in range(10)]
        siblings = await preview(2, sample_size=13, **path_filters)
        leaf = siblings[-1]
        assert leaf['caption'] == 'Member 12'
        values = [root['value'], parent['value'], leaf['value']]
        path = [token(value) for value in values]
        member, = await preview(2, member_path=path)
        assert member['value_path'] == values
        assert member['value_path_types'] == ['timestamp'] * 3
        assert member['member_ordinal'] == 12
        assert member['caption'] == leaf['caption']

        for index, value in enumerate(values):
            key = datetime.fromisoformat(value)
            wrong = key.replace(tzinfo=None)
            mismatched = path.copy()
            mismatched[index] = encode_member_key_token(wrong)
            assert await preview(2, member_path=mismatched) == []

        if zone == 'America/New_York':
            assert first_overlap['caption'] == second_overlap['caption'] == '2026-11-01 01:30:00'
        for offset, (overlap, caption) in enumerate((
            (first_overlap, 'First occurrence'), (second_overlap, 'Second occurrence'),
        )):
            instant = datetime.fromisoformat(overlap['value'])
            assert instant == datetime(2026, 11, 1, 5 + offset, 30, tzinfo=UTC)
            root_key = token(overlap['value'])
            parent, = await preview(1, parent_key=root_key)
            leaf, = await preview(2, ancestor_keys=root_key, parent_key=token(parent['value']))
            path = [root_key, token(parent['value']), token(leaf['value'])]
            restored, = await preview(2, member_path=path)
            assert restored['caption'] == leaf['caption'] == caption
            assert restored['value_path'] == [overlap['value'], parent['value'], leaf['value']]
            assert datetime.fromisoformat(leaf['value']) == datetime(
                2026, 11, 1, 5 + offset, 50, 0, 123456, tzinfo=UTC,
            )
            assert await preview(1, parent_key=encode_member_key_token(instant.replace(tzinfo=None))) == []
            editor_parent, = await preview(1, parent_key=overlap['key_value'])
            assert editor_parent['value'] == parent['value']

        if zone == 'America/New_York' and deployed:
            rows, _, columns = await execute_routed_query(
                connection,
                "SELECT CAST(NULL AS TIMESTAMP) AS value, "
                "TIMESTAMP '2026-11-01T06:30:00.123456Z' AS value, "
                "TIMESTAMP_NTZ '2026-11-01T01:30:00.123456' AS value, "
                "current_timezone() AS session_zone",
                member_timestamp_identity=True,
            )
            assert columns == ['value', 'value_1', 'value_2', 'session_zone']
            assert rows == [{
                'value': None,
                'value_1': datetime(2026, 11, 1, 6, 30, 0, 123456, tzinfo=UTC),
                'value_2': datetime(2026, 11, 1, 1, 30, 0, 123456),
                'session_zone': zone,
            }]


@pytest.mark.asyncio
@pytest.mark.parametrize('typed_keys', [False, True])
async def test_parent_and_ancestor_predicates_select_exact_branch(client, monkeypatch, pg, typed_keys):
    with pg.cursor() as cursor:
        cursor.execute('CREATE TABLE modely ("Root" jsonb, "Parent" jsonb, "Key" jsonb)')
        root_keys = ['1', '"1"', 'true', '{"r":1}', '[1]']
        parent_keys = ['1', '"1"', 'false', '{"p":1}', '[2]']
        root_keys += [json.dumps(key) for key in root_keys[2:]]
        parent_keys += [json.dumps(key) for key in parent_keys[2:]]
        parent_keys.append(json.dumps(" "))
        for root in root_keys:
            for parent in parent_keys:
                cursor.execute('INSERT INTO modely VALUES (%s::jsonb, %s::jsonb, %s::jsonb)',
                    (root, parent, json.dumps({'root': json.loads(root), 'parent': json.loads(parent)})))
    try:
        with router_http(monkeypatch, lambda body: pg_response(pg, body['raw_query'])):
            for root_text in root_keys:
                for parent_text in parent_keys:
                    root, parent = json.loads(root_text), json.loads(parent_text)
                    hid = uuid4()
                    query = urlencode({'sample_size': 50, 'include_level_counts': 'false',
                        'expand_level': 2, 'parent_key': encode_member_key_token(parent) if typed_keys else parent_text,
                        'ancestor_keys': encode_member_key_token(root) if typed_keys else root_text,
                        'typed_keys': str(typed_keys).lower()})
                    with entered(route_patches(hid)):
                        response = await get_preview(client, hid, query)
                    assert response.status_code == 200, response.text
                    member, = response.json()['members']
                    assert encode_jsonb_member_key_token(json.loads(member['value'])) == encode_jsonb_member_key_token({'root': root, 'parent': parent})
    finally:
        with pg.cursor() as cursor:
            cursor.execute('DROP TABLE modely')


@pytest.mark.asyncio
@pytest.mark.parametrize('data_type,display', [
    *[('JSONB', value) for value in ['null', '"caption"', '{"b":2,"a":1}', '[1,"a"]', None]],
    ('TIMESTAMP', datetime(2026, 1, 1, 12, 34, 56)),
    ('TIMESTAMP', None),
    ('TIMESTAMP', datetime(2026, 1, 1, 12, 34, 56, 120000)),
    ('TIMESTAMPTZ', datetime.fromisoformat('2026-01-01T12:34:56+00:00')),
    ('TIMESTAMPTZ', datetime.fromisoformat('2026-01-01T12:34:56.120000+01:30')),
])
@pytest.mark.parametrize('display_is_key', [False, True])
async def test_member_caption_keeps_source_text_separate_from_key(
    client, monkeypatch, pg, data_type, display, display_is_key,
):
    from shared.semantic.hierarchy_resolver import effective_member_caption_sql

    fallback_key = '{"key":1}' if data_type == 'JSONB' else datetime(2026, 1, 2, 12, 34, 56)
    key = display if display_is_key else fallback_key
    # SQL NULL keys are intentionally not previewed; use a non-null key for
    # the SQL NULL display fallback case.
    if key is None:
        key = fallback_key
    with pg.cursor() as cursor:
        cursor.execute(f'CREATE TABLE modely ("Parent" jsonb, "Key" {data_type}, "Display" {data_type})')
        cursor.execute(f'INSERT INTO modely VALUES (%s::jsonb, %s::{data_type}, %s::{data_type})', ('1', key, display))
    try:
        caption_dim = 'Key' if display_is_key else 'Display'
        expected = pg_response(pg, 'SELECT ' + effective_member_caption_sql(
            f'"{caption_dim}"', '"Key"', caption_data_type=data_type, key_data_type=data_type,
        ) + ' AS caption FROM modely')['rows'][0]['caption']
        hid = uuid4()
        with router_http(monkeypatch, lambda body: pg_response(pg, body['raw_query'])) as calls:
            with entered(route_patches(hid, count=2, caption_dim=caption_dim)):
                response = await get_preview(client, hid,
                    'sample_size=10&include_level_counts=false&include_key_path=true&expand_level=1')
        assert response.status_code == 200, response.text
        assert calls and all(call['force_route'] == 'source' for call in calls)
        member, = response.json()['members']
        assert member['caption'] == expected
        assert 'JSON_NULL_MEMBER' not in response.text
    finally:
        with pg.cursor() as cursor:
            cursor.execute('DROP TABLE modely')


@pytest.mark.asyncio
@pytest.mark.parametrize('shared', [False, True])
async def test_bug12754_history_health_consumes_structured_router_keys(monkeypatch, shared):
    from src.api.hierarchy_history_check import check_period_history, SHORT_HISTORY, UNMATCHED
    from .test_hierarchy_history_check import _hierarchy, _basis

    rows = [
        {'year': '{"y":2025}', 'month': 'true', 'first_date': '2025-10-01'},
        {'year': '{"y":2025}', 'month': '1', 'first_date': '2025-11-01'},
        {'year': '[2026]', 'month': 'false', 'first_date': '2026-01-01'},
        {'year': '[2026]', 'month': 'true' if shared else '0', 'first_date': '2026-02-01'},
    ]
    hierarchy, levels = _hierarchy()
    basis = AsyncMock(side_effect=[_basis('year'), _basis('month')])
    with router_http(monkeypatch, lambda body: {
        'column_types': {'year': 'JSONB', 'month': 'JSONB'}, 'rows': rows,
    }) as calls, patch('src.api.hierarchy_key_encoding_check.deployed_level_basis', basis), \
            patch('src.deployed_metadata.deployed_family', AsyncMock(return_value=SimpleNamespace(snapshot={}))):
        issues = await check_period_history(AsyncMock(), hierarchy, levels,
            model_slug='modely', bearer='token', persona_id=None, run=True)
    assert len(calls) == 1 and calls[0]['client_kind'] == 'hierarchy_preview'
    issue, = issues
    assert issue['issue_type'] == (SHORT_HISTORY if shared else UNMATCHED)
    if shared:
        assert issue['detail']['members_at_risk'] == 1
    else:
        assert issue['detail']['members_seen'] == 4
    assert issue['detail']['parents_seen'] == 2


@pytest.mark.parametrize('data_type,value', [
    ('BOOLEAN', False),
    ('NUMERIC', Decimal('1.250')),
    ('DATE', date(2026, 1, 1)),
    ('TIMESTAMPTZ', datetime.fromisoformat('2026-01-01T12:34:56+01:00')),
    ('TIME', time(12, 34, 56)),
    ('UUID', UUID(int=1)),
])
def test_bug12752_native_parent_tokens_keep_source_comparison(pg, data_type, value):
    from src.api.hierarchies import _preview_member_sql

    with pg.cursor() as cursor:
        cursor.execute(f'CREATE TABLE modely ("Parent" {data_type}, "Key" text)')
        try:
            text = value.isoformat() if hasattr(value, 'isoformat') else str(value)
            cursor.execute('INSERT INTO modely VALUES (%s, %s)', (text, 'selected'))
            sql = _preview_member_sql('modely', key_dimensions=['Key'], caption_dimension=None,
                filters=[('Parent', encode_member_key_token(value))], limit=10,
                dimension_types={'Parent': data_type})
            cursor.execute(sql)
            assert cursor.fetchall() == [('selected', 'selected')]
        finally:
            cursor.execute('DROP TABLE modely')
