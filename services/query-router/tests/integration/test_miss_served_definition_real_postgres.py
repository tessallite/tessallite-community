"""Only misses valid for the deployed definition count as demand (Bug-11558, Bug-11712).

Constitution 4.13: after a redeploy only queries valid for the deployed model
count as optimiser demand. A miss bound to an earlier definition than the one
deployed when it is logged (an in-flight query) is judged by the publication
rule (``shared.model_change_impact``): ignored when the change affects it,
counted toward the deployed definition when it does not. The logger reads the
deploy pointer under the model row's share lock and the ON CONFLICT clause and
RETURNING row decide the rollup, so only PostgreSQL proves the contract:

* an affected in-flight miss changes nothing, before the rollup restart, after
  it, or where no row exists yet;
* the first miss bound to the deployed definition restarts the rollup;
* an in-flight miss of a query the change does not affect keeps counting;
* a deploy that is moving the pointer is waited for, so its in-flight misses
  are judged against it.

Test escape: Bug-11558's guard asserted only the stored served definition,
not the counts, reasons and predicates of the rollup. Guard: this module.
Tier: T2.

Run:
    cd tessallite/services/query-router
    TESSALLITE_VERSIONING_DB_URL=postgresql+asyncpg://user:pw@127.0.0.1:5432/db \
      pytest tests/integration/test_miss_served_definition_real_postgres.py -v
"""
from __future__ import annotations

import asyncio
import copy
import os
import uuid
import time
from unittest.mock import AsyncMock
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db.models import AuditEvent, Model, ModelVersion, Project, QueryLog, QueryMissLog, RouteLog
from shared.miss_reason_taxonomy import (
    merge_miss_reason,
    miss_excluded_from_optimization,
    model_change_reason,
)
from shared.tests.real_pg import registered_tenant_authority
from shared.tests.schema_setup import create_tenant_tables
from shared.tests.workload_fixtures import workload_test_account_id
from shared.security.predicate_compiler import Principal
from shared.auth.middleware import CurrentUser
from shared.workload_binding import WorkloadCaller

from src.ir.logical_query import BoundQuery, RouteDecision
from src.logging.query_logger import _workload_fingerprint, log_query, log_query_miss

pytestmark = [pytest.mark.integration, pytest.mark.asyncio,
              pytest.mark.real_snapshot_resolver, pytest.mark.real_population_resolvers]

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ.get(
    "TESSALLITE_IMPORTER_REHYDRATION_DB_URL"
)
_T0 = datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc)
_QUERY_FINGERPRINT = "b" * 64
_TENANT = f"recorded-replay-{uuid.uuid4().hex}"
_CALLER = WorkloadCaller.from_user(CurrentUser(
    user_id="recorded-analyst", email="recorded-analyst", tenant_id=_TENANT, role="viewer", roles=["analyst"],
    account_id=workload_test_account_id("recorded-analyst"),
))
_FINGERPRINT = _workload_fingerprint(SimpleNamespace(
    logical_query=SimpleNamespace(query_fingerprint=_QUERY_FINGERPRINT, protocol="jdbc"),
    workload_principal=Principal(user_identity="recorded-analyst", roles=frozenset({"analyst"})),
    workload_caller=_CALLER,
))


@pytest_asyncio.fixture(autouse=True)
async def _recorded_tenant_authority(monkeypatch):
    if not _DB_URL:
        pytest.skip("no versioning/importer Postgres URL configured")
    async with registered_tenant_authority(_DB_URL, monkeypatch, tenant_id=_TENANT):
        yield


@asynccontextmanager
async def _isolated_schema(**pool_options):
    if not _DB_URL:
        pytest.skip("no versioning/importer Postgres URL configured")
    schema = f"bug11558_{uuid.uuid4().hex}"
    boot = create_async_engine(_DB_URL, future=True)
    async with boot.begin() as conn:
        await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        await conn.exec_driver_sql(f'SET search_path TO "{schema}"')
        await create_tenant_tables(
            conn, tables=["audit_events", "query_miss_logs", "models", "model_versions", "query_logs", "route_logs",
                          "personas", "persona_tag_restrictions", "persona_users", "data_tags", "data_tag_columns",
                          "dimensions", "row_security_rules", "user_access_bindings", "local_users",
                          "model_settings", "project_settings", "tenant_settings"],
        )
    await boot.dispose()

    engine = create_async_engine(_DB_URL, future=True, **pool_options)

    @event.listens_for(engine.sync_engine, "checkout")
    def _set_search_path(dbapi_connection, _record, _proxy):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        cursor.execute(f'SET search_path TO "{schema}"')
        cursor.close()

    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        drop = create_async_engine(_DB_URL, future=True)
        async with drop.begin() as conn:
            await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await drop.dispose()


async def _grant_recorded_analyst_access(session, model_id):
    """Fixture callers need the same live project grant as real executions."""
    from shared.db.models import UserAccessBinding

    model = await session.get(Model, model_id)
    session.add(UserAccessBinding(
        user_identity=_CALLER.user_id, project_id=model.project_id, role="viewer",
    ))
    await session.commit()


def _bound(model_id, version_id, epoch, measure="revenue") -> BoundQuery:
    logical = SimpleNamespace(
        query_fingerprint=_QUERY_FINGERPRINT,
        raw_query=f"SELECT region, SUM({measure}) FROM sales GROUP BY region",
        protocol="jdbc",
        grain=["region"], has_unresolvable_where=False, has_complex_sql=False,
    )
    model = SimpleNamespace(id=model_id, deployed_version_id=version_id, deploy_epoch=epoch)
    return BoundQuery(
        logical_query=logical, model=model,
        resolved_dimensions=[SimpleNamespace(name="region")],
        resolved_measures=[SimpleNamespace(name=measure)],
        resolved_filters=[],
        workload_principal=Principal(user_identity="recorded-analyst", roles=frozenset({"analyst"})),
        workload_caller=_CALLER,
    )


_OLD = {"measures": [{"id": "m1", "name": "revenue", "expression": "SUM(amount)"},
                     {"id": "m2", "name": "margin", "expression": "SUM(profit)"}]}
# The publication changes revenue's value; margin is untouched.
_NEW = {"measures": [{"id": "m1", "name": "revenue", "expression": "SUM(net_amount)"},
                     {"id": "m2", "name": "margin", "expression": "SUM(profit)"}]}


async def _deployed_model(factory, *, epoch, deployed=True):
    """A model with versions 5 (old) and 6 (new), deployed at ``epoch``."""
    model_id, project_id = uuid.uuid4(), uuid.uuid4()
    old_version, new_version = uuid.uuid4(), uuid.uuid4()
    async with factory() as session:
        session.add(Project(id=project_id, slug=f"p{project_id.hex[:8]}", display_name="P"))
        await session.flush()
        session.add(Model(id=model_id, project_id=project_id, slug="m", display_name="M", seed="s"))
        await session.flush()
        session.add_all([
            ModelVersion(id=old_version, model_id=model_id, version_number=5,
                         snapshot_json=_OLD, created_by="t"),
            ModelVersion(id=new_version, model_id=model_id, version_number=6,
                         snapshot_json=_NEW, created_by="t"),
        ])
        await session.flush()
        model = await session.get(Model, model_id)
        model.deployed_version_id = new_version if deployed else None
        model.deploy_epoch = epoch
        await session.commit()
    return model_id, old_version, new_version


def _excluded_row(model_id, version, epoch, count=400) -> QueryMissLog:
    """The row as publication leaves it: prior misses excluded."""
    return QueryMissLog(
        model_id=model_id, query_fingerprint=_FINGERPRINT,
        miss_reason=model_change_reason("grain_missing"),
        miss_reason_counts_json=merge_miss_reason(
            None, None, _T0, legacy_reason="grain_missing",
            legacy_occurrence_count=count, legacy_first_seen_at=_T0,
        ),
        requested_measures=["revenue"], requested_dimensions=["region"],
        occurrence_count=count, first_seen_at=_T0, last_seen_at=_T0,
        served_version_id=version, served_deploy_epoch=epoch,
    )


