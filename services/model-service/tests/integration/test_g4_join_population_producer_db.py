"""G4/B01 producer proof against a real tenant schema.

The unit seam for source introspection can prove that the helper is called, but
it cannot prove that the join producer's commit leaves the provenance and
participation values visible to a later request.  This probe drives the real
model-service handlers with a real ``AsyncSession`` and closes/reopens the
session after each write.  It deliberately exercises both the positive proof
and every shape that must remain default-owned or manually owned.

Test escape: the earlier guard returned the same ORM objects from an
``AsyncMock`` and therefore could not catch a missing commit, an omitted
producer field, or a new-session read seeing a stale row.  Guard: this file,
including the known-value assertions after a new-session reread.  Tier: T2.
"""
from __future__ import annotations

import os
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db.model_lock import model_advisory_lock_key
from shared.db.models import (
    AggregateColumn,
    AggregateDefinition,
    DataSource,
    DataTarget,
    Dimension,
    Join,
    Measure,
    Model,
    ModelColumn,
    ModelTable,
    Project,
    ProjectConnection,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
)
from shared.schema_drift.comparison import diff_schemas
from shared.schema_drift.remediation import apply_remediation
from shared.schemas.pydantic_models import JoinCreate, JoinUpdate
from shared.security.credential_crypto import encrypt_json
from shared.semantic.model_validator import revalidate_model
from shared.source_introspection import discover_registered_table_columns
from shared.source_pool import close_all_pools, reset_pool_manager_state
from shared.tests.real_pg import registered_tenant_authority

from src.api._model_lock import acquire_model_definition_lock
from src.api.hierarchies import _calendar_component_expression, _create_generated_uda
from src.api.joins import create_join, list_joins, update_join
from src.api.table_attributes import ColumnSyncItem, sync_columns

from .schema_setup import create_tenant_tables

pytestmark = pytest.mark.integration

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ.get(
    "TESSALLITE_IMPORTER_REHYDRATION_DB_URL"
)


@asynccontextmanager
async def _isolated_schema():
    """Yield a real tenant session factory in a disposable PostgreSQL schema."""
    if not _DB_URL:
        pytest.skip("no versioning/importer Postgres URL configured")
    schema = f"g4b01_{uuid.uuid4().hex}"
    boot = create_async_engine(_DB_URL, future=True)
    async with boot.begin() as conn:
        await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        await conn.exec_driver_sql(f'SET search_path TO "{schema}"')
        await create_tenant_tables(conn)
    await boot.dispose()

    engine = create_async_engine(
        _DB_URL, future=True, connect_args={"server_settings": {"search_path": schema}},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        drop = create_async_engine(_DB_URL, future=True)
        async with drop.begin() as conn:
            await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await drop.dispose()
        await engine.dispose()


def _user() -> SimpleNamespace:
    return SimpleNamespace(
        tenant_id="g4-b01-tenant",
        user_id="g4-b01-user",
        email="g4-b01@example.test",
        raw_token="g4-b01-token",
    )


async def _tenant_db(factory):
    async with factory() as session:
        yield session


@pytest_asyncio.fixture
async def source_authority(monkeypatch, override_auth):
    if not _DB_URL:
        pytest.skip("no versioning/importer Postgres URL configured")
    async with registered_tenant_authority(_DB_URL, monkeypatch, tenant_id=override_auth.tenant_id):
        yield


@pytest_asyncio.fixture
async def source_discovery(monkeypatch):
    # Keep the HTTP hop in-process. The discovery owner still reads PostgreSQL's
    # source catalogue over a separate connection.
    def route(factory, ids):
        async def discover(path, body, bearer):
            assert path == "discover-columns"
            assert body["project_id"] == str(ids.project)
            assert body["model_id"] == str(ids.model)
            assert bearer == _user().raw_token
            async with factory(info={"tenant_id": _user().tenant_id}) as router_db:
                table = await router_db.get(ModelTable, uuid.UUID(body["model_table_id"]))
                connection = await router_db.get(ProjectConnection, ids.connection)
                return await discover_registered_table_columns(
                    connection, table.physical_name, tenant_session=router_db,
                    with_primary_keys=body.get("include_metadata", False),
                )
        monkeypatch.setattr("src.api.connections._connection_introspect_via_router", discover)

    yield route
    await close_all_pools()
    reset_pool_manager_state()


async def _seed(factory):
    ids = SimpleNamespace(
        project=uuid.uuid4(), model=uuid.uuid4(), connection=uuid.uuid4(),
        source=uuid.uuid4(), fact=uuid.uuid4(), dim=uuid.uuid4(),
        ambiguous_dim=uuid.uuid4(), fact_fk=uuid.uuid4(), dim_pk=uuid.uuid4(),
        dim_code=uuid.uuid4(), ambiguous_pk=uuid.uuid4(), ambiguous_pk2=uuid.uuid4(),
    )
    async with factory() as db:
        await acquire_model_definition_lock(db, ids.model)
        source_schema = (await db.execute(text("SELECT current_schema()"))).scalar_one()
        for ddl in (
            "CREATE TABLE fact_sales (customer_id bigint)",
            "CREATE TABLE dim_customer (id bigint, code text)",
            "CREATE TABLE dim_ambiguous (id bigint, tenant_id bigint)",
        ):
            await db.execute(text(ddl))
        endpoint = make_url(_DB_URL)
        credentials = {
            "host": endpoint.host, "port": endpoint.port or 5432,
            "database": endpoint.database, "user": endpoint.username, "password": endpoint.password,
        }
        db.add(Project(
            id=ids.project, slug=f"g4-b01-{ids.project.hex[:8]}",
            display_name="G4 B01",
        ))
        db.add(ProjectConnection(
            id=ids.connection, project_id=ids.project,
            display_name="source", connection_type="postgresql",
            encrypted_credentials=encrypt_json(credentials), config={},
        ))
        db.add(Model(
            id=ids.model, project_id=ids.project,
            slug=f"model-{ids.model.hex[:8]}", display_name="G4 model",
            seed=ids.model.hex[:16],
        ))
        db.add(DataSource(
            id=ids.source, model_id=ids.model,
            project_connection_id=ids.connection, source_type="postgresql",
            display_name="source", default_schema=source_schema, config={},
        ))
        db.add_all([
            ModelTable(
                id=ids.fact, model_id=ids.model, source_id=ids.source,
                table_type="fact", physical_name=f"{source_schema}.fact_sales", alias="fact",
                display_name="Fact",
            ),
            ModelTable(
                id=ids.dim, model_id=ids.model, source_id=ids.source,
                table_type="dim_detail", physical_name=f"{source_schema}.dim_customer", alias="dim",
                display_name="Dimension",
            ),
            ModelTable(
                id=ids.ambiguous_dim, model_id=ids.model, source_id=ids.source,
                table_type="dim_detail", physical_name=f"{source_schema}.dim_ambiguous", alias="amb",
                display_name="Ambiguous dimension",
            ),
        ])
        db.add_all([
            ModelColumn(
                id=ids.fact_fk, model_table_id=ids.fact,
                column_name="customer_id", data_type="bigint", is_nullable=False,
            ),
            ModelColumn(
                id=ids.dim_pk, model_table_id=ids.dim,
                column_name="id", data_type="bigint", is_nullable=False,
                is_primary_key=True,
            ),
            ModelColumn(
                id=ids.dim_code, model_table_id=ids.dim,
                column_name="code", data_type="text", is_nullable=False,
            ),
            ModelColumn(
                id=ids.ambiguous_pk, model_table_id=ids.ambiguous_dim,
                column_name="id", data_type="bigint", is_nullable=False,
                is_primary_key=True,
            ),
            ModelColumn(
                id=ids.ambiguous_pk2, model_table_id=ids.ambiguous_dim,
                column_name="tenant_id", data_type="bigint", is_nullable=False,
                is_primary_key=True,
            ),
        ])
        await db.commit()
    return ids


async def _create(factory, ids, *, left_table_id, right_table_id,
                  left_column_name, right_column_name,
                  population_participation=None):
    body_values = {
        "left_table_id": left_table_id,
        "right_table_id": right_table_id,
        "join_type": "left",
        "left_column_name": left_column_name,
        "right_column_name": right_column_name,
    }
    if population_participation is not None:
        body_values["population_participation"] = population_participation
    body = JoinCreate.model_validate(body_values)
    async def _db(_tenant):
        async with factory() as db:
            yield db
    # This is the production handler, not a helper or a test double.  Only the
    # tenant-session dependency is supplied so the handler uses the real
    # ownership check, column resolver, lock, commit, and response builder.
    from unittest.mock import patch
    with patch("src.api.joins.get_tenant_db", _db):
        return await create_join(
            ids.project, ids.model, body, current_user=_user()
        )


async def _sync_dimension(factory, ids, table_id):
    async def _db(_tenant):
        async with factory() as db:
            yield db
    from unittest.mock import patch
    with patch("src.api.table_attributes.get_tenant_db", _db):
        await sync_columns(
            ids.project,
            ids.model,
            table_id,
            [ColumnSyncItem(
                column_name="id", data_type="bigint", is_nullable=False,
                is_primary_key=True,
            )],
            current_user=_user(),
        )


@pytest.mark.asyncio
async def test_source_refresh_flags_safe_joins_and_preserves_manual_provenance(source_discovery):
    """Source refresh flags eligible joins and preserves manual declarations."""
    async with _isolated_schema() as factory:
        ids = await _seed(factory)
        async with factory.begin() as db:
            await db.execute(text("ALTER TABLE fact_sales ADD COLUMN billing_customer_id bigint"))
            db.add(ModelColumn(
                model_table_id=ids.fact,
                column_name="billing_customer_id",
                data_type="bigint",
                is_nullable=True,
            ))
        source_discovery(factory, ids)
        safe = await _create(
            factory, ids, left_table_id=ids.fact, right_table_id=ids.dim,
            left_column_name="customer_id", right_column_name="id",
        )
        manual = await _create(
            factory, ids, left_table_id=ids.fact, right_table_id=ids.dim,
            left_column_name="billing_customer_id", right_column_name="id",
            population_participation="population_defining",
        )
        reversed_join = await _create(
            factory, ids, left_table_id=ids.dim, right_table_id=ids.fact,
            left_column_name="id", right_column_name="customer_id",
        )
        wrong_endpoint = await _create(
            factory, ids, left_table_id=ids.fact, right_table_id=ids.dim,
            left_column_name="customer_id", right_column_name="code",
        )
        ambiguous = await _create(
            factory, ids, left_table_id=ids.fact,
            right_table_id=ids.ambiguous_dim,
            left_column_name="customer_id", right_column_name="id",
        )

        # Source introspection is the real table-attributes producer boundary.
        await _sync_dimension(factory, ids, ids.dim)
        await _sync_dimension(factory, ids, ids.ambiguous_dim)

        async with factory() as db:
            rows = {
                row.id: row
                for row in (
                    await db.execute(select(Join).where(Join.model_id == ids.model))
                ).scalars().all()
            }
            # Omitted/default ownership is the only row eligible for automatic
            # classification.  The manual value, orientation, endpoint, and
            # ambiguous key all survive exactly as persisted.
            assert (
                rows[safe.id].population_participation,
                rows[safe.id].population_participation_source,
            ) == ("preserve_base_rows", "auto")
            assert (
                rows[manual.id].population_participation,
                rows[manual.id].population_participation_source,
            ) == ("population_defining", "manual")
            for row in (rows[reversed_join.id], rows[wrong_endpoint.id], rows[ambiguous.id]):
                assert (
                    row.population_participation,
                    row.population_participation_source,
                ) == ("preserve_base_rows", "default")


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [False, True])
async def test_join_writes_require_existing_source_columns(monkeypatch, source_discovery, registered):
    async with AsyncExitStack() as fixtures:
        factory = await fixtures.enter_async_context(_isolated_schema())
        ids = await _seed(factory)
        await fixtures.enter_async_context(_bare_dimension_with_preview_homonym(factory, ids))
        source_discovery(factory, ids)
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.model)
            db.add(UserDefinedAttribute(
                model_id=ids.model, table_id=ids.fact, name="calculated_key",
                expression="customer_id + 1", output_data_type="integer",
            ))
            if registered:
                db.add_all([
                    ModelColumn(model_table_id=ids.fact, column_name="calculated_key", data_type="unknown"),
                    ModelColumn(model_table_id=ids.dim, column_name="misspelled_id", data_type="integer"),
                ])
            await db.commit()
        valid = await _create(
            factory, ids, left_table_id=ids.fact, right_table_id=ids.dim,
            left_column_name="customer_id", right_column_name="id",
        )

        monkeypatch.setattr("src.api.joins.get_tenant_db", lambda _: _tenant_db(factory))
        with pytest.raises(HTTPException) as create_error:
            await create_join(
                ids.project, ids.model,
                JoinCreate(
                    left_table_id=ids.fact, right_table_id=ids.dim,
                    left_column_name="calculated_key", right_column_name="id",
                ),
                current_user=_user(),
            )
        assert create_error.value.status_code == 422
        assert "calculated_key" in create_error.value.detail["message"]
        assert "fact_sales" in create_error.value.detail["message"]

        with pytest.raises(HTTPException) as update_error:
            await update_join(
                ids.project, ids.model, valid.id,
                JoinUpdate(join_type="inner", right_column_name="misspelled_id"),
                current_user=_user(),
            )
        assert update_error.value.status_code == 422
        assert "misspelled_id" in update_error.value.detail["message"]
        assert "dim_customer" in update_error.value.detail["message"]

        async with factory() as db:
            joins = (await db.execute(select(Join))).scalars().all()
            assert [(j.id, j.join_type, j.right_column_id) for j in joins] == [
                (valid.id, "left", ids.dim_pk),
            ]
            stored = (await db.execute(select(ModelColumn).where(
                ModelColumn.column_name.in_(["calculated_key", "misspelled_id"]),
            ))).scalars().all()
            assert {(column.column_name, column.data_type) for column in stored} == (
                {("calculated_key", "unknown"), ("misspelled_id", "integer")} if registered else set()
            )


