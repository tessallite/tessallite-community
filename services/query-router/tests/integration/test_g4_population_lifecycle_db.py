"""G4/B02 lifecycle proof at the real matcher/refresh persistence boundary.

This is the counterpart to the model-service definition-writer probe: it uses
the same PostgreSQL tenant-schema shape the production query-router reads, so a
physical slice cannot be admitted merely because an in-memory test object says
it is fresh.  The test records a known slice-A cardinality, proves the real
population mismatch without writing it to the pocket, edits the persisted
definition to B, and only admits the known slice-B cardinality after the
definition is explicitly rebuilt and the graph proof returns.

Test escape: the previous guard called ``_match`` on a hand-built stale object,
so it could not catch a status/eligibility assignment that was lost at commit
or an old physical row becoming servable after a definition edit.  Guard: this
file's matcher, read-only matching, and new-session known-value assertions. Tier:
T3.
"""
from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from shared.artifact_location import quoted_artifact_table
from shared.config import bootstrap
from shared.tests.real_pg import registered_tenant_authority
from shared.tests.schema_setup import create_tenant_tables
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    DataSource,
    DataTarget,
    Join,
    Model,
    ModelColumn,
    ModelTable,
    PocketDefinition,
    PocketPredicate,
    Project,
    ProjectConnection,
)
from shared.pocket import refresh as pocket_refresh
from shared.semantic.build_join_keys import build_key_checks, measured_pairs
from shared.pocket import row_manifest as pocket_row_manifest
from shared.pocket.refresh import refresh_pocket_definition

from src.execution.dispatcher import execute_on_connection
from src.ir.logical_query import BoundQuery, LogicalFilter, LogicalQuery
from src.parsing.sql_parser import parse_sql_to_ir
from src.routing import pocket_matcher
from src.routing.pocket_matcher import PocketSkipReason, find_best_pocket
from src.rewrite.pocket import rewrite_for_pocket


pytestmark = pytest.mark.integration

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ.get(
    "TESSALLITE_IMPORTER_REHYDRATION_DB_URL"
)


@asynccontextmanager
async def _isolated_schema():
    if not _DB_URL:
        pytest.skip("no versioning/importer Postgres URL configured")
    schema = f"g4b02_{uuid.uuid4().hex}"
    boot = create_async_engine(_DB_URL, future=True)
    async with boot.begin() as conn:
        await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        await conn.exec_driver_sql(f'SET search_path TO "{schema}"')
        await create_tenant_tables(conn)
    await boot.dispose()

    engine = create_async_engine(_DB_URL, future=True)

    @event.listens_for(engine.sync_engine, "connect")
    def _set_search_path(dbapi_connection, _record):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        cursor.execute(f'SET search_path TO "{schema}"')
        cursor.close()

    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        with pytest.MonkeyPatch.context() as authority:
            async with registered_tenant_authority(_DB_URL, authority, tenant_id="g4b02-tenant"):
                yield factory, schema
    finally:
        drop = create_async_engine(_DB_URL, future=True)
        async with drop.begin() as conn:
            await conn.exec_driver_sql(
                f'DROP SCHEMA IF EXISTS "{_target_schema(schema)}" CASCADE'
            )
            await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await drop.dispose()
        await engine.dispose()


def _real_encrypted_credentials() -> bytes:
    from urllib.parse import unquote, urlparse

    from shared.security.credential_crypto import encrypt_json

    parsed = urlparse((_DB_URL or "").replace("+asyncpg", ""))
    return encrypt_json({
        "host": parsed.hostname or "localhost",
        "port": parsed.port or 5432,
        "database": (parsed.path or "/").lstrip("/"),
        "user": unquote(parsed.username or "tessallite"),
        "password": unquote(parsed.password or ""),
    })


def _target_schema(schema: str) -> str:
    return f"{schema}_pockets"