def _rollup(row: QueryMissLog) -> tuple:
    """Everything a miss contributes to optimiser demand."""
    return (row.occurrence_count, row.first_seen_at, row.last_seen_at, row.miss_reason,
            row.miss_reason_counts_json, row.predicates_json, row.predicate_variants_json,
            row.requested_dimensions, row.requested_measures, row.requested_grain,
            row.normalized_query, row.served_version_id, row.served_deploy_epoch)


async def _rows(factory, model_id) -> list[QueryMissLog]:
    async with factory() as session:
        return list((await session.execute(
            select(QueryMissLog).where(QueryMissLog.model_id == model_id)
        )).scalars())


async def _row(factory, model_id) -> QueryMissLog:
    rows = await _rows(factory, model_id)
    assert len(rows) == 1
    return rows[0]


async def _log(factory, bound, reason="grain_missing") -> None:
    async with factory() as session:
        await log_query_miss(session, bound, reason)


async def test_affected_in_flight_miss_never_changes_the_rollup():
    async with _isolated_schema() as factory:
        model_id, old_version, new_version = await _deployed_model(factory, epoch=6)
        async with factory() as session:
            session.add(_excluded_row(model_id, new_version, 6))
            await session.commit()

        # Before the restart: in flight across the deploy, bound to version 5.
        before = _rollup(await _row(factory, model_id))
        await _log(factory, _bound(model_id, old_version, 5), "stale")
        assert _rollup(await _row(factory, model_id)) == before

        # Bound to the deployed definition: the rollup restarts from it.
        await _log(factory, _bound(model_id, new_version, 6))
        row = await _row(factory, model_id)
        assert row.occurrence_count == 1
        assert not miss_excluded_from_optimization(row.miss_reason_counts_json, row.miss_reason)
        assert (row.served_version_id, row.served_deploy_epoch) == (new_version, 6)

        # After the restart: a slower in-flight miss still changes nothing.
        restarted = _rollup(row)
        await _log(factory, _bound(model_id, old_version, 5), "stale")
        assert _rollup(await _row(factory, model_id)) == restarted


async def test_affected_in_flight_miss_creates_no_first_row():
    async with _isolated_schema() as factory:
        model_id, old_version, _new = await _deployed_model(factory, epoch=6)
        await _log(factory, _bound(model_id, old_version, 5))
        assert await _rows(factory, model_id) == []


async def test_miss_after_undeploy_is_ignored():
    async with _isolated_schema() as factory:
        model_id, _old, new_version = await _deployed_model(factory, epoch=7, deployed=False)
        await _log(factory, _bound(model_id, new_version, 6))
        assert await _rows(factory, model_id) == []


async def test_still_valid_in_flight_miss_keeps_counting():
    async with _isolated_schema() as factory:
        model_id, old_version, new_version = await _deployed_model(factory, epoch=6)
        # First-ever row: counted toward the deployed definition.
        await _log(factory, _bound(model_id, old_version, 5, measure="margin"))
        row = await _row(factory, model_id)
        assert row.occurrence_count == 1
        assert (row.served_version_id, row.served_deploy_epoch) == (new_version, 6)
        # An existing row keeps accumulating, current or in flight.
        await _log(factory, _bound(model_id, new_version, 6, measure="margin"))
        await _log(factory, _bound(model_id, old_version, 5, measure="margin"), "stale")
        row = await _row(factory, model_id)
        assert row.occurrence_count == 3
        assert {e.get("reason"): e["occurrence_count"] for e in row.miss_reason_counts_json} == {
            "grain_missing": 2, "stale": 1,
        }
        assert (row.served_version_id, row.served_deploy_epoch) == (new_version, 6)


async def test_every_code_of_a_long_structured_reason_survives_persistence():
    """Bug-17261: a miss naming many refused candidates keeps every declared
    code in the stored reason, its history and the counted trace, on the first
    write and on the repeat."""
    from shared.miss_reason_taxonomy import split_reason_codes
    from src.api.routes import counted_miss_reason
    from src.parsing.sql_parser import parse_sql_to_ir

    codes = sorted([
        "connection_behaviour_differs", "exact_grain_mismatch", "grain_missing",
        "join_population_mismatch", "measure_missing", "persona_scope",
        "physical_identity_missing", "physical_schema_mismatch", "physical_schema_unproven",
        "quantile_proof_failed", "select_dim_missing", "stat_type_mismatch", "version_mismatch",
    ])
    decision = RouteDecision("source", "SELECT 1", "No aggregate served",
                             aggregate_skipped_reasons=list(reversed(codes)))
    reason = counted_miss_reason(decision)
    assert len(reason) > 255
    async with _isolated_schema() as factory:
        model_id, _old, version = await _deployed_model(factory, epoch=6)
        bound = _bound(model_id, version, 6)
        bound.logical_query = parse_sql_to_ir(bound.logical_query.raw_query, model_id, protocol="jdbc")
        log_ids = []
        for _ in range(2):
            async with factory() as session:
                log = await log_query(session, bound, decision, execution_ms=1, rows_returned=1,
                                      bytes_processed=0)
                await log_query_miss(session, bound, reason, observed_at=log.created_at,
                                     query_log_id=log.id)
                log_ids.append(log.id)
        row = await _row(factory, model_id)
        assert row.occurrence_count == 2
        assert row.miss_reason == reason
        assert split_reason_codes(row.miss_reason) == codes
        assert {e.get("reason"): e["occurrence_count"] for e in row.miss_reason_counts_json} == {reason: 2}
        async with factory() as session:
            traces = (await session.execute(select(RouteLog.route_stage, RouteLog.detail).where(
                RouteLog.query_log_id.in_(log_ids), RouteLog.route_stage.in_(["bind", "route"]),
            ))).all()
        assert sorted(d["counted_miss_reason"] for stage, d in traces if stage == "bind") == [reason, reason]
        route = [d for stage, d in traces if stage == "route"]
        assert len(route) == 2 and all(sorted(d["aggregate_skipped_reasons"]) == codes for d in route)


@pytest.mark.parametrize("rollup_state", ["absent", "excluded", "current"])
async def test_inflight_miss_uses_its_own_join_trace_after_a_newer_trace_commits(rollup_state):
    """Bug-11919: a newer request must not overwrite an old miss's evidence."""
    from src.parsing.sql_parser import parse_sql_to_ir

    async with _isolated_schema() as factory:
        model_id, old_version, new_version = await _deployed_model(factory, epoch=6)
        removed, kept = str(uuid.uuid4()), str(uuid.uuid4())
        earlier = _bound(model_id, old_version, 5)
        later = _bound(model_id, new_version, 6)
        for bound in (earlier, later):
            bound.logical_query = parse_sql_to_ir(bound.logical_query.raw_query, model_id, protocol="jdbc")
        old = copy.deepcopy(_OLD)
        old["joins"] = [{"id": join, "left_table_id": "fact", "right_table_id": table,
                         "join_type": "left", "population_participation": "preserve_base_rows"}
                        for join, table in [(removed, "old_lookup"), (kept, "kept_lookup")]]
        new = copy.deepcopy(old)
        new["joins"] = new["joins"][1:]
        async with factory() as session:
            (await session.get(ModelVersion, old_version)).snapshot_json = old
            (await session.get(ModelVersion, new_version)).snapshot_json = new
            if rollup_state != "absent":
                row = _excluded_row(model_id, new_version, 6)
                row.query_fingerprint = _workload_fingerprint(earlier)
                if rollup_state == "current":
                    row.occurrence_count, row.miss_reason, row.miss_reason_counts_json = 1, "grain_missing", None
                session.add(row)
            await session.commit()

        for bound, joins in [(earlier, [removed]), (later, [kept])]:
            bound.source_evidence.join_ids = joins
            async with factory() as session:
                await log_query(session, bound, RouteDecision("source", "SELECT 1", "source"),
                                execution_ms=1, rows_returned=1, bytes_processed=0)
        async with factory() as session:
            newest = (await session.execute(select(RouteLog.detail).select_from(RouteLog)
                .join(QueryLog, QueryLog.id == RouteLog.query_log_id).where(
                QueryLog.model_id == model_id, RouteLog.route_stage == "bind",
            ).order_by(QueryLog.created_at.desc()).limit(1))).scalar_one()
            assert newest["source_join_ids"] == [kept]
        before = [_rollup(row) for row in await _rows(factory, model_id)]
        await _log(factory, earlier, "stale")
        assert [_rollup(row) for row in await _rows(factory, model_id)] == before