@asynccontextmanager
async def _bare_dimension_with_preview_homonym(factory, ids, *, qualified=False):
    name = f"dim_customer_{ids.dim.hex}"
    explicit_schema = f"source_{ids.dim.hex}"
    relation = f"{explicit_schema if qualified else 'public'}.{name}"
    async with factory.begin() as db:
        await acquire_model_definition_lock(db, ids.model)
        # The source login searches public. The model's preview schema is the
        # isolated tenant schema, where the misleading key really exists.
        await db.execute(text(f"CREATE TABLE public.{name} (id bigint)"))
        await db.execute(text(f"CREATE TABLE {name} (id bigint, misspelled_id integer)"))
        dimension = await db.get(ModelTable, ids.dim)
        dimension.physical_name = name
        if qualified:
            await db.execute(text(f"CREATE SCHEMA {explicit_schema}"))
            await db.execute(text(f"CREATE TABLE {relation} (id bigint)"))
            catalog = (await db.execute(text("SELECT current_database()"))).scalar_one()
            dimension.physical_name = f"{catalog}.{relation}"
    try:
        yield relation
    finally:
        async with factory.begin() as db:
            await db.execute(text(f"DROP TABLE public.{name}"))
            if qualified:
                await db.execute(text(f"DROP SCHEMA {explicit_schema} CASCADE"))


async def _post_dimension_sync(client, override_auth, monkeypatch, factory, ids, payload=None, *, table_id=None):
    override_auth.role = "tenant_admin"
    override_auth.roles = ["tenant_admin"]
    monkeypatch.setattr("src.api.table_attributes.get_tenant_db", lambda _: _tenant_db(factory))
    result = await client.post(
        f"/api/v1/projects/{ids.project}/models/{ids.model}/tables/{table_id or ids.dim}/sync-columns",
        headers={"Authorization": f"Bearer {_user().raw_token}"},
        json=payload,
    )
    assert result.status_code == 204, result.text


async def _save_dimension_key(factory, ids, name):
    join = await _create(
        factory, ids, left_table_id=ids.fact, right_table_id=ids.dim,
        left_column_name="customer_id", right_column_name=name,
    )
    async with factory() as db:
        return (await db.get(Join, join.id)).right_column_id


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["sync", "create join", "update join"])
async def test_discovered_connection_is_fenced_through_commit(
    client, override_auth, monkeypatch, source_discovery, operation,
):
    from src.api import _column_helpers, table_attributes

    async with _isolated_schema() as factory:
        ids = await _seed(factory)
        source_discovery(factory, ids)
        join_id = None
        if operation == "update join":
            join_id = (await _create(
                factory, ids, left_table_id=ids.fact, right_table_id=ids.dim,
                left_column_name="customer_id", right_column_name="code",
            )).id
        if operation == "sync":
            async with factory.begin() as db:
                await acquire_model_definition_lock(db, ids.model)
                await db.execute(text("ALTER TABLE dim_customer ADD PRIMARY KEY (id)"))
                column = await db.get(ModelColumn, ids.dim_pk)
                column.drift_removed = True
                column.is_primary_key = False

        edit = update(ProjectConnection).where(ProjectConnection.id == ids.connection).values(
            display_name="changed connection",
        )
        connection_was_locked = False
        read_revision = _column_helpers.discovery_connection_revision

        async def try_connection_edit_after_recheck(db, table, *, project_id):
            nonlocal connection_was_locked
            revision = await read_revision(db, table, project_id=project_id)
            # Join authoring verifies each side twice. Sync verifies the table twice.
            reads[table.id] = reads.get(table.id, 0) + 1
            if reads[table.id] == 2:
                with pytest.raises(DBAPIError) as refusal:
                    async with factory.begin() as editor:
                        await editor.execute(text("SET LOCAL lock_timeout = '50ms'"))
                        await editor.execute(edit)
                assert refusal.value.orig.sqlstate == "55P03"
                connection_was_locked = True
            return revision

        reads = {}
        monkeypatch.setattr(_column_helpers, "discovery_connection_revision", try_connection_edit_after_recheck)
        monkeypatch.setattr(table_attributes, "discovery_connection_revision", try_connection_edit_after_recheck)
        if operation == "sync":
            await _post_dimension_sync(client, override_auth, monkeypatch, factory, ids)
        elif operation == "create join":
            await _save_dimension_key(factory, ids, "id")
        else:
            monkeypatch.setattr("src.api.joins.get_tenant_db", lambda _: _tenant_db(factory))
            await update_join(
                ids.project, ids.model, join_id, JoinUpdate(right_column_name="id"), current_user=_user(),
            )
        assert connection_was_locked
        async with factory.begin() as editor:
            await editor.execute(edit)
        async with factory() as db:
            if operation == "sync":
                restored = await db.get(ModelColumn, ids.dim_pk)
                assert not restored.drift_removed and restored.is_primary_key
            else:
                saved = await db.scalar(select(Join))
                assert saved.right_column_id == ids.dim_pk