async def _seed(factory, schema):
    ids = SimpleNamespace(
        project=uuid.uuid4(), model=uuid.uuid4(), connection=uuid.uuid4(),
        source=uuid.uuid4(), target=uuid.uuid4(), fact=uuid.uuid4(),
        dim=uuid.uuid4(), amount=uuid.uuid4(), region=uuid.uuid4(),
        join=uuid.uuid4(), pocket=uuid.uuid4(), predicate=uuid.uuid4(),
    )
    async with factory() as db:
        # The disposable tenant schema also owns the source rows and target
        # cache.  The refresh test below uses the production CTAS/finalisation
        # path against this real PostgreSQL table, so the known A/B values are
        # not synthesized in ORM metadata.
        target_schema = _target_schema(schema)
        await db.execute(text(f'CREATE SCHEMA "{target_schema}"'))
        await db.execute(text(
            f'CREATE TABLE "{schema}"."g4b02_source" '
            "(generation text NOT NULL, id integer NOT NULL, amount integer NOT NULL)"
        ))
        await db.execute(text(
            f'INSERT INTO "{schema}"."g4b02_source" '
            "(generation, id, amount) VALUES "
            "('A', 1, 10), ('A', 2, 20), ('A', 3, 30), "
            "('B', 101, 100), ('B', 102, 200), ('B', 103, 300), "
            "('B', 104, 400), ('B', 105, 500), ('B', 106, 600), "
            "('B', 107, 700)"
        ))
        await db.execute(text(
            f'CREATE TABLE "{schema}".dim_region AS '
            f'SELECT amount AS region FROM "{schema}".g4b02_source'
        ))
        db.add(Project(
            id=ids.project, slug="g4b02-project", display_name="G4 B02",
        ))
        db.add(ProjectConnection(
            id=ids.connection, project_id=ids.project,
            display_name="same-db", connection_type="postgresql",
            encrypted_credentials=_real_encrypted_credentials(),
            config={"schema": schema},
        ))
        model = Model(
            id=ids.model, project_id=ids.project, slug="g4b02model",
            display_name="G4 B02 model", seed="g4b02seed",
        )
        await acquire_model_definition_lock(db, ids.model)
        db.add(model)
        db.add(DataSource(
            id=ids.source, model_id=ids.model,
            project_connection_id=ids.connection, source_type="postgresql",
            display_name="source", default_schema="public", config={},
        ))
        db.add(DataTarget(
            id=ids.target, model_id=ids.model,
            project_connection_id=ids.connection, target_type="postgresql",
            display_name="target", config={"schema": target_schema},
        ))
        # ``models.target_id`` and the child rows form a cycle; persist the
        # project/connection/model/source/target roots before the graph and
        # artifact rows that reference them.
        await db.flush()
        model.target_id = ids.target
        await db.flush()
        db.add_all([
            ModelTable(
                id=ids.fact, model_id=ids.model, source_id=ids.source,
                table_type="fact", physical_name=f"{schema}.g4b02_source", alias="fact",
                display_name="Fact",
            ),
            ModelTable(
                id=ids.dim, model_id=ids.model, source_id=ids.source,
                table_type="dim_detail", physical_name=f"{schema}.dim_region", alias="region",
                display_name="Region",
            ),
        ])
        await db.flush()
        db.add_all([
            ModelColumn(
                id=ids.amount, model_table_id=ids.fact,
                column_name="amount", data_type="integer", is_nullable=False,
            ),
            ModelColumn(
                id=ids.region, model_table_id=ids.dim,
                column_name="region", data_type="integer", is_nullable=False,
                is_primary_key=True,
            ),
        ])
        await db.flush()
        db.add_all([
            # An INNER edge makes a fact-only query's pocket population
            # unprovable, which is the durable G4 mismatch path.
            Join(
                id=ids.join, model_id=ids.model,
                left_table_id=ids.fact, right_table_id=ids.dim,
                join_type="inner", cardinality="many_to_one",
                left_column_id=ids.amount, right_column_id=ids.region,
                population_participation="preserve_base_rows",
                population_participation_source="manual",
            ),
            PocketDefinition(
                id=ids.pocket, model_id=ids.model, target_id=ids.target,
                physical_table_name="slice_a", target_schema=target_schema,
                defining_sql="SELECT * FROM g4b02model WHERE amount > 0 /* slice A */",
                query_fingerprint="slice-a-fingerprint",
                predicate_set_hash="slice-a-predicates", status="stale",
                population_eligibility="unknown",
            ),
        ])
        await db.flush()
        # Bug-11087: every pocket has a governing WHERE. ``amount > 0`` holds
        # for every row of both slices, so the known values are unchanged.
        db.add(PocketPredicate(
            pocket_definition_id=ids.pocket, column_name="amount",
            operator="gt", value_json={"value": 0},
        ))
        await db.commit()
    return ids


