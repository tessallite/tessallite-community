"""P4.1 — source-versus-saved equality + live physical pre-select on PostgreSQL.

Opt-in: set ``TESSALLITE_PHASE3_COMPOSITE_DB_URL`` (same disposable owner DSN
used by Phase 3 composite proofs). KPI / P4.2 / P4.3 remain unauthorized.
"""
from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from shared.saved_result_legality import (
    LegalityReason,
    evaluate_identity_legality,
    evaluate_physical_schema_legality,
    evaluate_requested_freshness,
)
from shared.saved_result_physical_probe import (
    PhysicalProbeStatus,
    expected_aggregate_physical_columns,
    probe_postgresql_relation_columns,
)

_DB_URL = os.environ.get("TESSALLITE_PHASE3_COMPOSITE_DB_URL", "").strip()

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not _DB_URL,
        reason="set TESSALLITE_PHASE3_COMPOSITE_DB_URL for P4.1 source-vs-saved PG",
    ),
]


@asynccontextmanager
async def _schema_session(*, tables=()):
    schema = f"p41_eq_{uuid.uuid4().hex[:12]}"
    boot = create_async_engine(_DB_URL, future=True)
    try:
        async with boot.begin() as conn:
            await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            if tables:
                from shared.tests.schema_setup import create_tenant_tables

                await conn.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
                await create_tenant_tables(conn, tables=tables)
    finally:
        await boot.dispose()

    engine = create_async_engine(_DB_URL, future=True)

    @event.listens_for(engine.sync_engine, "checkout")
    def _set_search_path(dbapi_connection, _record, _proxy):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        cursor.execute(f'SET search_path TO "{schema}", public')
        cursor.close()

    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory, schema
    finally:
        drop = create_async_engine(_DB_URL, future=True)
        async with drop.begin() as conn:
            await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await drop.dispose()
        await engine.dispose()


async def _seed_source_and_saved(db: AsyncSession, schema: str) -> str:
    """Create source fact + matching aggregate physical table; return qualified name."""
    source = f'"{schema}".p41_orders_fact'
    saved = f'"{schema}".p41_orders_agg'
    await db.execute(
        text(
            f"CREATE TABLE {source} ("
            "region text NOT NULL, amount numeric NOT NULL)"
        )
    )
    await db.execute(
        text(
            f"INSERT INTO {source} (region, amount) VALUES "
            "('EMEA', 8.00), ('EMEA', 4.00), ('APAC', 100.00)"
        )
    )
    await db.execute(
        text(
            f"CREATE TABLE {saved} ("
            "region text NOT NULL, amount__sum numeric NOT NULL)"
        )
    )
    await db.execute(
        text(
            f"INSERT INTO {saved} (region, amount__sum) "
            f"SELECT region, SUM(amount) FROM {source} GROUP BY region"
        )
    )
    await db.commit()
    return f"{schema}.p41_orders_agg"


async def test_source_and_saved_return_identical_grain_sums():
    async with _schema_session() as (factory, schema):
        async with factory() as db:
            qualified = await _seed_source_and_saved(db, schema)
            source_rows = (
                await db.execute(
                    text(
                        f'SELECT region, SUM(amount) AS v FROM "{schema}".p41_orders_fact '
                        "GROUP BY region ORDER BY region"
                    )
                )
            ).all()
            saved_rows = (
                await db.execute(
                    text(
                        f'SELECT region, amount__sum AS v FROM "{schema}".p41_orders_agg '
                        "ORDER BY region"
                    )
                )
            ).all()
            assert [(r[0], Decimal(r[1])) for r in source_rows] == [
                (r[0], Decimal(r[1])) for r in saved_rows
            ]
            assert [(r[0], Decimal(r[1])) for r in source_rows] == [
                ("APAC", Decimal("100.00")),
                ("EMEA", Decimal("12.00")),
            ]

            probe = await probe_postgresql_relation_columns(
                db, qualified, default_schema=schema
            )
            assert probe.status is PhysicalProbeStatus.OK
            assert probe.columns == frozenset({"region", "amount__sum"})
            schema_ok = evaluate_physical_schema_legality(
                physical_table_name=qualified,
                expected_columns={"region", "amount__sum"},
                actual_columns=probe.columns,
            )
            assert schema_ok.ok


async def test_live_probe_fails_closed_when_saved_table_dropped():
    async with _schema_session() as (factory, schema):
        async with factory() as db:
            qualified = await _seed_source_and_saved(db, schema)
            await db.execute(text(f'DROP TABLE "{schema}".p41_orders_agg'))
            await db.commit()
            probe = await probe_postgresql_relation_columns(
                db, qualified, default_schema=schema
            )
            assert probe.status is PhysicalProbeStatus.MISSING
            # Source remains answerable — planning treats the candidate as a miss.
            source_total = (
                await db.execute(
                    text(f'SELECT SUM(amount) FROM "{schema}".p41_orders_fact')
                )
            ).scalar_one()
            assert Decimal(source_total) == Decimal("112.00")