@pytest.mark.asyncio
async def test_sync_rejects_a_connection_revised_after_discovery(
    client, override_auth, monkeypatch, source_discovery,
):
    from src.api import table_attributes

    async with _isolated_schema() as factory:
        ids = await _seed(factory)
        source_discovery(factory, ids)
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            await db.execute(text("ALTER TABLE dim_customer ADD PRIMARY KEY (id)"))
            column = await db.get(ModelColumn, ids.dim_pk)
            column.drift_removed = True
            column.is_primary_key = False
        discover = table_attributes.discover_model_table_columns

        async def discover_then_edit(**kwargs):
            columns = await discover(**kwargs)
            async with factory.begin() as editor:
                connection = await editor.get(ProjectConnection, ids.connection)
                connection.display_name = "changed connection"
            return columns

        monkeypatch.setattr(table_attributes, "discover_model_table_columns", discover_then_edit)
        monkeypatch.setattr(table_attributes, "get_tenant_db", lambda _: _tenant_db(factory))
        override_auth.roles = ["tenant_admin"]
        override_auth.role = "tenant_admin"
        response = await client.post(
            f"/api/v1/projects/{ids.project}/models/{ids.model}/tables/{ids.dim}/sync-columns",
            headers={"Authorization": f"Bearer {_user().raw_token}"},
        )
        assert response.status_code == 409, response.text
        async with factory() as db:
            column = await db.get(ModelColumn, ids.dim_pk)
            assert column.drift_removed and not column.is_primary_key


@pytest.mark.asyncio
@pytest.mark.parametrize("qualified", [False, True])
async def test_sync_registered_relation_enables_join(
    client, override_auth, monkeypatch, source_discovery, qualified,
):
    override_auth.role = "tenant_admin"
    override_auth.roles = ["tenant_admin"]
    async with AsyncExitStack() as fixtures:
        factory = await fixtures.enter_async_context(_isolated_schema())
        ids = await _seed(factory)
        relation = await fixtures.enter_async_context(
            _bare_dimension_with_preview_homonym(factory, ids, qualified=qualified),
        )
        source_discovery(factory, ids)
        async with factory.begin() as db:
            # Keep the conflicting preview relation and add source fields
            # that have never been registered in the model.
            await db.execute(text(f"ALTER TABLE {relation} DROP COLUMN id"))
            await db.execute(text(f"ALTER TABLE {relation} ADD COLUMN sync_key bigint PRIMARY KEY"))
            await db.execute(text(f'ALTER TABLE {relation} ADD COLUMN label text COLLATE "C"'))

        monkeypatch.setattr("src.api.table_attributes.get_tenant_db", lambda _: _tenant_db(factory))
        response = await client.post(
            f"/api/v1/projects/{ids.project}/models/{ids.model}/tables/{ids.dim}/sync-columns",
            headers={"Authorization": f"Bearer {_user().raw_token}"},
        )
        assert response.status_code == 204, response.text
        async with factory() as db:
            stored = {column.column_name: column for column in (
                await db.scalars(select(ModelColumn).where(ModelColumn.model_table_id == ids.dim))
            ).all()}
            assert set(stored) == {"id", "code", "sync_key", "label"}
            key = stored["sync_key"]
            assert (key.data_type, key.is_nullable, key.is_primary_key) == ("bigint", False, True)
            assert stored["label"].source_collation == "C"

        join = await _create(
            factory, ids, left_table_id=ids.fact, right_table_id=ids.dim,
            left_column_name="customer_id", right_column_name="sync_key",
        )
        async with factory() as db:
            persisted = await db.get(Join, join.id)
            assert persisted.right_column_id == key.id


@pytest.mark.asyncio
@pytest.mark.parametrize("use_payload", [False, True])
async def test_sync_restores_the_same_join_column_and_its_attribute(
    client, override_auth, monkeypatch, source_discovery, source_authority, use_payload,
):
    """A restored source key can still be saved on its original join (Bug-18040, Bug-18047)."""
    payload = [{"column_name": "id", "data_type": "text", "is_primary_key": False}]
    async with _isolated_schema() as factory:
        ids = await _seed(factory)
        source_discovery(factory, ids)
        join = await _create(
            factory, ids, left_table_id=ids.fact, right_table_id=ids.dim,
            left_column_name="customer_id", right_column_name="id",
        )
        attribute_id = uuid.uuid4()
        target_id = uuid.uuid4()
        rebuilt_id, still_invalid_id, unrelated_id = (uuid.uuid4() for _ in range(3))
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            table = await db.get(ModelTable, ids.dim)
            await db.execute(text("ALTER TABLE dim_customer DROP COLUMN id, DROP COLUMN code"))
            column = await db.get(ModelColumn, ids.dim_pk)
            column.drift_removed = True
            (await db.get(ModelColumn, ids.dim_code)).drift_removed = True
            db.add(UserDefinedAttribute(
                id=attribute_id, model_id=ids.model, table_id=ids.dim, name="detail",
                expression="id + 1", output_data_type="integer", validated=False,
                validation_error=f"Source column 'id' no longer exists in table '{table.physical_name}'.",
                column_refs=[UserDefinedAttributeColumnRef(column_id=column.id)],
            ))
            db.add(DataTarget(
                id=target_id, model_id=ids.model, project_connection_id=ids.connection,
                target_type="postgresql", display_name="target",
            ))
            await db.flush()
            db.add_all([
                Dimension(model_id=ids.model, name="Detail", user_defined_attribute_id=attribute_id,
                          is_invalid=True, invalid_reason="The attribute's source is missing."),
                Dimension(model_id=ids.model, name="Code", source_column_id=ids.dim_code,
                          is_invalid=True, invalid_reason="The code is missing."),
                AggregateDefinition(id=rebuilt_id, model_id=ids.model, target_id=target_id,
                                    physical_table_name="agg_detail", grain=["Detail"],
                                    status="disabled", invalid_reason="The attribute's source is missing."),
                AggregateDefinition(id=still_invalid_id, model_id=ids.model, target_id=target_id,
                                    physical_table_name="agg_detail_by_code", grain=["Detail", "Code"],
                                    status="disabled", invalid_reason="The code is missing."),
                # Built only from the fact table: the restored dimension column does not touch it.
                AggregateDefinition(id=unrelated_id, model_id=ids.model, target_id=target_id,
                                    physical_table_name="agg_total", grain=[],
                                    status="disabled", invalid_reason="Unrelated aggregate state.",
                                    built_from_source_tables=[(await db.get(ModelTable, ids.fact)).physical_name],
                                    built_from_source_connection_id=ids.connection),
            ])
        if use_payload:
            await _post_dimension_sync(client, override_auth, monkeypatch, factory, ids, payload)
            async with factory() as db:
                assert (await db.get(ModelColumn, ids.dim_pk)).drift_removed
                assert not (await db.get(UserDefinedAttribute, attribute_id)).validated
        async with factory.begin() as db:
            await db.execute(text("ALTER TABLE dim_customer ADD COLUMN id bigint PRIMARY KEY"))

        await _post_dimension_sync(
            client, override_auth, monkeypatch, factory, ids, payload if use_payload else None,
        )

        async with factory() as db:
            restored = await db.get(ModelColumn, ids.dim_pk)
            assert (restored.drift_removed, restored.data_type, restored.is_nullable, restored.is_primary_key) == (
                False, "bigint", False, True,
            )
            attribute = await db.get(UserDefinedAttribute, attribute_id)
            assert attribute.validated and attribute.validation_error is None
            ref = await db.scalar(select(UserDefinedAttributeColumnRef).where(
                UserDefinedAttributeColumnRef.attribute_id == attribute_id,
            ))
            assert ref.column_id == restored.id
            dimensions = {dim.name: dim for dim in (await db.scalars(select(Dimension))).all()}
            assert not dimensions["Detail"].is_invalid
            assert dimensions["Code"].is_invalid
            rebuilt = await db.get(AggregateDefinition, rebuilt_id)
            assert (rebuilt.status, rebuilt.is_stale, rebuilt.invalid_reason) == ("pending", True, None)
            still_invalid = await db.get(AggregateDefinition, still_invalid_id)
            assert still_invalid.status == "disabled"
            assert "Code" in still_invalid.invalid_reason
            unrelated = await db.get(AggregateDefinition, unrelated_id)
            assert (unrelated.status, unrelated.invalid_reason) == ("disabled", "Unrelated aggregate state.")
        monkeypatch.setattr("src.api.joins.get_tenant_db", lambda _: _tenant_db(factory))
        await update_join(
            ids.project, ids.model, join.id, JoinUpdate(right_column_name="id"), current_user=_user(),
        )
        async with factory() as db:
            [saved] = (await db.scalars(select(Join).where(Join.model_id == ids.model))).all()
            assert (saved.id, saved.right_column_id) == (join.id, ids.dim_pk)
            assert (await db.get(AggregateDefinition, still_invalid_id)).status == "disabled"
            assert (await db.get(AggregateDefinition, rebuilt_id)).is_stale