@pytest.mark.parametrize("uses_default", [False, True])
async def test_inflight_default_dependency_does_not_require_a_persisted_query_trace(uses_default):
    """Best-effort logging is not the authority for the current request."""
    from src.parsing.sql_parser import parse_sql_to_ir

    async with _isolated_schema() as factory:
        model_id, old_version, new_version = await _deployed_model(factory, epoch=6)
        old = copy.deepcopy(_OLD)
        old["measures"][1]["default_agg"] = "sum"
        new = copy.deepcopy(old)
        new["measures"][1]["default_agg"] = "avg"
        async with factory() as session:
            (await session.get(ModelVersion, old_version)).snapshot_json = old
            (await session.get(ModelVersion, new_version)).snapshot_json = new
            await session.commit()
        bound = _bound(model_id, old_version, 5)
        predicate = "margin" if uses_default else "SUM(margin)"
        bound.logical_query = parse_sql_to_ir(
            bound.logical_query.raw_query + f" HAVING {predicate} > 100", model_id, protocol="jdbc",
        )
        # This is the renderer-produced witness tested with real source SQL
        # in test_column_usage_stable_refs_8074.
        bound.source_evidence.default_aggregation_measure_ids = ["m2"] if uses_default else []
        bound.source_evidence.join_ids = []
        await _log(factory, bound)
        rows = await _rows(factory, model_id)
        assert len(rows) == (0 if uses_default else 1)
        if rows:
            assert (rows[0].served_version_id, rows[0].served_deploy_epoch) == (new_version, 6)


@pytest.mark.parametrize("side", ["old", "new"])
@pytest.mark.parametrize("state", ["pruned", "json_null", "list", "scalar", "empty",
                                   "columns_without_tables", "malformed_rows", "unavailable"])
async def test_unavailable_snapshot_never_adds_or_restarts_inflight_demand(side, state):
    """Unprovable compatibility leaves existing history intact and creates no demand."""
    async with _isolated_schema() as factory:
        model_id, old_version, new_version = await _deployed_model(factory, epoch=6)
        async with factory() as session:
            session.add(_excluded_row(model_id, new_version, 6))
            target = old_version if side == "old" else new_version
            if state == "pruned":
                await session.execute(delete(ModelVersion).where(ModelVersion.id == target))
            else:
                version = await session.get(ModelVersion, target)
                if state == "unavailable":
                    version.snapshot_unavailable = True
                else:
                    version.snapshot_json = {
                        "json_null": None, "list": [], "scalar": "unreadable", "empty": {},
                        "columns_without_tables": {"columns": [{"id": "orphan"}]},
                        "malformed_rows": {"measures": [None]},
                    }[state]
            await session.commit()
        before = _rollup(await _row(factory, model_id))
        # Margin is unchanged in valid snapshots: a fail-open comparison would
        # restart this history and credit another occurrence.
        await _log(factory, _bound(model_id, old_version, 5, measure="margin"))
        assert _rollup(await _row(factory, model_id)) == before
        first = _bound(model_id, old_version, 5, measure="margin")
        first.logical_query.query_fingerprint = "c" * 64
        await _log(factory, first)
        assert len(await _rows(factory, model_id)) == 1


async def test_fresh_miss_records_its_bound_served_definition():
    """Bug-14079: miss rollups retain demand without duplicating statement values."""
    async with _isolated_schema() as factory:
        model_id, _old, new_version = await _deployed_model(factory, epoch=3)
        bound = _bound(model_id, new_version, 3)
        bound.logical_query.raw_query = (
            "SELECT region, SUM(revenue) FROM sales WHERE region = 'North' GROUP BY region"
        )
        await _log(factory, bound)
        row = await _row(factory, model_id)
        assert (row.served_version_id, row.served_deploy_epoch) == (new_version, 3)
        assert row.normalized_query is None

        async with factory() as session:
            legacy = await session.get(QueryMissLog, row.id)
            legacy.normalized_query = bound.logical_query.raw_query
            await session.commit()
        await _log(factory, bound)
        row = await _row(factory, model_id)
        assert row.occurrence_count == 2
        assert row.normalized_query is None


@pytest.mark.parametrize("mandatory", [False, True])
@pytest.mark.parametrize("used_join", [False, True])
async def test_bug11996_inflight_population_follows_unchanged_join_inputs(mandatory, used_join):
    from shared.tests.workload_fixtures import joined_population_snapshot

    async with _isolated_schema() as factory:
        model_id, old_version, new_version = await _deployed_model(factory, epoch=6)
        old = joined_population_snapshot()
        if not mandatory:
            old["joins"][0]["population_participation"] = "preserve_base_rows"
        new = copy.deepcopy(old)
        new["tables"][2]["physical_name"] = "replacement_lookup"
        async with factory() as session:
            (await session.get(ModelVersion, old_version)).snapshot_json = old
            (await session.get(ModelVersion, new_version)).snapshot_json = new
            await session.commit()
        bound = _bound(model_id, old_version, 5)
        bound.source_evidence.join_ids = ["lookup_join"] if used_join else []
        await _log(factory, bound)
        rows = await _rows(factory, model_id)
        assert len(rows) == (0 if mandatory or used_join else 1)


@pytest.mark.parametrize("group", ["sales_group", "stock_group"])
@pytest.mark.parametrize("change", ["fact", "membership", "lookup"])
@pytest.mark.parametrize("dimension_only", [False, True])
async def test_inflight_population_only_demand_uses_its_selected_fact_group(group, change, dimension_only):
    from shared.tests.workload_fixtures import shared_dimension_population_snapshot

    async with _isolated_schema() as factory:
        model_id, old_version, new_version = await _deployed_model(factory, epoch=6)
        old = shared_dimension_population_snapshot()
        new = copy.deepcopy(old)
        if change == "fact":
            new["tables"][0]["physical_name"] = "replacement_sales"
        elif change == "membership":
            new["fact_groups"][0]["table_bindings"].pop()
        else:
            new["tables"][2]["physical_name"] = "replacement_lookup"
        async with factory() as session:
            (await session.get(ModelVersion, old_version)).snapshot_json = old
            (await session.get(ModelVersion, new_version)).snapshot_json = new
            await session.commit()
        bound = _bound(model_id, old_version, 5)
        bound.resolved_measures[0].name = "__row_count"
        bound.logical_query.raw_query = "SELECT COUNT(*) FROM sales"
        if dimension_only:
            bound.resolved_measures = []
            bound.logical_query.raw_query = "SELECT region FROM sales GROUP BY region"
        bound.logical_query.composed_fact_group_id = group
        bound.source_evidence.join_ids = []
        await _log(factory, bound)
        rows = await _rows(factory, model_id)
        assert len(rows) == (0 if group == "sales_group" else 1)