class _LiveSourceConnection:
    """The connector-neutral surface over the test's real asyncpg session."""

    def __init__(self, conn):
        self._conn = conn

    async def execute(self, sql: str, *args) -> None:
        await self._conn.execute(sql, *args)

    async def fetch(self, sql: str, *args) -> list[dict]:
        return [dict(row) for row in await self._conn.fetch(sql, *args)]

    async def fetch_one(self, sql: str, *args) -> dict | None:
        row = await self._conn.fetchrow(sql, *args)
        return dict(row) if row is not None else None


@asynccontextmanager
async def _live_source(schema: str):
    import asyncpg

    conn = await asyncpg.connect((_DB_URL or "").replace("+asyncpg", ""))
    try:
        await conn.execute(f'SET search_path TO "{schema}"')
        yield _LiveSourceConnection(conn)
    finally:
        await conn.close()


def _bound(
    model, column_id, fingerprint: str, *,
    raw_query: str = "SELECT SUM(amount) FROM g4b02model WHERE amount > 0",
) -> BoundQuery:
    measure = SimpleNamespace(
        id="measure-amount", name="amount", source_column_id=column_id,
        default_agg="sum", is_additive=True, measure_type="standard",
        expression=None, calc_agg_mode=None, semi_additive_behavior=None,
        variant_kind=None,
    )
    # The query narrows into the pocket's governing ``amount > 0``.
    governing = LogicalFilter("amount", "gt", 0)
    logical = LogicalQuery(
        model_id=str(model.id), protocol="jdbc", raw_query=raw_query,
        requested_measures=["amount"], requested_dimensions=[], filters=[governing], grain=[],
        order_by=[], limit=None, offset=None, query_fingerprint=fingerprint,
        # Bug-10626: whether the query aggregates the measure is read from
        # the parser's SELECT items.
        select_expressions=parse_sql_to_ir(raw_query, str(model.id)).select_expressions,
    )
    return BoundQuery(
        logical_query=logical, model=model, resolved_measures=[measure],
        resolved_dimensions=[], resolved_filters=[governing],
        # The governing filter's column is bound like any filter dimension.
        resolved_dimensions_by_name={
            "amount": SimpleNamespace(name="amount", source_column_id=column_id),
        },
    )


async def _execute_pocket_values(factory, ids, fingerprint: str):
    """Execute a matched pocket query through the production rewrite/dispatcher seam."""
    from conftest import attach_fixture_deployed_shape

    async with factory() as db:
        db.info["tenant_id"] = "g4b02-tenant"
        model = await db.get(Model, ids.model)
        bound = _bound(
            model,
            ids.amount,
            fingerprint,
            # Bug-10626: a pocket serves a measure the query aggregates; a bare
            # measure goes to the source route.
            raw_query="SELECT SUM(amount) AS amount FROM g4b02model WHERE amount > 0",
        )
        # Supply the declared graph carried by the real binder, using the
        # fixture's existing persisted columns, tables and joins.
        await attach_fixture_deployed_shape(bound, db)
        result = await find_best_pocket(bound, db)
        assert result.pocket is not None
        # The production dialect resolver uses sqlglot's canonical ``postgres``
        # name for the PostgreSQL connector.
        rewritten = rewrite_for_pocket(bound, result.pocket, "postgres")
        connection = await db.get(ProjectConnection, ids.connection)
        rows, _bytes_processed, columns = await execute_on_connection(
            rewritten, connection, db,
        )
        await db.commit()
        return result, rows, columns, rewritten


