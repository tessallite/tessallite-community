"""Test-only process bridge to the real router for named-set service tests.

The services each own a package named ``src``. Only their HTTP seam is
replaced by this pipe; parsing, binding, security, routing, rewriting and
source/runtime execution all run in the router process against the caller's
disposable PostgreSQL fixture.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from threading import Event, get_ident
import uuid


release_stalled_preparation = Event()


def stall_named_set_preparation(prepare, started, name, ns, *args, **kwargs):
    if ns.name == name:
        (started / f"{os.getpid()}-{get_ident()}").touch()
        release_stalled_preparation.wait(20)
    return prepare(ns, *args, **kwargs)


def unresponsive_named_set_preparation(prepare, name, ns, *args, **kwargs):
    if ns.name == name:
        import signal
        import time

        previous = signal.signal(signal.SIGALRM, signal.SIG_IGN)
        try:
            time.sleep(20)
        finally:
            signal.signal(signal.SIGALRM, previous)
    return prepare(ns, *args, **kwargs)


def unavailable_mdx_parser(*_args, **_kwargs):
    from shared.semantic.ts_mdx_parser import MDXParserUnavailableError

    raise MDXParserUnavailableError("Parser is unavailable")


_ROUTER = r'''
import asyncio, json, os, sys, uuid
from contextlib import asynccontextmanager
import pytest
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from shared.auth.middleware import CurrentUser
from shared.db.models import Persona
from shared.db.runtime import close_runtime_database
from shared.security.predicate_compiler import Principal
from shared.source_pool import close_all_pools, reset_pool_manager_state
from src.api import routes
from src.api import named_list_binding
from src.api.routes import BatchExplainRequest, ExecuteRequest, _handle_execute, _handle_explain
from src.semantic.snapshot_resolver import reset_request_pins

async def main():
    config = json.loads(sys.argv[1])
    tenant_id = config['tenant_id']
    engine = create_async_engine(os.environ['TESSALLITE_VERSIONING_DB_URL'],
        connect_args={'server_settings': {'search_path': config['schema']}})
    factory = async_sessionmaker(engine, expire_on_commit=False,
        info={'tenant_id': tenant_id})

    async def tenant_db(_tenant):
        async with factory() as db:
            yield db

    routes._owner_db_session.get_tenant_db = tenant_db
    named_list_binding.isolated_tenant_session = asynccontextmanager(tenant_db)
    user = CurrentUser(user_id='named-set-user', tenant_id=tenant_id,
        email='named-set@example.test', role='tenant_admin', roles=['tenant_admin'])
    principal = Principal(user_identity=user.email, roles=frozenset({'tenant_admin'}))
    try:
        print('ready', flush=True)
        while line := await asyncio.to_thread(sys.stdin.readline):
            body = json.loads(line)
            try:
                reset_request_pins()
                if body.pop('_reset_pools', False):
                    await close_all_pools()
                    reset_pool_manager_state()
                    print(json.dumps({'result': 'ok'}), flush=True)
                    continue
                if body.pop('_field_surface', False):
                    from src.api.query_contracts import CatalogueFieldSurface
                    result = await routes.model_field_surface(current_user=user, **body)
                    print(json.dumps({'result': CatalogueFieldSurface.model_validate(result).model_dump(mode='json')}), flush=True)
                    continue
                if 'statements' in body:
                    result = await routes.explain_batch(BatchExplainRequest(**body), user)
                    print(json.dumps({'result': result.model_dump(mode='json')}), flush=True)
                    continue
                async with factory() as db:
                    persona_id = body.get('persona_id')
                    persona = await db.get(Persona, uuid.UUID(persona_id)) if persona_id else None
                    if body.pop('_explain', False):
                        result = await _handle_explain(ExecuteRequest(**body), db,
                            current_user=user, principal=principal, persona_id=persona_id, persona=persona)
                    else:
                        result = await _handle_execute(ExecuteRequest(**body), db,
                            user_identity=user.email, current_user=user, principal=principal,
                            persona_id=persona_id, persona=persona, tenant_id=user.tenant_id,
                            service_scope_verified=True)
                    await db.commit()
                    packet = {'result': result.model_dump(mode='json')}
            except Exception as exc:
                packet = {'error': str(getattr(exc, 'detail', exc)),
                    'status': getattr(exc, 'status_code', None)}
            print(json.dumps(packet), flush=True)
    finally:
        await close_all_pools()
        await close_runtime_database()
        await engine.dispose()

asyncio.run(main())
'''


async def _await_startup(process, service):
    # Finish imports before starting the next interpreter or timing a query.
    try:
        ready = await asyncio.wait_for(process.stdout.readline(), 45)
    except TimeoutError as exc:
        raise AssertionError(f"{service} process timed out during startup") from exc
    if ready != b"ready\n":
        raise AssertionError(f"{service} process failed to signal readiness")


@asynccontextmanager
async def router_queries(schema: str, model_id, *, tenant_id: str | None = None):
    import pytest
    from shared.tests.real_pg import registered_tenant_authority, require_real_pg_urls

    url, = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    async with AsyncExitStack() as stack:
        if tenant_id is None:
            patch = stack.enter_context(pytest.MonkeyPatch.context())
            tenant_id = await stack.enter_async_context(registered_tenant_authority(url, patch))
        yield await stack.enter_async_context(_router_queries(schema, model_id, url, tenant_id))


@asynccontextmanager
async def _router_queries(schema: str, model_id, system_url: str, tenant_id: str):
    router = Path(__file__).resolve().parents[2] / "services" / "query-router"
    errors = tempfile.TemporaryFile()
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _ROUTER, json.dumps({"schema": schema, "tenant_id": tenant_id}), cwd=router,
        env={**os.environ, "PYTHONPATH": str(router.parents[1]), "SYSTEM_DATABASE_URL": system_url},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=errors,
    )
    calls = []
    # One router process answers one line at a time; concurrent callers queue.
    turn = asyncio.Lock()

    async def _send(body):
        async with turn:
            process.stdin.write((json.dumps(body) + "\n").encode())
            await process.stdin.drain()
            line = await asyncio.wait_for(process.stdout.readline(), 45)
        if not line:
            errors.seek(0)
            diagnostic = errors.read().decode()
            for key in ("TESSALLITE_VERSIONING_DB_URL", "RUNTIME_DATABASE_URL"):
                diagnostic = diagnostic.replace(os.environ.get(key, "<unset>"), "<protected DSN>")
            raise AssertionError(f"Router process exited before replying: {diagnostic}")
        return json.loads(line)

    async def exchange(body):
        calls.append(body)
        return await _send(body)

    async def reset_pools() -> None:
        packet = await _send({"_reset_pools": True})
        assert "error" not in packet, packet

    async def execute(sql: str, *, expected_error: str | None = None, **scope):
        packet = await exchange({"model_id": str(model_id), "raw_query": sql, "protocol": "jdbc", **scope})
        if expected_error is not None:
            assert expected_error in packet.get("error", ""), packet
            return packet
        assert "error" not in packet, {"query": sql, **packet}
        return packet["result"]

    execute.calls = calls
    execute.tenant_id = tenant_id
    execute.explain_batch = exchange
    execute.field_surface = exchange
    execute.reset_pools = reset_pools
    try:
        await _await_startup(process, "Router")
        yield execute
    finally:
        if process.returncode is None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 15)
            except TimeoutError:
                process.kill()
                await process.wait()
        errors.close()


_GATEWAY = r'''
import asyncio, json, sys
import pytest
from unittest.mock import AsyncMock
from defusedxml import ElementTree as ET
from xml.sax.saxutils import escape
from src.dax import xmla_server, session_store
from src import router_client

async def run_config(config):
    from shared.config.settings import get_settings
    get_settings().NAMED_LIST_MEMBER_CAP = config.pop('_member_cap')
    tenant_id = config.get('tenant_id', 'named-set-boundary')
    for name, value in {
        '_resolve_model_id': (config['model_id'], config['project_id'], config.get('persona'), None),
        '_resolve_model_slug': config['slug'],
        'get_model_dimensions': config['dimensions'], 'get_model_measures': config['measures'],
        'get_model_hierarchies': config.get('hierarchies', []),
        'get_model_named_sets': config['sets'], 'get_model_kpis': [],
        'list_all_models_for_tenant': [], '_fetch_trust_values': {},
    }.items():
        setattr(xmla_server, name, AsyncMock(return_value=value))
    surface = {kind: {str(row['id']) for row in config[key]} for kind, key in
        [('measures', 'measures'), ('dimensions', 'dimensions')]}
    surface['hierarchies'] = {str(row['id']) for row in config.get('hierarchies', [])}
    xmla_server.get_model_field_surface = AsyncMock(return_value=surface)
    router_client.get_model_field_surface = AsyncMock(return_value=surface)
    async def execute(model_id, sql, **kwargs):
        print(json.dumps({'request': {'sql': sql, 'model_id': str(model_id), 'persona_id': kwargs.get('persona_id'),
            'session_vars': kwargs.get('session_vars')}}), flush=True)
        return json.loads(await asyncio.to_thread(sys.stdin.readline))
    xmla_server.execute_query = execute
    if config.get('discover_sets'):
        method = ET.fromstring('<Discover xmlns="urn:schemas-microsoft-com:xml-analysis">'
            '<RequestType>MDSCHEMA_SETS</RequestType><Restrictions/><Properties><PropertyList>'
            '<Catalog>'+escape(config['slug'])+'</Catalog></PropertyList></Properties></Discover>')
        return (await xmla_server._handle_discover(method, tenant_id, 'fixture')).body.decode()

    async def run(statement):
        method = ET.fromstring('<Execute xmlns="urn:schemas-microsoft-com:xml-analysis">'
            '<Command><Statement>'+escape(statement)+'</Statement></Command><Properties><PropertyList>'
            '<Catalog>'+escape(config['slug'])+'</Catalog></PropertyList></Properties></Execute>')
        return await xmla_server._handle_execute(method, tenant_id, 'fixture', 'named-set-fixture')
    if config.get('session_cube'):
        await session_store.put(
            'named-set-fixture', 'fixture', principal=(tenant_id, '2cef7279-0641-4406-9676-8d93ccc8b7b3'),
        )
        created = await run(config['session_cube'])
        assert b'Fault' not in created.body, created.body.decode()
    statements = config.get('statements', [config.get('statement')])
    responses = [(await run(statement)).body.decode() for statement in statements]
    return responses if 'statements' in config else responses[0]

async def main():
    print('ready', flush=True)
    while line := await asyncio.to_thread(sys.stdin.readline):
        result = await run_config(json.loads(line))
        print(json.dumps({'result': result}), flush=True)

asyncio.run(main())
'''


@asynccontextmanager
async def xmla_queries(execute):
    """Keep one real XMLA interpreter for a consolidated scenario."""
    from shared.config.settings import get_settings
    gateway = Path(__file__).resolve().parents[2] / "services" / "gateway"
    cache = tempfile.TemporaryDirectory(prefix="nsrc34-xmla-")
    errors = tempfile.TemporaryFile()
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _GATEWAY, cwd=gateway,
        env={**os.environ, "PYTHONPATH": str(gateway.parents[1]),
             "XMLA_SESSION_CACHE_PATH": str(Path(cache.name) / "sessions.json")},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=errors,
    )

    async def query(config):
        body = {**config, "_member_cap": get_settings().NAMED_LIST_MEMBER_CAP}
        if tenant_id := getattr(execute, "tenant_id", None):
            body["tenant_id"] = tenant_id
        process.stdin.write((json.dumps(body) + "\n").encode())
        await process.stdin.drain()
        while line := await asyncio.wait_for(process.stdout.readline(), 45):
            packet = json.loads(line)
            if "result" in packet:
                return packet["result"]
            request = packet["request"]
            result = await execute(request.pop("sql"), **request)
            process.stdin.write((json.dumps(result) + "\n").encode())
            await process.stdin.drain()
        errors.seek(0)
        raise AssertionError("Gateway process exited without its XMLA result: " + errors.read().decode())
    completed = False
    try:
        await _await_startup(process, "Gateway")
        yield query
        completed = True
    finally:
        if process.returncode is None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 15)
            except TimeoutError:
                process.kill()
                await process.wait()
        if completed:
            errors.seek(0)
            diagnostic = errors.read().decode()
            errors.close()
            cache.cleanup()
            assert process.returncode == 0, diagnostic
        else:
            errors.close()
            cache.cleanup()


async def xmla_query(config: dict, execute):
    """Single-call compatibility; consolidated scenarios use xmla_queries."""
    async with xmla_queries(execute) as query:
        return await query(config)


@asynccontextmanager
async def named_set_model(*, aggregation="p50", facts=None, extra_aggregations=None, schema=None):
    """A deployed model, on the explicitly configured scratch database."""
    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from shared.db.models import (DataSource, Dimension, FactGroup, FactGroupTableBinding,
                                  Measure, Model, ModelColumn, ModelTable, ModelVersion,
                                  Project, ProjectConnection)
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.security.credential_crypto import encrypt_json
    from shared.tests.real_pg import require_real_pg_urls
    from shared.tests.schema_setup import create_tenant_tables

    url, = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    owns_schema = schema is None
    schema = schema or "named_set_" + uuid.uuid4().hex
    engine = create_async_engine(url) if owns_schema else None
    scoped = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        if owns_schema and engine is not None:
            async with engine.begin() as connection:
                await connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
                await connection.exec_driver_sql(f'SET search_path TO "{schema}"')
                await create_tenant_tables(connection)
        async with async_sessionmaker(scoped, expire_on_commit=False)() as db:
            project_id, model_id, connection_id, source_id, table_id = [uuid.uuid4() for _ in range(5)]
            db.add(Project(id=project_id, slug="named-set-matrix", display_name="Matrix"))
            await db.flush()
            db.add(Model(id=model_id, project_id=project_id, slug="sales", display_name="Sales", seed=uuid.uuid4().hex))
            await db.flush()
            await acquire_model_definition_lock(db, model_id)
            endpoint = make_url(url)
            db.add(ProjectConnection(id=connection_id, project_id=project_id, display_name="Scratch",
                connection_type="postgresql", config={}, encrypted_credentials=encrypt_json({
                    "host": endpoint.host, "port": endpoint.port or 5432, "database": endpoint.database,
                    "user": endpoint.username, "password": endpoint.password})))
            await db.flush()
            db.add(DataSource(id=source_id, model_id=model_id, project_connection_id=connection_id,
                              display_name="Scratch", source_type="postgresql"))
            await db.flush()
            db.add(ModelTable(id=table_id, model_id=model_id, source_id=source_id, table_type="fact",
                              physical_name=f"{schema}.orders", alias="orders", display_name="Orders"))
            await db.flush()
            group_id = uuid.uuid4()
            db.add(FactGroup(id=group_id, model_id=model_id, name="Orders", slug="orders"))
            await db.flush()
            db.add(FactGroupTableBinding(fact_group_id=group_id, model_table_id=table_id))
            member_id, value_id, dim_id, measure_id, region_id, region_dim_id = [uuid.uuid4() for _ in range(6)]
            db.add_all([ModelColumn(id=member_id, model_table_id=table_id, column_name="customer", data_type="text"),
                        ModelColumn(id=value_id, model_table_id=table_id, column_name="amount", data_type="numeric"),
                        ModelColumn(id=region_id, model_table_id=table_id, column_name="region", data_type="text")])
            await db.flush()
            db.add_all([Dimension(id=dim_id, model_id=model_id, name="customer", source_column_id=member_id),
                        Dimension(id=region_dim_id, model_id=model_id, name="region", source_column_id=region_id),
                        Measure(id=measure_id, model_id=model_id, name="value", source_column_id=value_id,
                                default_agg=aggregation, data_type="numeric", is_additive=False)])
            extra_measures = [{"id": str(uuid.uuid4()), "name": name, "default_agg": agg,
                               "is_additive": False} for name, agg in (extra_aggregations or {}).items()]
            db.add_all([Measure(id=uuid.UUID(row["id"]), model_id=model_id, name=row["name"],
                               source_column_id=value_id, default_agg=row["default_agg"],
                               data_type="numeric", is_additive=False) for row in extra_measures])
            await db.execute(text("CREATE TABLE orders(customer text,region text,amount numeric)"))
            await db.execute(text("INSERT INTO orders VALUES (:customer,:region,:amount)"), [
                {"customer": c, "region": r, "amount": v} for c, r, v in (facts if facts is not None else
                [("A", "North", 1), ("A", "North", 1), ("A", "North", 100), ("B", "North", 30), ("B", "North", 30)])])
            await db.flush()
            version_id = uuid.uuid4()
            db.add(ModelVersion(id=version_id, model_id=model_id, version_number=1,
                                snapshot_json=await snapshot_model(model_id, db), created_by="matrix@example.test"))
            await db.flush()
            (await db.get(Model, model_id)).deployed_version_id = version_id
            await db.commit()
        await scoped.dispose()
        scoped = None
        yield {"model_id": str(model_id), "project_id": str(project_id), "slug": "sales", "schema": schema,
               "dimensions": [{"id": str(dim_id), "name": "customer", "data_type": "text"},
                              {"id": str(region_dim_id), "name": "region", "data_type": "text"}],
               "measures": [{"id": str(measure_id), "name": "value", "default_agg": aggregation,
                             "is_additive": False}, *extra_measures]}
    finally:
        if scoped is not None:
            await scoped.dispose()
        if owns_schema and engine is not None:
            async with engine.begin() as connection:
                await connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await engine.dispose()