@pytest.mark.parametrize("different_groups", [False, True])
async def test_bug11997_identical_count_sql_keeps_each_groups_demand(different_groups):
    from shared.tests.workload_fixtures import joined_population_snapshot
    from src.parsing.sql_parser import parse_sql_to_ir

    async with _isolated_schema() as factory:
        model_id, _old, version = await _deployed_model(factory, epoch=6)
        async with factory() as session:
            (await session.get(ModelVersion, version)).snapshot_json = joined_population_snapshot()
            await session.commit()
        for group in ["sales_group", "stock_group" if different_groups else "sales_group"]:
            bound = _bound(model_id, version, 6, measure="__row_count")
            bound.logical_query = parse_sql_to_ir("SELECT COUNT(*) FROM sales", model_id, protocol="jdbc")
            bound.logical_query.composed_fact_group_id = group
            bound.resolved_dimensions = []
            bound.source_evidence.join_ids = []
            async with factory() as session:
                log = await log_query(session, bound, RouteDecision("source", "SELECT 1", "source"),
                                      execution_ms=1, rows_returned=1, bytes_processed=0)
                await log_query_miss(session, bound, "grain_missing", observed_at=log.created_at,
                                     query_log_id=log.id)
        rows = await _rows(factory, model_id)
        assert sorted(row.occurrence_count for row in rows) == ([1, 1] if different_groups else [2])
        async with factory() as session:
            history = (await session.execute(select(QueryLog.query_fingerprint).where(
                QueryLog.model_id == model_id,
            ))).scalars().all()
        assert set(history) == {row.query_fingerprint for row in rows}


@pytest.mark.parametrize("name", ["Year", "Calendar.Year"])
async def test_bug11998_inflight_hierarchy_alias_uses_the_selected_namespace(name):
    from shared.tests.workload_fixtures import seed_workload_model

    async with _isolated_schema() as factory:
        async with factory() as session:
            f = await seed_workload_model(session)
            await _grant_recorded_analyst_access(session, f.model_id)
            old = copy.deepcopy(f.old)
            level = {"id": str(uuid.uuid4()), "name": "Year", "ordinal": 0,
                     "key_attribute_source": "physical_column", "key_attribute_id": old["columns"][0]["id"]}
            old["hierarchies"] = [{"id": str(uuid.uuid4()), "name": "Calendar", "levels": [level]}]
            new = copy.deepcopy(old)
            new["hierarchies"].append({"id": str(uuid.uuid4()), "name": "Fiscal", "levels": [
                {**level, "id": str(uuid.uuid4()), "key_attribute_id": old["columns"][1]["id"]},
            ]})
            (await session.get(ModelVersion, f.old_version)).snapshot_json = old
            (await session.get(ModelVersion, f.new_version)).snapshot_json = new
            await session.commit()
        bound = _bound(f.model_id, f.old_version, 1)
        bound.resolved_dimensions[0].name = name
        bound.logical_query.grain = [name]
        bound.logical_query.raw_query = f'SELECT "{name}", SUM(revenue) FROM sales GROUP BY "{name}"'
        await _log(factory, bound)
        assert len(await _rows(factory, f.model_id)) == (0 if name == "Year" else 1)


@pytest.mark.parametrize("restart", [False, True])
async def test_bug11994_demand_starts_at_its_first_successful_execution(restart):
    from src.parsing.sql_parser import parse_sql_to_ir

    async with _isolated_schema() as factory:
        model_id, _old, new_version = await _deployed_model(factory, epoch=3)
        bound = _bound(model_id, new_version, 3)
        bound.logical_query = parse_sql_to_ir(bound.logical_query.raw_query, model_id, protocol="jdbc")
        bound.logical_query.query_fingerprint = _QUERY_FINGERPRINT
        if restart:
            async with factory() as session:
                session.add(_excluded_row(model_id, new_version, 3))
                await session.commit()
        async with factory() as session:
            log = await log_query(session, bound, RouteDecision("source", "SELECT 1", "source"),
                                  execution_ms=1, rows_returned=1, bytes_processed=0)
            await log_query_miss(session, bound, "grain_missing", observed_at=log.created_at)
        row = await _row(factory, model_id)
        assert row.first_seen_at == log.created_at
        assert row.occurrence_count == 1


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("persona_scoped", [False, True])
async def test_reversed_miss_writes_share_current_period_and_keep_latest_observation(restart, persona_scoped):
    """Accepted writes need period ownership, not timestamp-order inference."""
    from shared.db.models import Persona
    from shared.miss_reason_taxonomy import current_demand_history_sql
    from src.parsing.sql_parser import parse_sql_to_ir

    async with _isolated_schema() as factory:
        model_id, _old, version = await _deployed_model(factory, epoch=6)
        bound = _bound(model_id, version, 6)
        bound.logical_query = parse_sql_to_ir(bound.logical_query.raw_query, model_id, protocol="jdbc")
        persona = uuid.uuid4() if persona_scoped else None
        if persona:
            async with factory() as session:
                session.add(Persona(id=persona, model_id=model_id, name="Analyst", slug="analyst"))
                await session.commit()

        async def record(when):
            async with factory() as session:
                log = await log_query(
                    session, bound, RouteDecision("source", "SELECT 1", "source"),
                    execution_ms=1000, rows_returned=1, bytes_processed=1000, persona_id=persona,
                )
                log.created_at = when
                await session.commit()
                return log

        async def count(log):
            async with factory() as session:
                await log_query_miss(session, bound, "grain_missing", persona_id=persona,
                                     observed_at=log.created_at, query_log_id=log.id)

        if restart:
            prior = await record(_T0)
            await count(prior)
            async with factory() as session:
                row = (await session.execute(select(QueryMissLog))).scalar_one()
                row.miss_reason = model_change_reason(row.miss_reason)
                await session.commit()

        early = await record(_T0 + timedelta(minutes=1))
        late = await record(_T0 + timedelta(minutes=2))
        await count(late)
        await count(early)
        async with factory() as session:
            eligible = set((await session.execute(select(QueryLog.id).where(
                QueryLog.model_id == model_id, current_demand_history_sql(),
            ))).scalars())
            assert eligible == {early.id, late.id}
            row = (await session.execute(select(QueryMissLog))).scalar_one()
            assert row.occurrence_count == 2
            assert row.first_seen_at == row.last_seen_at == late.created_at
            assert row.predicate_variants_json[0]["last_seen_at"] == late.created_at.isoformat()
            assert row.miss_reason_counts_json[0]["last_seen_at"] == late.created_at.isoformat()
            details = (await session.execute(select(RouteLog.detail).where(
                RouteLog.query_log_id.in_([early.id, late.id]), RouteLog.route_stage == "bind",
            ))).scalars().all()
            assert len(details) == 2
            assert all(detail["counted_miss"] is True for detail in details)
            assert all(detail["counted_miss_reason"] == row.miss_reason for detail in details)
            assert all(detail["demand_period_start"] == late.created_at.isoformat() for detail in details)


@pytest.mark.parametrize("outcome", ["counted", "old_affected", "cache", "maintenance", "invalid_field"])
async def test_bug11994_success_history_credits_only_the_miss_owners_verdict(outcome):
    from shared.audit.logger import audit
    from src.parsing.sql_parser import parse_sql_to_ir

    async with _isolated_schema() as factory:
        model_id, old_version, new_version = await _deployed_model(factory, epoch=6)
        bound = _bound(model_id, old_version if outcome == "old_affected" else new_version,
                       5 if outcome == "old_affected" else 6)
        bound.logical_query = parse_sql_to_ir(bound.logical_query.raw_query, model_id, protocol="jdbc")
        if outcome == "invalid_field":
            bound.uses_invalid_objects = [("measure", "revenue")]
        async with factory() as session:
            log = await log_query(
                session, bound, RouteDecision("source", "SELECT 1", "source"),
                execution_ms=1000, rows_returned=1, bytes_processed=1000,
                client_kind="maintenance" if outcome == "maintenance" else None,
                cache_status="cache_hit" if outcome == "cache" else None,
            )
            if outcome == "invalid_field":
                await audit(session, action="query.execute", severity="info", target_id=model_id)
            if outcome not in {"cache", "maintenance"}:
                await log_query_miss(session, bound, "grain_missing",
                                     observed_at=log.created_at, query_log_id=log.id)
        async with factory() as session:
            detail = (await session.execute(select(RouteLog.detail).where(
                RouteLog.query_log_id == log.id, RouteLog.route_stage == "bind",
            ))).scalar_one()
            assert detail["counted_miss"] is (outcome == "counted")
            if outcome == "invalid_field":
                event = (await session.execute(select(AuditEvent).where(
                    AuditEvent.target_id == model_id,
                ))).scalar_one()
                assert event.action == "query.execute"
        rows = await _rows(factory, model_id)
        assert sum(row.occurrence_count for row in rows) == (1 if outcome == "counted" else 0)