async def test_illegal_candidates_refuse_then_source_answer_unchanged():
    """Stale / wrong-scope / missing physical / wrong version → refuse saved."""
    now = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc)
    fresh = datetime(2026, 9, 14, 11, 0, tzinfo=timezone.utc)
    vid = "11111111-1111-1111-1111-111111111111"

    cases = [
        evaluate_requested_freshness(
            requested=None,
            last_refreshed_at=fresh,
            now=now,
            is_stale=True,
            status_servable=True,
        ),
        evaluate_identity_legality(
            artifact_persona_id="p1",
            request_persona_id="p2",
            physical_table_name="t",
        ),
        evaluate_identity_legality(physical_table_name=None),
        evaluate_identity_legality(
            physical_table_name="t",
            deployed_version_id=vid,
            deploy_epoch=2,
            built_for_version_id=vid,
            built_for_epoch=1,
        ),
    ]
    reasons = [c.reason for c in cases]
    assert reasons == [
        LegalityReason.STALE,
        LegalityReason.PERSONA_SCOPE,
        LegalityReason.PHYSICAL_IDENTITY_MISSING,
        LegalityReason.VERSION_MISMATCH,
    ]
    assert all(not c.ok for c in cases)

    async with _schema_session() as (factory, schema):
        async with factory() as db:
            await _seed_source_and_saved(db, schema)
            # After every illegal saved refusal, source still yields the known answer.
            source_total = (
                await db.execute(
                    text(f'SELECT SUM(amount) FROM "{schema}".p41_orders_fact')
                )
            ).scalar_one()
            assert Decimal(source_total) == Decimal("112.00")


async def test_schema_mismatch_refuses_when_live_columns_incomplete():
    async with _schema_session() as (factory, schema):
        async with factory() as db:
            qualified = await _seed_source_and_saved(db, schema)
            probe = await probe_postgresql_relation_columns(
                db, qualified, default_schema=schema
            )
            assert probe.status is PhysicalProbeStatus.OK
            mismatch = evaluate_physical_schema_legality(
                physical_table_name=qualified,
                expected_columns={"region", "amount__sum", "amount__count"},
                actual_columns=probe.columns,
            )
            assert not mismatch.ok
            assert mismatch.reason == LegalityReason.PHYSICAL_SCHEMA_MISMATCH

            class _Agg:
                columns = [
                    type("C", (), {"physical_col_name": "region"})(),
                    type("C", (), {"physical_col_name": "amount__sum"})(),
                ]
                grain_physical_cols = ["region"]

            assert expected_aggregate_physical_columns(_Agg()) == {
                "region",
                "amount__sum",
            }


async def test_batch_probe_reads_candidate_catalogue_once(record_property):
    """Bug-13644: candidate count does not multiply catalogue or target reads."""
    from time import perf_counter
    from types import SimpleNamespace

    from shared.db.models import DataTarget, Model, Project, ProjectConnection
    from shared.saved_result_physical_probe import probe_artifact_relation_columns
    from shared.security.credential_crypto import encrypt_json

    # This test drops a relation to show that the next routing decision sees it.
    async with _schema_session(tables=("data_targets",)) as (factory, schema):
        async with factory() as db:
            project = Project(slug="probe", display_name="Probe")
            db.add(project)
            await db.flush()
            model = Model(project_id=project.id, slug="probe", display_name="Probe", seed=uuid.uuid4().hex)
            endpoint = db.bind.url
            local_connection = ProjectConnection(
                project_id=project.id, display_name="Local", connection_type="postgresql",
                encrypted_credentials=encrypt_json({}),
                config={"host": endpoint.host, "port": endpoint.port or 5432, "database": endpoint.database},
            )
            db.add_all([model, local_connection])
            await db.flush()
            target = DataTarget(
                model_id=model.id, project_connection_id=local_connection.id,
                display_name="Local target", target_type="postgresql",
            )
            db.add(target)
            await db.flush()
            await _seed_source_and_saved(db, schema)
            artifacts = [
                SimpleNamespace(id=name, physical_table_name=f"{schema}.{name}", target_id=target.id)
                for name in ("p41_orders_agg", "p41_orders_fact", "absent")
            ]
            read_counts = {"target": 0, "catalogue": 0}

            def count_reads(conn, cursor, statement, parameters, context, executemany):
                if "FROM data_targets" in statement:
                    read_counts["target"] += 1
                if "information_schema.tables" in statement:
                    read_counts["catalogue"] += 1

            engine = db.bind.sync_engine
            event.listen(engine, "before_cursor_execute", count_reads)
            try:
                start = perf_counter()
                results = await probe_artifact_relation_columns(db, artifacts, model)
                elapsed_ms = (perf_counter() - start) * 1000
            finally:
                event.remove(engine, "before_cursor_execute", count_reads)
            record_property("three_artifact_probe_ms", round(elapsed_ms, 3))
            print(f"Three-artifact metadata probe: {elapsed_ms:.3f} ms, reads={read_counts}")
            assert read_counts == {"target": 1, "catalogue": 1}
            assert results["p41_orders_agg"].columns == frozenset({"region", "amount__sum"})
            assert results["p41_orders_fact"].columns == frozenset({"region", "amount"})
            assert results["absent"].status is PhysicalProbeStatus.MISSING
            await db.execute(text(f'DROP TABLE "{schema}".p41_orders_agg'))
            latest = await probe_artifact_relation_columns(db, artifacts, model)
            assert latest["p41_orders_agg"].status is PhysicalProbeStatus.MISSING


