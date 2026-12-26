"""``sync-columns`` must persist the source's primary-key answer (Bug-8618).

Discovery (``shared/source_introspection.py``) now reads PRIMARY KEY
constraints from the source catalogue, but a producer with no consumer changes
nothing. This pins the consumer half: the sync endpoint writes the discovered
flag onto both new and existing columns, and — the case that matters — leaves
the stored value untouched when the payload does not state one.

That asymmetry is load-bearing. ``_stamp_primary_keys`` OMITS the field when
the catalogue read fails, so "we could not look" must never be persisted as
"there is no key": a source outage would otherwise clear every declared key on
the model at the next re-sync, and the pocket row-population proof would
silently stop admitting a pocket it had previously proven safe.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from shared.tests.scoped_records import scoped_scalar

from .conftest import (
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    client,
    make_mock_db,
)

TABLE_ID = uuid4()


def _existing_column(name: str, *, is_primary_key: bool):
    """A stand-in for a stored ``ModelColumn`` row the endpoint mutates."""
    return SimpleNamespace(
        id=uuid4(),
        model_table_id=TABLE_ID,
        column_name=name,
        data_type="text",
        is_nullable=True,
        is_primary_key=is_primary_key,
        drift_removed=False,
    )


def _mock_db(existing: list, *, connector: str = "postgresql") -> AsyncMock:
    db = make_mock_db()
    db.add_all = MagicMock()
    db.scalar = scoped_scalar(db, default=connector)
    table = SimpleNamespace(id=TABLE_ID, model_id=TEST_MODEL_ID, alias_of_table_id=None,
                            source_id=uuid4(), physical_name="public.inputs", table_type="fact")
    revision = uuid4(), datetime.now(timezone.utc)

    async def _get(entity, ident=None, *a, **kw):
        return table

    db.get = AsyncMock(side_effect=_get)
    result = MagicMock()
    result.scalars.return_value.all.return_value = existing
    async def execute(stmt):
        from shared.db.models import ModelColumn, ModelTable, ProjectConnection

        selected = stmt.column_descriptions[0]["expr"] if hasattr(stmt, "column_descriptions") else None
        response = MagicMock()
        response.fetchall.return_value = []
        response.scalars.return_value.all.return_value = []
        if selected is ModelColumn:
            response = result
            response.scalar_one_or_none.return_value = existing[0] if existing else None
        elif selected is ModelTable:
            response.scalars.return_value.all.return_value = (
                [] if "alias_of_table_id_1" in stmt.compile().params else [table]
            )
            response.scalar_one_or_none.return_value = table
        elif getattr(selected, "class_", None) is ProjectConnection:
            response.tuples.return_value.one_or_none.return_value = revision
        return response

    db.execute = AsyncMock(side_effect=execute)
    return db


async def _post(client, body: list[dict]):
    return await client.post(
        f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}"
        f"/tables/{TABLE_ID}/sync-columns",
        json=body,
        headers={"Authorization": "Bearer test-discovery-credential"},
    )


@pytest.mark.asyncio
async def test_sync_sets_the_discovered_key_on_an_existing_column(client) -> None:
    col = _existing_column("id", is_primary_key=False)
    db = _mock_db([col])
    with (
        patch("src.api.table_attributes.get_tenant_db", async_gen_from(db)),
        patch("src.api.table_attributes.ensure_model_in_project", AsyncMock()),
        patch("src.api.table_attributes.acquire_model_definition_lock", AsyncMock()),
    ):
        resp = await _post(client, [
            {"column_name": "id", "data_type": "text",
             "is_nullable": False, "is_primary_key": True},
        ])
    assert resp.status_code == 204, resp.text
    assert col.is_primary_key is True


@pytest.mark.asyncio
async def test_sync_clears_a_key_the_source_no_longer_declares(client) -> None:
    """A stale ``True`` is what the population proof reads as evidence that a
    join cannot duplicate rows, so a source that dropped the constraint must
    win — otherwise a forgone acceleration becomes a wrong number."""
    col = _existing_column("id", is_primary_key=True)
    db = _mock_db([col])
    with (
        patch("src.api.table_attributes.get_tenant_db", async_gen_from(db)),
        patch("src.api.table_attributes.ensure_model_in_project", AsyncMock()),
        patch("src.api.table_attributes.acquire_model_definition_lock", AsyncMock()),
    ):
        resp = await _post(client, [
            {"column_name": "id", "data_type": "text",
             "is_nullable": False, "is_primary_key": False},
        ])
    assert resp.status_code == 204, resp.text
    assert col.is_primary_key is False


@pytest.mark.asyncio
async def test_an_omitted_flag_leaves_the_stored_value_alone(client) -> None:
    """The failed-catalogue-read / older-client case."""
    col = _existing_column("id", is_primary_key=True)
    db = _mock_db([col])
    with (
        patch("src.api.table_attributes.get_tenant_db", async_gen_from(db)),
        patch("src.api.table_attributes.ensure_model_in_project", AsyncMock()),
        patch("src.api.table_attributes.acquire_model_definition_lock", AsyncMock()),
    ):
        resp = await _post(client, [
            {"column_name": "id", "data_type": "text", "is_nullable": False},
        ])
    assert resp.status_code == 204, resp.text
    assert col.is_primary_key is True, (
        "an unstated key must not be read as 'the source has no key'; a "
        "catalogue outage would otherwise clear every declared key"
    )


@pytest.mark.asyncio
async def test_a_new_column_records_the_discovered_key(client) -> None:
    db = _mock_db([])
    added: list = []
    db.add = MagicMock(side_effect=added.append)
    with (
        patch("src.api.table_attributes.get_tenant_db", async_gen_from(db)),
        patch("src.api.table_attributes.ensure_model_in_project", AsyncMock()),
        patch("src.api.table_attributes.acquire_model_definition_lock", AsyncMock()),
    ):
        resp = await _post(client, [
            {"column_name": "id", "data_type": "text",
             "is_nullable": False, "is_primary_key": True},
            {"column_name": "name", "data_type": "text",
             "is_nullable": True, "is_primary_key": False},
        ])
    assert resp.status_code == 204, resp.text
    by_name = {c.column_name: c for c in added}
    assert by_name["id"].is_primary_key is True
    assert by_name["name"].is_primary_key is False


@pytest.mark.asyncio
@pytest.mark.parametrize("old,new,expected", [
    ("numeric", "numeric(10,2)", "numeric(10,2)"),
    ("DECIMAL", "numeric(10,2)", "numeric(10,2)"),
    ("numeric(10,2)", "numeric(12,4)", "numeric(10,2)"),
    ("text", "numeric(10,2)", "text"),
    ("numeric", "text", "numeric"),
])
async def test_sync_refreshes_only_unspecified_decimal_bounds(client, old, new, expected):
    col = _existing_column("amount", is_primary_key=False)
    col.data_type = old
    db = _mock_db([col])
    with (
        patch("src.api.table_attributes.get_tenant_db", async_gen_from(db)),
        patch("src.api.table_attributes.ensure_model_in_project", AsyncMock()),
        patch("src.api.table_attributes.acquire_model_definition_lock", AsyncMock()),
        patch("src.api.table_attributes.emit_webhook", AsyncMock()),
        # The readers of a retyped column are rechecked against PostgreSQL in
        # test_decimal_sync_preserves_drift_before_advancing_snapshot.
        patch("shared.schema_drift.remediation._recheck_retyped_readers", AsyncMock()),
    ):
        response = await _post(client, [{"column_name": "amount", "data_type": new}])
    assert response.status_code == 204, response.text
    assert col.data_type == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("connector,old,new,expected", [
    ("sqlserver", "decimal", "decimal(18,2)", "decimal(18,2)"),
    ("sqlserver", "numeric", "numeric(12,3)", "numeric(12,3)"),
    ("snowflake", "NUMBER", "NUMBER(18,2)", "NUMBER(18,2)"),
    ("sqlserver", "float", "float(53)", "float"),
    ("sqlserver", "text", "decimal(18,2)", "text"),
])
async def test_resync_only_enriches_legacy_decimal_bounds(client, connector, old, new, expected):
    col = _existing_column("amount", is_primary_key=False)
    col.data_type = old
    db = _mock_db([col], connector=connector)
    with (
        patch("src.api.table_attributes.get_tenant_db", async_gen_from(db)),
        patch("src.api.table_attributes.ensure_model_in_project", AsyncMock()),
        patch("src.api.table_attributes.acquire_model_definition_lock", AsyncMock()),
        patch("src.api.table_attributes.emit_webhook", AsyncMock()) as webhook,
    ):
        response = await _post(client, [{"column_name": "amount", "data_type": new}])
    assert response.status_code == 204, response.text
    assert col.data_type == expected
    db.add_all.assert_not_called()
    webhook.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.skipif(not os.environ.get("TESSALLITE_VERSIONING_DB_URL"), reason="requires PostgreSQL")
@pytest.mark.parametrize("usage,draft_removed", [
    ("measure", False), ("dimension", False), (None, False),
    ("measure", True), ("dimension", True),
])
async def test_decimal_sync_preserves_drift_before_advancing_snapshot(client, monkeypatch, usage, draft_removed):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import (
        AggregateColumn, AggregateDefinition, DataSource, DataTarget, Dimension, Measure, Model,
        ModelAlert, ModelColumn, ModelTable, ModelVersion, PocketDefinition, Project,
        ProjectConnection, SchemaChangeEvent,
    )
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.schema_drift.comparison import diff_schemas
    from shared.source_updates import SourceUpdatedDuringRefresh, assert_source_update_current
    from shared.tests.schema_setup import TenantSchemaPool

    url = os.environ["TESSALLITE_VERSIONING_DB_URL"]
    pool = TenantSchemaPool()
    try:
        async with pool.schema(url) as schema:
            engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
            try:
                async with AsyncSession(engine, expire_on_commit=False) as db:
                    project = Project(id=TEST_PROJECT_ID, slug="decimal-sync", display_name="Sync")
                    db.add(project)
                    await db.flush()
                    model = Model(id=TEST_MODEL_ID, project_id=project.id, slug="golden", display_name="Sync", seed="sync")
                    connection = ProjectConnection(project_id=project.id, display_name="Source", connection_type="postgresql",
                                                   encrypted_credentials=b"unused-test-only")
                    db.add_all([model, connection])
                    await db.flush()
                    await acquire_model_definition_lock(db, model.id)
                    source = DataSource(model_id=model.id, project_connection_id=connection.id,
                                        source_type="jdbc", display_name="Source")
                    target = DataTarget(model_id=model.id, project_connection_id=connection.id,
                                        target_type="postgresql", display_name="Target")
                    db.add_all([source, target])
                    await db.flush()
                    table = ModelTable(id=TABLE_ID, model_id=model.id, source_id=source.id, table_type="fact",
                                       physical_name="public.inputs", alias="f", display_name="Inputs")
                    db.add(table)
                    await db.flush()
                    column = ModelColumn(model_table_id=table.id, column_name="amount", data_type="numeric")
                    db.add(column)
                    await db.flush()
                    measure = None
                    if usage == "measure":
                        measure = Measure(model_id=model.id, name="mean_amount", default_agg="avg",
                                          source_column_id=column.id)
                        db.add(measure)
                    elif usage == "dimension":
                        db.add(Dimension(model_id=model.id, name="amount", source_column_id=column.id))
                    pocket = PocketDefinition(model_id=model.id, target_id=target.id, physical_table_name="cache_inputs",
                                              defining_sql="SELECT amount FROM inputs", query_fingerprint="sync",
                                              predicate_set_hash="all", status="fresh")
                    db.add(pocket)
                    await db.flush()
                    deployed = ModelVersion(model_id=model.id, version_number=1,
                                            snapshot_json=await snapshot_model(model.id, db), created_by="test")
                    db.add(deployed)
                    await db.flush()
                    model.deployed_version_id = deployed.id
                    pocket.built_for_version_id = deployed.id
                    deployment_epoch = model.deploy_epoch
                    pocket.built_for_epoch = deployment_epoch
                    aggregate = None
                    if not draft_removed:
                        # A retyped column of its table outdates its stored rows.
                        aggregate = AggregateDefinition(
                            model_id=model.id, target_id=target.id, physical_table_name="agg_inputs",
                            grain=["amount"] if usage == "dimension" else [], status="fresh",
                        )
                        db.add(aggregate)
                        await db.flush()
                        if measure is not None:
                            db.add(AggregateColumn(aggregate_definition_id=aggregate.id, measure_id=measure.id,
                                                   physical_col_name="mean_amount__avg", stat_type="avg"))
                    await db.commit()
                    # The generation a refresh starting now would capture.
                    build_epoch = await db.scalar(select(Model.source_update_epoch).where(Model.id == model.id))
                    if draft_removed:
                        entity = Measure if usage == "measure" else Dimension
                        member = (await db.execute(select(entity).where(entity.model_id == model.id))).scalar_one()
                        await acquire_model_definition_lock(db, model.id)
                        await db.delete(member)
                        await db.commit()
                    published = []

                    async def publish(tenant_id, event_type, payload):
                        async with AsyncSession(engine) as observer:
                            assert len((await observer.execute(select(SchemaChangeEvent))).scalars().all()) == 1
                        published.append((event_type, payload))

                    monkeypatch.setattr("src.api.table_attributes.emit_webhook", publish, raising=False)
                    monkeypatch.setattr("src.api.table_attributes.get_tenant_db", async_gen_from(db))
                    monkeypatch.setattr("src.api.table_attributes.acquire_model_definition_lock", acquire_model_definition_lock)
                    payload = [{"column_name": "amount", "data_type": "numeric(10,2)"}]
                    response = await _post(client, payload)
                    assert response.status_code == 204, response.text
                    column_id, pocket_id, deployed_id = column.id, pocket.id, deployed.id
                    aggregate_id = aggregate.id if aggregate is not None else None
                    db.expire_all()
                    column = await db.get(ModelColumn, column_id)
                    pocket = await db.get(PocketDefinition, pocket_id)
                    deployed = await db.get(ModelVersion, deployed_id)
                    table = await db.get(ModelTable, TABLE_ID)
                    assert column.data_type == "numeric(10,2)"
                    snapshot = await snapshot_model(TEST_MODEL_ID, db)
                    assert snapshot["columns"][0]["data_type"] == "numeric(10,2)"
                    assert deployed.snapshot_json["columns"][0]["data_type"] == "numeric"
                    if draft_removed:
                        family = "measures" if usage == "measure" else "dimensions"
                        assert snapshot[family] == []
                        assert deployed.snapshot_json[family][0]["source_column_id"] == str(column.id)
                    events = (await db.execute(select(SchemaChangeEvent))).scalars().all()
                    assert len(events) == 1
                    event = events[0]
                    assert event.change_type == "type_changed"
                    assert event.is_breaking is (usage is not None)
                    assert event.detail["old_data_type"] == "numeric"
                    assert event.detail["new_data_type"] == "numeric(10,2)"
                    assert len(published) == 1
                    assert published[0][0] == "schema_drift.detected"
                    assert published[0][1]["breaking_count"] == int(usage is not None)
                    alert = (await db.execute(select(ModelAlert))).scalar_one()
                    assert alert.category == "schema_drift"
                    assert alert.related_object_id == event.id
                    # Built from the retyped table, the pocket stops serving whether or not a field
                    # reads the column (Bug-17372); a breaking change also clears its build.
                    assert pocket.status == "stale"
                    assert pocket.source_update_epoch > build_epoch
                    assert pocket.built_for_version_id == (None if usage else deployed.id)
                    assert pocket.built_for_epoch == (None if usage else deployment_epoch)
                    assert diff_schemas(table, {"amount": column.data_type}, {"amount": "numeric(10,2)"}, {"amount"}) == []
                    if aggregate_id is not None:
                        aggregate = await db.get(AggregateDefinition, aggregate_id)
                        # Built from the retyped table: withdrawn, still fitting, whatever reads the column.
                        assert (aggregate.status, aggregate.is_stale) == ("fresh", True)
                        assert aggregate.source_update_epoch > build_epoch
                        with pytest.raises(SourceUpdatedDuringRefresh):
                            await assert_source_update_current(
                                db, AggregateDefinition, aggregate_id, TEST_MODEL_ID, build_epoch, full=True,
                            )
                    response = await _post(client, payload)
                    assert response.status_code == 204, response.text
                    assert len((await db.execute(select(SchemaChangeEvent))).scalars().all()) == 1
                    assert len(published) == 1
            finally:
                await engine.dispose()
    finally:
        await pool.close()


# ---------------------------------------------------------------------------
# Constitution 4.17: a column's own collation travels the same way.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("payload, expected", [
    ({"source_collation": "Latin1_General_CI_AI"}, "Latin1_General_CI_AI"),
    ({"source_collation": None}, None),
    ({}, "Kept_CS"),
])
async def test_sync_records_a_columns_own_collation_and_keeps_it_when_unstated(
    client, payload, expected,
) -> None:
    col = _existing_column("region", is_primary_key=False)
    col.source_collation = "Kept_CS"
    db = _mock_db([col])
    with (
        patch("src.api.table_attributes.get_tenant_db", async_gen_from(db)),
        patch("src.api.table_attributes.ensure_model_in_project", AsyncMock()),
        patch("src.api.table_attributes.acquire_model_definition_lock", AsyncMock()),
        patch("src.api.table_attributes.discover_model_table_columns", AsyncMock(return_value=[
            {"column_name": "region", "source_collation": expected},
        ])),
    ):
        resp = await _post(client, [
            {"column_name": "region", "data_type": "nvarchar", "is_nullable": True, **payload},
        ])
    assert resp.status_code == 204, resp.text
    assert col.source_collation == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('discovered', ['custom_ci', '__unknown__', None, '__database_default__'])
@pytest.mark.parametrize('new_column', [False, True])
async def test_bug12437_sync_trusts_server_discovery_not_forged_default(client, discovered, new_column):
    col = _existing_column('region', is_primary_key=False)
    col.source_collation = 'custom_ci'
    db = _mock_db([] if new_column else [col])
    added = []
    db.add = MagicMock(side_effect=added.append)
    discovery = AsyncMock(return_value=[{'column_name': 'region', 'source_collation': discovered}])
    with (
        patch('src.api.table_attributes.get_tenant_db', async_gen_from(db)),
        patch('src.api.table_attributes.ensure_model_in_project', AsyncMock()),
        patch('src.api.table_attributes.acquire_model_definition_lock', AsyncMock()),
        patch('src.api.connections._connection_introspect_via_router', discovery),
    ):
        resp = await _post(client, [{'column_name': 'region', 'data_type': 'text',
                                    'source_collation': '__database_default__'}])
    assert resp.status_code == 204, resp.text
    stored = added[0] if new_column else col
    assert stored.source_collation == discovered
    discovery.assert_awaited_once()
    assert discovery.call_args.args[0:2] == ('discover-columns', {
        'model_table_id': str(TABLE_ID), 'project_id': str(TEST_PROJECT_ID),
        'model_id': str(TEST_MODEL_ID), 'include_metadata': True,
    })