async def test_miss_logged_while_a_deploy_moves_the_pointer_is_judged_against_it():
    """The logger waits for an uncommitted pointer move, then sees it."""
    async with _isolated_schema() as factory:
        model_id, old_version, new_version = await _deployed_model(factory, epoch=5)
        async with factory() as deploy:
            model = await deploy.get(Model, model_id)
            model.deployed_version_id = old_version
            await deploy.commit()
            model.deployed_version_id = new_version
            model.deploy_epoch = 6
            await deploy.flush()  # the deploy holds the model row
            pending = asyncio.create_task(_log(factory, _bound(model_id, old_version, 5)))
            async with factory() as probe:
                for _ in range(200):
                    waiting = (await probe.execute(text(
                        "SELECT count(*) FROM pg_locks WHERE NOT granted"
                    ))).scalar_one()
                    if waiting:
                        break
                    await asyncio.sleep(0.05)
            assert waiting and not pending.done()
            await deploy.commit()
        await pending
        assert await _rows(factory, model_id) == []


@pytest.mark.parametrize("mode", ["allow_list", "cls"])
async def test_access_change_keeps_inflight_demand_without_binding_again(mode, monkeypatch):
    """Bug-19725: demand is valid for the deployed model, so an access change drops none."""
    from shared.tests.workload_fixtures import seed_workload_model
    from src.api import workload_binding

    async def refuse(*_args, **_kwargs):
        raise AssertionError("logging a miss bound a recorded query again")

    monkeypatch.setattr(workload_binding, "bind_recorded_workloads", refuse)
    async with _isolated_schema() as factory:
        async with factory() as session:
            f = await seed_workload_model(session, mode=mode)
            await session.commit()
        async with factory() as session:
            await log_query_miss(session, _bound(f.model_id, f.old_version, 1), "grain_missing",
                                 persona_id=f.persona_id)
        row, = await _rows(factory, f.model_id)
        assert (row.occurrence_count, row.served_version_id) == (1, f.new_version)
        assert not miss_excluded_from_optimization(row.miss_reason_counts_json, row.miss_reason)


async def test_rebind_uses_selected_snapshot_and_restores_session_and_request_pin():
    from shared.tests.workload_fixtures import seed_workload_model
    from shared.workload_binding import RecordedWorkload, WorkloadBindRequest
    from src.api.workload_binding import bind_recorded_workloads
    from src.semantic.snapshot_resolver import resolve_deployed_shape

    async with _isolated_schema() as factory:
        async with factory() as session:
            f = await seed_workload_model(session)
            await _grant_recorded_analyst_access(session, f.model_id)
            model = await session.get(Model, f.model_id)
            # Use a selected shape that differs from the committed definition.
            import copy
            selected = copy.deepcopy(f.selected)
            selected["measures"][1]["name"] = "new_margin"
            before = await resolve_deployed_shape(model, session)
            result = await bind_recorded_workloads(session, WorkloadBindRequest(
                model_id=f.model_id, version_id=uuid.uuid4(), deploy_epoch=3, snapshot=selected,
                queries=[RecordedWorkload(query=sql, persona_id=f.persona_id,
                                          caller=_CALLER,
                                          principal=Principal(user_identity="recorded-analyst", roles=frozenset({"analyst"})))
                         for sql in ["SELECT SUM(new_margin) FROM sales", "SELECT SUM(margin) FROM sales"]],
            ))
            assert result == [True, False]
            assert (model.deployed_version_id, model.deploy_epoch) == (f.new_version, 2)
            assert model not in session.dirty
            assert await resolve_deployed_shape(model, session) is before
            await session.commit()
        async with factory() as session:
            model = await session.get(Model, f.model_id)
            assert (model.deployed_version_id, model.deploy_epoch) == (f.new_version, 2)


@pytest.mark.parametrize("model_specific", [False, True])
async def test_recorded_replay_rechecks_current_model_entitlement_after_revocation(model_specific):
    """F4/Bug-12278: a service replay never lends its access to the caller."""
    from shared.db.models import UserAccessBinding
    from shared.db.model_write_lock_guard import model_write_lock_exempt
    from shared.tests.workload_fixtures import seed_workload_model
    from shared.workload_binding import RecordedWorkload, WorkloadBindRequest
    from src.api.workload_binding import bind_recorded_workloads

    async with _isolated_schema() as factory:
        async with factory() as session:
            f = await seed_workload_model(session)
            model = await session.get(Model, f.model_id)
            binding = UserAccessBinding(
                user_identity=_CALLER.user_id, project_id=model.project_id,
                model_id=f.model_id if model_specific else None, role="viewer",
            )
            session.add(binding)
            await session.commit()
            body = WorkloadBindRequest(
                model_id=f.model_id, version_id=f.new_version, deploy_epoch=2, snapshot=f.selected,
                queries=[RecordedWorkload(
                    query="SELECT SUM(margin) FROM sales", persona_id=f.persona_id,
                    caller=_CALLER, principal=Principal(
                        user_identity=_CALLER.user_id, roles=frozenset(_CALLER.roles),
                    ),
                )],
            )
            assert await bind_recorded_workloads(session, body) == [True]
            await session.delete(binding)
            # Another user's grant cannot keep this caller's demand alive.
            session.add(UserAccessBinding(
                user_identity="another-analyst", project_id=model.project_id, role="viewer",
            ))
            await session.commit()
            assert await bind_recorded_workloads(session, body) == [False]
            # Regranting on another model also does not grant this model.
            other_model_id = uuid.uuid4()
            async with model_write_lock_exempt(session, "test: another entitled model"):
                session.add(Model(id=other_model_id, project_id=model.project_id,
                                  slug="other-sales", display_name="Other sales", seed="other"))
                await session.flush()
            session.add(UserAccessBinding(
                user_identity=_CALLER.user_id, project_id=model.project_id,
                model_id=other_model_id, role="viewer",
            ))
            await session.commit()
            assert await bind_recorded_workloads(session, body) == [False]