@pytest.mark.asyncio
async def test_sync_restores_physical_fields_and_alias_keys_without_a_key_catalogue(
    client, override_auth, monkeypatch, source_discovery,
):
    async with _isolated_schema() as factory:
        ids = await _seed(factory)
        source_discovery(factory, ids)
        await _save_dimension_key(factory, ids, "id")
        alias_id, alias_key_id, dimension_id, measure_id = (uuid.uuid4() for _ in range(4))
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            dim = await db.get(ModelTable, ids.dim)
            db.add(ModelTable(
                id=alias_id, model_id=ids.model, source_id=dim.source_id,
                alias_of_table_id=dim.id, table_type=dim.table_type,
                physical_name=dim.physical_name, alias="customer_copy", display_name="Customer copy",
            ))
            (await db.get(ModelColumn, ids.dim_pk)).drift_removed = True
            (await db.get(ModelColumn, ids.dim_code)).is_primary_key = True
            (await db.get(ModelColumn, ids.fact_fk)).drift_removed = True
            db.add_all([
                ModelColumn(id=alias_key_id, model_table_id=alias_id, column_name="id", data_type="bigint",
                            alias_of_column_id=ids.dim_pk, drift_removed=True, is_primary_key=True),
                Dimension(id=dimension_id, model_id=ids.model, name="Customer",
                          source_column_id=ids.dim_pk, is_invalid=True, invalid_reason="Missing source key."),
                Measure(id=measure_id, model_id=ids.model, name="Sales",
                        source_column_id=ids.fact_fk, is_invalid=True, invalid_reason="Missing source key."),
            ])

        from src.api.connections import _connection_introspect_via_router

        async def discovery_without_keys(*args):
            # The physical catalogue is still real. This models a connector
            # that could list columns but could not read the key constraints.
            async with factory() as editor:
                assert await editor.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {
                    "key": model_advisory_lock_key(ids.model),
                })
            return [
                {key: value for key, value in row.items() if key != "is_primary_key"}
                for row in await _connection_introspect_via_router(*args)
            ]

        monkeypatch.setattr("src.api.connections._connection_introspect_via_router", discovery_without_keys)
        await _post_dimension_sync(client, override_auth, monkeypatch, factory, ids, [{
            "column_name": "id", "data_type": "bigint", "is_primary_key": True,
        }], table_id=alias_id)
        await _post_dimension_sync(client, override_auth, monkeypatch, factory, ids, table_id=ids.fact)

        async with factory() as db:
            for column_id in (ids.dim_pk, alias_key_id):
                column = await db.get(ModelColumn, column_id)
                assert not column.drift_removed
                assert not column.is_primary_key
            assert not (await db.get(ModelColumn, ids.dim_code)).is_primary_key
            assert not (await db.get(Dimension, dimension_id)).is_invalid
            assert not (await db.get(Measure, measure_id)).is_invalid
        joined = await _create(
            factory, ids, left_table_id=ids.fact, right_table_id=alias_id,
            left_column_name="customer_id", right_column_name="id",
        )
        async with factory() as db:
            assert (await db.get(Join, joined.id)).right_column_id == alias_key_id