@pytest.mark.asyncio
async def test_g4_r2_b02_definition_edit_and_known_values(monkeypatch):
    """B02: old slice-A rows never re-enter until a real B materialisation."""
    monkeypatch.setitem(bootstrap._SNAPSHOT, "pocket.enabled", True)
    monkeypatch.setattr(
        pocket_matcher, "get_setting",
        lambda *args, **kwargs: _true_setting(),
    )
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)

        # Keep the production refresh/finalisation protocol intact.  Only the
        # external router validation, system setting, and connector checkout
        # seams are replaced: the CTAS runs against a real PostgreSQL table,
        # and the real run/finalisation/manifest writers persist its result.
        @asynccontextmanager
        async def _open_live(_conn_obj, **_kwargs):
            async with _live_source(schema) as source:
                yield source

        async def _explain(body, *_args, **_kwargs):
            from conftest import attach_fixture_deployed_shape

            async with factory() as db:
                bound = _bound(await db.get(Model, ids.model), ids.amount, "build")
                await attach_fixture_deployed_shape(bound, db)
                tables = {tid: await db.get(ModelTable, tid) for tid in (ids.fact, ids.dim)}
                checks = build_key_checks(bound.deployed_shape, tables, [str(ids.join)])
            generation = "A" if "slice A" in body["raw_query"] else "B"
            return {
                "pocket_population": {"proven": True, "predicates": []},
                "materialization_key_checks": checks,
                "rewritten_query": (
                    f'SELECT f.id, f.amount FROM "{schema}".g4b02_source f '
                    f'LEFT JOIN "{schema}".dim_region d ON f.amount = d.region '
                    f"WHERE f.generation = '{generation}'"
                ),
            }

        async def _describe_materialised_columns(
            _target_conn, *, schema: str | None, table: str, **_kwargs,
        ) -> list[dict]:
            # The descriptors the real resolver returns for the catalogue's
            # columns (``shared.pocket.row_manifest.resolve_materialised_columns``):
            # the pocket rewrite reads the column names from them.
            from shared.semantic.artifact_manifest import MaterializedRowColumn

            async with _live_source(schema or "") as source:
                rows = await source.fetch(
                    "SELECT column_name, data_type, is_nullable "
                    "FROM information_schema.columns "
                    "WHERE table_schema = $1 AND table_name = $2 "
                    "ORDER BY ordinal_position",
                    schema, table,
                )
            return [
                MaterializedRowColumn(
                    ordinal=ordinal,
                    logical_name=row["column_name"],
                    physical_column=row["column_name"],
                    output_type=row["data_type"],
                    nullable=row["is_nullable"] == "YES",
                ).to_dict()
                for ordinal, row in enumerate(rows)
            ]

        async def _no_max_rows(*_args, **_kwargs):
            return 0

        class _SystemSession:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, *_args):
                return False

        def _system_session():
            return _SystemSession()


        monkeypatch.setattr(pocket_refresh, "open_source_connection", _open_live)
        monkeypatch.setattr(pocket_refresh, "explain_source_query", _explain)
        monkeypatch.setattr(
            pocket_refresh, "_validate_pocket_via_router", AsyncMock(return_value=None),
        )
        monkeypatch.setattr(pocket_refresh, "get_setting", _no_max_rows)
        monkeypatch.setattr(pocket_refresh, "SystemSessionLocal", _system_session)
        monkeypatch.setattr(
            pocket_row_manifest,
            "resolve_materialised_columns",
            _describe_materialised_columns,
        )

        # Establish the provable A population, then execute through the real
        # matcher -> pocket rewriter -> shared dispatcher boundary.  A direct
        # target-table read would not catch a rewrite/dispatcher regression.
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.model)
            join = await db.get(Join, ids.join)
            join.join_type = "left"
            await db.commit()
        pocket_matcher.invalidate_model_join_graph_cache(ids.model)
        async with factory(info={"tenant_id": "g4b02-tenant"}) as db:
            first_run = await refresh_pocket_definition(
                ids.pocket, db, triggered_by="g4-r2", refresh_mode="full",
            )
            assert (first_run.status, first_run.rows_written) == ("completed", 3), first_run.error_message
        a_result, a_rows, a_columns, a_sql = await _execute_pocket_values(
            factory, ids, "slice-a-fingerprint",
        )
        assert a_result.pocket.id == ids.pocket
        assert a_columns == ["amount"]
        # Slice A holds 10, 20 and 30.
        assert [int(row["amount"]) for row in a_rows] == [60]
        first_table = a_result.pocket.physical_table_name
        assert quoted_artifact_table(_target_schema(schema), first_table) in a_sql

        # Return to the real mismatching graph: the matcher refuses this query's
        # plan, but the refusal belongs to the query and is never written to
        # the pocket, so another query's valid route is not cancelled.
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.model)
            join = await db.get(Join, ids.join)
            join.join_type = "inner"
            await db.commit()
        pocket_matcher.invalidate_model_join_graph_cache(ids.model)

        async with factory() as db:
            model = await db.get(Model, ids.model)
            result = await find_best_pocket(
                _bound(model, ids.amount, "slice-a-fingerprint"), db,
            )
            assert result.pocket is None
            assert result.skipped_reason == PocketSkipReason.JOIN_POPULATION_MISMATCH
            await db.commit()

        # A new session sees the pocket exactly as the build left it: matching
        # is a read (Bug-13643).
        async with factory() as db:
            pocket = await db.get(PocketDefinition, ids.pocket)
            assert (
                pocket.status,
                pocket.population_eligibility,
                pocket.population_eligibility_reason,
                pocket.row_count,
            ) == ("fresh", "unknown", None, 3)

        # This is the persisted state written by the production definition
        # editor: changing the slice to B withdraws the old physical generation
        # and resets only the proof/build axes.  Keep the old row_count so the
        # next matcher call can prove it was not accidentally served.
        async with factory() as db:
            pocket = await db.get(PocketDefinition, ids.pocket)
            pocket.defining_sql = "SELECT * FROM g4b02model WHERE amount > 0 /* slice B */"
            pocket.query_fingerprint = "slice-b-fingerprint"
            pocket.predicate_set_hash = "slice-b-predicates"
            pocket.status = "stale"
            pocket.population_eligibility = "unknown"
            pocket.population_eligibility_reason = None
            pocket.population_proof_fingerprint = None
            pocket.built_for_version_id = None
            pocket.built_for_epoch = None
            pocket.row_manifest = None
            pocket.active_refresh_run_id = None
            await db.commit()

        # The old A table remains on disk, but the committed B definition is
        # stale and therefore cannot expose it: the real matcher refuses the
        # route, so no user-visible A rows can be returned.
        async with factory() as db:
            model = await db.get(Model, ids.model)
            result = await find_best_pocket(
                _bound(model, ids.amount, "slice-b-fingerprint"), db,
            )
            assert result.pocket is None
            assert result.skipped_reason == PocketSkipReason.NO_CANDIDATES
            await db.commit()
        async with factory() as db:
            pocket = await db.get(PocketDefinition, ids.pocket)
            assert (pocket.status, pocket.row_count) == ("stale", 3)

        # Restore population eligibility through the real graph state, then run
        # the production refresh producer.  Do not assign successful status,
        # table, fingerprint, or row-count fields here: the real CTAS,
        # finalisation guard, and row-manifest writer must make those writes.
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.model)
            join = await db.get(Join, ids.join)
            join.join_type = "left"
            await db.commit()
        pocket_matcher.invalidate_model_join_graph_cache(ids.model)

        async with factory(info={"tenant_id": "g4b02-tenant"}) as db:
            rebuilt_run = await refresh_pocket_definition(
                ids.pocket, db, triggered_by="g4-r2", refresh_mode="full",
            )
            assert (rebuilt_run.status, rebuilt_run.rows_written) == (
                "completed", 7,
            )

        # Execute the matched B pocket through the production rewrite and
        # dispatcher.  This is a user-visible known-value assertion and fails
        # if either seam returns the source/A generation instead.
        b_result, b_rows, b_columns, b_sql = await _execute_pocket_values(
            factory, ids, "slice-b-fingerprint",
        )
        assert (
            b_result.pocket.id,
            b_result.pocket.row_count,
        ) == (ids.pocket, 7)
        rebuilt_table = b_result.pocket.physical_table_name
        assert rebuilt_table != first_table
        assert b_columns == ["amount"]
        # Slice B holds 100, 200, ..., 700 (the query totals the measure).
        assert [int(row["amount"]) for row in b_rows] == [2800]
        assert quoted_artifact_table(_target_schema(schema), rebuilt_table) in b_sql

        async with factory() as db:
            pocket = await db.get(PocketDefinition, ids.pocket)
            assert (
                pocket.status, pocket.population_eligibility,
                pocket.population_proof_fingerprint,
                pocket.row_count, pocket.active_refresh_run_id,
            ) == ("fresh", "unknown", None, 7, rebuilt_run.id)
            assert pocket.population_predicates == {"proven": True, "predicates": []}
            assert pocket.physical_table_name == rebuilt_table
            assert pocket.row_manifest["build_refresh_run_id"] == str(rebuilt_run.id)
            binding = pocket.row_manifest["source_binding"]
            assert measured_pairs(binding, rebuilt_run.id) == {(str(ids.region), str(ids.amount))}
            assert not measured_pairs(binding, first_run.id)
            assert {c["physical_column"] for c in pocket.row_manifest["columns"]} == {"id", "amount"}