@pytest.mark.parametrize("role", ["tenant_admin", "viewer", "modeler"])
@pytest.mark.parametrize("account_state", ["demoted", "disabled", "deleted", "revoked"])
async def test_recorded_administrator_replay_rechecks_live_authority(account_state, role, monkeypatch):
    """F1/F4: account revocation wins even when project bindings survive."""
    from shared.auth import middleware
    from shared.db.models import LocalUser
    from shared.tests.workload_fixtures import seed_workload_model
    from shared.workload_binding import RecordedWorkload, WorkloadBindRequest
    from src.api.workload_binding import bind_recorded_workloads

    async with _isolated_schema() as factory:
        async with factory() as session:
            f = await seed_workload_model(session)
            identity = "administrator@example.test"
            account = LocalUser(username=identity, email=identity, hashed_password="unused",
                                role=role, is_active=True)
            session.add(account)
            await session.commit()

            async def db_for_user(_tenant):
                yield session

            monkeypatch.setattr(middleware, "get_tenant_db", db_for_user)
            user = CurrentUser(user_id=identity, email=identity, tenant_id=_TENANT, role=role, account_id=account.id)
            body = WorkloadBindRequest(
                model_id=f.model_id, version_id=f.new_version, deploy_epoch=2, snapshot=f.selected,
                queries=[RecordedWorkload(query="SELECT SUM(margin) FROM sales", persona_id=f.persona_id,
                    caller=WorkloadCaller.from_user(user), principal=Principal.from_current_user(user))],
            )
            from shared.db.models import UserAccessBinding
            model = await session.get(Model, f.model_id)
            if role != "tenant_admin":
                session.add(UserAccessBinding(user_identity=identity, project_id=model.project_id, role="modeler"))
            await session.commit()
            # A surviving grant never revives a revoked human account.
            assert await bind_recorded_workloads(session, body) == [True]
            if account_state == "deleted":
                await session.delete(account)
            elif account_state == "demoted":
                account.role = "member"
            elif account_state == "disabled":
                account.is_active = False
            else:
                account.token_version += 1
            await session.commit()
            assert await bind_recorded_workloads(session, body) == [False]


@pytest.mark.parametrize("case, expected", [
    ("revoked", False), ("granted", True), ("privileged", True),
    ("project_modeler", True), ("locked", True), ("locked_conflict", False),
    ("voluntary_filter", True),
])
async def test_recorded_replay_uses_executions_persona_entitlement(case, expected, monkeypatch):
    """Bug-12097: replay shares execution's grant, identity and lock decision."""
    from fastapi import HTTPException, Request
    from shared.auth.middleware import CurrentEmbedUser, CurrentUser
    from shared.db.model_write_lock_guard import model_write_lock_exempt
    from shared.db.models import LocalUser, Persona, UserAccessBinding
    from shared.tests.workload_fixtures import seed_workload_model
    from shared.workload_binding import RecordedWorkload, WorkloadBindRequest
    from src.api import routes
    from src.api.workload_binding import bind_recorded_workloads
    from src.security.persona_gate import resolve_execution_persona

    async with _isolated_schema() as factory:
        async with factory() as session:
            f = await seed_workload_model(session)
            model = await session.get(Model, f.model_id)
            async with model_write_lock_exempt(session, "test: persona audience grant"):
                persona = await session.get(Persona, f.persona_id)
                persona.audience_roles = ["analyst"]
                persona.bypass_row_security = case != "voluntary_filter"
                await session.commit()
            identity = str(uuid.uuid4())
            user = CurrentUser(user_id=identity, email="analyst@example.test", tenant_id=_TENANT,
                               role="tenant_admin" if case == "privileged" else "viewer", roles=["analyst"],
                               account_id=workload_test_account_id(identity))
            session.add(LocalUser(id=user.account_id, username=identity, email=identity, hashed_password="unused",
                                  role=user.role, is_active=True))
            if case == "privileged":

                async def db_for_admin(_tenant):
                    yield session

                monkeypatch.setattr("shared.auth.middleware.get_tenant_db", db_for_admin)
            if case.startswith("locked"):
                user = CurrentEmbedUser(user_id=identity, email=user.email, tenant_id=_TENANT,
                                        persona_id=str(f.persona_id), model_ids=[str(f.model_id)],
                                        project_ids=[str(model.project_id)], rls_role="analyst",
                                        token_id=str(uuid.uuid4()), capabilities=["query"], expires_at=int(time.time()) + 3600)
                monkeypatch.setattr("shared.auth.embed_revocation.is_embed_token_revoked",
                                    AsyncMock(return_value=False))
            session.add(UserAccessBinding(user_identity=identity, project_id=model.project_id,
                                          role="modeler" if case == "project_modeler" else "viewer"))
            await session.commit()
            # The grant exists when the report originally runs.
            assert (await resolve_execution_persona(session, current_user=user, model_id=str(f.model_id),
                    requested_persona_id=str(f.persona_id))).id == f.persona_id
            async with model_write_lock_exempt(session, "test: revoke recorded audience"):
                if case != "granted":
                    persona.audience_roles = ["another-audience"]
                await session.commit()
            requested = f.other_persona_id if case == "locked_conflict" else f.persona_id
            caller = WorkloadCaller.from_user(user)
            principal = Principal.from_current_user(user)
            if not expected:
                async def db_for_user(_tenant):
                    yield session

                monkeypatch.setattr('shared.db.session.get_tenant_db', db_for_user)
                with pytest.raises(HTTPException) as error:
                    await routes.execute_query(
                        routes.ExecuteRequest(model_id=str(f.model_id), persona_id=str(requested),
                                              raw_query="SELECT SUM(margin) FROM sales"),
                        Request({"type": "http", "headers": []}), current_user=user,
                        x_simulate_principal=None, x_simulate_roles=None,
                        x_simulate_groups=None, x_simulate_claims=None,
                    )
                assert error.value.status_code == 403
                assert "persona" in str(error.value.detail).lower()
            else:
                assert (await resolve_execution_persona(session, current_user=user, model_id=str(f.model_id),
                        requested_persona_id=str(requested))).id == requested
            verdict = await bind_recorded_workloads(session, WorkloadBindRequest(
                model_id=f.model_id, version_id=f.new_version, deploy_epoch=2, snapshot=f.selected,
                queries=[RecordedWorkload(query="SELECT SUM(margin) FROM sales", persona_id=requested,
                                          principal=principal, caller=caller)],
            ))
            assert verdict == [expected]


@pytest.mark.parametrize("shared_alias", [False, True])
async def test_conformed_binding_replay_and_inflight_demand_use_the_selected_group(shared_alias):
    """Bug-12098/Bug-12104: ambiguity and alias binding use the selected group."""
    from shared.tests.workload_fixtures import conformed_workload_snapshots, seed_workload_model
    from shared.db.model_write_lock_guard import model_write_lock_exempt
    from shared.workload_binding import RecordedWorkload, WorkloadBindRequest
    from src.api.workload_binding import bind_recorded_workloads

    async with _isolated_schema() as factory:
        async with factory() as session:
            f = await seed_workload_model(session)
            await _grant_recorded_analyst_access(session, f.model_id)
            old, selected = conformed_workload_snapshots(f.old)
            if shared_alias:
                old["conformed_dimensions"][0]["name"] = "shared_region"
                selected = copy.deepcopy(old)
            async with model_write_lock_exempt(session, "test: conformed served definitions"):
                (await session.get(ModelVersion, f.old_version)).snapshot_json = old
                (await session.get(ModelVersion, f.new_version)).snapshot_json = selected
                await session.commit()
            groups = [g["id"] for g in old["fact_groups"]]
            principal = Principal(user_identity="recorded-analyst", roles=frozenset({"analyst"}))
            queries = ([
                RecordedWorkload(query="SELECT shared_region, country FROM sales GROUP BY shared_region, country",
                                 fact_group_id=group, principal=principal, caller=_CALLER)
                for group in groups
            ] if shared_alias else [
                RecordedWorkload(query=f"SELECT region, country, SUM({measure}) FROM sales GROUP BY region, country",
                                 fact_group_id=group, principal=principal, caller=_CALLER)
                for group, measure in zip(groups, ("margin", "other_revenue"))
            ])
            verdicts = await bind_recorded_workloads(session, WorkloadBindRequest(
                model_id=f.model_id, version_id=f.new_version, deploy_epoch=2,
                snapshot=selected, queries=queries,
            ))
            assert verdicts == ([True, True] if shared_alias else [False, True])
            if not shared_alias:
                for group, measure, count in zip(groups, ("margin", "other_revenue"), (0, 1)):
                    late = _bound(f.model_id, f.old_version, 1, measure)
                    late.resolved_dimensions.append(SimpleNamespace(name="country"))
                    late.logical_query.composed_fact_group_id = group
                    await log_query_miss(session, late, "grain_missing")
                    rows = (await session.execute(select(QueryMissLog).where(
                        QueryMissLog.model_id == f.model_id,
                        QueryMissLog.query_fingerprint == _workload_fingerprint(late)))).scalars().all()
                    assert sum(r.occurrence_count for r in rows) == count


