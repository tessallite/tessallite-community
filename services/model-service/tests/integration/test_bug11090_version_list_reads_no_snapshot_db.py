"""Listing a model's versions does not read any version's snapshot.

The version list shows each version's number, summary, author, deployed flag
and Git state. It used to fetch every version's full snapshot as well. A
snapshot is megabytes of JSON and decoding it runs on the service's event
loop, so on a model with 31 versions (55 MB of snapshots) one list request
held every other request to the model service for seconds, and the gateway's
session check for an Excel user timed out with a 503 (Bug-11090).

Test escape: the list was only tested against a mocked session and tiny
snapshots, so what it asked the database for was never observed.
Guard: against real PostgreSQL, the statements the list route sends are
captured and none of them reads ``snapshot_json``; the answer is unchanged.
The stall itself (another request waiting) is not asserted: it only shows as
elapsed time on megabytes of data, and a timing threshold is unreliable under
load (Bug-11072).
Tier: T1.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import event, select

from shared.db.models import Model, ModelVersion
from src.api import versions as versions_api
from src.api._model_lock import acquire_model_definition_lock
from src.auth.middleware import CurrentUser

from tests.integration.test_versioning_consistency_db import (
    _DB_URL,
    _isolated_schema,
    _seed_model,
)

pytestmark = [pytest.mark.integration]


@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.asyncio
async def test_version_list_reads_no_snapshot_and_answers_as_before(
    tenant_schema_pool, monkeypatch,
):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        version_ids = [uuid.uuid4() for _ in range(3)]
        async with factory() as s:
            model_id = await _seed_model(s)
            await acquire_model_definition_lock(s, model_id)
            for number, version_id in enumerate(version_ids, start=1):
                s.add(ModelVersion(
                    id=version_id, model_id=model_id, version_number=number,
                    snapshot_json={"marker": f"snapshot-of-v{number}"},
                    summary=f"save {number}", created_by="modeller@test",
                    snapshot_unavailable=(number == 1),
                    git_save_status="synced" if number == 3 else "failed",
                    git_save_error=None if number == 3 else "remote_unavailable",
                    git_save_attempts=number,
                ))
            await s.flush()
            model = await s.get(Model, model_id)
            model.deployed_version_id = version_ids[1]
            project_id = model.project_id
            await s.commit()

        statements: list[str] = []
        engine = factory.kw["bind"].sync_engine

        def _capture(_conn, _cursor, statement, *_rest):
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", _capture)
        try:
            async with factory() as s:
                async def _tenant_db(_tenant):
                    yield s

                monkeypatch.setattr(versions_api, "get_tenant_db", _tenant_db)
                response = await versions_api.list_versions(
                    project_id, model_id,
                    current_user=CurrentUser(
                        user_id="admin@test", tenant_id="t", email="admin@test",
                        role="tenant_admin",
                    ),
                    role="admin",
                )
            list_statements = [s for s in statements if "model_versions" in s]
            statements.clear()

            # Control: the same capture does see a read of the snapshots.
            async with factory() as s:
                await s.execute(
                    select(ModelVersion).where(ModelVersion.model_id == model_id)
                )
            control_statements = [s for s in statements if "model_versions" in s]
        finally:
            event.remove(engine, "before_cursor_execute", _capture)

    assert any("snapshot_json" in s for s in control_statements)
    assert list_statements, "the list did not query the versions table"
    assert not [s for s in list_statements if "snapshot_json" in s]

    # Newest first, with every field the version history shows.
    assert [
        (
            i.id, i.version_number, i.summary, i.created_by, i.is_deployed,
            i.snapshot_unavailable, i.git_save_status, i.git_save_error,
            i.git_save_attempts, i.git_deploy_status, i.git_deploy_error,
            i.git_deploy_attempts,
        )
        for i in response.items
    ] == [
        (version_ids[2], 3, "save 3", "modeller@test", False, False,
         "synced", None, 3, "unknown", None, 0),
        (version_ids[1], 2, "save 2", "modeller@test", True, False,
         "failed", "remote_unavailable", 2, "unknown", None, 0),
        (version_ids[0], 1, "save 1", "modeller@test", False, True,
         "failed", "remote_unavailable", 1, "unknown", None, 0),
    ]
    assert all(i.created_at is not None for i in response.items)


@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.asyncio
async def test_an_export_with_history_decodes_the_snapshots_off_the_event_loop(
    tenant_schema_pool, monkeypatch,
):
    """An export with history carries every version's snapshot, by design.
    The snapshots are read as text and each is decoded on a worker thread, so
    the event loop is free between versions; the exported rows are the ones
    the full rows give. Asserted on where the decoding runs and on what the
    database is asked for, not on elapsed time."""
    import json
    import threading

    from shared.model_snapshot import serialiser

    snapshots = {
        1: {"tables": [{"id": "t1", "alias": "sales"}], "note": "café", "n": 1.5},
        2: {},
        3: {"measures": [{"id": "m1", "expression": None}], "aggregates": [{"id": "a"}]},
    }
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            await acquire_model_definition_lock(s, model_id)
            for number, snapshot in snapshots.items():
                s.add(ModelVersion(
                    id=uuid.uuid4(), model_id=model_id, version_number=number,
                    snapshot_json=snapshot, summary=f"save {number}",
                    created_by="modeller@test",
                    snapshot_unavailable=(number == 2),
                ))
            await s.commit()

        async with factory() as s:
            full_rows = [
                serialiser.row_to_snapshot_dict(v)
                for v in (await s.execute(
                    select(ModelVersion)
                    .where(ModelVersion.model_id == model_id)
                    .order_by(ModelVersion.version_number)
                )).scalars().all()
            ]

        decoded_on: list[int] = []
        real_loads = json.loads

        def _loads(text, *args, **kwargs):
            decoded_on.append(threading.get_ident())
            return real_loads(text, *args, **kwargs)

        statements: list[str] = []
        engine = factory.kw["bind"].sync_engine

        def _capture(_conn, _cursor, statement, *_rest):
            statements.append(statement)

        monkeypatch.setattr(serialiser.json, "loads", _loads)
        event.listen(engine, "before_cursor_execute", _capture)
        try:
            async with factory() as s:
                exported = await serialiser.snapshot_model(
                    model_id, s, include_versions=True, include_aggregates=True,
                )
        finally:
            event.remove(engine, "before_cursor_execute", _capture)
            monkeypatch.undo()

    # Same rows, same field order, same content as the full rows.
    assert exported["model_versions"] == full_rows
    assert [list(row) for row in exported["model_versions"]] == [
        list(row) for row in full_rows
    ]
    # One decode per version, none of them on the event loop's thread.
    assert len(decoded_on) == len(snapshots)
    assert threading.get_ident() not in decoded_on
    # The snapshots leave the database as text: the driver decodes nothing
    # on the event loop.
    reads = [s for s in statements if "model_versions" in s and "snapshot_json" in s]
    assert reads and all("CAST(model_versions.snapshot_json AS TEXT)" in s for s in reads)