@pytest.mark.asyncio
@pytest.mark.parametrize("keys", ["column_names", "key_pairs"])
@pytest.mark.parametrize("write", ["create", "update", "repointed_source"])
async def test_join_discovery_releases_writers_and_refuses_a_changed_registration(
    monkeypatch, source_discovery, write, keys,
):
    async with _isolated_schema() as factory:
        ids = await _seed(factory)
        source_discovery(factory, ids)
        join_id = None
        if write == "update":
            join_id = (await _create(
                factory, ids, left_table_id=ids.fact, right_table_id=ids.dim,
                left_column_name="customer_id", right_column_name="id",
            )).id

        from src.api.connections import _connection_introspect_via_router

        async def discover_then_edit(path, body, bearer):
            result = await _connection_introspect_via_router(path, body, bearer)
            if body["model_table_id"] == str(ids.dim):
                async with factory.begin() as editor:
                    obtained = await editor.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"),
                                                   {"key": model_advisory_lock_key(ids.model)})
                    assert obtained, "a second writer could not lock the model during source discovery"
                    await acquire_model_definition_lock(editor, ids.model)
                    if write == "create":
                        (await editor.get(ModelTable, ids.dim)).physical_name = "other.customer"
                    elif write == "update":
                        (await editor.get(ModelColumn, ids.dim_pk)).drift_removed = True
                    else:
                        new_connection = ProjectConnection(
                            project_id=ids.project, display_name="repointed", connection_type="postgresql",
                            encrypted_credentials=encrypt_json({"database": "different_database"}), config={},
                        )
                        editor.add(new_connection)
                        await editor.flush()
                        (await editor.get(DataSource, ids.source)).project_connection_id = new_connection.id
            return result

        monkeypatch.setattr("src.api.connections._connection_introspect_via_router", discover_then_edit)
        monkeypatch.setattr("src.api.joins.get_tenant_db", lambda _: _tenant_db(factory))
        predicate = (
            {"key_pairs": [{"left": {"kind": "physical", "id": ids.fact_fk},
                            "right": {"kind": "physical", "id": ids.dim_pk}}]}
            if keys == "key_pairs" else {"left_column_name": "customer_id", "right_column_name": "id"}
        )
        with pytest.raises(HTTPException) as error:
            if write != "update":
                await create_join(
                    ids.project, ids.model, JoinCreate(
                        left_table_id=ids.fact, right_table_id=ids.dim, **predicate,
                    ), current_user=_user(),
                )
            else:
                predicate.pop("left_column_name", None)
                await update_join(
                    ids.project, ids.model, join_id,
                    JoinUpdate(join_type="inner", **predicate), current_user=_user(),
                )
        assert error.value.status_code == 409
        async with factory() as db:
            assert [(row.id, row.join_type) for row in (await db.scalars(select(Join))).all()] == (
                [] if join_id is None else [(join_id, "left")]
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("predicate", [
    "column_names", "one_key_pair", "compound_key_pairs", "calculated_key", "assistant_compound",
])
async def test_every_join_predicate_is_proven_against_the_source(monkeypatch, source_discovery, predicate):
    """Bug-14006: a key registered in the model but dropped from the source is refused
    whichever way the predicate is declared; a valid compound and calculated key saves."""
    from shared.schemas.pydantic_models import AssistantApplyRequest
    from src.api.fact_group_assistant import apply_fact_group_assistant_option

    async with _isolated_schema() as factory:
        ids = await _seed(factory)
        source_discovery(factory, ids)
        dropped_id, dropped_next_id, customer_next_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            # Registered at the last sync; the source no longer has the column.
            db.add(ModelColumn(id=dropped_id, model_table_id=ids.fact, column_name="legacy_id", data_type="bigint"))
            await db.flush()
            for attribute_id, name, column_id, column_name in (
                (dropped_next_id, "legacy_next", dropped_id, "legacy_id"),
                (customer_next_id, "customer_next", ids.fact_fk, "customer_id"),
            ):
                db.add(UserDefinedAttribute(
                    id=attribute_id, model_id=ids.model, table_id=ids.fact, name=name,
                    expression=f"{column_name} + 1", output_data_type="bigint", validated=True,
                    column_refs=[UserDefinedAttributeColumnRef(column_id=column_id)],
                ))

        def pair(left_kind, left_id, right_id=ids.dim_pk):
            return {"left": {"kind": left_kind, "id": left_id}, "right": {"kind": "physical", "id": right_id}}

        stale = {
            "column_names": {"left_column_name": "legacy_id", "right_column_name": "id"},
            "one_key_pair": {"key_pairs": [pair("physical", dropped_id)]},
            "compound_key_pairs": {"key_pairs": [pair("physical", ids.fact_fk), pair("physical", dropped_id, ids.dim_code)]},
            "calculated_key": {"key_pairs": [pair("user_defined", dropped_next_id)]},
            "assistant_compound": {"key_pairs": [pair("physical", ids.fact_fk), pair("physical", dropped_id, ids.dim_code)]},
        }[predicate]
        valid = {"key_pairs": [pair("physical", ids.fact_fk), pair("user_defined", customer_next_id, ids.dim_code)]}

        async def write(keys):
            body = {"left_table_id": ids.fact, "right_table_id": ids.dim, "join_type": "left", **keys}
            if predicate != "assistant_compound":
                return await create_join(ids.project, ids.model, JoinCreate(**body), current_user=_user())
            return await apply_fact_group_assistant_option(ids.project, ids.model, AssistantApplyRequest.model_validate({
                "decision": {"item_key": "k", "item_kind": "role_playing_dimension",
                             "option_code": "alias_dimension_per_role", "option": {"code": "x"}},
                "operations": [{"op": "create_join", "join": body}],
            }), _user())

        monkeypatch.setattr("src.api.joins.get_tenant_db", lambda _: _tenant_db(factory))
        monkeypatch.setattr("src.api.fact_group_assistant.get_tenant_db", lambda _: _tenant_db(factory))
        with pytest.raises(HTTPException) as refused:
            await write(stale)
        assert refused.value.status_code == 422
        assert "legacy_id" in str(refused.value.detail)
        async with factory() as db:
            assert (await db.scalars(select(Join))).all() == []
        await write(valid)
        async with factory() as db:
            [saved] = (await db.scalars(select(Join))).all()
            assert len(saved.key_pairs) == 2


@pytest.mark.asyncio
async def test_sync_rechecks_calculations_and_their_stored_aggregates(
    client, override_auth, monkeypatch, source_discovery, source_authority,
):
    """Verify recovery of calculations and aggregates after source drift (Bug-16848)."""
    from shared import source_executor

    async with _isolated_schema() as factory:
        ids = await _seed(factory)
        source_discovery(factory, ids)
        target_id, units_id, attribute_id, label_id, label_sum_id = (uuid.uuid4() for _ in range(5))
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            db.add_all([
                DataTarget(
                    id=target_id, model_id=ids.model, project_connection_id=ids.connection,
                    target_type="postgresql", display_name="Target",
                ),
                ModelColumn(
                    id=units_id, model_table_id=ids.fact, column_name="units",
                    data_type="bigint", drift_removed=True,
                ),
            ])
            await db.flush()
            for uda_id, name, expression, output in (
                (
                    attribute_id, "available_units",
                    "COALESCE(CAST(units / 2.0 AS NUMERIC(10,0)), CAST(0 AS NUMERIC(10,0)))",
                    "integer",
                ),
                (label_id, "units_label", "CAST(units AS TEXT)", "varchar"),
            ):
                db.add(UserDefinedAttribute(
                    id=uda_id, model_id=ids.model, table_id=ids.fact, name=name,
                    expression=expression, output_data_type=output, validated=False,
                    validation_error="Source column 'units' no longer exists in table 'fact_sales'.",
                    column_refs=[UserDefinedAttributeColumnRef(column_id=units_id)],
                ))
            await db.flush()
            db.add_all([
                Measure(model_id=ids.model, name="sales", source_column_id=ids.fact_fk),
                Measure(model_id=ids.model, name="volume", default_agg="sum", user_defined_attribute_id=attribute_id),
                Measure(id=label_sum_id, model_id=ids.model, name="label_sum", default_agg="sum",
                        user_defined_attribute_id=label_id),
                Measure(model_id=ids.model, name="label_count", default_agg="count",
                        user_defined_attribute_id=label_id),
            ])
            aggregate_ids = {"label_sum": uuid.uuid4()}
            db.add(AggregateDefinition(
                id=aggregate_ids["label_sum"], model_id=ids.model, target_id=target_id,
                physical_table_name="agg_label_sum", status="fresh", grain=[],
                columns=[AggregateColumn(
                    measure_id=label_sum_id, physical_col_name="label_sum", stat_type="sum",
                )],
            ))
            # Built only from the dimension table: a fact-table change does not touch it.
            control_id = uuid.uuid4()
            db.add(AggregateDefinition(
                id=control_id, model_id=ids.model, target_id=target_id,
                physical_table_name="agg_dim_control", status="fresh", grain=[],
                built_from_source_tables=[(await db.get(ModelTable, ids.dim)).physical_name],
                built_from_source_connection_id=ids.connection,
            ))
            for name, expression in {
                "net_sales": 'measure("sales") * 2',
                "sales_and_volume": 'measure("sales") + measure("volume")',
                "nested_sales": 'measure("net_sales") * 2',
            }.items():
                measure_id, aggregate_id = uuid.uuid4(), uuid.uuid4()
                aggregate_ids[name] = aggregate_id
                db.add_all([
                    Measure(
                        id=measure_id, model_id=ids.model, name=name, measure_type="calculated",
                        expression=expression, calc_agg_mode="per_row_then_aggregate",
                        is_invalid=True, invalid_reason="Referenced measure is invalid.",
                    ),
                    AggregateDefinition(
                        id=aggregate_id, model_id=ids.model, target_id=target_id,
                        physical_table_name=f"agg_{name}", status="fresh", grain=[],
                        columns=[AggregateColumn(
                            measure_id=measure_id, physical_col_name=name, stat_type="sum",
                        )],
                    ),
                ])

        async def apply_source_change(ddl, before, after):
            async with factory.begin() as db:
                await acquire_model_definition_lock(db, ids.model)
                await db.execute(text(ddl))
                table = await db.get(ModelTable, ids.fact)
                events = diff_schemas(table, before, after, {"customer_id"})
                assert len(events) == 1
                db.add_all(events)
                await apply_remediation(ids.model, events, db)

        async def sync_and_read(ddl):
            async with factory.begin() as db:
                await db.execute(text(ddl))
            await _post_dimension_sync(client, override_auth, monkeypatch, factory, ids, table_id=ids.fact)
            async with factory() as db:
                measures = {m.name: m for m in (await db.scalars(select(Measure))).all()}
                aggregates = {name: await db.get(AggregateDefinition, agg_id)
                              for name, agg_id in aggregate_ids.items()}
                return measures, aggregates

        await apply_source_change(
            "ALTER TABLE fact_sales ALTER COLUMN customer_id TYPE text",
            {"customer_id": "bigint"}, {"customer_id": "text"},
        )
        # Aggregates that store only a calculation over the retyped measure,
        # directly or through another calculation, stop serving at once; so does
        # every aggregate built from the changed table (table-level withdrawal).
        # One built only from another table keeps serving.
        async with factory() as db:
            stale = {
                name: (await db.get(AggregateDefinition, agg_id)).is_stale
                for name, agg_id in aggregate_ids.items()
            }
            control = await db.get(AggregateDefinition, control_id)
        assert stale == {
            "net_sales": True, "sales_and_volume": True, "nested_sales": True, "label_sum": True,
        }
        assert (control.status, control.is_stale) == ("fresh", False)
        await apply_source_change(
            "ALTER TABLE fact_sales DROP COLUMN customer_id", {"customer_id": "text"}, {},
        )
        measures, aggregates = await sync_and_read("ALTER TABLE fact_sales ADD COLUMN customer_id text")
        assert measures["sales"].is_invalid
        assert "incompatible with aggregation 'sum'" in measures["sales"].invalid_reason
        assert measures["net_sales"].is_invalid
        assert aggregates["net_sales"].status == "disabled"
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            await revalidate_model(ids.model, db)
            assert (await db.scalar(select(Measure).where(Measure.name == "sales"))).is_invalid
            assert (await db.get(AggregateDefinition, aggregate_ids["net_sales"])).status == "disabled"

        await apply_source_change(
            "ALTER TABLE fact_sales DROP COLUMN customer_id", {"customer_id": "text"}, {},
        )
        measures, aggregates = await sync_and_read("ALTER TABLE fact_sales ADD COLUMN customer_id bigint")
        assert not measures["sales"].is_invalid
        assert not measures["net_sales"].is_invalid
        assert (aggregates["net_sales"].status, aggregates["net_sales"].is_stale) == ("pending", True)
        assert "volume" in measures["sales_and_volume"].invalid_reason
        assert aggregates["sales_and_volume"].status == "disabled"
        assert not measures["nested_sales"].is_invalid
        assert (aggregates["nested_sales"].status, aggregates["nested_sales"].is_stale) == (
            "pending", True,
        )

        # A later structural save must also see the still-missing UDA operand.
        await _save_dimension_key(factory, ids, "id")
        async with factory() as db:
            assert (await db.get(AggregateDefinition, aggregate_ids["sales_and_volume"])).status == "disabled"

        measures, aggregates = await sync_and_read("ALTER TABLE fact_sales ADD COLUMN units text")
        async with factory() as db:
            attribute = await db.get(UserDefinedAttribute, attribute_id)
            assert not attribute.validated and "types could not be verified" in attribute.validation_error
            assert (await db.get(UserDefinedAttribute, label_id)).validated
            column = await db.get(ModelColumn, units_id)
            assert not column.drift_removed and column.data_type == "text"
        assert measures["volume"].is_invalid
        assert measures["sales_and_volume"].is_invalid
        assert aggregates["sales_and_volume"].status == "disabled"
        assert "incompatible with aggregation 'sum'" in measures["label_sum"].invalid_reason
        assert measures["label_sum"].is_invalid
        assert not measures["label_count"].is_invalid
        assert aggregates["label_sum"].status == "disabled"

        execute_source = source_executor.execute_source_sql

        async def check_lock_after_source_proof(*args, **kwargs):
            result = await execute_source(*args, **kwargs)
            with pytest.raises(DBAPIError) as refusal:
                async with factory.begin() as editor:
                    await editor.execute(text("SET LOCAL lock_timeout = '50ms'"))
                    await editor.execute(
                        update(ProjectConnection).where(ProjectConnection.id == ids.connection)
                        .values(display_name="changed connection")
                    )
            assert refusal.value.orig.sqlstate == "55P03"
            return result

        monkeypatch.setattr(source_executor, "execute_source_sql", check_lock_after_source_proof)
        measures, aggregates = await sync_and_read("ALTER TABLE fact_sales ALTER COLUMN units TYPE bigint USING units::bigint")
        async with factory() as db:
            attribute = await db.get(UserDefinedAttribute, attribute_id)
            assert attribute.validated and attribute.validation_error is None
            assert (await db.get(ModelColumn, units_id)).data_type == "bigint"
        assert not measures["volume"].is_invalid
        assert not measures["sales_and_volume"].is_invalid
        assert (aggregates["sales_and_volume"].status, aggregates["sales_and_volume"].is_stale) == (
            "pending", True,
        )
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            await revalidate_model(ids.model, db)
            assert (await db.get(Measure, label_sum_id)).is_invalid
            assert (await db.get(AggregateDefinition, aggregate_ids["label_sum"])).status == "disabled"


@pytest.mark.asyncio
async def test_sync_checks_generated_integer_results_and_restores_calendar_keys(
    client, override_auth, monkeypatch, source_discovery, source_authority,
):
    for api in ("table_attributes", "user_defined_attributes"):
        monkeypatch.setattr(f"src.api.{api}.acquire_model_definition_lock", acquire_model_definition_lock)
    async with _isolated_schema() as factory:
        ids = await _seed(factory)
        source_discovery(factory, ids)
        date_id = uuid.uuid4()
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            await db.execute(text("ALTER TABLE fact_sales ADD COLUMN sold_on date"))
            db.add(ModelColumn(
                id=date_id, model_table_id=ids.fact, column_name="sold_on", data_type="date",
            ))
            await db.flush()
            for name, component in (("edited_year", "year"), ("calendar_month", "month")):
                attribute = await _create_generated_uda(
                    db, model_id=ids.model, table_id=ids.fact, name=name,
                    expression=_calendar_component_expression("sold_on", component),
                    output_data_type="integer", referenced_column_ids=[date_id],
                )
                if name == "edited_year":
                    edited_id = attribute.id
                db.add(Measure(
                    model_id=ids.model, name=name, default_agg="sum",
                    user_defined_attribute_id=attribute.id,
                ))
            for name, expression in (
                ("legacy_quarter", "FLOOR(MOD(EXTRACT(MONTH FROM (sold_on)) - 4 + 12, 12) / 3) + 1"),
                ("legacy_fiscal_period", "MOD(EXTRACT(MONTH FROM (sold_on)) - 4 + 12, 12) + 1"),
                ("legacy_iso_weekday", "EXTRACT(ISODOW FROM (sold_on))"),
            ):
                attribute_id = uuid.uuid4()
                db.add(UserDefinedAttribute(
                    id=attribute_id, model_id=ids.model, table_id=ids.fact, name=name, expression=expression,
                    output_data_type="integer", validated=True, is_generated=True,
                    column_refs=[UserDefinedAttributeColumnRef(column_id=date_id)],
                ))
                await db.flush()
                db.add(Measure(
                    model_id=ids.model, name=name, default_agg="sum", user_defined_attribute_id=attribute_id,
                ))

        override_auth.role = "tenant_admin"
        override_auth.roles = ["tenant_admin"]
        monkeypatch.setattr("src.api.user_defined_attributes.get_tenant_db", lambda _: _tenant_db(factory))
        fractional = "EXTRACT(YEAR FROM (sold_on)) + 0.5"
        response = await client.put(
            f"/api/v1/projects/{ids.project}/models/{ids.model}/tables/{ids.fact}/user-defined-attributes/{edited_id}",
            headers={"Authorization": f"Bearer {_user().raw_token}"},
            json={"expression": fractional},
        )
        assert response.status_code == 200, response.text

        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            await db.execute(text("ALTER TABLE fact_sales DROP COLUMN sold_on"))
            table = await db.get(ModelTable, ids.fact)
            column = await db.get(ModelColumn, date_id)
            column.drift_removed = True
            for attribute in await db.scalars(select(UserDefinedAttribute).where(
                UserDefinedAttribute.table_id == ids.fact,
            )):
                attribute.validated = False
                attribute.validation_error = (
                    f"Source column 'sold_on' no longer exists in table '{table.physical_name}'."
                )
            await revalidate_model(ids.model, db)
        async with factory.begin() as db:
            await db.execute(text("ALTER TABLE fact_sales ADD COLUMN sold_on date"))
            await db.execute(text("INSERT INTO fact_sales (sold_on) VALUES (DATE '2025-03-31'), (NULL)"))

        await _post_dimension_sync(client, override_auth, monkeypatch, factory, ids, table_id=ids.fact)

        async with factory() as db:
            attributes = {uda.name: uda for uda in (await db.scalars(select(UserDefinedAttribute))).all()}
            measures = {m.name: m for m in (await db.scalars(select(Measure))).all()}
            edited = attributes["edited_year"]
            assert not edited.validated
            assert "types could not be verified" in edited.validation_error
            assert edited.expression == fractional
            assert measures["edited_year"].is_invalid
            assert edited.validation_error in measures["edited_year"].invalid_reason
            for name, expected in (
                ("calendar_month", 3), ("legacy_quarter", 4),
                ("legacy_fiscal_period", 12), ("legacy_iso_weekday", 1),
            ):
                attribute = attributes[name]
                assert attribute.validated and attribute.validation_error is None
                assert not measures[name].is_invalid
                values = (await db.execute(text(
                    f"SELECT {attribute.expression} FROM fact_sales ORDER BY sold_on NULLS LAST"
                ))).scalars().all()
                assert values == [expected, None]
                assert isinstance(values[0], int)


@pytest.mark.asyncio
async def test_sync_reads_selectable_materialized_view_columns(
    client, override_auth, monkeypatch, source_discovery,
):
    async with _isolated_schema() as factory:
        ids = await _seed(factory)
        source_discovery(factory, ids)
        role = f"source_{ids.dim.hex}"
        password = uuid.uuid4().hex
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            schema = await db.scalar(text("SELECT current_schema()"))
            await db.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'"))
            await db.execute(text(f"GRANT USAGE ON SCHEMA {schema} TO {role}"))
            await db.execute(text(f"GRANT SELECT ON fact_sales TO {role}"))
            await db.execute(text(
                """CREATE MATERIALIZED VIEW customer_keys AS
                   SELECT 123::numeric(12,2) AS customer_key,
                          'name'::text COLLATE "C" AS label, 456::integer AS private_key"""
            ))
            await db.execute(text(f"GRANT SELECT (customer_key, label) ON customer_keys TO {role}"))
            table = await db.get(ModelTable, ids.dim)
            table.physical_name = f"{schema}.customer_keys"
            connection = await db.get(ProjectConnection, ids.connection)
            endpoint = make_url(_DB_URL)
            connection.encrypted_credentials = encrypt_json({
                "host": endpoint.host, "port": endpoint.port or 5432, "database": endpoint.database,
                "user": role, "password": password,
            })
        try:
            await _post_dimension_sync(client, override_auth, monkeypatch, factory, ids)
            async with factory() as db:
                stored = {column.column_name: column for column in (
                    await db.scalars(select(ModelColumn).where(ModelColumn.model_table_id == ids.dim))
                ).all()}
                assert set(stored) == {"id", "code", "customer_key", "label"}
                key = stored["customer_key"]
                assert (key.data_type, key.is_nullable, key.is_primary_key) == ("numeric(12,2)", True, False)
                assert stored["label"].source_collation == "C"
            assert await _save_dimension_key(factory, ids, "customer_key") == key.id
        finally:
            async with factory.begin() as db:
                await db.execute(text(f"DROP OWNED BY {role}"))
                await db.execute(text(f"DROP ROLE {role}"))


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog", [None, "Analytics"])
@pytest.mark.parametrize("case_sensitive", [False, True])
async def test_sync_uses_redshift_session_case_resolution(
    client, override_auth, monkeypatch, source_discovery, catalog, case_sensitive,
):
    from shared import source_introspection as owner
    from shared.connector_qualify import table_node

    async with _isolated_schema() as factory:
        ids = await _seed(factory)
        source_discovery(factory, ids)
        namespace = [part for part in (catalog, "Sales") if part]
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            connection = await db.get(ProjectConnection, ids.connection)
            connection.connection_type = "redshift"
            for table_id, leaf in ((ids.fact, "Transactions"), (ids.dim, "Orders")):
                table = await db.get(ModelTable, table_id)
                table.physical_name = ".".join([*namespace, leaf])

        original_fetch = owner.fetch_introspection_pg
        def resolve(parts):
            return tuple(parts if case_sensitive else (part.lower() for part in parts))

        relations = {
            resolve([*namespace, "Transactions"]): "customer_id",
            resolve([*namespace, "Orders"]): "order_key",
        }

        async def fetch_redshift(args, sql, *params, connector):
            if connector != "redshift":
                return await original_fetch(args, sql, *params, connector=connector)
            if not sql.startswith("SHOW COLUMNS FROM TABLE "):
                return []
            relation = table_node(sql.removeprefix("SHOW COLUMNS FROM TABLE "))
            column = relations.get(resolve([part.name for part in relation.parts]))
            return [{
                "column_name": column, "data_type": "bigint", "is_nullable": "NO",
                "numeric_precision": 64, "numeric_scale": 0,
            }] if column else []

        monkeypatch.setattr(owner, "fetch_introspection_pg", fetch_redshift)
        await _post_dimension_sync(client, override_auth, monkeypatch, factory, ids)
        async with factory() as db:
            key = await db.scalar(select(ModelColumn).where(
                ModelColumn.model_table_id == ids.dim, ModelColumn.column_name == "order_key",
            ))
            assert (key.data_type, key.is_nullable) == ("bigint", False)
        assert await _save_dimension_key(factory, ids, "order_key") == key.id


@pytest.mark.asyncio
async def test_sync_and_save_join_on_catalog_qualified_spark_relation(
    client, override_auth, monkeypatch, source_discovery,
):
    from contextlib import closing
    from pyhive import hive

    host = os.getenv("ACCEPTANCE_SPARK_HOST")
    if not host:
        pytest.skip("no disposable Spark Thrift source configured")
    port = int(os.getenv("ACCEPTANCE_SPARK_PORT", "10000"))
    suffix = uuid.uuid4().hex
    fact_name, dim_name = f"sales_{suffix}", f"orders_{suffix}"
    with closing(hive.connect(host=host, port=port, auth="NOSASL")) as conn, closing(conn.cursor()) as cursor:
        try:
            cursor.execute(f"CREATE TABLE spark_catalog.default.{fact_name} (customer_id BIGINT) USING parquet")
            cursor.execute(
                f"CREATE TABLE spark_catalog.default.{dim_name} "
                "(order_key BIGINT, amount DECIMAL(12,2)) USING parquet PARTITIONED BY (order_key)"
            )
            async with _isolated_schema() as factory:
                ids = await _seed(factory)
                source_discovery(factory, ids)
                async with factory.begin() as db:
                    await acquire_model_definition_lock(db, ids.model)
                    connection = await db.get(ProjectConnection, ids.connection)
                    connection.connection_type = "hadoop_spark"
                    connection.encrypted_credentials = encrypt_json({
                        "host": host, "port": port, "auth_method": "NOSASL", "database": "default",
                    })
                    for table_id, name in ((ids.fact, fact_name), (ids.dim, dim_name)):
                        table = await db.get(ModelTable, table_id)
                        table.physical_name = f"spark_catalog.default.{name}"

                await _post_dimension_sync(client, override_auth, monkeypatch, factory, ids)
                async with factory() as db:
                    stored = {column.column_name: column for column in (
                        await db.scalars(select(ModelColumn).where(ModelColumn.model_table_id == ids.dim))
                    ).all()}
                    assert set(stored) == {"id", "code", "order_key", "amount"}
                    assert stored["amount"].data_type == "decimal(12,2)"
                assert await _save_dimension_key(factory, ids, "order_key") == stored["order_key"].id
        finally:
            cursor.execute(f"DROP TABLE IF EXISTS spark_catalog.default.{dim_name}")
            cursor.execute(f"DROP TABLE IF EXISTS spark_catalog.default.{fact_name}")


@pytest.mark.asyncio
async def test_join_response_keeps_imported_outer_join_types_when_cardinality_changes(monkeypatch):
    async with _isolated_schema() as factory:
        ids = await _seed(factory)
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.model)
            right_join = Join(
                model_id=ids.model, left_table_id=ids.fact, right_table_id=ids.dim,
                left_column_id=ids.fact_fk, right_column_id=ids.dim_pk,
                join_type="right_outer",
            )
            full_join = Join(
                model_id=ids.model, left_table_id=ids.fact, right_table_id=ids.ambiguous_dim,
                left_column_id=ids.fact_fk, right_column_id=ids.ambiguous_pk,
                join_type="full join",
            )
            db.add_all([right_join, full_join])
            await db.commit()

        monkeypatch.setattr("src.api.joins.get_tenant_db", lambda _: _tenant_db(factory))
        rows = await list_joins(ids.project, ids.model, current_user=_user())
        assert {row.id: row.join_type for row in rows} == {
            right_join.id: "right", full_join.id: "full",
        }
        for join in (right_join, full_join):
            changed = await update_join(
                ids.project, ids.model, join.id,
                JoinUpdate(cardinality="many_to_one"), current_user=_user(),
            )
            assert changed.cardinality == "many_to_one"

        async with factory() as db:
            rows = (await db.execute(select(Join))).scalars().all()
            assert {(row.join_type, row.cardinality) for row in rows} == {
                ("right_outer", "many_to_one"), ("full join", "many_to_one"),
            }


