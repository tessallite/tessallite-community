"""Publication-time miss exclusion on real PostgreSQL (Bug-11424..11427).

The deploy-time impact check selects affected query-miss rows with PostgreSQL
JSONB operators, ``DISTINCT ON`` and row locks. A mocked session cannot prove
those semantics, so this module runs the production function against a fully
migrated tenant schema:

* Bug-11426: the witness is the newest bind trace that compiled a source
  plan; a later accelerated trace (no source plan) does not hide join use.
* Bug-11427: witnesses are read in one set-based query before locking, and
  only affected miss rows are locked.
* Bug-11424: a COUNT(*) miss depends on its fact population.
* Bug-11425: a fact-group membership change affects that group's queries.
* Bug-11624: every value-defining measure field and the columns it names.
* Bug-11625: an added join affects queries that joined its endpoint tables.
* Bug-11626: calendar and hierarchy changes affect time-variant queries.
* Bug-11558: an excluded row records the annotating publication's version
  and deploy epoch.

Run:
    cd tessallite/services/model-service
    TESSALLITE_TESTING=1 \
    TESSALLITE_VERSIONING_DB_URL=postgresql+asyncpg://user:pw@127.0.0.1:5432/db \
      pytest tests/integration/test_publication_impact_witness_db.py -v
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.exc import DBAPIError

from shared.db.models import ModelVersion, QueryLog, QueryMissLog, RouteLog
from shared.tests.real_pg import registered_tenant_authority
from shared.tests.workload_fixtures import workload_test_account_id
from src.api.versions import _mark_model_change_affected_misses

from tests.integration.test_phase1_declarations_db import (  # noqa: F401
    _migrated_db as _migrated_schema_db,
    _seed_declarations,
)

pytestmark = [pytest.mark.integration]

_T0 = datetime.now(timezone.utc) - timedelta(hours=1)
_MARK = "model-change-affecting-the-query"
_PRINCIPAL = {"user_identity": "recorded-analyst", "roles": ["analyst"], "groups": [], "claims": {}}
_CALLER = {"user_id": "recorded-analyst", "email": "recorded-analyst", "tenant_id": "test",
           "role": "viewer", "roles": ["analyst"], "persona_id": None, "kind": "user",
           "account_id": str(workload_test_account_id("recorded-analyst"))}


@pytest_asyncio.fixture
async def _migrated_db(_migrated_schema_db, monkeypatch):
    _, schema = _migrated_schema_db
    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ["TESSALLITE_IMPORTER_REHYDRATION_DB_URL"]
    async with registered_tenant_authority(url, monkeypatch, tenant_id=schema.removesuffix("_meta")):
        yield _migrated_schema_db


def _recorded_caller(session):
    return {**_CALLER, "tenant_id": session.info["tenant_id"]}


async def _seed_recorded_workload(session, *, identities=("recorded-analyst",), **kwargs):
    """Bug-12309: valid reports need current grants before persona replay."""
    from shared.db.models import LocalUser, Model, UserAccessBinding
    from shared.tests.workload_fixtures import seed_workload_model

    fixture = await seed_workload_model(session, **kwargs)
    model = await session.get(Model, fixture.model_id)
    session.add_all([LocalUser(id=workload_test_account_id(identity), username=identity, email=identity, role="viewer",
                               hashed_password="unused", is_active=True)
                     for identity in identities if identity != "recorded-analyst"])
    session.add_all([UserAccessBinding(user_identity=identity, project_id=model.project_id, role="viewer")
                     for identity in identities])
    await session.commit()
    return fixture


_ROUTER_START_SECONDS = 180


@pytest.fixture(scope="module")
def _workload_router():
    """One owned HTTP process for recording and replay in the disposable database."""
    if not (os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ.get("TESSALLITE_IMPORTER_REHYDRATION_DB_URL")):
        pytest.skip("requires an explicit disposable versioning database")
    from shared.config.settings import get_settings
    from src.api import versions

    with socket.socket() as available:
        available.bind(("127.0.0.1", 0))
        port = available.getsockname()[1]
    # Embed replay checks the real revocation owner in this disposable DB.
    from shared.db.models import RevokedEmbedToken, SystemSetting
    revocation_engine = create_engine((os.environ.get("TESSALLITE_VERSIONING_DB_URL") or
        os.environ["TESSALLITE_IMPORTER_REHYDRATION_DB_URL"]).replace("+asyncpg", "+psycopg2"))
    with revocation_engine.begin() as connection:
        connection.execute(text("CREATE SCHEMA IF NOT EXISTS tess_system"))
        RevokedEmbedToken.__table__.create(connection, checkfirst=True)
        SystemSetting.__table__.create(connection, checkfirst=True)
    revocation_engine.dispose()
    root = Path(__file__).resolve().parents[4]
    environment = {**os.environ, "PYTHONPATH": str(root), "TESSALLITE_TESTING": "1",
                   "TESSALLITE_WORKLOAD_BIND_DELAY_SECONDS": "0.15",
                   "SYSTEM_DATABASE_URL": os.environ.get("TESSALLITE_VERSIONING_DB_URL") or
                                          os.environ["TESSALLITE_IMPORTER_REHYDRATION_DB_URL"]}
    process = subprocess.Popen(
        [sys.executable, "-m", "shared.tests.workload_binding_server", str(port)],
        cwd=root / "services/query-router", env=environment,
        stdout=subprocess.DEVNULL,
    )
    # ``versions`` keeps the settings it loaded at import. The workload probe reads
    # the current ones, which are another object once a test cleared their cache.
    addressed = {id(item): item for item in (versions._settings, get_settings())}.values()
    previous = [(item, item.QUERY_ROUTER_URL) for item in addressed]
    try:
        # The router imports the whole query-router binding stack before it
        # listens; on a busy machine that alone can take tens of seconds
        # (Bug-12368). A process that exits fails at once, so the deadline
        # only bounds a start that hangs.
        deadline = time.monotonic() + _ROUTER_START_SECONDS
        while True:
            if process.poll() is not None:
                pytest.fail("Dedicated workload router failed to start")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    pytest.fail(
                        f"Dedicated workload router did not listen within {_ROUTER_START_SECONDS}s"
                    )
                time.sleep(0.05)
        for item, _ in previous:
            item.QUERY_ROUTER_URL = f"http://127.0.0.1:{port}"
        yield versions._settings.QUERY_ROUTER_URL
    finally:
        for item, address in previous:
            item.QUERY_ROUTER_URL = address
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


async def _record_query_misses(router, schema, *, model, persona, measure, subjects, group=None):
    async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
        response = await client.post(
            f"{router}/_test/{schema.removesuffix('_meta')}/record-misses",
            json={
                "model_id": str(model.id), "version_id": str(model.deployed_version_id),
                "deploy_epoch": model.deploy_epoch,
                "persona_id": str(persona), "fact_group_id": group, "measure": measure,
                "subjects": [{"user_identity": user, "role": role} for user, role in subjects],
            },
        )
        response.raise_for_status()
        return response.json()


async def _previous_version(session, model_id, snapshot) -> uuid.UUID:
    version = ModelVersion(model_id=model_id, version_number=901, snapshot_json=snapshot,
                           created_by="publication-impact-test")
    session.add(version)
    await session.flush()
    return version.id


def _miss(model_id, fingerprint, persona_id=None, measures=("revenue",), dimensions=()):
    return QueryMissLog(model_id=model_id, query_fingerprint=fingerprint, persona_id=persona_id,
                        miss_reason="grain_missing", requested_measures=list(measures),
                        requested_dimensions=list(dimensions), occurrence_count=3,
                        first_seen_at=_T0, last_seen_at=_T0)


def _trace(session, model_id, fingerprint, persona_id, minutes, detail):
    log = QueryLog(id=uuid.uuid4(), model_id=model_id, persona_id=persona_id, protocol="jdbc", raw_query="SELECT 1",
                   query_fingerprint=fingerprint, route_type="source",
                   created_at=_T0 + timedelta(minutes=minutes))
    session.add(log)
    session.add(RouteLog(query_log_id=log.id, route_stage="bind", detail=detail))


def _request_trace(session, miss, *, fact_group_id=None):
    """A real successful request carries its input dialect in the bind trace."""
    log = QueryLog(id=uuid.uuid4(), model_id=miss.model_id, persona_id=miss.persona_id,
                   protocol="jdbc", raw_query=miss.normalized_query,
                   query_fingerprint=miss.query_fingerprint, route_type="source", status="success",
                   created_at=miss.last_seen_at)
    trace = RouteLog(query_log_id=log.id, route_stage="bind",
                     detail={"input_dialect": "postgres", "fact_group_id": fact_group_id,
                             "principal": _PRINCIPAL, "caller": _recorded_caller(session)})
    session.add_all([log, trace])
    return log, trace


async def _reasons(session, model_id) -> dict[tuple[str, uuid.UUID | None], str]:
    rows = (await session.execute(select(QueryMissLog).where(QueryMissLog.model_id == model_id))).scalars()
    return {(row.query_fingerprint, row.persona_id): row.miss_reason for row in rows}


@pytest.mark.asyncio
@pytest.mark.parametrize("remove_suggested_measure", [False, True])
async def test_security_publication_handles_validated_suggestion_shapes_without_report_context(
    _migrated_db, _workload_router, remove_suggested_measure,
):
    """Synthetic aggregate demand is not an executed user's report.

    The producer's stable shape identity remains distinct from report history.
    Real reports still bind under their recorded principal; changed suggestion
    fields are excluded by the ordinary definition-impact owner.
    """
    import hashlib
    import json
    from shared.db.models import Model
    from src.api import versions

    factory, schema = _migrated_db
    async with factory() as session:
        f = await _seed_recorded_workload(session, mode="row_security")
        shape = {"model_id": str(f.model_id), "grain": ["region"], "measures": ["revenue"]}
        fingerprint = hashlib.sha256(("agent_suggestion:" + json.dumps(shape, sort_keys=True)).encode()).hexdigest()
        suggestion = _miss(f.model_id, fingerprint, measures=("revenue",), dimensions=("region",))
        suggestion.requested_grain = ["region"]
        report = _miss(f.model_id, "c" * 64, measures=("margin",))
        report.normalized_query = "SELECT SUM(margin) FROM sales"
        session.add_all([suggestion, report])
        _request_trace(session, report)
        selected = await session.get(ModelVersion, f.new_version)
        if remove_suggested_measure:
            await versions.acquire_model_definition_lock(session, f.model_id)
            selected.snapshot_json = {**f.selected, "measures": [
                m for m in f.selected["measures"] if m["name"] != "revenue"
            ]}
        selected_snapshot = selected.snapshot_json
        model = await session.get(Model, f.model_id)
        model.deployed_version_id, model.deploy_epoch = f.old_version, 1
        await session.commit()
        await versions.acquire_model_definition_lock(session, f.model_id)
        model.deployed_version_id, model.deploy_epoch = f.new_version, 2
        await session.flush()
        await versions._mark_model_change_affected_misses(
            session, f.model_id, f.old_version, selected_snapshot,
            new_version_id=f.new_version, new_epoch=2,
        )
        await session.commit()
        await session.refresh(suggestion)
        await session.refresh(report)
        assert (_MARK in suggestion.miss_reason) == remove_suggested_measure
        assert report.miss_reason == "grain_missing"
        assert suggestion.occurrence_count == report.occurrence_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", ["revert", "discard"])
async def test_version_restore_repairs_invalid_composite_draft(
    _migrated_db, _workload_router, monkeypatch, client, override_auth, restore,
):
    """Bug-11915, Bug-13745, Bug-14649, Bug-18009: recover from an invalid draft."""
    from src.auth.middleware import CurrentUser
    from src.auth import rbac
    from shared.db.models import (
        FactGroup, FactGroupTableBinding, Measure, Model, ModelColumn, ModelTable, Persona, UserAccessBinding,
    )
    from shared.db.model_write_lock_guard import model_write_lock_exempt
    from shared.model_snapshot import consistent_read
    from shared.model_snapshot.serialiser import SnapshotReferenceError, snapshot_model
    from shared.schemas.pydantic_models import MeasureCreate, MeasureUpdate
    from src.api import measures, versions

    factory, schema = _migrated_db
    async with factory() as session:
        f = await _seed_declarations(session, with_shared_calculation=False)

        async def tenant_db(_tenant):
            yield session

        async def no_remote_effect(*args, **kwargs):
            pass

        monkeypatch.setattr(measures, "get_tenant_db", tenant_db)
        monkeypatch.setattr(measures, "acquire_model_definition_lock", versions.acquire_model_definition_lock)
        monkeypatch.setattr(versions, "get_tenant_db", tenant_db)
        monkeypatch.setattr(versions, "_evict_query_router_cache", no_remote_effect)
        monkeypatch.setattr(versions, "emit_webhook", no_remote_effect)
        monkeypatch.setattr(versions, "git_target", no_remote_effect)
        monkeypatch.setattr(versions, "finish_model_publication", no_remote_effect)
        user = CurrentUser(tenant_id=schema.removesuffix("_meta"), user_id="test",
                           email="revert@example.test", role="tenant_admin")

        peer_snapshot = await snapshot_model(f.second_model_id, session)
        peer_version = await _previous_version(session, f.second_model_id, peer_snapshot)
        await session.commit()
        published = await versions.deploy_model(
            f.project_id, f.second_model_id, versions.DeployBody(version_id=peer_version),
            current_user=user, system_db=None,
        )
        assert published["deployed_version_id"] == str(peer_version)

        operands = [
            {"id": str(uuid.uuid4()), "model_id": str(model_id),
             "fact_group_id": str(group_id), "measure_id": str(measure_id)}
            for model_id, group_id, measure_id in (
                (f.model_id, f.fact_group_id, f.measure_id),
                (f.second_model_id, f.second_fact_group_id, f.second_measure_id),
            )
        ]
        composite = await measures.create_measure(
            f.project_id, f.model_id, MeasureCreate(
                name="combined", display_name="Combined", measure_type="composite",
                composite_program={
                    "operands": operands,
                    "combine": {"op": "add", "args": [
                        {"ref": {"operand_id": operand["id"], "measure_id": operand["measure_id"]}}
                        for operand in operands
                    ]},
                },
            ), current_user=user,
        )
        composite_id = composite.id
        alternate_fact_id, alternate_group_id = uuid.uuid4(), uuid.uuid4()
        previous_deployment = uuid.uuid4()
        async with model_write_lock_exempt(session, "test: revert recovery fixture"):
            saved = await snapshot_model(f.model_id, session)
            old = await _previous_version(session, f.model_id, saved)
            persona = await session.get(Persona, f.persona_id)
            persona.included_measure_ids = [str(composite_id)]
            await session.flush()
            deployed_shape = await snapshot_model(f.model_id, session)
            session.add(ModelVersion(id=previous_deployment, model_id=f.model_id, version_number=902,
                                     snapshot_json=deployed_shape, created_by="test"))
            if restore == "discard":
                measure = await session.get(Measure, f.measure_id)
                deployed_label = measure.display_name
                measure.display_name = "Saved revenue"
                await session.flush()
                latest_shape = await snapshot_model(f.model_id, session)
                latest = ModelVersion(model_id=f.model_id, version_number=903,
                                      snapshot_json=latest_shape, created_by="test")
                session.add(latest)
                session.add(UserAccessBinding(
                    user_identity=override_auth.user_id, project_id=f.project_id,
                    model_id=f.model_id, role="modeler",
                ))
            session.add(ModelTable(
                id=alternate_fact_id, model_id=f.model_id, source_id=f.source_id,
                table_type="fact", physical_name="returns", alias="returns", display_name="Returns",
            ))
            session.add(FactGroup(
                id=alternate_group_id, model_id=f.model_id, name="Returns", slug="returns",
            ))
            await session.flush()
            session.add(ModelColumn(model_table_id=alternate_fact_id, column_name="amount", data_type="numeric"))
            session.add(FactGroupTableBinding(
                fact_group_id=alternate_group_id, model_table_id=alternate_fact_id,
            ))
            model = await session.get(Model, f.model_id)
            model.deployed_version_id, model.deploy_epoch = previous_deployment, 1
            if restore == "discard":
                history = {old: saved, previous_deployment: deployed_shape, latest.id: latest_shape}
            await session.commit()

        operand = await measures.update_measure(
            project_id=f.project_id, model_id=f.model_id, measure_id=f.measure_id,
            body=MeasureUpdate(source_table_id=alternate_fact_id, source_column_name="amount"),
            current_user=user,
        )
        assert not operand.is_invalid
        with pytest.raises(SnapshotReferenceError, match="composite measure 'combined' is invalid"):
            await snapshot_model(f.model_id, session)
        await session.rollback()

        if restore == "discard":
            async def request_db(_tenant):
                async with factory() as db:
                    yield db

            async def snapshot_factory(_tenant):
                return factory

            monkeypatch.setattr(versions, "get_tenant_db", request_db)
            monkeypatch.setattr(rbac, "get_tenant_db", request_db)
            monkeypatch.setattr(consistent_read, "get_tenant_snapshot_session_factory", snapshot_factory)
            base = f"/api/v1/projects/{f.project_id}/models/{f.model_id}"
            pending = await client.get(f"{base}/pending-changes")
            assert pending.status_code == 200, pending.text
            changes = pending.json()
            assert changes["unsaved"]["diff"] is None
            assert "composite measure 'combined' is invalid" in changes["unsaved"]["draft_error"]
            saved_changes = changes["saved_undeployed"]
            assert (saved_changes["deployed_version"], saved_changes["saved_version"]) == (902, 903)
            [measure_change] = saved_changes["diff"]["measures"]["changed"]
            assert measure_change["id"] == str(f.measure_id)
            assert measure_change["changes"]["display_name"] == {
                "from": deployed_label, "to": "Saved revenue",
            }

            save = await client.post(f"{base}/versions", json={})
            assert save.status_code == 409, save.text
            assert changes["unsaved"]["draft_error"] in save.json()["detail"]
            discard = await client.post(f"{base}/discard-draft", json={"to": "deployed"})
            assert discard.status_code == 200, discard.text
            assert discard.json()["restored_to_version"] == 902

            async with factory() as check:
                assert (await check.get(Measure, f.measure_id)).source_column_id == f.column_id
                draft = await snapshot_model(f.model_id, check)
                assert any(row["id"] == str(composite_id) for row in draft["measures"])
                model = await check.get(Model, f.model_id)
                assert (model.deployed_version_id, model.deploy_epoch) == (previous_deployment, 1)
                rows = await check.scalars(select(ModelVersion).where(ModelVersion.model_id == f.model_id))
                assert {row.id: row.snapshot_json for row in rows} == history
            return

        result = await versions.revert_to_version(
            project_id=f.project_id, model_id=f.model_id, version_id=old,
            body=versions.RevertBody(confirm=str(old)), current_user=user, system_db=None,
        )
        assert result["status"] == "ok" and result["published"]
        session.expire_all()
        assert (await session.get(Measure, f.measure_id)).source_column_id == f.column_id
        assert not (await session.get(Measure, composite_id)).is_invalid
        assert (await session.get(Persona, f.persona_id)).included_measure_ids == [str(composite_id)]
        restored = await session.get(Model, f.model_id)
        assert restored.deploy_epoch == 2 and restored.deployed_version_id not in (old, previous_deployment)
        assert (await session.get(ModelVersion, old)).snapshot_json == saved
        # Revert publishes the saved definition with the live access policies.
        published = (await session.get(ModelVersion, restored.deployed_version_id)).snapshot_json
        live_governance = ("personas", "data_tags", "persona_tag_restrictions", "row_security_rules")
        assert published == {
            **saved,
            **{key: deployed_shape[key] for key in live_governance},
            "require_persona": restored.require_persona,
        }
        assert [persona["included_measure_ids"] for persona in published["personas"]] == [[str(composite_id)]]
        assert published["require_persona"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["deploy", "revert"])
@pytest.mark.parametrize("suggestion_uses_changed_name", [False, True])
async def test_conformed_publication_rebinds_group_names_before_optimizer_selection(
    _migrated_db, _workload_router, operation, suggestion_uses_changed_name,
):
    """Bug-12098/Bug-12105: invalid demand cannot displace valid report/shape demand."""
    from shared.db.model_write_lock_guard import model_write_lock_exempt
    from shared.db.models import Model
    from shared.miss_reason_taxonomy import miss_excluded_from_optimization
    from shared.tests.workload_fixtures import conformed_workload_snapshots
    from shared.workload_binding import agent_suggestion_fingerprint
    from src.api import versions

    factory, schema = _migrated_db
    async with factory() as session:
        f = await _seed_recorded_workload(session)
        old, repointed = conformed_workload_snapshots(f.old)
        current, selected = ((f.old_version, f.new_version) if operation == "deploy"
                             else (f.new_version, f.old_version))
        async with model_write_lock_exempt(session, "test: conformed publication"):
            (await session.get(ModelVersion, f.old_version)).snapshot_json = old
            (await session.get(ModelVersion, f.new_version)).snapshot_json = repointed
            model = await session.get(Model, f.model_id)
            model.deployed_version_id, model.deploy_epoch = current, 2
            model.miss_threshold_daily = model.miss_threshold_weekly = 1
            misses = []
            for index, (grain, measure, count, group) in enumerate([
                (["region", "country"], "margin", 100, old["fact_groups"][0]["id"]),
                (["country"], "margin", 10, old["fact_groups"][0]["id"]),
                (["region", "country"], "other_revenue", 20, old["fact_groups"][1]["id"]),
            ]):
                miss = _miss(f.model_id, str(index) * 64, measures=(measure,), dimensions=grain)
                miss.requested_grain = grain
                miss.occurrence_count = count
                projection = ", ".join(grain)
                miss.normalized_query = f"SELECT {projection}, SUM({measure}) FROM sales GROUP BY {projection}"
                session.add(miss)
                for _ in range(count):
                    log, trace = _request_trace(session, miss, fact_group_id=group)
                    log.fact_group_id = group
                    log.execution_ms = 1
                    trace.detail.update(
                        counted_miss=True,
                        counted_miss_reason=miss.miss_reason,
                        demand_period_start=miss.first_seen_at.isoformat(),
                    )
                misses.append(miss)
            suggested_grain = ["region", "country"] if suggestion_uses_changed_name else ["country"]
            suggestion = _miss(f.model_id, agent_suggestion_fingerprint(
                f.model_id, suggested_grain, ["margin"],
            ), measures=("margin",), dimensions=suggested_grain)
            suggestion.requested_grain = suggested_grain
            suggestion.miss_reason_counts_json = [{
                "reason": suggestion.miss_reason,
                "occurrence_count": suggestion.occurrence_count,
                "first_seen_at": suggestion.first_seen_at.isoformat(),
                "last_seen_at": suggestion.last_seen_at.isoformat(),
            }]
            session.add(suggestion)
            await session.commit()
        await versions.acquire_model_definition_lock(session, f.model_id)
        version = await session.get(ModelVersion, selected)
        snapshot = version.snapshot_json
        model.deployed_version_id, model.deploy_epoch = selected, 3
        await session.flush()
        await versions._mark_model_change_affected_misses(
            session, f.model_id, current, snapshot, new_version_id=selected,
            new_epoch=3,
        )
        await session.commit()
        for index, miss in enumerate(misses):
            await session.refresh(miss)
            assert miss_excluded_from_optimization(miss.miss_reason_counts_json, miss.miss_reason) == (
                index == 0)
        assert [m.occurrence_count for m in misses] == [100, 10, 20]
        await session.refresh(suggestion)
        assert miss_excluded_from_optimization(suggestion.miss_reason_counts_json, suggestion.miss_reason) == (
            suggestion_uses_changed_name)
        assert suggestion.occurrence_count == 3
        script = """
