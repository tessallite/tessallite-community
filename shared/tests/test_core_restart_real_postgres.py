"""Core restart recovery against an isolated schema on scratch PostgreSQL.

Opt in with TESSALLITE_CORE_RESTART_TEST_DB_URL. The test creates and drops only
its own schemas; it never uses the product databases.

Covers Bug-10454 (an interrupted judge-pending turn is closed without releasing
its answer), Bug-13554 (every start reconciles), Bug-17456 (presence survives
the idle-session timeout), Bug-17457 (an ended process's work is reconciled
beside a live peer), Bug-17458 (presence takes no system-pool slot),
Bug-17506 (work written before ownership was recorded is closed at every
start, with or without a recorded Core exit, once), Bug-17507 (work of a
process that ends after a start is closed by the recurring pass), Bug-17508
(an attempt is closed only once every process running it has ended) and
Bug-17509 (a late writer cannot overwrite a recovery outcome, and a build in
progress is not retired) and Bug-17565 (the recurring pass, through its
registered entry point, completes the closure of work with no recorded owner
for a tenant the start could not reach) and Bug-17627 (a replica is not
admitted to an attempt that is already terminal), Bug-14791 (abandoned running
refreshes are closed) and Bug-14245 (stale queued pocket refreshes are closed).
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import types
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import func, null, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateTable

from shared import core_restart, process_presence
from shared.agent import turn_ownership
from shared.aggregate_refresh_lock import aggregate_refresh_lock
from shared.db import runtime_workarea_lifecycle
from shared.db.models import (
    AgentTurn, AggregateDefinition, AggregateRefreshRun, RefreshBatch, PocketDefinition, PocketRefreshRun,
    SchedulerJobExecution, SystemAuditEvent, SystemSetting, SystemTenant,
)
from shared.db.pooling import internal_pool_kwargs, internal_server_settings
from shared.db.runtime_workarea import WorkareaCapacity, WorkareaGeneration
from shared.pocket_refresh_lock import pocket_refresh_lock

DB_URL = os.environ.get("TESSALLITE_CORE_RESTART_TEST_DB_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="scratch PostgreSQL URL not configured")
ROOT = Path(__file__).resolve().parents[2]

# The production internal-connection settings with a short idle timeout; the
# presence probe interval is long so only explicit checks run in the test.
SETTINGS = types.SimpleNamespace(
    DB_POOL_RETAINED=2, DB_POOL_IDLE_TTL_SECONDS=1,
    DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS=0, PROCESS_PRESENCE_CHECK_SECONDS=60,
)
ANSWER = {
    "answer_text": "Revenue was 42.", "rendered_output": "<table/>",
    "chart_type": "bar", "query_result_rows": 7,
    "query_result_sample": [{"revenue": 42}],
    "result_meta": {"rows_returned": 7, "complete": True},
    "citations": [{"field": "revenue"}], "calculation_steps": [{"step": 1}],
    "semantic_query": {"measures": ["revenue"]}, "thought_summary": "summed",
}


def _module(monkeypatch, name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    # Registered first, as an import does: dataclasses look their module up.
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def _owner(owner):
    # An explicit None would let the column default record this process.
    return null() if owner is None else owner


def _owners(owner):
    return null() if owner is None else [owner]


def _generation(owner, *, state="BUILDING", claimed=None):
    generation_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    return WorkareaGeneration(
        generation_id=generation_id, tenant_id="scratch",
        project_id=uuid.uuid4(), model_id=uuid.uuid4(),
        request_id=uuid.uuid4(), origin_step_id=uuid.uuid4(),
        relation_name=f"operand_{generation_id.hex}", relation_kind="operand",
        state=state, reserved_bytes=1, reserved_rows=1, created_at=now,
        orphan_purge_after=now + timedelta(days=1), cleanup_claimed_at=claimed,
        cleanup_retry_after=claimed and now + timedelta(days=1),
        owner_process_id=_owner(owner),
    )


def _work(owner):
    """One unfinished row of each kind owned by ``owner``."""
    stamp = uuid.uuid4().hex[:8]
    return {
        "review": AgentTurn(conversation_id=uuid.uuid4(), turn_index=0,
                            user_message="question", status="judge_pending",
                            owner_process_ids=_owners(owner), **ANSWER),
        "streaming": AgentTurn(conversation_id=uuid.uuid4(), turn_index=0,
                               user_message="question", status="streaming",
                               owner_process_ids=_owners(owner)),
        "attempt": SchedulerJobExecution(job_id=f"job_{stamp}", trigger_source="manual",
                                         scheduled_fire_time=datetime.now(timezone.utc),
                                         status="started", owner_process_ids=_owners(owner)),
        "build": _generation(owner),
        "claim": _generation(owner, state="EVICTING", claimed=datetime.now(timezone.utc)),
    }


async def _state(factory, work):
    async with factory() as db:
        review = await db.get(AgentTurn, work["review"].id)
        return {
            "review": review.status,
            "answer": {field: getattr(review, field) for field in ANSWER},
            "streaming": (await db.get(AgentTurn, work["streaming"].id)).status,
            "attempt": (await db.get(SchedulerJobExecution, work["attempt"].id)).status,
            "build": (await db.get(WorkareaGeneration, work["build"].generation_id)).state,
            "claim": (await db.get(WorkareaGeneration, work["claim"].generation_id)).state,
        }


async def _state_of(factory, turn) -> str:
    async with factory() as db:
        return (await db.get(AgentTurn, turn.id)).status


async def _held_by(conn, presence) -> int:
    key = process_presence.presence_key(presence.process_id)
    return await conn.scalar(text(
        "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted"
        " AND classid = :high AND objid = :low AND objsubid = 1"
    ), {"high": key >> 32, "low": key & 0xFFFFFFFF})


@pytest.mark.asyncio
async def test_restart_recovery_per_owner_on_postgres(monkeypatch):
    suffix = uuid.uuid4().hex[:12]
    sys_schema, tenant_schema, work_schema = (
        f"cr_sys_{suffix}", f"cr_tenant_{suffix}", f"cr_work_{suffix}"
    )
    translate = {"tess_system": sys_schema, None: tenant_schema, "workarea": work_schema}
    server_settings = {"server_settings": internal_server_settings(SETTINGS)}
    admin = create_async_engine(DB_URL, poolclass=NullPool)
    # The ordinary system pool exactly as production builds it, capped at one
    # connection with no overflow, which SYSTEM_DB_POOL_SIZE=1 allows.
    bounded = create_async_engine(
        DB_URL, **internal_pool_kwargs(1, SETTINGS), pool_timeout=5,
        pool_pre_ping=True, connect_args=server_settings,
    )
    system = async_sessionmaker(bounded.execution_options(schema_translate_map=translate),
                                expire_on_commit=False)
    # Tenant and runtime sessions have pools of their own, as in production.
    tenant_engine = create_async_engine(DB_URL)
    factory = async_sessionmaker(tenant_engine.execution_options(schema_translate_map=translate),
                                 expire_on_commit=False)
    tables = (
        SystemSetting, SystemAuditEvent, SystemTenant, SchedulerJobExecution,
        AgentTurn, AggregateDefinition, AggregateRefreshRun, RefreshBatch, PocketDefinition, PocketRefreshRun,
        WorkareaCapacity, WorkareaGeneration,
    )
    presences: list[process_presence.ProcessPresence] = []
    lost: list[uuid.UUID] = []
    try:
        async with admin.begin() as conn:
            for schema in (sys_schema, tenant_schema, work_schema):
                await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            conn = await conn.execution_options(schema_translate_map=translate)
            for model in tables:
                await conn.execute(CreateTable(model.__table__, include_foreign_key_constraints=[]))

        monkeypatch.setattr(core_restart, "SystemSessionLocal", system)
        monkeypatch.setattr(process_presence, "_current", None)
        agent = _module(monkeypatch, "agent_core_recovery",
                        "services/agent-service/src/core_restart_recovery.py")
        ledger = _module(monkeypatch, "src.jobs.execution_ledger",
                         "services/scheduler/src/jobs/execution_ledger.py")
        scheduler = _module(monkeypatch, "scheduler_core_recovery",
                            "services/scheduler/src/jobs/core_restart_recovery.py")
        query = _module(monkeypatch, "query_core_recovery",
                        "services/query-router/src/core_restart_recovery.py")
        # The recurring pass as the scheduler registers it, over the modules above.
        monkeypatch.setitem(sys.modules, "src.jobs.core_restart_recovery", scheduler)
        _module(monkeypatch, "src.jobs.job_outcome", "services/scheduler/src/jobs/job_outcome.py")
        sweep = _module(monkeypatch, "scheduler_abandoned_work",
                        "services/scheduler/src/jobs/abandoned_work.py")

        async def _factory(_tenant):
            return factory

        async def _tenants():
            return ["scratch"]

        monkeypatch.setattr(agent, "get_tenant_session_factory", _factory)
        monkeypatch.setattr(turn_ownership, "active_tenant_slugs", _tenants)
        monkeypatch.setattr(scheduler, "SystemSessionLocal", system)
        monkeypatch.setattr(scheduler, "get_tenant_session_factory", _factory)
        monkeypatch.setattr(scheduler, "active_tenant_slugs", _tenants)
        monkeypatch.setattr(query, "get_runtime_session_factory", lambda: _factory(None))
        monkeypatch.setattr(sweep, "get_tenant_session_factory", _factory)
        monkeypatch.setattr(sweep, "active_tenant_slugs", _tenants)
        dropped: list[str] = []

        async def _drop(relation_name, **_kwargs):
            dropped.append(relation_name)

        monkeypatch.setattr(runtime_workarea_lifecycle, "drop_runtime_relation", _drop)
        owners = {"agent-service": agent.recover, "scheduler": scheduler.recover,
                  "query-router": query.recover}

        # Bug-13817: an unreachable runtime database does not stop the start.
        async def _unreachable():
            raise ConnectionRefusedError("runtime database unreachable")

        with monkeypatch.context() as outage:
            outage.setattr(query, "get_runtime_session_factory", _unreachable)
            assert await query.recover(None) == {
                "workarea_generations": 0, "workarea_cleanup_claims": 0,
                "query_logs_without_outcome": 0, "workarea_failures": 1,
            }

        async def _start(process_id):
            presence = process_presence.ProcessPresence(process_id, DB_URL, SETTINGS, lost.append)
            await presence.start()
            presences.append(presence)
            return presence

        async def _start_all():
            for owner, recover in owners.items():
                await core_restart.recover_owner(owner, recover)

        # This process (the replacement), a live peer and an ended process.
        this = await process_presence.hold(url=DB_URL, settings=SETTINGS, on_lost=lost.append)
        presences.append(this)
        live = await _start(uuid.uuid4())
        ended = await _start(uuid.uuid4())
        works = {name: _work(owner) for name, owner in (
            ("live", live.process_id), ("ended", ended.process_id), ("unknown", None),
        )}
        async with factory() as db:
            async with db.begin():
                db.add(WorkareaCapacity(capacity_id=1, reserved_bytes=10, reserved_entries=10,
                                        active_builds=10, updated_at=datetime.now(timezone.utc)))
                for work in works.values():
                    db.add_all(work.values())
        await ended.close()

        # An ordinary connection idle past the timeout is closed by the server;
        # the live peer's presence connection, idle as long, keeps its lock.
        idle_engine = create_async_engine(DB_URL, poolclass=NullPool, connect_args=server_settings)
        try:
            async with idle_engine.connect() as idle:
                await idle.scalar(text("SELECT 1"))
                await idle.commit()
                await asyncio.sleep(2.5)
                with pytest.raises(DBAPIError):
                    await idle.scalar(text("SELECT 1"))
        finally:
            await idle_engine.dispose()

        await _start_all()
        assert await _state(factory, works["live"]) == {
            "review": "judge_pending", "answer": ANSWER, "streaming": "streaming",
            "attempt": "started", "build": "BUILDING", "claim": "EVICTING",
        }
        closed = {
            "review": "error", "answer": dict.fromkeys(ANSWER) | {
                "answer_text": core_restart.REASON + ". Please try again."},
            "streaming": "error", "attempt": "error", "build": "RETIRED", "claim": "RETIRED",
        }
        assert await _state(factory, works["ended"]) == closed
        # Work written before ownership was recorded is closed at a start with
        # no recorded Core exit; a cleanup claim with no owner is left to the
        # ordinary claim retry.
        assert await _state(factory, works["unknown"]) == closed | {"claim": "EVICTING"}
        live_relations = {works["live"][kind].relation_name for kind in ("build", "claim")}
        assert live_relations.isdisjoint(dropped)
        closed_relations = sorted([works["ended"]["build"].relation_name,
                                   works["ended"]["claim"].relation_name,
                                   works["unknown"]["build"].relation_name])
        assert sorted(dropped) == closed_relations

        # The ended process lost its presence connection without noticing and
        # finishes late: neither its attempt outcome nor its turn write
        # replaces what recovery recorded.
        monkeypatch.setattr(process_presence, "_current", types.SimpleNamespace(
            process_id=ended.process_id, alive=lambda: True))
        attempt = works["ended"]["attempt"]
        async with system() as db:
            assert await ledger.record_finished(
                db, job_id=attempt.job_id, scheduled_fire_time=attempt.scheduled_fire_time,
                status="success", outcome="completed", trigger_source="manual") is None
            await db.commit()
        async with factory() as db:
            with pytest.raises(turn_ownership.TurnClosed):
                await turn_ownership.lock_for_write(
                    db, AgentTurn.id == works["ended"]["streaming"].id)
        monkeypatch.setattr(process_presence, "_current", this)
        async with system() as db:
            recovered = await db.get(SchedulerJobExecution, attempt.id)
            assert (recovered.status, recovered.error_text, recovered.owner_process_ids) == (
                "error", core_restart.REASON, [])

        # Recovery used the one pooled connection only transiently: ordinary
        # system work still gets it while every presence stays held.
        assert bounded.pool.checkedout() == 0
        async with system() as db:
            assert await db.scalar(select(func.count()).select_from(SystemTenant)) == 0

        # Starting again changes nothing and cleans nothing twice.
        await _start_all()
        assert sorted(dropped) == closed_relations
        assert (await _state(factory, works["live"]))["review"] == "judge_pending"
        assert await _state(factory, works["unknown"]) == closed | {"claim": "EVICTING"}

        # A pending Core exit receives each owner's counts, once, including
        # the work written before ownership was recorded.
        works["unknown_exit"] = _work(None)
        async with factory() as db:
            async with db.begin():
                db.add_all(works["unknown_exit"].values())
        restart_id = await core_restart.record_child_exit(
            "scheduler", 137, datetime.now(timezone.utc))
        await live.close()
        await _start_all()
        cleaned = (await core_restart.last_restart())["cleaned"]
        assert cleaned["agent-service"] == {"agent_turns_failed": 2,
                                            "agent_turns_review_interrupted": 2,
                                            "tenants_failed": 0}
        assert cleaned["scheduler"]["scheduler_job_attempts"] == 2
        assert cleaned["query-router"] == {"workarea_generations": 2,
                                           "workarea_cleanup_claims": 1,
                                           "query_logs_without_outcome": 0,
                                           "workarea_failures": 0}
        assert (await _state(factory, works["live"]))["review"] == "error"
        assert await _state(factory, works["unknown_exit"]) == closed | {"claim": "EVICTING"}
        await core_restart.report_cleanup(restart_id, "scheduler", {"scheduler_job_attempts": 9})
        assert (await core_restart.last_restart())["cleaned"] == cleaned
        dropped_before = sorted(dropped)
        await _start_all()
        assert sorted(dropped) == dropped_before
        assert (await core_restart.last_restart())["cleaned"] == cleaned

        # A live refresh holding its advisory lock is left running; once the
        # lock is free its run is closed.
        aggregate_id, pocket_id = uuid.uuid4(), uuid.uuid4()
        aggregate_run = AggregateRefreshRun(aggregate_definition_id=aggregate_id,
                                            refresh_mode="full", status="running")
        pocket_run = PocketRefreshRun(pocket_definition_id=pocket_id,
                                      refresh_mode="full", status="running")
        old_queued = PocketRefreshRun(
            pocket_definition_id=pocket_id, refresh_mode="manual", status="queued",
            started_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        recent_queued = PocketRefreshRun(
            pocket_definition_id=pocket_id, refresh_mode="manual", status="queued",
        )
        async with factory() as db:
            async with db.begin():
                db.add_all([aggregate_run, pocket_run, old_queued, recent_queued])
        async with factory() as lock_db:
            async with aggregate_refresh_lock(lock_db, aggregate_id):
                async with pocket_refresh_lock(lock_db, pocket_id):
                    counts = await scheduler.recover(None)
                    assert (counts["aggregate_refresh_runs"], counts["pocket_refresh_runs"]) == (0, 0)
        counts = await scheduler.reconcile(None)
        assert (counts["aggregate_refresh_runs"], counts["pocket_refresh_runs"]) == (1, 2)
        async with factory() as observer:
            assert (await observer.get(AggregateRefreshRun, aggregate_run.id)).status == "failed"
            assert (await observer.get(PocketRefreshRun, pocket_run.id)).status == "failed"
            stopped = await observer.get(PocketRefreshRun, old_queued.id)
            assert stopped.status == "failed"
            assert stopped.error_message == core_restart.REASON
            assert stopped.completed_at is not None
            assert (await observer.get(PocketRefreshRun, recent_queued.id)).status == "queued"

        # A build of an ended process that publishes before its retirement
        # claim stays published: its relation and capacity are untouched.
        racer = await _start(uuid.uuid4())
        racing = _generation(racer.process_id)
        async with factory() as db:
            async with db.begin():
                db.add(racing)
        await racer.close()
        async with factory() as db:
            reserved_before = (await db.get(WorkareaCapacity, 1)).reserved_bytes
        retire = query.retire_workarea_generation

        async def _publish_then_retire(generation_id, **kwargs):
            async with factory() as builder:
                async with builder.begin():
                    (await builder.get(WorkareaGeneration, generation_id)).state = "PUBLISHED"
            return await retire(generation_id, **kwargs)

        monkeypatch.setattr(query, "retire_workarea_generation", _publish_then_retire)
        assert (await query.recover(None))["workarea_generations"] == 0
        async with factory() as db:
            assert (await db.get(WorkareaGeneration, racing.generation_id)).state == "PUBLISHED"
            assert (await db.get(WorkareaCapacity, 1)).reserved_bytes == reserved_before
        assert racing.relation_name not in dropped
        monkeypatch.setattr(query, "retire_workarea_generation", retire)

        # A build in progress holds its generation row (as the relation build
        # does): recovery leaves it although its process ended, and retires it
        # once the build has let go.
        builder = await _start(uuid.uuid4())
        building = _generation(builder.process_id)
        async with factory() as db:
            async with db.begin():
                db.add(building)
        await builder.close()
        async with factory() as build:
            async with build.begin():
                await build.execute(
                    select(WorkareaGeneration.state)
                    .where(WorkareaGeneration.generation_id == building.generation_id)
                    .with_for_update(read=True, key_share=True))
                assert (await query.recover(None))["workarea_generations"] == 0
        assert building.relation_name not in dropped
        assert (await query.recover(None))["workarea_generations"] == 1
        assert building.relation_name in dropped

        # Rolling replacement: a predecessor still running when this process
        # starts keeps its work; once it ends, the recurring pass closes it
        # without another start. An attempt this process joined (both
        # replicas fired the same schedule) stays open while this one lives.
        predecessor = await _start(uuid.uuid4())
        fire = datetime.now(timezone.utc)
        monkeypatch.setattr(process_presence, "_current", predecessor)
        async with system() as db:
            for job_id in ("predecessor_job", "shared_fire"):
                await ledger.record_started(db, job_id=job_id, scheduled_fire_time=fire)
            await db.commit()
        monkeypatch.setattr(process_presence, "_current", this)
        async with system() as db:
            joined = await ledger.record_started(db, job_id="shared_fire", scheduled_fire_time=fire)
            await db.commit()
        assert joined.acquired
        handover = AgentTurn(conversation_id=uuid.uuid4(), turn_index=0, user_message="question",
                             status="streaming", owner_process_ids=[predecessor.process_id])
        async with factory() as db:
            async with db.begin():
                db.add(handover)

        async def _attempts():
            async with system() as db:
                rows = (await db.execute(select(SchedulerJobExecution).where(
                    SchedulerJobExecution.scheduled_fire_time == fire))).scalars().all()
                return {row.job_id: (row.status, row.owner_process_ids) for row in rows}

        assert (await _attempts())["shared_fire"][1] == [predecessor.process_id, this.process_id]
        await _start_all()
        assert {job: status for job, (status, _) in (await _attempts()).items()} == {
            "predecessor_job": "started", "shared_fire": "started"}
        assert (await _state_of(factory, handover)) == "streaming"

        await predecessor.close()
        incident = await core_restart.last_restart()
        async with system() as db:
            events = await db.scalar(select(func.count()).select_from(SystemAuditEvent))
        assert (await sweep.abandoned_work_sweep()).status == "success"
        assert {job: status for job, (status, _) in (await _attempts()).items()} == {
            "predecessor_job": "error", "shared_fire": "started"}
        assert (await _state_of(factory, handover)) == "error"
        async with system() as db:
            assert await ledger.record_finished(
                db, job_id="shared_fire", scheduled_fire_time=fire,
                status="success", outcome="completed") is not None
            await db.commit()
        assert (await _attempts())["shared_fire"][0] == "success"
        # A replica that fires the same schedule once the attempt is terminal
        # is not admitted, so it does not run the job, and the recorded
        # outcome stays.
        late = await _start(uuid.uuid4())
        monkeypatch.setattr(process_presence, "_current", late)
        async with system() as db:
            refused = await ledger.record_started(db, job_id="shared_fire", scheduled_fire_time=fire)
            await db.commit()
        monkeypatch.setattr(process_presence, "_current", this)
        await late.close()
        assert not refused.acquired
        status, owners = (await _attempts())["shared_fire"]
        assert status == "success" and late.process_id not in owners
        # Repeating the pass closes nothing twice and reports no incident.
        assert (await sweep.abandoned_work_sweep()).status == "success"
        assert (await _attempts())["shared_fire"][0] == "success"
        assert await core_restart.last_restart() == incident
        async with system() as db:
            assert await db.scalar(select(func.count()).select_from(SystemAuditEvent)) == events

        # The tenant database is unreachable when the agent service starts:
        # nothing is closed there, and the recurring pass, once the tenant is
        # back, closes what the start would have, turns with no recorded owner
        # included, while a live process's turn keeps running.
        gone = await _start(uuid.uuid4())
        deferred = {
            "unowned": AgentTurn(conversation_id=uuid.uuid4(), turn_index=0,
                                 user_message="question", status="streaming",
                                 owner_process_ids=null()),
            "unowned_review": AgentTurn(conversation_id=uuid.uuid4(), turn_index=0,
                                        user_message="question", status="judge_pending",
                                        owner_process_ids=null(), **ANSWER),
            "ended": AgentTurn(conversation_id=uuid.uuid4(), turn_index=0,
                               user_message="question", status="streaming",
                               owner_process_ids=[gone.process_id]),
            "live": AgentTurn(conversation_id=uuid.uuid4(), turn_index=0,
                              user_message="question", status="streaming",
                              owner_process_ids=[this.process_id]),
        }
        async with factory() as db:
            async with db.begin():
                db.add_all(deferred.values())
        await gone.close()

        async def _unreachable(_tenant):
            raise ConnectionRefusedError("tenant database unavailable")

        async def _deferred_states():
            return {name: await _state_of(factory, turn) for name, turn in deferred.items()}

        monkeypatch.setattr(agent, "get_tenant_session_factory", _unreachable)
        assert (await agent.recover(None))["tenants_failed"] == 1
        assert set((await _deferred_states()).values()) == {"streaming", "judge_pending"}
        monkeypatch.setattr(agent, "get_tenant_session_factory", _factory)
        for _ in range(2):
            assert (await sweep.abandoned_work_sweep()).status == "success"
            assert await _deferred_states() == {
                "unowned": "error", "unowned_review": "error", "ended": "error",
                "live": "streaming"}
        async with factory() as db:
            review = await db.get(AgentTurn, deferred["unowned_review"].id)
            assert {field: getattr(review, field) for field in ANSWER} == closed["answer"]
            assert review.owner_process_ids == []
        assert await core_restart.last_restart() == incident
        async with system() as db:
            assert await db.scalar(select(func.count()).select_from(SystemAuditEvent)) == events

        # This process loses its presence connection: it records no further
        # owned work and is stopped.
        async with admin.connect() as conn:
            assert await conn.scalar(text("SELECT pg_terminate_backend(:pid)"),
                                     {"pid": await _held_by(conn, this)})
        assert await this.check() is False
        assert lost == [this.process_id]
        with pytest.raises(Exception) as refused:
            async with factory() as db:
                async with db.begin():
                    db.add(AgentTurn(conversation_id=uuid.uuid4(), turn_index=0,
                                     user_message="question", status="streaming"))
        assert isinstance(refused.value, process_presence.PresenceLost) or isinstance(
            getattr(refused.value, "orig", None), process_presence.PresenceLost)
    finally:
        for presence in presences:
            await presence.close()
        await bounded.dispose()
        await tenant_engine.dispose()
        async with admin.begin() as conn:
            for schema in (work_schema, tenant_schema, sys_schema):
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()
