"""Two-project PostgreSQL guards for scoped query-router and security record loading."""
from __future__ import annotations

import os
import types
import uuid
from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.auth.middleware import CurrentUser
from shared.connection_scope import CONNECTION_NOT_IN_PROJECT
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    DataSource,
    Dimension,
    Model,
    ModelColumn,
    ModelTable,
    Persona,
    Project,
    ProjectConnection,
    RowSecurityRule,
)
from shared.security.credential_crypto import encrypt_json
from shared.security.predicate_compiler import (
    Principal,
    RowSecurityCompileError,
    compile_row_security,
)

from src.api import connection_introspect, introspect
from src.security.persona_gate import bind_optional_caption, load_persona

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]


@asynccontextmanager
async def _isolated_session(pool):
    async with pool.schema(_DB_URL) as schema:
        engine = create_async_engine(_DB_URL, future=True)

        @event.listens_for(engine.sync_engine, "connect")
        def _set_search_path(dbapi_connection, _record):  # noqa: ANN001
            cursor = dbapi_connection.cursor()
            cursor.execute(f'SET search_path TO "{schema}"')
            cursor.close()

        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            yield factory
        finally:
            await engine.dispose()


def _admin_user() -> CurrentUser:
    return CurrentUser(
        tenant_id="test",
        user_id="admin@example.com",
        email="admin@example.com",
        role="tenant_admin",
    )


async def _seed(db):
    ids: dict[str, uuid.UUID] = {}
    creds = encrypt_json({"host": "pg-host", "port": 5432, "database": "analytics"})
    for suffix in ("a", "b"):
        pid = uuid.uuid4()
        cid = uuid.uuid4()
        mid = uuid.uuid4()
        sid = uuid.uuid4()
        tbl_id = uuid.uuid4()
        col_id = uuid.uuid4()
        pers_id = uuid.uuid4()

        db.add(Project(id=pid, slug=f"qr-{suffix}-{pid.hex[:6]}", display_name=f"Project {suffix}"))
        await db.flush()
        db.add(ProjectConnection(
            id=cid, project_id=pid, display_name=f"Conn {suffix}",
            connection_type="postgresql", encrypted_credentials=creds, config={},
        ))
        db.add(Model(
            id=mid, project_id=pid, slug=f"qrmod-{suffix}-{mid.hex[:6]}",
            display_name=f"Model {suffix}", seed=f"qrseed-{suffix}",
        ))
        await db.flush()
        await acquire_model_definition_lock(db, mid)
        db.add(DataSource(
            id=sid, model_id=mid, project_connection_id=cid,
            source_type="jdbc", display_name=f"Source {suffix}", config={},
        ))
        await db.flush()
        db.add(ModelTable(
            id=tbl_id, model_id=mid, source_id=sid, table_type="fact",
            physical_name=f"public.fact_{suffix}", alias=f"fact_{suffix}",
            display_name=f"Fact {suffix}",
        ))
        await db.flush()
        db.add(ModelColumn(
            id=col_id, model_table_id=tbl_id, column_name="region",
            data_type="text",
        ))
        await db.flush()
        db.add(Dimension(
            model_id=mid, name="region", source_column_id=col_id,
        ))
        db.add(Persona(
            id=pers_id, model_id=mid, name=f"Persona {suffix}", slug=f"persona-{suffix}",
        ))
        ids.update({
            f"project_{suffix}": pid, f"conn_{suffix}": cid, f"model_{suffix}": mid,
            f"source_{suffix}": sid, f"table_{suffix}": tbl_id, f"col_{suffix}": col_id,
            f"persona_{suffix}": pers_id,
        })

    # Attach a user-mapping rule on model A whose mapping_table_id points at model B.
    db.add(RowSecurityRule(
        id=uuid.uuid4(), model_id=ids["model_a"], name="cross_model_map",
        dimension_path="fact_a.region", rule_type="user_mapping",
        mapping_table_id=ids["table_b"],
        mapping_user_column="user_email", mapping_value_column="region",
        is_enabled=True,
    ))
    await db.commit()
    return types.SimpleNamespace(**ids)