import asyncio, json, os, sys
from uuid import UUID
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from src.advisor.miss_analyzer import find_miss_candidates
async def main():
    data = json.load(sys.stdin)
    engine = create_async_engine(os.environ['TESSALLITE_VERSIONING_DB_URL'],
        connect_args={'server_settings': {'search_path': data['schema']}})
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            candidates = await find_miss_candidates(model_id=UUID(data['model']), db=db)
            print(json.dumps([{'grain': sorted(c.grain), 'measures': sorted(c.measures),
                               'count': c.occurrence_count} for c in candidates]))
    finally:
        await engine.dispose()
asyncio.run(main())
"""
        result = subprocess.run([sys.executable, "-c", script], input=json.dumps({
            "schema": schema, "model": str(f.model_id),
        }), cwd=Path(__file__).resolve().parents[4] / "services/optimizer",
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[4])},
            capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        candidates = json.loads(result.stdout.strip().splitlines()[-1])
        assert candidates == ([
            {"grain": ["country", "region"], "measures": ["other_revenue"], "count": 20},
            {"grain": ["country"], "measures": ["margin"], "count": 10 if suggestion_uses_changed_name else 13},
        ])


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["allow_list", "data_tag", "row_security"])
async def test_access_change_keeps_recorded_demand_and_calls_no_service(_migrated_db, monkeypatch, change):
    """Bug-19725: publication time must not follow the recorded history.

    Demand is valid for the deployed model, not for one persona (constitution
    4.13), so who may see a field changes no recorded demand. The optimizer
    sweep judges the recorded queries against the model in the background.
    """
    from shared.db.model_write_lock_guard import model_write_lock_exempt
    from shared.db.models import Model
    from src.api import _measure_rename_publication, versions

    probe = AsyncMock(side_effect=AssertionError("publication called the query router"))
    monkeypatch.setattr(_measure_rename_publication, "probe_recorded_workloads", probe)
    factory, schema = _migrated_db
    async with factory() as session:
        f = await _seed_recorded_workload(session)
        old, selected = copy.deepcopy(f.old), copy.deepcopy(f.old)
        persona = next(row for row in selected["personas"] if str(row["id"]) == str(f.persona_id))
        if change == "allow_list":
            persona["included_measure_ids"] = []
        elif change == "data_tag":
            tag = str(uuid.uuid4())
            selected["data_tags"] = [{"id": tag, "tag_name": "private", "column_ids": [old["columns"][0]["id"]]}]
            selected["persona_tag_restrictions"] = [{"persona_id": str(f.persona_id), "data_tag_id": tag}]
        else:
            selected["row_security_rules"] = [{"id": str(uuid.uuid4()), "is_enabled": True,
                                               "predicate_expression": "region = 'E'"}]
        async with model_write_lock_exempt(session, "test: access publication"):
            (await session.get(ModelVersion, f.old_version)).snapshot_json = old
            (await session.get(ModelVersion, f.new_version)).snapshot_json = selected
            model = await session.get(Model, f.model_id)
            model.deployed_version_id, model.deploy_epoch = f.old_version, 1
            session.add(_miss(f.model_id, "a" * 64, f.persona_id))
            await session.commit()
        version = await session.get(ModelVersion, f.new_version)
        rename_check = await _measure_rename_publication.prepare_measure_rename(
            session, model, version, selected, None)
        await versions.probe_measure_rename(
            session, model, version, rename_check, tenant_id=schema.removesuffix("_meta"))
        model.deployed_version_id, model.deploy_epoch = f.new_version, 2
        await session.flush()
        await _mark_model_change_affected_misses(
            session, f.model_id, f.old_version, selected, new_version_id=f.new_version, new_epoch=2)
        await session.commit()
        assert await _reasons(session, f.model_id) == {("a" * 64, f.persona_id): "grain_missing"}
        probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_trace_omits_persisted_revalidation_subject(_migrated_db, monkeypatch):
    """Real stored context stays available only to its internal reader.

    The HTTP/RBAC contract is tested by test_query_log_access_db; this proves the actual
    PostgreSQL read and projection without replacing the field under test.
    """
    from shared.auth.middleware import CurrentUser
    from shared.db.models import Model
    from src.api import logs

    factory, schema = _migrated_db
    async with factory() as session:
        f = await _seed_recorded_workload(session)
        model = await session.get(Model, f.model_id)
        log = QueryLog(model_id=f.model_id, user_identity="original-user", protocol="jdbc",
                       raw_query="SELECT SUM(revenue) FROM sales", query_fingerprint="a" * 64,
                       route_type="source", status="success")
        session.add(log)
        await session.flush()
        stage = RouteLog(query_log_id=log.id, route_stage="bind", detail={
            "caller": _recorded_caller(session),
            "resolved_measures": ["revenue"], "principal": {"user_identity": "original-user",
                "roles": ["analyst"], "groups": ["private-group"], "claims": {"department": "private"}},
        })
        session.add(stage)
        await session.commit()

        async def tenant_db(_tenant):
            yield session

        monkeypatch.setattr(logs, "get_tenant_db", tenant_db)
        trace = await logs.get_query_trace(
            model.project_id, log.id,
            current_user=CurrentUser(user_id="admin", tenant_id=schema.removesuffix("_meta"),
                                     email="admin@example.test", role="tenant_admin"),
        )
        assert len(trace) == 1 and trace[0].detail == {"resolved_measures": ["revenue"]}
        stored = (await session.execute(select(RouteLog.detail).where(RouteLog.id == stage.id))).scalar_one()
        assert stored["principal"]["claims"] == {"department": "private"}
        assert stored["caller"] == _recorded_caller(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted_out_of_order", [False, True])
async def test_join_witness_is_newest_source_plan_and_only_affected_rows_are_locked(_migrated_db, accepted_out_of_order):
    factory, schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        model_id = fixture.model_id
        persona = uuid.uuid4()
        old = {"joins": [{"id": "edge", "left_table_id": "t", "right_table_id": "r",
                          "right_column_id": "region_code", "population_participation": "preserve_base_rows"}]}
        selected = {"joins": [{**old["joins"][0], "right_column_id": "region_manager"}]}
        previous = await _previous_version(session, model_id, old)
        a, b, d = "a" * 64, "b" * 64, "d" * 64
        misses = [_miss(model_id, a), _miss(model_id, a, persona), _miss(model_id, b, persona), _miss(model_id, d)]
        period = _T0 + timedelta(minutes=5)
        if accepted_out_of_order:
            for miss in misses:
                miss.first_seen_at = period
        session.add_all(misses)
        counted = {"counted_miss": True, "demand_period_start": period.isoformat()} if accepted_out_of_order else {}
        # A: source plan used the edge; a later aggregate hit has no source plan.
        _trace(session, model_id, a, None, 1, {"source_join_ids": ["edge"], **counted})
        _trace(session, model_id, a, None, 2, {"source_join_ids": None})
        # A late ignored execution cannot hide the current counted witness.
        _trace(session, model_id, a, None, 3, {"source_join_ids": [], "counted_miss": False})
        # A for the persona: its newest source plan no longer uses the edge.
        _trace(session, model_id, a, persona, 1, {"source_join_ids": ["edge"], **counted})
        _trace(session, model_id, a, persona, 2, {"source_join_ids": [], **counted})
        _trace(session, model_id, a, persona, 3, {"source_join_ids": ["edge"], "counted_miss": False})
        # B: only accelerated evidence. D: a legacy trace without the field.
        _trace(session, model_id, b, persona, 1, {"source_join_ids": None})
        if accepted_out_of_order:
            _trace(session, model_id, b, persona, -1, {"source_join_ids": ["edge"], "counted_miss": True,
                                                      "demand_period_start": _T0.isoformat()})
        _trace(session, model_id, d, None, 1, {"resolved_measures": ["revenue"]})
        await session.commit()

        publication = uuid.uuid4()
        await _mark_model_change_affected_misses(session, model_id, previous, selected,
                                                 new_version_id=publication, new_epoch=7)
        reasons = await _reasons(session, model_id)
        assert _MARK in reasons[(a, None)]
        assert reasons[(a, persona)] == reasons[(b, persona)] == reasons[(d, None)] == "grain_missing"
        # Bug-11558: an excluded row records the annotating publication; an
        # unaffected row keeps its own served definition.
        served = {(row.query_fingerprint, row.persona_id): (row.served_version_id, row.served_deploy_epoch)
                  for row in (await session.execute(
                      select(QueryMissLog).where(QueryMissLog.model_id == model_id))).scalars()}
        assert served[(a, None)] == (publication, 7)
        assert served[(a, persona)] == served[(d, None)] == (None, None)

        # Bug-11427: the publication transaction is still open. Only the
        # affected row is locked, so concurrent miss logging on others proceeds.
        async with factory() as other:
            for fingerprint, persona_id, locked in ((a, None, True), (a, persona, False),
                                                    (b, persona, False), (d, None, False)):
                statement = select(QueryMissLog.id).where(
                    QueryMissLog.model_id == model_id, QueryMissLog.query_fingerprint == fingerprint,
                    QueryMissLog.persona_id.is_not_distinct_from(persona_id),
                ).with_for_update(nowait=True)
                # The fixture's search_path is transaction-scoped; restore it
                # after each probe's rollback.
                await other.execute(text(f'SET search_path TO "{schema}"'))
                if locked:
                    with pytest.raises(DBAPIError, match="could not obtain lock"):
                        await other.execute(statement)
                else:
                    assert (await other.execute(statement)).scalar_one() is not None
                await other.rollback()
        await session.commit()


@pytest.mark.asyncio
async def test_count_star_miss_depends_on_the_fact_population(_migrated_db):
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        model_id = fixture.model_id
        old = {"tables": [{"id": "fact", "table_type": "fact", "physical_name": "payments", "source_id": "s"},
                          {"id": "dim", "table_type": "dim_detail", "physical_name": "regions", "source_id": "s"}],
               "dimensions": [], "measures": []}
        previous = await _previous_version(session, model_id, old)
        count_only, other = "c" * 64, "e" * 64
        session.add_all([_miss(model_id, count_only, measures=["__row_count"]),
                         _miss(model_id, other, measures=["unrelated"])])
        await session.commit()

        dimension_repoint = copy.deepcopy(old)
        dimension_repoint["tables"][1]["physical_name"] = "regions_v2"
        await _mark_model_change_affected_misses(session, model_id, previous, dimension_repoint, new_version_id=uuid.uuid4(), new_epoch=1)
        assert (await _reasons(session, model_id))[(count_only, None)] == "grain_missing"

        fact_repoint = copy.deepcopy(old)
        fact_repoint["tables"][0]["physical_name"] = "payments_v2"
        await _mark_model_change_affected_misses(session, model_id, previous, fact_repoint, new_version_id=uuid.uuid4(), new_epoch=1)
        reasons = await _reasons(session, model_id)
        assert _MARK in reasons[(count_only, None)]
        assert reasons[(other, None)] == "grain_missing"
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["table", "source", "join_column", "description"])
async def test_bug11996_publication_sees_changes_behind_an_unchanged_join(_migrated_db, change):
    from shared.tests.workload_fixtures import joined_population_snapshot

    factory, _schema = _migrated_db
    async with factory() as session:
        f = await _seed_declarations(session)
        old = joined_population_snapshot()
        previous = await _previous_version(session, f.model_id, old)
        sales, stock = "a" * 64, "b" * 64
        session.add_all([_miss(f.model_id, sales, measures=["revenue"]),
                         _miss(f.model_id, stock, measures=["on_hand"])])
        await session.commit()
        new = copy.deepcopy(old)
        if change == "table":
            new["tables"][2]["physical_name"] = "replacement_lookup"
        elif change == "source":
            new["data_sources"][0]["default_schema"] = "replacement_schema"
        elif change == "join_column":
            new["columns"][2]["data_type"] = "numeric"
        else:
            new["tables"][2]["description"] = "Display only"
        await _mark_model_change_affected_misses(
            session, f.model_id, previous, new, new_version_id=uuid.uuid4(), new_epoch=2,
        )
        reasons = await _reasons(session, f.model_id)
        assert (_MARK in reasons[(sales, None)]) == (change != "description")
        assert reasons[(stock, None)] == "grain_missing"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["fact", "membership", "lookup", "description"])
@pytest.mark.parametrize("measures", [["__row_count"], []])
async def test_publication_population_only_demand_is_scoped_by_fact_group(_migrated_db, change, measures):
    from shared.tests.workload_fixtures import shared_dimension_population_snapshot

    factory, _schema = _migrated_db
    async with factory() as session:
        f = await _seed_declarations(session)
        old = shared_dimension_population_snapshot()
        previous = await _previous_version(session, f.model_id, old)
        sales, stock = "a" * 64, "b" * 64
        for fp, group in [(sales, "sales_group"), (stock, "stock_group")]:
            session.add(_miss(f.model_id, fp, measures=measures, dimensions=["region"]))
            _trace(session, f.model_id, fp, None, 0,
                   {"source_join_ids": [], "resolved_measures": measures, "fact_group_id": group})
        await session.commit()
        new = copy.deepcopy(old)
        if change == "fact":
            new["tables"][0]["physical_name"] = "replacement_sales"
        elif change == "membership":
            new["fact_groups"][0]["table_bindings"].pop()
        elif change == "lookup":
            new["tables"][2]["physical_name"] = "replacement_lookup"
        else:
            new["fact_groups"][0]["description"] = "Display only"
        await _mark_model_change_affected_misses(
            session, f.model_id, previous, new, new_version_id=uuid.uuid4(), new_epoch=2,
        )
        reasons = await _reasons(session, f.model_id)
        assert (_MARK in reasons[(sales, None)]) == (change != "description")
        assert reasons[(stock, None)] == "grain_missing"


@pytest.mark.asyncio
@pytest.mark.parametrize("added_level", ["Year", "Quarter"])
async def test_bug11998_hierarchy_addition_agrees_with_the_real_binder(
    _migrated_db, _workload_router, added_level,
):
    from shared.db.models import Model
    from shared.workload_binding import RecordedWorkload, WorkloadBindRequest, probe_recorded_workloads
    from src.api import versions

    factory, schema = _migrated_db
    async with factory() as session:
        f = await _seed_recorded_workload(session)
        old = copy.deepcopy(f.old)
        old["hierarchies"] = [{"id": str(uuid.uuid4()), "name": "Calendar", "levels": [
            {"id": str(uuid.uuid4()), "name": "Year", "ordinal": 0,
             "key_attribute_source": "physical_column", "key_attribute_id": old["columns"][0]["id"]},
        ]}]
        selected = copy.deepcopy(old)
        selected["hierarchies"].append({"id": str(uuid.uuid4()), "name": "Fiscal", "levels": [
            {"id": str(uuid.uuid4()), "name": added_level, "ordinal": 0,
             "key_attribute_source": "physical_column", "key_attribute_id": old["columns"][1]["id"]},
        ]})
        (await session.get(ModelVersion, f.old_version)).snapshot_json = old
        (await session.get(ModelVersion, f.new_version)).snapshot_json = selected
        model = await session.get(Model, f.model_id)
        model.deployed_version_id, model.deploy_epoch = f.old_version, 1
        queries = []
        for fp, level in [("a" * 64, "Year"), ("b" * 64, "Calendar.Year")]:
            sql = f'SELECT "{level}", SUM(margin) FROM sales GROUP BY "{level}"'
            row = _miss(f.model_id, fp, f.other_persona_id, measures=["margin"], dimensions=[level])
            row.normalized_query = sql
            session.add(row)
            _request_trace(session, row)
            queries.append(RecordedWorkload(query=sql, persona_id=f.other_persona_id,
                                            principal=_PRINCIPAL, caller=_recorded_caller(session)))
        await session.commit()
        for snapshot, expected in [(old, [True, True]),
                                   (selected, [added_level != "Year", True])]:
            verdicts = await probe_recorded_workloads(schema.removesuffix("_meta"), WorkloadBindRequest(
                model_id=f.model_id, version_id=f.new_version, deploy_epoch=2,
                snapshot=snapshot, queries=queries,
            ))
            assert verdicts.verdicts == expected
        await versions.acquire_model_definition_lock(session, f.model_id)
        model.deployed_version_id, model.deploy_epoch = f.new_version, 2
        await session.flush()
        await _mark_model_change_affected_misses(
            session, f.model_id, f.old_version, selected, new_version_id=f.new_version, new_epoch=2,
        )
        reasons = await _reasons(session, f.model_id)
        assert (_MARK in reasons[("a" * 64, f.other_persona_id)]) == (added_level == "Year")
        assert reasons[("b" * 64, f.other_persona_id)] == "grain_missing"


@pytest.mark.asyncio
async def test_added_semantic_name_retires_shadowed_demand_but_preserves_canonical_request(
    _migrated_db, _workload_router,
):
    """Bug-12352: two accepted binds can refer to different stable fields."""
    from shared.db.models import Model
    from src.api import versions

    factory, schema = _migrated_db
    async with factory() as session:
        f = await _seed_recorded_workload(session)
        old = copy.deepcopy(f.old)
        selected = copy.deepcopy(old)
        selected["measures"].append({**old["measures"][1], "id": str(uuid.uuid4()), "name": "amount"})
        (await session.get(ModelVersion, f.old_version)).snapshot_json = old
        (await session.get(ModelVersion, f.new_version)).snapshot_json = selected
        model = await session.get(Model, f.model_id)
        model.deployed_version_id, model.deploy_epoch = f.old_version, 1
        for fp, name in [("a" * 64, "amount"), ("b" * 64, "revenue")]:
            row = _miss(f.model_id, fp, measures=[name])
            row.normalized_query = f"SELECT SUM({name}) FROM sales"
            session.add(row)
            _request_trace(session, row)
        await session.commit()
        await versions.acquire_model_definition_lock(session, f.model_id)
        model.deployed_version_id, model.deploy_epoch = f.new_version, 2
        await session.flush()
        await _mark_model_change_affected_misses(
            session, f.model_id, f.old_version, selected, new_version_id=f.new_version,
            new_epoch=2,
        )
        await session.commit()
        reasons = await _reasons(session, f.model_id)
        assert _MARK in reasons[("a" * 64, None)]
        assert reasons[("b" * 64, None)] == "grain_missing"
        rows = (await session.execute(select(QueryMissLog).where(QueryMissLog.model_id == f.model_id))).scalars().all()
        assert all(row.occurrence_count == 3 for row in rows)


@pytest.mark.asyncio
async def test_fact_group_membership_change_affects_that_groups_queries(_migrated_db):
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        model_id = fixture.model_id
        old = {
            "tables": [{"id": "t"}, {"id": "t2"}, {"id": "t3"}],
            "columns": [{"id": "c", "model_table_id": "t", "column_name": "amount"},
                        {"id": "c2", "model_table_id": "t2", "column_name": "units"}],
            "measures": [{"id": "m", "name": "revenue", "source_column_id": "c"},
                         {"id": "m2", "name": "units", "source_column_id": "c2"}],
            "dimensions": [],
            "fact_groups": [{"id": "g1", "slug": "sales", "table_bindings": [{"id": "b1", "model_table_id": "t"}]},
                            {"id": "g2", "slug": "stock", "table_bindings": [{"id": "b2", "model_table_id": "t2"}]}],
        }
        previous = await _previous_version(session, model_id, old)
        sales, stock = "f" * 64, "9" * 64
        session.add_all([_miss(model_id, sales, measures=["revenue"]), _miss(model_id, stock, measures=["units"])])
        await session.commit()

        renamed = copy.deepcopy(old)
        renamed["fact_groups"][0]["slug"] = "sales-renamed"
        await _mark_model_change_affected_misses(session, model_id, previous, renamed, new_version_id=uuid.uuid4(), new_epoch=1)
        assert set((await _reasons(session, model_id)).values()) == {"grain_missing"}

        rebound = copy.deepcopy(old)
        rebound["fact_groups"][0]["table_bindings"].append({"id": "b3", "model_table_id": "t3"})
        await _mark_model_change_affected_misses(session, model_id, previous, rebound, new_version_id=uuid.uuid4(), new_epoch=1)
        reasons = await _reasons(session, model_id)
        assert _MARK in reasons[(sales, None)]
        assert reasons[(stock, None)] == "grain_missing"
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("change,affects", [
    ("semi_additive_behavior", True), ("is_additive", True), ("measure_type", True),
    ("resolved_date_col_id", True), ("account_column_renamed", True), ("format", False),
])
async def test_value_defining_measure_settings_affect_their_queries(_migrated_db, change, affects):
    """Bug-11624: every value-defining measure field and the columns it names
    decide the value; display format does not."""
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        model_id = fixture.model_id
        old = {
            "tables": [{"id": "t"}],
            "columns": [{"id": c, "model_table_id": "t", "column_name": c} for c in ("amount", "account", "booked", "paid")],
            "measures": [
                {"id": "m", "name": "balance", "source_column_id": "amount", "measure_type": "standard",
                 "is_additive": True, "semi_additive_behavior": None, "semi_additive_account_column_id": "account",
                 "resolved_date_col_id": "booked", "format": "#,##0"},
                {"id": "o", "name": "unrelated", "source_column_id": "paid"},
            ],
            "dimensions": [],
        }
        previous = await _previous_version(session, model_id, old)
        balance, unrelated = "1" * 64, "2" * 64
        session.add_all([_miss(model_id, balance, measures=["balance"]),
                         _miss(model_id, unrelated, measures=["unrelated"])])
        await session.commit()

        selected = copy.deepcopy(old)
        edits = {"semi_additive_behavior": "last_value", "is_additive": False, "measure_type": "calculated",
                 "resolved_date_col_id": "paid", "format": "0.00"}
        if change == "account_column_renamed":
            selected["columns"][1]["column_name"] = "account_v2"
        else:
            selected["measures"][0][change] = edits[change]
        await _mark_model_change_affected_misses(session, model_id, previous, selected, new_version_id=uuid.uuid4(), new_epoch=1)
        reasons = await _reasons(session, model_id)
        assert (_MARK in reasons[(balance, None)]) is affects
        assert reasons[(unrelated, None)] == "grain_missing"
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("before,after,excluded", [
    ("sum", "count", True),
    ("count", "sum", True),
    ("sum", "p50", True),
    ("count", "count_distinct", True),
    ("sum", "avg", False),
])
async def test_publication_excludes_prior_demand_when_per_row_operand_changes(
    _migrated_db, before, after, excluded,
):
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.miss_reason_taxonomy import miss_excluded_from_optimization_sql

    factory, _schema = _migrated_db
    async with factory() as session:
        model_id = (await _seed_declarations(session)).model_id
        old = {"measures": [
            {"id": "base", "name": "units", "default_agg": before, "measure_type": "standard"},
            {"id": "calc", "name": "weighted_units", "default_agg": "sum", "measure_type": "calculated",
             "calc_agg_mode": "per_row_then_aggregate", "expression": 'measure("units") * 5'},
        ]}
        await acquire_model_definition_lock(session, model_id)
        previous = await _previous_version(session, model_id, old)
        calculated = _miss(model_id, "1" * 64, measures=["weighted_units"])
        explicit_base = _miss(model_id, "2" * 64, measures=["units"])
        session.add_all([calculated, explicit_base])
        for miss in (calculated, explicit_base):
            _trace(session, model_id, miss.query_fingerprint, None, 0,
                   {"source_join_ids": [], "default_aggregation_measure_ids": []})
        await session.commit()

        selected = copy.deepcopy(old)
        selected["measures"][0]["default_agg"] = after
        await acquire_model_definition_lock(session, model_id)
        await _mark_model_change_affected_misses(
            session, model_id, previous, selected, new_version_id=uuid.uuid4(), new_epoch=1,
        )
        await session.commit()

        demand = (await session.execute(select(QueryMissLog.query_fingerprint).where(
            QueryMissLog.model_id == model_id,
            ~miss_excluded_from_optimization_sql(QueryMissLog.miss_reason_counts_json, QueryMissLog.miss_reason),
        ))).scalars().all()
        expected = {explicit_base.query_fingerprint}
        if not excluded:
            expected.add(calculated.query_fingerprint)
        assert set(demand) == expected
        assert calculated.occurrence_count == explicit_base.occurrence_count == 3


@pytest.mark.asyncio
async def test_added_join_affects_queries_that_joined_its_endpoint_tables(_migrated_db):
    """Bug-11625: an added edge has no historical use, but it can change the
    path of a query that joined either endpoint table."""
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        model_id = fixture.model_id
        old = {"joins": [
            {"id": "sales_region", "left_table_id": "sales", "right_table_id": "region",
             "population_participation": "preserve_base_rows"},
            {"id": "stock_store", "left_table_id": "stock", "right_table_id": "store",
             "population_participation": "preserve_base_rows"},
        ]}
        selected = copy.deepcopy(old)
        selected["joins"].append({"id": "sales_country", "left_table_id": "sales", "right_table_id": "country",
                                  "population_participation": "preserve_base_rows"})
        previous = await _previous_version(session, model_id, old)
        via_endpoint, elsewhere, single_table = "3" * 64, "4" * 64, "5" * 64
        session.add_all([_miss(model_id, via_endpoint), _miss(model_id, elsewhere), _miss(model_id, single_table)])
        _trace(session, model_id, via_endpoint, None, 1, {"source_join_ids": ["sales_region"]})
        _trace(session, model_id, elsewhere, None, 1, {"source_join_ids": ["stock_store"]})
        _trace(session, model_id, single_table, None, 1, {"source_join_ids": []})
        await session.commit()

        await _mark_model_change_affected_misses(session, model_id, previous, selected, new_version_id=uuid.uuid4(), new_epoch=1)
        reasons = await _reasons(session, model_id)
        assert _MARK in reasons[(via_endpoint, None)]
        assert reasons[(elsewhere, None)] == reasons[(single_table, None)] == "grain_missing"
        await session.commit()


def _uid(label: str) -> str:
    """A snapshot id: serialised UUID text, stable per label (Bug-13111)."""
    return str(uuid.uuid5(uuid.NAMESPACE_OID, label))


def _calendar_model() -> dict:
    return {
        "tables": [{"id": _uid("fact")}, {"id": _uid("cal"), "calendar_table_id": _uid("fiscal")}],
        "calendar_tables": [{"id": _uid("fiscal"), "calendar_type": "fiscal", "fiscal_year_start_month": 4}],
        "columns": [{"id": _uid("amount"), "model_table_id": _uid("fact"), "column_name": "amount"},
                    {"id": _uid("fy"), "model_table_id": _uid("cal"), "column_name": "fiscal_year"},
                    {"id": _uid("month"), "model_table_id": _uid("cal"), "column_name": "month_key"}],
        "dimensions": [{"id": _uid("d"), "name": "fiscal_year", "source_column_id": _uid("fy")}],
        "hierarchies": [{"id": _uid("h"), "name": "Fiscal", "levels": [
            {"id": _uid("l1"), "name": "fiscal_month", "ordinal": 1, "key_attribute_id": _uid("month"),
             "key_attribute_source": "physical_column", "description": "Month", "attributes": []},
        ]}],
        "measures": [
            {"id": _uid("m"), "name": "revenue", "source_column_id": _uid("amount")},
            {"id": _uid("ytd"), "name": "revenue_ytd", "variant_of_measure_id": None, "variant_kind": "ytd",
             "resolved_calendar_id": _uid("fiscal"), "hierarchy_id": _uid("h"), "source_column_id": _uid("amount")},
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["fiscal_start", "hierarchy_level_key", "hierarchy_removed", "level_description"])
async def test_calendar_and_hierarchy_changes_affect_time_variant_queries(_migrated_db, change):
    """Bug-11626: a fiscal-start or hierarchy change alters time-variant values
    with unchanged measures; a level description does not."""
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        model_id = fixture.model_id
        old = _calendar_model()
        previous = await _previous_version(session, model_id, old)
        ytd, fiscal_year, level, plain, qualified = "6" * 64, "7" * 64, "8" * 64, "0" * 64, "9" * 64
        qualified_miss = _miss(model_id, qualified, measures=["revenue"], dimensions=["Fiscal.fiscal_month"])
        qualified_miss.normalized_query = ('SELECT "Fiscal.fiscal_month", SUM(revenue) FROM sales '
                                          'GROUP BY "Fiscal.fiscal_month"')
        session.add_all([_miss(model_id, ytd, measures=["revenue_ytd"]),
                         _miss(model_id, fiscal_year, measures=["revenue"], dimensions=["fiscal_year"]),
                         _miss(model_id, level, measures=["revenue"], dimensions=["fiscal_month"]),
                         _miss(model_id, plain, measures=["revenue"]), qualified_miss])
        await session.commit()

        selected = copy.deepcopy(old)
        if change == "fiscal_start":
            selected["calendar_tables"][0]["fiscal_year_start_month"] = 7
        elif change == "hierarchy_level_key":
            selected["hierarchies"][0]["levels"][0]["key_attribute_id"] = _uid("fy")
        elif change == "hierarchy_removed":
            selected["hierarchies"] = []
        else:
            selected["hierarchies"][0]["levels"][0]["description"] = "Fiscal month"
        await _mark_model_change_affected_misses(session, model_id, previous, selected, new_version_id=uuid.uuid4(), new_epoch=1)
        reasons = await _reasons(session, model_id)
        expected = {"fiscal_start": {ytd, fiscal_year, level, qualified},
                    "hierarchy_level_key": {ytd, level, qualified},
                    "hierarchy_removed": {ytd, level, qualified},
                    "level_description": set()}[change]
        assert {fingerprint for (fingerprint, _), reason in reasons.items() if _MARK in reason} == expected
        assert reasons[(plain, None)] == "grain_missing"
        await session.commit()


def _serialised_physical_model() -> dict:
    """Rows normalised by the serialiser, so field names are the snapshot's own."""
    from shared.db.models import DataSource, ModelColumn, ModelTable, UserDefinedAttribute
    from shared.model_snapshot.serialiser import row_to_snapshot_dict

    ids = {name: uuid.uuid4() for name in ("model", "source", "sales", "stock", "amount", "units", "day", "uda")}
    rows = {
        "data_sources": [DataSource(id=ids["source"], model_id=ids["model"], project_connection_id=ids["model"],
                                    source_type="bigquery", display_name="Source", default_schema="sales",
                                    config={"location": "EU"})],
        "tables": [ModelTable(id=ids[t], model_id=ids["model"], source_id=ids["source"], table_type="fact",
                              physical_name=t, alias=t, display_name=t) for t in ("sales", "stock")],
        "columns": [ModelColumn(id=ids["amount"], model_table_id=ids["sales"], column_name="amount",
                                data_type="NUMERIC", is_hidden=False, is_primary_key=False, is_nullable=True),
                    ModelColumn(id=ids["day"], model_table_id=ids["sales"], column_name="day",
                                data_type="DATE", is_hidden=False, is_primary_key=False, is_nullable=True,
                                description="Booking day"),
                    ModelColumn(id=ids["units"], model_table_id=ids["stock"], column_name="units",
                                data_type="NUMERIC", is_hidden=False, is_primary_key=False, is_nullable=True)],
        "user_defined_attributes": [UserDefinedAttribute(id=ids["uda"], model_id=ids["model"], table_id=ids["sales"],
                                                         name="band", expression="amount > 100",
                                                         output_data_type="BOOLEAN", validated=True)],
    }
    snapshot = {key: [row_to_snapshot_dict(row) for row in values] for key, values in rows.items()}
    snapshot["measures"] = [{"id": "revenue", "name": "revenue", "source_column_id": str(ids["amount"])},
                            {"id": "on_hand", "name": "on_hand", "source_column_id": str(ids["units"])}]
    snapshot["dimensions"] = [{"id": "band", "name": "band", "user_defined_attribute_id": str(ids["uda"])},
                              {"id": "day", "name": "day", "source_column_id": str(ids["day"])}]
    return snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("change,expected", [
    ("uda_table", {"band"}),
    ("sales_physical_name", {"revenue", "band", "day"}),
    ("column_data_type", {"day"}),
    ("uda_output_type", {"band"}),
    ("source_default_schema", {"revenue", "band", "day", "on_hand"}),
    ("source_config", {"revenue", "band", "day", "on_hand"}),
    ("column_description", set()),
])
async def test_physical_metadata_changes_follow_the_definition_closure(_migrated_db, change, expected):
    """Bug-11732: an attribute is owned through its serialised ``table_id``.
    Bug-11733: a column, attribute, table or data-source change is value-defining
    when the definition closure compares the changed field; description is not."""
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        model_id = fixture.model_id
        old = _serialised_physical_model()
        previous = await _previous_version(session, model_id, old)
        fingerprints = {name: str(index) * 64 for index, name in enumerate(("revenue", "band", "day", "on_hand"), 1)}
        session.add_all([
            _miss(model_id, fingerprints["revenue"], measures=["revenue"]),
            _miss(model_id, fingerprints["band"], measures=[], dimensions=["band"]),
            _miss(model_id, fingerprints["day"], measures=[], dimensions=["day"]),
            _miss(model_id, fingerprints["on_hand"], measures=["on_hand"]),
        ])
        await session.commit()

        selected = copy.deepcopy(old)
        uda, day_column = selected["user_defined_attributes"][0], selected["columns"][1]
        sales, source = selected["tables"][0], selected["data_sources"][0]
        if change == "uda_table":
            uda["table_id"] = selected["tables"][1]["id"]
        elif change == "sales_physical_name":
            sales["physical_name"] = "sales_v2"
        elif change == "column_data_type":
            day_column["data_type"] = "TIMESTAMP"
        elif change == "uda_output_type":
            uda["output_data_type"] = "STRING"
        elif change == "source_default_schema":
            source["default_schema"] = "sales_eu"
        elif change == "source_config":
            source["config"] = {"location": "US"}
        else:
            day_column["description"] = "Day the booking was made"
        await _mark_model_change_affected_misses(session, model_id, previous, selected,
                                                 new_version_id=uuid.uuid4(), new_epoch=1)
        reasons = await _reasons(session, model_id)
        assert {name for name, fingerprint in fingerprints.items()
                if _MARK in reasons[(fingerprint, None)]} == expected
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["account", "grant", "system-admin", "embed"])
async def test_revocation_and_publication_have_an_authoritative_commit_order(
    _migrated_db, _workload_router, monkeypatch, authority,
):
    """Bug-12353, Bug-13793: actual writers cannot pass the final check before commit.

    An account writer holds only its own account exclusively; publication
    holds each admitted account shared, so the two still order on it.

    Both schedules use events and observed PostgreSQL lock waits, never a sleep
    chosen to make a race likely. Each distinct authority writer runs for real.
    The product's system pool has two connections with no overflow.
    """
    import asyncpg
    from sqlalchemy import delete
    from fastapi import HTTPException
    from sqlalchemy.dialects.postgresql import insert
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from shared.auth import authority_fence, embed_revocation, middleware
    from shared.auth.middleware import CurrentEmbedUser, CurrentUser
    from shared.db import session as sessions
    from shared.db.models import LocalUser, Model, RevokedEmbedToken, SystemSetting, UserAccessBinding
    from shared.schemas.pydantic_models import UserUpdate
    from shared.workload_binding import WorkloadCaller
    from src.api import access, auth, versions
    from src.api._measure_rename_probe import probe_measure_rename

    factory, schema = _migrated_db
    tenant = schema.removesuffix("_meta")
    authority_url = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ["TESSALLITE_IMPORTER_REHYDRATION_DB_URL"]
    system_engine = create_async_engine(authority_url, pool_size=2, max_overflow=0)
    system_factory = async_sessionmaker(system_engine, expire_on_commit=False)
    monkeypatch.setattr(sessions, "SystemSessionLocal", system_factory)
    actor = CurrentUser(user_id="operator", email="operator@example.test", tenant_id=tenant, role="tenant_admin")

    async def tenant_db(_tenant):
        assert _tenant == tenant
        async with factory() as db:
            yield db

    monkeypatch.setattr(auth, "get_tenant_db", tenant_db)
    monkeypatch.setattr(access, "get_tenant_db", tenant_db)
    real_lock = authority_fence.lock_system_authority
    oracle = await asyncpg.connect(authority_url.replace("postgresql+asyncpg://", "postgresql://"))
    async with system_factory() as db:
        previous = await db.get(SystemSetting, middleware.SYSTEM_ADMIN_TOKEN_VERSION_KEY)
        previous_values = ({column.name: getattr(previous, column.name) for column in SystemSetting.__table__.columns}
                           if previous is not None else None)
    created_tokens = []
    try:
        for revoke_first in (True, False):
            async with factory() as db:
                f = await _seed_recorded_workload(db)
                account = (await db.execute(select(LocalUser).where(LocalUser.email == "recorded-analyst"))).scalar_one()
                account.is_active, account.token_version = True, 0
                account_id = account.id
                model = await db.get(Model, f.model_id)
                project_id = model.project_id
                model.deployed_version_id, model.deploy_epoch = f.old_version, 1
                grant_id = (await db.execute(select(UserAccessBinding.id).where(
                    UserAccessBinding.project_id == project_id,
                    UserAccessBinding.user_identity == "recorded-analyst",
                ))).scalar_one()
                token_id = uuid.uuid4()
                created_tokens.append(token_id)
                expiry = datetime.now(timezone.utc) + timedelta(hours=1)
                caller = {**_CALLER, "tenant_id": tenant}
                if authority == "system-admin":
                    caller.update(user_id="admin", email="admin", tenant_id="__system__",
                                  role="system_admin", token_version=0)
                elif authority == "embed":
                    caller = WorkloadCaller.from_user(CurrentEmbedUser(
                        user_id="recorded-analyst", email="recorded-analyst", tenant_id=tenant,
                        persona_id=str(f.persona_id), rls_role="analyst", token_id=str(token_id),
                        expires_at=int(expiry.timestamp()), capabilities=["query"],
                        project_ids=[str(project_id)], model_ids=[str(f.model_id)],
                    )).model_dump(mode="json")
                miss = _miss(f.model_id, "a" * 64, f.persona_id, measures=["margin"])
                miss.normalized_query = "SELECT SUM(margin) FROM sales"
                db.add(miss)
                _request_trace(db, miss)
                await db.flush()
                trace = (await db.execute(select(RouteLog).where(RouteLog.query_log_id.in_(
                    select(QueryLog.id).where(QueryLog.model_id == f.model_id))))).scalar_one()
                trace.detail = {**trace.detail, "caller": caller}
                await db.commit()
            recorded = WorkloadCaller.model_validate(caller)
            rename_check = SimpleNamespace(
                before=SimpleNamespace(queries=[recorded]), callers={"recorded": recorded}, probe=AsyncMock())
            async with system_factory() as db:
                await db.execute(insert(SystemSetting).values(key=middleware.SYSTEM_ADMIN_TOKEN_VERSION_KEY, value_json=0)
                    .on_conflict_do_update(index_elements=[SystemSetting.key], set_={"value_json": 0}))
                await db.commit()

            writer_acquired, writer_attempted, publisher_attempted = asyncio.Event(), asyncio.Event(), asyncio.Event()
            release_writer, checked, commit_publication = asyncio.Event(), asyncio.Event(), asyncio.Event()
            pids = {}

            async def observe_lock(db, *, tenant_id=None, project_id=None, account=None, shared=False):
                who = "publish" if asyncio.current_task().get_name() == "fence-publish" else "revoke"
                pids[who] = (await db.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                (publisher_attempted if who == "publish" else writer_attempted).set()
                await real_lock(db, tenant_id=tenant_id, project_id=project_id, account=account, shared=shared)
                if who == "revoke" and not shared:
                    writer_acquired.set()
                    if revoke_first:
                        await release_writer.wait()

            monkeypatch.setattr(authority_fence, "lock_system_authority", observe_lock)

            async def revoke():
                if authority == "account":
                    await auth.update_user(str(account_id), UserUpdate(is_active=False), actor)
                elif authority == "grant":
                    await access.revoke_access(project_id, grant_id, actor)
                elif authority == "system-admin":
                    await middleware.bump_system_admin_token_version()
                else:
                    await embed_revocation.revoke_embed_token(token_id, tenant, actor.email, expiry)

            async def publish():
                async with factory() as db:
                    model = await db.get(Model, f.model_id)
                    await versions.acquire_model_definition_lock(db, f.model_id)
                    await probe_measure_rename(
                        db, model, await db.get(ModelVersion, f.new_version), rename_check, tenant_id=tenant)
                    checked.set()
                    if not revoke_first:
                        await commit_publication.wait()
                    model.deployed_version_id, model.deploy_epoch = f.new_version, 2
                    await db.flush()
                    await versions._mark_model_change_affected_misses(
                        db, f.model_id, f.old_version, f.selected, new_version_id=f.new_version,
                        new_epoch=2)
                    await db.commit()

            async def assert_waiter(who, blocker):
                async with asyncio.timeout(10):
                    while pids[blocker] not in await oracle.fetchval("SELECT pg_blocking_pids($1)", pids[who]):
                        await asyncio.sleep(0)

            tasks = []
            try:
                if revoke_first:
                    tasks.append(asyncio.create_task(revoke(), name="fence-revoke"))
                    await asyncio.wait_for(writer_acquired.wait(), 10)
                    tasks.append(asyncio.create_task(publish(), name="fence-publish"))
                    await asyncio.wait_for(publisher_attempted.wait(), 10)
                    await assert_waiter("publish", "revoke")
                    release_writer.set()
                    await tasks[0]
                    with pytest.raises(HTTPException) as conflict:
                        await tasks[1]
                    assert conflict.value.status_code == 409
                else:
                    tasks.append(asyncio.create_task(publish(), name="fence-publish"))
                    await asyncio.wait_for(checked.wait(), 10)
                    tasks.append(asyncio.create_task(revoke(), name="fence-revoke"))
                    await asyncio.wait_for(writer_attempted.wait(), 10)
                    await assert_waiter("revoke", "publish")
                    commit_publication.set()
                    await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

            async with factory() as db:
                model = await db.get(Model, f.model_id)
                assert (model.deployed_version_id, model.deploy_epoch) == ((f.old_version, 1) if revoke_first else (f.new_version, 2))
                saved = (await db.execute(select(QueryMissLog).where(QueryMissLog.model_id == f.model_id))).scalar_one()
                assert saved.miss_reason == "grain_missing" and saved.occurrence_count == 3
                if authority == "account":
                    assert not (await db.get(LocalUser, account_id)).is_active
                elif authority == "grant":
                    assert await db.get(UserAccessBinding, grant_id) is None
            async with system_factory() as db:
                if authority == "system-admin":
                    assert await middleware.get_system_admin_token_version(db=db) == 1
                elif authority == "embed":
                    assert await db.get(RevokedEmbedToken, (token_id, tenant)) is not None
    finally:
        async with system_factory() as db:
            await db.execute(delete(RevokedEmbedToken).where(RevokedEmbedToken.jti.in_(created_tokens),
                                                           RevokedEmbedToken.tenant_id == tenant))
            if previous_values is None:
                await db.execute(delete(SystemSetting).where(SystemSetting.key == middleware.SYSTEM_ADMIN_TOKEN_VERSION_KEY))
            else:
                await db.execute(insert(SystemSetting).values(**previous_values).on_conflict_do_update(
                    index_elements=[SystemSetting.key], set_={key: value for key, value in previous_values.items() if key != "key"}))
            await db.commit()
        await oracle.close()
        await system_engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["deploy", "revert"])