async def test_derived_route_batches_distinct_storing_connections(monkeypatch, record_property):
    """The router tries distinct stores in order with one scoped connection read."""
    from time import perf_counter

    from shared.connection_behaviour import PROFILE_CONFIG_KEY, PROFILE_VERSION, TIME_ZONE, normalise, probes_for
    from shared.db.models import DataSource, DataTarget, Model, ModelTable, Project, ProjectConnection
    from shared.security.credential_crypto import encrypt_json
    from src.routing import router
    from test_derived_exact_serving import _derived_bound_query, _month_agg

    # Keep the inventory and population fixtures small. The connection rows,
    # scope predicates, parity check and exact proof are all exercised here.
    async def proven(self, aggregate):
        return True, None

    async def settings():
        yield None

    async def enabled(key, **options):
        return True

    bound = _derived_bound_query()
    bound.logical_query.time_period_grains = [("month", "order_date")]
    bound.dim_type_by_name = {"order_date": "TIMESTAMP WITH TIME ZONE"}
    monkeypatch.setattr(router.AggregatePopulationChecker, "proven", proven)
    monkeypatch.setattr("shared.db.session.get_system_db", settings)
    monkeypatch.setattr("shared.config.resolver.get_setting", enabled)

    async with _schema_session(tables=("data_targets", "model_tables")) as (factory, schema):
        async with factory() as db:
            project = Project(slug="derived", display_name="Derived")
            other_project = Project(slug="other", display_name="Other")
            db.add_all([project, other_project])
            await db.flush()
            model = Model(project_id=project.id, slug="orders", display_name="Orders", seed=uuid.uuid4().hex)
            other_model = Model(project_id=project.id, slug="other", display_name="Other", seed=uuid.uuid4().hex)
            db.add_all([model, other_model])
            await db.flush()
            bound.model.id = model.id
            bound.model.project_id = model.project_id

            await db.execute(text("SET LOCAL TIME ZONE 'UTC'"))
            utc = {
                probe.key: normalise((await db.execute(text(probe.sql))).mappings().all())
                for probe in probes_for("postgresql") if probe.family == TIME_ZONE
            }
            different = {**utc, "date_of_late_utc": "2024-02-01"}

            def connection(owner, name, results):
                return ProjectConnection(
                    project_id=owner.id, display_name=name, connection_type="postgresql",
                    encrypted_credentials=encrypt_json({}),
                    config={PROFILE_CONFIG_KEY: {"version": PROFILE_VERSION, "results": results}},
                )

            source = connection(project, "Source", utc)
            stores = [
                connection(project, "Different time zone", different),
                connection(project, "Unmeasured time zone", {}),
                connection(project, "Matching time zone", utc),
                connection(other_project, "Different project", utc),
            ]
            db.add_all([source, *stores])
            await db.flush()
            data_source = DataSource(
                model_id=model.id, project_connection_id=source.id, source_type="postgresql",
                display_name="Orders",
            )
            db.add(data_source)
            await db.flush()
            db.add(ModelTable(
                model_id=model.id, source_id=data_source.id, table_type="fact",
                physical_name="orders", alias="orders", display_name="Orders",
            ))
            targets = [
                DataTarget(
                    model_id=owner.id, project_connection_id=store.id,
                    display_name=store.display_name, target_type="postgresql",
                )
                for owner, store in [
                    (model, stores[0]), (model, stores[1]),
                    (other_model, stores[2]), (model, stores[3]), (model, stores[2]),
                ]
            ]
            db.add_all(targets)
            await db.flush()
            candidates = []
            for target in targets:
                candidate = _month_agg()
                candidate.model_id = model.id
                candidate.target_id = target.id
                candidate.target_schema = schema
                candidates.append(candidate)
            # Make the newest assets the ineligible ones, regardless of input order.
            refreshed = datetime.now(timezone.utc)
            for offset, candidate in enumerate(candidates):
                candidate.last_refreshed_at = refreshed - timedelta(seconds=offset)
            await db.commit()

        async def inventory(model_id, db):
            return list(reversed(candidates))

        monkeypatch.setattr("src.semantic.binder.load_active_aggregates", inventory)
        counts = {"targets": 0, "joined_connections": 0, "standalone_connections": 0}

        def count_reads(conn, cursor, statement, parameters, context, executemany):
            if "FROM data_targets" in statement:
                counts["targets"] += 1
            if "JOIN project_connections" in statement:
                counts["joined_connections"] += 1
            if "FROM project_connections" in statement:
                counts["standalone_connections"] += 1

        async with factory() as db:
            engine = db.bind.sync_engine
            event.listen(engine, "before_cursor_execute", count_reads)
            try:
                start = perf_counter()
                decision = await router._try_derived_exact_route(bound, db, target_dialect="postgres")
                elapsed_ms = (perf_counter() - start) * 1000
            finally:
                event.remove(engine, "before_cursor_execute", count_reads)
            record_property("derived_connection_route_ms", round(elapsed_ms, 3))
            print(f"Derived aggregate connection resolution: {elapsed_ms:.3f} ms, reads={counts}")
            assert counts == {"targets": 1, "joined_connections": 1, "standalone_connections": 1}
            assert decision is not None
            assert decision.route_type == "aggregate"
            assert decision.aggregate_id == str(candidates[-1].id)