async def test_render_copy_keeps_publication_and_inflight_join_witnesses():
    """Bug-12040: actual SQL, logged history and both impact readers agree."""
    from label_ids import label_id
    from test_render_golden import _attach_deployed_shape, _grouped_render_with_unshown_measure
    from shared.model_change_impact import model_change_impact, trace_witnessed_workloads
    from src.rewrite.source_sql import rewrite_for_source

    async with _isolated_schema() as factory:
        model_id, old_version, new_version = await _deployed_model(factory, epoch=5)
        original, rendered, graph = _grouped_render_with_unshown_measure("HAVING SUM(profit) > 100")
        original.model.id, original.model.deployed_version_id, original.model.deploy_epoch = model_id, old_version, 5
        original.logical_query.model_id = str(model_id)
        original.logical_query.query_fingerprint = "c" * 64
        table_ids = {table.id: uuid.UUID(int=100 + index)
                     for index, table in enumerate(sorted(graph.tables, key=lambda row: row.id))}
        column_ids = {column.id: uuid.UUID(int=200 + index)
                      for index, column in enumerate(sorted(graph.columns, key=lambda row: row.id))}
        for table in graph.tables:
            table.physical_name = "w26_sales" if table.id == label_id("t-fact") else "w26_country"
        _attach_deployed_shape(original, graph)
        rendered.deployed_shape = original.deployed_shape
        sql = await rewrite_for_source(rendered, graph, target_dialect="postgres")
        old = {"measures": [{"id": "revenue", "name": "revenue"}, {"id": "profit", "name": "profit"}],
               "joins": [{"id": str(label_id("j-1")), "left_table_id": str(label_id("t-fact")), "right_table_id": str(label_id("t-dim")),
                          "left_column_id": str(label_id("c-fkey")), "right_column_id": str(label_id("c-dkey")),
                          "population_participation": "enrichment_only"}]}
        selected = copy.deepcopy(old)
        selected["joins"][0]["right_column_id"] = str(label_id("alternative_key"))
        async with factory() as session:
            await session.execute(text("CREATE TABLE w26_sales(amount NUMERIC, profit NUMERIC, country_id INTEGER)"))
            await session.execute(text("CREATE TABLE w26_country(id INTEGER, country_name TEXT)"))
            await session.execute(text("INSERT INTO w26_sales VALUES (100,60,1),(200,60,1),(50,10,2)"))
            await session.execute(text("INSERT INTO w26_country VALUES (1,'EU'),(2,'NA')"))
            assert list((await session.execute(text(sql))).all()) == [("EU", 300)]
            (await session.get(ModelVersion, old_version)).snapshot_json = old
            (await session.get(ModelVersion, new_version)).snapshot_json = selected
            model = await session.get(Model, model_id)
            model.deployed_version_id = old_version
            await session.commit()
            log = await log_query(session, original, RouteDecision(
                route_type="source", rewritten_query=sql, reason="grain_missing",
            ), execution_ms=1, rows_returned=1, bytes_processed=0)
            await log_query_miss(session, original, "grain_missing", observed_at=log.created_at, query_log_id=log.id)
            traces = list((await session.execute(select(RouteLog.detail).where(
                RouteLog.query_log_id == log.id, RouteLog.route_stage == "bind",
            ))).scalars())
            assert len(traces) == 1 and traces[0]["source_join_ids"] == [str(label_id("j-1"))]
            impact = model_change_impact(old, selected)
            assert await trace_witnessed_workloads(
                session, model_id, impact, [_workload_fingerprint(original)],
            ) == {None: {_workload_fingerprint(original)}}
            before = _rollup(await _row(factory, model_id))
            model.deployed_version_id, model.deploy_epoch = new_version, 6
            await session.commit()
        await _log(factory, original)
        assert _rollup(await _row(factory, model_id)) == before

@pytest.mark.parametrize(
    "recorded_sql, add_calculated_measure",
    [
        ("SELECT SUM(revenue) FROM sales", False),
        ("SELECT SUM(revenue_doubled) FROM sales", True),
        ("SELECT amount + 1 AS adjusted_amount FROM sales", False),
    ],
    ids=["direct-restricted-column", "calculated-measure-closure", "derived-expression-leaf"],
)
async def test_publication_replay_rejects_cls_denied_queries_and_normal_serve_is_403(
    recorded_sql, add_calculated_measure, monkeypatch,
):
    """INT-001: replay uses the serving CLS closure, including derived leaves."""
    from fastapi import HTTPException, Request
    from shared.db.model_write_lock_guard import model_write_lock_exempt
    from shared.db.models import Persona, UserAccessBinding
    from shared.tests.workload_fixtures import seed_workload_model
    from shared.workload_binding import RecordedWorkload, WorkloadBindRequest
    from src.api import routes
    from src.api.workload_binding import bind_recorded_workloads

    async with _isolated_schema() as factory:
        async with factory() as session:
            f = await seed_workload_model(session, mode="cls")
            binding_epoch = 2
            if add_calculated_measure:
                async with model_write_lock_exempt(session, "test: calculated CLS measure"):
                    snapshot = copy.deepcopy(f.selected)
                    base = next(m for m in snapshot["measures"] if m["name"] == "revenue")
                    calculated_id = uuid.uuid4()
                    expression = 'measure("revenue") * 2'
                    calculated = {
                        **base,
                        "id": str(calculated_id),
                        "name": "revenue_doubled",
                        "source_column_id": None,
                        "user_defined_attribute_id": None,
                        "measure_type": "calculated",
                        "expression": expression,
                    }
                    snapshot["measures"].append(calculated)
                    included = [*snapshot["personas"][0]["included_measure_ids"], str(calculated_id)]
                    snapshot["personas"][0]["included_measure_ids"] = included
                    persona_row = await session.get(Persona, f.persona_id)
                    persona_row.included_measure_ids = included
                    version = await session.get(ModelVersion, f.new_version)
                    version.snapshot_json = snapshot
                    model_row = await session.get(Model, f.model_id)
                    model_row.deploy_epoch = 3
                    f.selected = snapshot
                    binding_epoch = 3
                    await session.commit()

            model = await session.get(Model, f.model_id)
            async with model_write_lock_exempt(session, "test: CLS replay admission"):
                persona = await session.get(Persona, f.persona_id)
                persona.audience_roles = ["analyst"]
                await session.commit()
            user = CurrentUser(
                user_id="recorded-analyst", email="recorded-analyst@example.test",
                tenant_id=_TENANT, role="viewer", roles=["analyst"], account_id=_CALLER.account_id,
            )
            session.add(UserAccessBinding(
                user_identity=user.user_id, project_id=model.project_id, role="viewer",
            ))
            await session.commit()
            principal = Principal(
                user_identity=user.user_id, roles=frozenset({"analyst"}),
            )
            replay = await bind_recorded_workloads(session, WorkloadBindRequest(
                model_id=f.model_id, version_id=f.new_version, deploy_epoch=binding_epoch,
                snapshot=f.selected,
                queries=[RecordedWorkload(
                    query=recorded_sql, protocol="jdbc", dialect="postgresql",
                    persona_id=f.persona_id, principal=principal,
                    caller=WorkloadCaller.from_user(user),
                )],
            ))
            assert replay == [False]

            async def db_for_user(_tenant):
                yield session

            monkeypatch.setattr('shared.db.session.get_tenant_db', db_for_user)
            with pytest.raises(HTTPException) as error:
                await routes.execute_query(
                    routes.ExecuteRequest(
                        model_id=str(f.model_id), persona_id=str(f.persona_id),
                        raw_query=recorded_sql,
                    ),
                    Request({"type": "http", "headers": []}),
                    current_user=user,
                    x_simulate_principal=None, x_simulate_roles=None,
                    x_simulate_groups=None, x_simulate_claims=None,
                )
            assert error.value.status_code == 403
            assert error.value.detail["error_code"] in {
                "COLUMN_RESTRICTED", "OBJECT_NOT_AVAILABLE",
            }