@pytest.mark.asyncio
async def test_query_router_reads_exclude_foreign_rows_before_materialization(
    tenant_schema_pool,
):
    """Connection, source, caption, persona and mapping-table reads filter in SQL."""
    async with _isolated_session(tenant_schema_pool) as factory:
        async with factory() as seed_db:
            f = await _seed(seed_db)

        user = _admin_user()
        unknown = uuid.uuid4()

        async with factory() as db:
            loaded: list[object] = []
            event.listen(db.sync_session, "loaded_as_persistent", lambda _, row: loaded.append(row))

            # Connection introspection: foreign connection id matches unknown id.
            conn_refusals = []
            for bad_conn in (f.conn_b, unknown):
                with pytest.raises(HTTPException) as exc:
                    await connection_introspect._resolve_connection(
                        db, str(bad_conn), str(f.project_a), user
                    )
                conn_refusals.append((exc.value.status_code, exc.value.detail))
            assert conn_refusals[0] == conn_refusals[1] == (404, "Connection not found")
            assert not any(isinstance(r, ProjectConnection) and r.id == f.conn_b for r in loaded)

            # Source introspection: foreign source id matches unknown id.
            src_a = await introspect._resolve_model_connection(
                db, str(f.model_a), str(f.source_b), expected_project_id=f.project_a
            )
            src_u = await introspect._resolve_model_connection(
                db, str(f.model_a), str(unknown), expected_project_id=f.project_a
            )
            assert src_a == src_u == (None, "Specified data source not found for this model.")
            assert not any(isinstance(r, DataSource) and r.id == f.source_b for r in loaded)

            # A stored source that names a foreign connection is refused on both
            # introspection routes, and the foreign row is never loaded.
            await acquire_model_definition_lock(db, f.model_a)
            await db.execute(
                update(DataSource).where(DataSource.id == f.source_a)
                .values(project_connection_id=f.conn_b)
            )
            assert await introspect._resolve_model_connection(
                db, str(f.model_a), str(f.source_a), expected_project_id=f.project_a
            ) == (None, CONNECTION_NOT_IN_PROJECT)
            with pytest.raises(HTTPException) as reg_exc:
                await connection_introspect._registered_model_table(
                    db, types.SimpleNamespace(id=f.model_a, project_id=f.project_a), f.table_a
                )
            assert (reg_exc.value.status_code, reg_exc.value.detail) == (404, CONNECTION_NOT_IN_PROJECT)
            await db.execute(
                update(DataSource).where(DataSource.id == f.source_a)
                .values(project_connection_id=f.conn_a)
            )
            assert not any(isinstance(r, ProjectConnection) and r.id == f.conn_b for r in loaded)

            # Persona lookup: foreign persona matches unknown persona payload.
            with pytest.raises(HTTPException) as p_foreign:
                await load_persona(db, model_id=str(f.model_a), persona_id=str(f.persona_b))
            with pytest.raises(HTTPException) as p_unknown:
                await load_persona(db, model_id=str(f.model_a), persona_id=str(unknown))
            assert p_foreign.value.status_code == p_unknown.value.status_code == 404
            assert p_foreign.value.detail["error_code"] == p_unknown.value.detail["error_code"]
            assert not any(isinstance(r, Persona) and r.id == f.persona_b for r in loaded)

            # Optional caption binding: foreign ModelColumn is never materialized.
            bound_a = types.SimpleNamespace(
                model=types.SimpleNamespace(id=f.model_a),
                deployed_shape=None,
                persona_display_surface={str(f.col_a), str(f.col_b)},
            )
            dim_foreign = types.SimpleNamespace(source_column_id=f.col_b)
            assert await bind_optional_caption(bound_a, dim_foreign, db, persona=None) is None
            assert not any(isinstance(r, ModelColumn) and r.id == f.col_b for r in loaded)

            # Row-security user-mapping compilation rejects foreign ModelTable before materialization.
            with pytest.raises(RowSecurityCompileError, match="not found"):
                await compile_row_security(
                    f.model_a,
                    Principal(user_identity="alice@example.com", roles=frozenset()),
                    db,
                )
            assert not any(isinstance(r, ModelTable) and r.id == f.table_b for r in loaded)

            # Warm-session isolation + positive controls.
            conn_b = await connection_introspect._resolve_connection(
                db, str(f.conn_b), str(f.project_b), user
            )
            assert conn_b.id == f.conn_b
            with pytest.raises(HTTPException) as warm_exc:
                await connection_introspect._resolve_connection(
                    db, str(f.conn_b), str(f.project_a), user
                )
            assert warm_exc.value.status_code == 404

            conn_a, err = await introspect._resolve_model_connection(
                db, str(f.model_a), str(f.source_a), expected_project_id=f.project_a
            )
            assert err is None and conn_a is not None and conn_a.id == f.conn_a
            dim_own = types.SimpleNamespace(source_column_id=f.col_a)
            assert await bind_optional_caption(bound_a, dim_own, db, persona=None) is dim_own