@pytest.mark.parametrize("delete_first", [False, True])
async def test_publication_and_model_delete_follow_one_lock_order(
    _migrated_db, monkeypatch, operation, delete_first,
):
    import asyncpg
    from shared.auth import authority_fence
    from shared.db.models import Model
    from shared.model_snapshot import cascade_delete
    from shared.model_snapshot.serialiser import snapshot_model
    from src.api import versions
    from src.auth.middleware import CurrentUser

    factory, schema = _migrated_db
    tenant = schema.removesuffix("_meta")
    async with factory() as db:
        f = await _seed_declarations(db, with_shared_calculation=False)
        saved = await snapshot_model(f.model_id, db)
        version_id = await _previous_version(db, f.model_id, saved)
        model = await db.get(Model, f.model_id)
        model.deployed_version_id, model.deploy_epoch = version_id, 1
        await db.commit()

    async def tenant_db(_tenant):
        async with factory() as db:
            yield db
    monkeypatch.setattr(versions, "get_tenant_db", tenant_db)
    # Source probing and post-commit notifications are outside the lock boundary.
    from unittest.mock import AsyncMock
    for name in ("_validate_join_population_on_deploy", "_evict_query_router_cache", "emit_webhook",
                 "trigger_predictive_cold_start", "audit", "_enqueue_pending_kpi_reeval", "git_target"):
        monkeypatch.setattr(versions, name, AsyncMock(return_value=[] if name == "_validate_join_population_on_deploy" else None))
    monkeypatch.setattr(versions, "_validate_fact_group_paths_on_deploy", AsyncMock(return_value=([], [])))
    monkeypatch.setattr(versions, "_kick_aggregate_rebuild", lambda *args: None)
    first_acquired, second_attempted, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_authority = authority_fence.lock_system_authority
    pids = {}
    first = "delete" if delete_first else "publish"
    second = "publish" if delete_first else "delete"

    async def observe_authority(db, **kwargs):
        actor = asyncio.current_task().get_name()
        if kwargs.get("project_id") is not None:
            pids[actor] = (await db.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            if actor == second:
                second_attempted.set()
        await real_authority(db, **kwargs)
        if kwargs.get("project_id") is not None and actor == first:
            first_acquired.set()
            await release.wait()
    monkeypatch.setattr(authority_fence, "lock_system_authority", observe_authority)
    user = CurrentUser(user_id="test", email="test@example.test", tenant_id=tenant, role="tenant_admin")

    async def publish():
        if operation == "deploy":
            result = await versions.deploy_model(f.project_id, f.model_id,
                versions.DeployBody(version_id=version_id), current_user=user, system_db=None)
        else:
            result = await versions.revert_to_version(f.project_id, f.model_id, version_id,
                versions.RevertBody(confirm=str(version_id)), current_user=user, system_db=None)
        assert result["status"] == "ok"

    async def delete():
        async with factory() as db:
            db.info["tenant_id"] = tenant
            errors = await cascade_delete.delete_model_cascade(db, f.model_id)
            assert errors == []
            assert await db.get(Model, f.model_id, populate_existing=True) is None
            await db.commit()

    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ["TESSALLITE_IMPORTER_REHYDRATION_DB_URL"]
    oracle = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    tasks = []
    try:
        tasks.append(asyncio.create_task(delete() if delete_first else publish(), name=first))
        await asyncio.wait_for(first_acquired.wait(), 10)
        tasks.append(asyncio.create_task(publish() if delete_first else delete(), name=second))
        await asyncio.wait_for(second_attempted.wait(), 10)
        async with asyncio.timeout(10):
            while pids[first] not in await oracle.fetchval("SELECT pg_blocking_pids($1)", pids[second]):
                await asyncio.sleep(0)
        release.set()
        if delete_first:
            await asyncio.wait_for(tasks[0], 45)
            from fastapi import HTTPException
            with pytest.raises(HTTPException) as refused:
                await asyncio.wait_for(tasks[1], 45)
            assert refused.value.status_code == 404
        else:
            await asyncio.wait_for(asyncio.gather(*tasks), 45)
        async with factory() as db:
            assert await db.get(Model, f.model_id) is None
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await oracle.close()