async def test_incompatible_mapping_source_is_422_for_serving_and_false_for_replay(monkeypatch):
    """INT-002: normal serving and publication replay share source admission."""
    from fastapi import HTTPException, Request
    from shared.db.model_write_lock_guard import model_write_lock_exempt
    from shared.db.models import ModelTable, Persona, UserAccessBinding
    from shared.tests.workload_fixtures import seed_workload_model
    from shared.workload_binding import RecordedWorkload, WorkloadBindRequest
    from src.api import routes
    from src.api.workload_binding import bind_recorded_workloads

    async with _isolated_schema() as factory:
        async with factory() as session:
            f = await seed_workload_model(session, mode="row_security")
            model = await session.get(Model, f.model_id)
            source_id = (await session.execute(
                select(ModelTable.source_id).where(ModelTable.model_id == f.model_id)
            )).scalar_one()
            async with model_write_lock_exempt(session, "test: mapping-source replay admission"):
                persona = await session.get(Persona, f.persona_id)
                persona.audience_roles = ["analyst"]
                await session.commit()
            from shared.db.models import LocalUser
            session.add(LocalUser(id=workload_test_account_id("mapping-user"), username="mapping-user", email="mapping-user", hashed_password="unused",
                                  role="viewer", is_active=True))
            user = CurrentUser(
                user_id="mapping-user", email="mapping@example.test", tenant_id=_TENANT,
                role="viewer", roles=["analyst"], account_id=workload_test_account_id("mapping-user"),
            )
            session.add(UserAccessBinding(
                user_identity=user.user_id, project_id=model.project_id, role="viewer",
            ))
            await session.commit()
            principal = Principal(
                user_identity=user.user_id, roles=frozenset({"analyst"}),
            )
            compiled = SimpleNamespace(
                mapping_source_ids=[str(uuid.uuid4())], policy_hash="mapping-policy",
                security_column_owners=(),
            )
            monkeypatch.setattr('src.api.governed_query.select_governed_fact_group', AsyncMock(return_value=compiled))
            monkeypatch.setattr('src.security.has_active_rules', lambda _compiled: True)
            monkeypatch.setattr(
                'src.api.governed_query.touched_source_ids',
                AsyncMock(return_value={str(source_id)}),
            )

            async def db_for_user(_tenant):
                yield session

            monkeypatch.setattr('shared.db.session.get_tenant_db', db_for_user)
            query = "SELECT SUM(revenue) FROM sales"
            with pytest.raises(HTTPException) as error:
                await routes.execute_query(
                    routes.ExecuteRequest(
                        model_id=str(f.model_id), persona_id=str(f.persona_id), raw_query=query,
                    ),
                    Request({"type": "http", "headers": []}), current_user=user,
                    x_simulate_principal=None, x_simulate_roles=None,
                    x_simulate_groups=None, x_simulate_claims=None,
                )
            assert error.value.status_code == 422
            assert error.value.detail["error_type"] == "rls_cross_source_mapping"

            verdicts = await bind_recorded_workloads(session, WorkloadBindRequest(
                model_id=f.model_id, version_id=f.new_version, deploy_epoch=2,
                snapshot=f.selected,
                queries=[RecordedWorkload(
                    query=query, protocol="jdbc", dialect="postgresql",
                    persona_id=f.persona_id, principal=principal,
                    caller=WorkloadCaller.from_user(user),
                )],
            ))
            assert verdicts == [False]


async def test_concurrent_recorded_admin_probes_reuse_two_connection_pool(monkeypatch):
    """F2: both pool slots may already be held by simultaneous publications."""
    from shared.auth import middleware
    from shared.db.models import LocalUser
    from shared.tests.workload_fixtures import seed_workload_model
    from shared.workload_binding import RecordedWorkload, WorkloadBindRequest
    from src.api.workload_binding import bind_recorded_workloads

    async with _isolated_schema(pool_size=2, max_overflow=0, pool_timeout=0.3) as factory:
        async with factory() as session:
            f = await seed_workload_model(session)
            session.add(LocalUser(id=workload_test_account_id("pool-admin"), username="pool-admin", email="pool-admin", hashed_password="unused",
                                  role="tenant_admin", is_active=True))
            await session.commit()
        async def tenant_db(_tenant):
            async with factory() as db:
                yield db
        monkeypatch.setattr(middleware, "get_tenant_db", tenant_db)
        user = CurrentUser(user_id="pool-admin", email="pool-admin", tenant_id=_TENANT, role="tenant_admin",
                           account_id=workload_test_account_id("pool-admin"))
        body = WorkloadBindRequest(model_id=f.model_id, version_id=f.new_version, deploy_epoch=2,
            snapshot=f.selected, queries=[RecordedWorkload(query="SELECT SUM(margin) FROM sales",
                persona_id=f.persona_id, caller=WorkloadCaller.from_user(user),
                principal=Principal.from_current_user(user))])
        ready = asyncio.Barrier(2)
        async def probe():
            async with factory() as db:
                await db.execute(select(Model).where(Model.id == f.model_id))
                await ready.wait()
                return await bind_recorded_workloads(db, body)
        assert await asyncio.gather(probe(), probe()) == [[True], [True]]


@pytest.mark.parametrize("restriction", ["project", "model", "query", "revoked", "legacy", "expired", "expiry_missing"])
async def test_recorded_embed_replay_preserves_scope_and_revocation(restriction, monkeypatch):
    """F5: publication cannot recover broader rights than the original embed."""
    from shared.auth.middleware import CurrentEmbedUser
    from shared.tests.workload_fixtures import seed_workload_model
    from shared.workload_binding import RecordedWorkload, WorkloadBindRequest
    from src.api.workload_binding import bind_recorded_workloads

    revoked = AsyncMock(return_value=False)
    monkeypatch.setattr("shared.auth.embed_revocation.is_embed_token_revoked", revoked)
    async with _isolated_schema() as factory:
        async with factory() as db:
            f = await seed_workload_model(db)
            model = await db.get(Model, f.model_id)
            embed = CurrentEmbedUser(user_id="embed", email="embed", tenant_id=_TENANT,
                persona_id=str(f.persona_id), rls_role="analyst", token_id=str(uuid.uuid4()),
                project_ids=[str(model.project_id)], model_ids=[str(f.model_id)], capabilities=["query"],
                expires_at=int(time.time()) + 3600)
            query = RecordedWorkload(query="SELECT SUM(margin) FROM sales", persona_id=f.persona_id,
                caller=WorkloadCaller.from_user(embed), principal=Principal.from_current_user(embed))
            body = WorkloadBindRequest(model_id=f.model_id, version_id=f.new_version, deploy_epoch=2,
                                       snapshot=f.selected, queries=[query])
            assert await bind_recorded_workloads(db, body) == [True]
            if restriction == "project":
                query.caller.embed_scope.project_ids = [str(uuid.uuid4())]
            elif restriction == "model":
                query.caller.embed_scope.model_ids = [str(uuid.uuid4())]
            elif restriction == "query":
                query.caller.embed_scope.capabilities = []
            elif restriction == "revoked":
                revoked.return_value = True
            elif restriction in {"expired", "expiry_missing"}:
                query.caller.embed_scope.expires_at = int(time.time()) - 1 if restriction == "expired" else None
            else:
                query.caller.embed_scope = None
            assert await bind_recorded_workloads(db, body) == [False]
