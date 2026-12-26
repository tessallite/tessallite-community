"""Real-PostgreSQL fixtures for the deployed-definition drift suites.

A fresh tenant schema with a fact table (columns gross and net), a published
model version produced by the real serialiser, and fresh aggregates. Used by
the shared drift suite and the scheduler's discovery suite, so both exercise
the same persisted definition.
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db.models import (
    AggregateColumn,
    AggregateDefinition,
    DataSource,
    DataTarget,
    Model,
    ModelColumn,
    ModelTable,
    ModelVersion,
    Project,
    ProjectConnection,
)
from shared.model_snapshot.serialiser import snapshot_model
from shared.security.credential_crypto import encrypt_json
from shared.tests.real_pg import require_real_pg_urls
from shared.tests.schema_setup import create_tenant_tables


@asynccontextmanager
async def tenant_schema():
    """A session factory over a fresh tenant schema holding every tenant table."""
    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    schema = f"drift_deployed_{uuid.uuid4().hex}"
    boot = create_async_engine(url)
    try:
        async with boot.begin() as conn:
            await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            await conn.exec_driver_sql(f'SET search_path TO "{schema}"')
            await create_tenant_tables(conn)
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        try:
            yield async_sessionmaker(engine, expire_on_commit=False)
        finally:
            await engine.dispose()
    finally:
        async with boot.begin() as conn:
            await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await boot.dispose()


async def seed_fact_table(db, project_id, model_id, table_id, target_id, gross_col, net_col):
    """A project, model, source, target and fact table with columns gross and net."""
    connection_id, source_id = uuid.uuid4(), uuid.uuid4()
    db.add(Project(id=project_id, slug=f"drift-{project_id.hex[:8]}", display_name="Drift"))
    db.add(ProjectConnection(
        id=connection_id, project_id=project_id, display_name="Source",
        connection_type="postgresql", encrypted_credentials=encrypt_json({}), config={},
    ))
    db.add(Model(
        id=model_id, project_id=project_id, slug=f"model-{model_id.hex[:8]}",
        display_name="Drift model", seed=model_id.hex[:16],
    ))
    await db.flush()
    db.add_all([
        DataSource(
            id=source_id, model_id=model_id, project_connection_id=connection_id,
            source_type="postgresql", display_name="Source", config={},
        ),
        DataTarget(
            id=target_id, model_id=model_id, project_connection_id=connection_id,
            target_type="postgresql", display_name="Target",
        ),
    ])
    await db.flush()
    db.add(ModelTable(
        id=table_id, model_id=model_id, source_id=source_id, table_type="fact",
        physical_name="public.fact_sales", alias="fact", display_name="Fact",
    ))
    await db.flush()
    db.add_all([
        ModelColumn(id=gross_col, model_table_id=table_id, column_name="gross", data_type="numeric"),
        ModelColumn(id=net_col, model_table_id=table_id, column_name="net", data_type="numeric"),
    ])
    await db.flush()


async def publish(db, model_id, snapshot_readable=True, *, withheld=()):
    """Store the current definition as the deployed version.

    ``withheld`` column and attribute ids are left out of the published
    columns, attributes and attribute column references while the fields that
    read them stay, so the snapshot holds references it cannot resolve.
    """
    version_id = uuid.uuid4()
    published = await snapshot_model(model_id, db) if snapshot_readable else {}
    withheld = {str(row_id) for row_id in withheld}
    if withheld:
        for family, key in (
            ("columns", "id"), ("user_defined_attributes", "id"), ("uda_column_refs", "attribute_id"),
        ):
            published[family] = [row for row in published[family] if str(row[key]) not in withheld]
    version = ModelVersion(
        id=version_id, model_id=model_id, version_number=1, created_by="seed",
        snapshot_json=published, snapshot_unavailable=not snapshot_readable,
    )
    db.add(version)
    await db.flush()
    (await db.get(Model, model_id)).deployed_version_id = version_id
    return version


def fresh_aggregate(model_id, target_id, name, measure_id, grain=()):
    return AggregateDefinition(
        id=uuid.uuid4(), model_id=model_id, target_id=target_id,
        physical_table_name=f"agg_{name}", status="fresh", grain=list(grain),
        columns=[AggregateColumn(measure_id=measure_id, physical_col_name=name, stat_type="sum")],
    )