@pytest.mark.parametrize("route", ["ordinary", "secured", "derived"])
async def test_failed_inventory_read_preserves_governed_source_answer(route, monkeypatch):
    """Bug-14116: recover a failed PostgreSQL read without losing caller state or RLS."""
    from conftest import make_bound_query, make_dimension, make_measure
    from shared.security.predicate_compiler import CompiledPredicate
    from src.api._sql_disclosure import consumer_route_reason
    from src.routing.aggregate_matcher import AggregateSkipReason
    from src.routing.router import route_query

    async with _schema_session() as (factory, schema):
        async with factory() as db:
            await _seed_source_and_saved(db, schema)
            fact = f'"{schema}".p41_orders_fact'
            await db.execute(text(f"INSERT INTO {fact} VALUES ('EMEA', 3)"))
            group_key = "LOWER(region)" if route == "derived" else "region"
            query = f"SELECT {group_key}, SUM(amount) FROM {fact} GROUP BY {group_key}"

            async def broken_inventory(model_id, session, **options):
                await session.execute(text("SELECT unreadable_column FROM pg_catalog.pg_class"))

            async def source_sql(bound_query, session, **options):
                # Like a normal rewrite, it needs the same metadata session.
                assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
                return f"{query} ORDER BY {group_key}"

            monkeypatch.setattr("src.routing.router.rewrite_for_source", source_sql)
            bound = make_bound_query([make_dimension("region")], [make_measure("amount")])
            if route == "derived":
                from test_derived_exact_serving import _BDE, _Occ

                bound = make_bound_query([], [make_measure("amount")], raw_sql=query)
                bound.logical_query.expression_occurrences = [_Occ("region-key", "GROUP_KEY")]
                bound.bound_derived_expressions = [
                    _BDE("region-lower", group_key, "region-key", ["region-column"], ["region"]),
                ]
                monkeypatch.setattr("src.semantic.binder.load_active_aggregates", broken_inventory)
            else:
                monkeypatch.setattr("src.routing.aggregate_matcher.load_active_aggregates", broken_inventory)
            compiled = CompiledPredicate(
                sql_expression="region = 'EMEA'",
                active_rule_ids=("region-scope",),
                security_dimension_columns=("region",),
            ) if route == "secured" else None
            decision = await route_query(bound, db, row_security=compiled, render_dialect="postgres")
            assert decision.route_type == "source"
            assert AggregateSkipReason.METADATA_UNAVAILABLE in decision.aggregate_skipped_reasons
            assert "Aggregate metadata could not be read" in decision.reason
            consumer_reason = consumer_route_reason(
                decision.route_type, decision.reason, list(compiled.active_rule_ids) if compiled else [],
            )
            assert "aggregate metadata could not be read" in consumer_reason
            assert decision.pending_hit_credit is None
            expected_rows = [("EMEA", Decimal("15"))]
            if route != "secured":
                expected_rows.insert(0, ("APAC", Decimal("100")))
            if route == "derived":
                expected_rows = [(region.lower(), amount) for region, amount in expected_rows]
            assert (await db.execute(text(decision.rewritten_query))).all() == expected_rows