@pytest.mark.asyncio
async def test_attribute_repair_requires_source_proof_before_measures_can_use_it(
    client, override_auth, monkeypatch, source_discovery, source_authority,
):
    """Verify authoring and stored repair outcomes (Bug-16453, Bug-15510, Bug-16848, Bug-16983, Bug-16984)."""
    override_auth.role = "tenant_admin"
    override_auth.roles = ["tenant_admin"]
    failure = "The source could not verify the attribute's type"
    whole_number = (
        "COALESCE((CASE WHEN customer_id > 0 THEN CAST(customer_id / 2.0 AS NUMERIC(10,0)) "
        "WHEN customer_id = 0 THEN CAST(NULL AS NUMERIC(10,1)) END), NULL, -1.0)"
    )
    async with _isolated_schema() as factory:
        ids = await _seed(factory)
        source_discovery(factory, ids)
        for api in ("user_defined_attributes", "measures", "tables"):
            monkeypatch.setattr(f"src.api.{api}.get_tenant_db", lambda _: _tenant_db(factory))
            monkeypatch.setattr(f"src.api.{api}.acquire_model_definition_lock", acquire_model_definition_lock)
        base_id, dependent_id, indirect_id, bad_id, repoint_id = (uuid.uuid4() for _ in range(5))
        unchanged_id, classification_id, classification_source_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with factory.begin() as db:
            await db.execute(text("INSERT INTO fact_sales (customer_id) VALUES (7), (9)"))
            for attr_id, name, expression in (
                (base_id, "amount", "CAST(customer_id AS text)"),
                (dependent_id, "doubled", "amount * 2"),
                (indirect_id, "tripled", "doubled + amount"),
                (bad_id, "fraction", "amount / 2.0"),
                (classification_id, "report_amount", "doubled + 1"),
            ):
                db.add(UserDefinedAttribute(
                    id=attr_id, model_id=ids.model, table_id=ids.fact, name=name,
                    expression=expression, output_data_type="integer", validated=False,
                    validation_error=failure,
                    column_refs=[UserDefinedAttributeColumnRef(column_id=ids.fact_fk)],
                ))
            for name, expression, output_type in (
                ("bridge", "CAST(amount AS text)", "varchar"),
                ("adjusted", "customer_id", "integer"),
            ):
                db.add(UserDefinedAttribute(
                    model_id=ids.model, table_id=ids.fact, name=name,
                    expression=expression, output_data_type=output_type, validated=True,
                    column_refs=[UserDefinedAttributeColumnRef(column_id=ids.fact_fk)],
                ))
            db.add(UserDefinedAttribute(
                id=unchanged_id, model_id=ids.model, table_id=ids.fact, name="recoverable",
                expression=whole_number, output_data_type="integer", validated=False,
                validation_error=failure,
                column_refs=[UserDefinedAttributeColumnRef(column_id=ids.fact_fk)],
            ))
            db.add(UserDefinedAttribute(
                id=classification_source_id, model_id=ids.model, table_id=ids.fact,
                name="amount_for_classification", expression="customer_id",
                output_data_type="varchar", validated=False, validation_error=failure,
                column_refs=[UserDefinedAttributeColumnRef(column_id=ids.fact_fk)],
            ))
            await db.flush()
            adjusted_id = await db.scalar(select(UserDefinedAttribute.id).where(
                UserDefinedAttribute.name == "adjusted",
            ))
            for attr_id, name in (
                (base_id, "total"), (indirect_id, "triple_total"), (bad_id, "fraction_total"),
                (unchanged_id, "recoverable_total"),
            ):
                db.add(Measure(
                    model_id=ids.model, name=name, data_type="integer", default_agg="sum",
                    user_defined_attribute_id=attr_id, is_invalid=True, invalid_reason=failure,
                ))
            db.add(Measure(
                id=repoint_id, model_id=ids.model, name="customers", data_type="integer",
                source_column_id=ids.fact_fk, default_agg="sum",
            ))

        model_url = f"/api/v1/projects/{ids.project}/models/{ids.model}"
        attributes_url = f"{model_url}/tables/{ids.fact}/user-defined-attributes"
        edit_url = f"{attributes_url}/{base_id}"
        measures_url = f"{model_url}/measures"
        headers = {"Authorization": f"Bearer {_user().raw_token}"}
        preview = await client.post(
            f"{attributes_url}/validate", headers=headers,
            json={"expression": whole_number, "output_data_type": "integer"},
        )
        assert preview.status_code == 200, preview.text
        assert preview.json()["live_validation"]["success"]
        assert preview.json()["live_validation"]["sample_value"] in {"4", "5"}

        unchanged_url = f"{attributes_url}/{unchanged_id}"
        unchanged = await client.put(
            unchanged_url, headers=headers,
            json={"expression": whole_number, "output_data_type": "integer", "description": "Label"},
        )
        assert unchanged.status_code == 200, unchanged.text
        assert unchanged.json()["validation_error"] == failure

        for conditional in (
            "CASE WHEN customer_id > 0 THEN {value} ELSE 0.5 END",
            "COALESCE({value}, CAST(customer_id AS NUMERIC))",
        ):
            expression = conditional.format(value=whole_number)
            mismatch = await client.post(
                f"{attributes_url}/validate", headers=headers,
                json={"expression": expression, "output_data_type": "integer"},
            )
            assert mismatch.status_code == 200, mismatch.text
            live = mismatch.json()["live_validation"]
            assert live["executed"] and not live["success"]
            assert "does not match 'integer'" in live["error"]

            rejected_repair = await client.put(unchanged_url, headers=headers, json={"expression": expression})
            assert rejected_repair.status_code == 422, rejected_repair.text
            assert rejected_repair.json()["detail"] == live["error"]

            rejected_dependent = await client.post(
                attributes_url, headers=headers,
                json={
                    "name": "unverified_amount", "expression": conditional.format(value="recoverable"),
                    "output_data_type": "integer",
                },
            )
            assert rejected_dependent.status_code == 422, rejected_dependent.text
            assert rejected_dependent.json()["detail"] == live["error"]

        through_recoverable = await client.post(
            attributes_url, headers=headers,
            json={"name": "rounded_amount", "expression": "recoverable", "output_data_type": "integer"},
        )
        assert through_recoverable.status_code == 201, through_recoverable.text
        assert through_recoverable.json()["validated"]
        async with factory() as db:
            recoverable = await db.get(UserDefinedAttribute, unchanged_id)
            assert (recoverable.expression, recoverable.validated, recoverable.validation_error) == (
                whole_number, False, failure,
            )
            assert await db.scalar(select(UserDefinedAttribute).where(
                UserDefinedAttribute.name == "unverified_amount",
            )) is None
            assert (await db.scalar(select(Measure).where(Measure.name == "recoverable_total"))).is_invalid

        async with factory.begin() as db:
            await db.execute(text("ALTER TABLE fact_sales ALTER COLUMN customer_id TYPE text"))
        stale_preview = await client.put(unchanged_url, headers=headers, json={"revalidate": True})
        assert stale_preview.status_code == 422, stale_preview.text
        async with factory.begin() as db:
            assert (await db.get(UserDefinedAttribute, unchanged_id)).validation_error == failure
            await db.execute(text(
                "ALTER TABLE fact_sales ALTER COLUMN customer_id TYPE integer USING customer_id::integer"
            ))
        # The source accepts the formula, but the model still records bigint.
        stale_metadata = await client.put(unchanged_url, headers=headers, json={"revalidate": True})
        assert stale_metadata.status_code == 422, stale_metadata.text
        assert "Sync the table's columns" in stale_metadata.json()["detail"]
        async with factory.begin() as db:
            assert (await db.get(UserDefinedAttribute, unchanged_id)).validation_error == failure
            await db.execute(text("ALTER TABLE fact_sales ALTER COLUMN customer_id TYPE bigint"))

        explicit = await client.put(unchanged_url, headers=headers, json={"revalidate": True})
        assert explicit.status_code == 200, explicit.text
        assert explicit.json()["expression"] == whole_number
        assert explicit.json()["validated"] is True
        assert explicit.json()["validation_error"] is None
        async with factory() as db:
            assert not (await db.scalar(select(Measure).where(Measure.name == "recoverable_total"))).is_invalid

        mismatch = await client.post(
            f"{attributes_url}/validate", headers=headers,
            json={"expression": "CAST(customer_id AS text)", "output_data_type": "integer"},
        )
        assert mismatch.status_code == 200, mismatch.text
        live = mismatch.json()["live_validation"]
        assert live["executed"] and not live["success"]
        assert "does not match 'integer'" in live["error"]
        assert live["sample_value"] is None
        declined = await client.put(edit_url, headers=headers, json={"revalidate": True})
        assert declined.status_code == 422, declined.text
        assert declined.json()["detail"] == live["error"]

        for expression in ("amount", "bridge"):
            rejected_attribute = await client.post(
                attributes_url, headers=headers,
                json={"name": "unsound", "expression": expression, "output_data_type": "integer"},
            )
            assert rejected_attribute.status_code == 422, rejected_attribute.text
            assert rejected_attribute.json()["detail"] == live["error"]
            rejected_edit = await client.put(
                f"{attributes_url}/{adjusted_id}", headers=headers, json={"expression": expression},
            )
            assert rejected_edit.status_code == 422, rejected_edit.text
            assert rejected_edit.json()["detail"] == live["error"]

        metadata = await client.put(edit_url, headers=headers, json={"description": "Edited label"})
        assert metadata.status_code == 200, metadata.text
        assert metadata.json()["description"] == "Edited label"
        assert metadata.json()["validated"] is False
        assert metadata.json()["validation_error"] == failure

        for expression in (
            "CAST(customer_id AS NUMERIC)",
            "CAST(customer_id / 2.0 AS NUMERIC(10,1))",
            "CAST(customer_id AS NUMERIC(10,0)) / 2.0",
        ):
            incompatible = await client.put(edit_url, headers=headers, json={"expression": expression})
            assert incompatible.status_code == 422, incompatible.text
            assert "does not match 'integer'" in incompatible.json()["detail"]

        measure_values = {"user_defined_attribute_id": str(base_id)}
        rejected_create = await client.post(
            measures_url, headers=headers, json={"name": "new_total", **measure_values},
        )
        rejected_patch = await client.patch(
            f"{measures_url}/{repoint_id}", headers=headers, json=measure_values,
        )
        for response in (rejected_create, rejected_patch):
            assert response.status_code == 422, response.text
            assert response.json()["detail"] == f"User-defined attribute 'amount' is invalid: {failure}"
        rejected_classification = await client.post(
            f"{model_url}/sources/{ids.source}/tables/{ids.fact}/apply-classification",
            headers=headers,
            json={"changes": [{
                "attribute_id": str(classification_id),
                "attribute_source": "user_defined_attribute",
                "role": "measure",
                "name": "triple_candidate_total",
            }]},
        )
        assert rejected_classification.status_code == 422, rejected_classification.text
        assert rejected_classification.json()["detail"] == (
            f"User-defined attribute 'report_amount' is invalid: {failure}"
        )
        async with factory() as db:
            saved = await db.get(UserDefinedAttribute, base_id)
            assert (saved.expression, saved.validated, saved.validation_error) == (
                "CAST(customer_id AS text)", False, failure,
            )
            repoint = await db.get(Measure, repoint_id)
            assert repoint.source_column_id == ids.fact_fk
            assert repoint.user_defined_attribute_id is None
            assert await db.scalar(select(Measure).where(Measure.name == "triple_candidate_total")) is None
            assert (await db.scalar(select(Measure).where(Measure.name == "total"))).is_invalid
            assert await db.scalar(select(UserDefinedAttribute).where(UserDefinedAttribute.name == "unsound")) is None
            assert (await db.get(UserDefinedAttribute, adjusted_id)).expression == "customer_id"

        proven_dependent = await client.post(
            attributes_url, headers=headers,
            json={"name": "amount_length", "expression": "LENGTH(amount)", "output_data_type": "integer"},
        )
        assert proven_dependent.status_code == 201, proven_dependent.text
        assert proven_dependent.json()["validated"] is True
        length_values = {"user_defined_attribute_id": proven_dependent.json()["id"]}
        length_total = await client.post(
            measures_url, headers=headers, json={"name": "length_total", **length_values},
        )
        assert length_total.status_code == 201, length_total.text

        repaired = await client.put(edit_url, headers=headers, json={"expression": "customer_id + 1"})
        assert repaired.status_code == 200, repaired.text
        assert repaired.json()["validated"] is True
        assert repaired.json()["validation_error"] is None
        accepted = await client.post(
            measures_url, headers=headers, json={"name": "new_total", **measure_values},
        )
        assert accepted.status_code == 201, accepted.text
        # LENGTH(bigint) does not exist, so the repair withdraws the dependent.
        refused_length = await client.post(
            measures_url, headers=headers, json={"name": "length_total_2", **length_values},
        )
        assert refused_length.status_code == 422, refused_length.text
        assert refused_length.json()["detail"].startswith(
            "User-defined attribute 'amount_length' is invalid: "
        )
        async with factory() as db:
            for attr_id in (base_id, dependent_id, indirect_id, classification_id):
                saved = await db.get(UserDefinedAttribute, attr_id)
                assert saved.validated and saved.validation_error is None
            unresolved = await db.get(UserDefinedAttribute, bad_id)
            assert not unresolved.validated
            withdrawn = await db.get(UserDefinedAttribute, uuid.UUID(length_values["user_defined_attribute_id"]))
            assert not withdrawn.validated
            assert "length" in withdrawn.validation_error
            bridge = await db.scalar(select(UserDefinedAttribute).where(UserDefinedAttribute.name == "bridge"))
            assert bridge.validated and bridge.validation_error is None
            measures = {row.name: row for row in await db.scalars(select(Measure))}
            assert measures["length_total"].is_invalid
            assert "length_total_2" not in measures
            assert not measures["total"].is_invalid
            assert not measures["triple_total"].is_invalid
            assert measures["fraction_total"].is_invalid
            assert measures["new_total"].user_defined_attribute_id == base_id

        classified_dependent = await client.post(
            attributes_url, headers=headers,
            json={
                "name": "classified_amount",
                "expression": "CASE amount_for_classification WHEN 7 THEN 1 ELSE 0 END",
                "output_data_type": "integer",
            },
        )
        assert classified_dependent.status_code == 201, classified_dependent.text
        assert classified_dependent.json()["validated"] is True
        classified_id = classified_dependent.json()["id"]
        classified_values = {"user_defined_attribute_id": classified_id}
        classified_total = await client.post(
            measures_url, headers=headers, json={"name": "classified_total", **classified_values},
        )
        assert classified_total.status_code == 201, classified_total.text

        repaired_text = await client.put(
            f"{attributes_url}/{classification_source_id}", headers=headers,
            json={"expression": "CAST(customer_id AS VARCHAR(20))"},
        )
        assert repaired_text.status_code == 200, repaired_text.text
        assert repaired_text.json()["validated"] is True
        assert repaired_text.json()["validation_error"] is None

        incompatible_preview = await client.post(
            f"{attributes_url}/validate", headers=headers,
            json={
                "expression": "CASE CAST(customer_id AS VARCHAR(20)) WHEN 7 THEN 1 ELSE 0 END",
                "output_data_type": "integer",
            },
        )
        assert incompatible_preview.status_code == 200, incompatible_preview.text
        assert incompatible_preview.json()["live_validation"]["success"] is False

        refused_classified_create = await client.post(
            measures_url, headers=headers, json={"name": "classified_total_2", **classified_values},
        )
        refused_classified_patch = await client.patch(
            f"{measures_url}/{repoint_id}", headers=headers, json=classified_values,
        )
        for response in (refused_classified_create, refused_classified_patch):
            assert response.status_code == 422, response.text
            assert response.json()["detail"].startswith(
                "User-defined attribute 'classified_amount' is invalid: "
            )
        async with factory() as db:
            repaired_source = await db.get(UserDefinedAttribute, classification_source_id)
            assert repaired_source.validated and repaired_source.validation_error is None
            withdrawn_classified = await db.get(UserDefinedAttribute, uuid.UUID(classified_id))
            assert not withdrawn_classified.validated
            assert withdrawn_classified.validation_error
            measures = {row.name: row for row in await db.scalars(select(Measure))}
            assert measures["classified_total"].is_invalid
            assert "classified_total_2" not in measures
            repoint = await db.get(Measure, repoint_id)
            assert repoint.source_column_id == ids.fact_fk
            assert repoint.user_defined_attribute_id is None