async def _true_setting():
    return True


@pytest.mark.real_snapshot_resolver
async def test_ordered_named_query_refresh_serves_persisted_pages(monkeypatch):
    import src.api.query_success_log as qr_query_success_log

    from fastapi import HTTPException

    from shared.db.models import Dimension, ModelVersion, NamedQuery, NamedQueryArtifact
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.named_query import refresh as named_query_refresh
    from src.api import routes
    from src.api.query_contracts import ExecuteRequest

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        source = f'"{schema}"."g4b02_source"'
        definition = (
            'SELECT id, amount AS "Revenue" FROM g4b02model '
            'ORDER BY 2 DESC NULLS LAST, id'
        )
        compiled = definition.replace("g4b02model", source)
        named_query_id = uuid.uuid4()
        version_id = uuid.uuid4()
        snapshot_query = {
            "id": str(named_query_id), "name": "sales_page", "shape": "projection",
            "definition_sql": definition, "row_cap": 20,
            "output_columns": [{"name": name, "type": "number"} for name in ("id", "Revenue")],
        }

        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            await db.execute(text(f'ALTER TABLE {source} ALTER COLUMN amount DROP NOT NULL'))
            await db.execute(text(
                f"UPDATE {source} SET amount = CASE id WHEN 1 THEN NULL WHEN 2 THEN 30 ELSE 30 END "
                "WHERE id <= 3"
            ))
            await db.execute(text(f"DELETE FROM {source} WHERE id > 3"))
            await db.execute(text(f"INSERT INTO {source} VALUES ('C', 4, 10)"))
            id_column = ModelColumn(model_table_id=ids.fact, column_name="id", data_type="integer")
            db.add(id_column)
            await db.flush()
            db.add_all([
                Dimension(model_id=ids.model, name="id", source_column_id=id_column.id),
                Dimension(model_id=ids.model, name="amount", source_column_id=ids.amount),
            ])
            db.add(NamedQuery(**{**snapshot_query, "id": named_query_id}, model_id=ids.model))
            await db.flush()
            db.add(ModelVersion(
                id=version_id, model_id=ids.model, version_number=1,
                snapshot_json=await snapshot_model(ids.model, db), created_by="page-test",
            ))
            await db.flush()
            model = await db.get(Model, ids.model)
            model.deployed_version_id = version_id

        monkeypatch.setattr(
            named_query_refresh, "_validate_definition_via_router", AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            named_query_refresh, "_get_rewritten_sql", AsyncMock(return_value=compiled),
        )
        monkeypatch.setattr(qr_query_success_log, "record_query_success", AsyncMock())
        async with factory(info={"tenant_id": "g4b02-tenant"}) as db:
            run = await named_query_refresh.refresh_named_query_artifact(named_query_id, db)
            assert run.status == "completed", run.error_message

        async with factory.begin() as db:
            artifact = await db.scalar(
                select(NamedQueryArtifact).where(NamedQueryArtifact.named_query_id == named_query_id)
            )
            stored = quoted_artifact_table(artifact.target_schema, artifact.physical_table_name)
            await db.execute(text(f"CREATE INDEX sales_page_layout ON {stored} (id)"))
            await db.execute(text(f"CLUSTER {stored} USING sales_page_layout"))

        async with factory(info={"tenant_id": "g4b02-tenant"}) as db:
            for offset, expected in (
                (0, [{"id": 2, "Revenue": 30}, {"id": 3, "Revenue": 30}]),
                (2, [{"id": 4, "Revenue": 10}, {"id": 1, "Revenue": None}]),
            ):
                body = ExecuteRequest(
                    model_id=str(ids.model), protocol="jdbc",
                    raw_query=f"SELECT * FROM @sales_page LIMIT 2 OFFSET {offset}",
                )
                response = await routes._handle_named_query_reference(
                    db, body, parse_sql_to_ir(body.raw_query, str(ids.model)),
                    ref_name="sales_page", persona=None, principal=None,
                    user_identity="page-test", tenant_id="g4b02-tenant",
                )
                assert response.route_type == "named_query", response.reason
                assert response.rows == expected

        # Withdrawal takes effect while the deployed snapshot still contains
        # the definition and before storage cleanup.
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            await db.delete(await db.get(NamedQuery, named_query_id))

        async with factory(info={"tenant_id": "g4b02-tenant"}) as db:
            body = ExecuteRequest(
                model_id=str(ids.model), protocol="jdbc",
                raw_query="SELECT * FROM @sales_page LIMIT 2 OFFSET 2",
            )
            with pytest.raises(HTTPException) as withdrawn:
                await routes._handle_named_query_reference(
                    db, body, parse_sql_to_ir(body.raw_query, str(ids.model)),
                    ref_name="sales_page", persona=None, principal=None,
                    user_identity="page-test", tenant_id="g4b02-tenant",
                )
            assert withdrawn.value.status_code == 400
            assert "Unknown Named Query reference: @sales_page" in withdrawn.value.detail
