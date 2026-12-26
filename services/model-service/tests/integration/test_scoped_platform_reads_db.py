"""Two-project PostgreSQL guards for scoped platform and security record loading."""
from __future__ import annotations

import json
import os
import types
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.aggregate_connection import resolve_source_connection as resolve_model_source
from shared.auth.middleware import CurrentUser
from shared.auth.project_access import load_authorized_model, load_scoped_record
from shared.connection_scope import CONNECTION_NOT_IN_PROJECT, CrossProjectConnectionError
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    AggregateDefinition,
    CalendarTable,
    DataSource,
    DataTarget,
    Dimension,
    HierarchyDefinition,
    HierarchyLevel,
    Join,
    LLMProviderConfig,
    Measure,
    Model,
    ModelColumn,
    ModelTable,
    ModelVersion,
    Persona,
    PocketDefinition,
    Project,
    ProjectConnection,
    RowSecurityRule,
    SavedPivotView,
    SourceColumnStatistics,
    SourceStatistics,
    UserAccessBinding,
    UserDefinedAttribute,
)
from shared.schemas.pydantic_models import HierarchyBatchDateRequest
from shared.security.credential_crypto import encrypt_json

from src.api import (
    access as access_api,
    aggregates as aggregates_api,
    connections as connections_api,
    glossary as glossary_api,
    hierarchies as hierarchies_api,
    llm_config as llm_config_api,
    personas as personas_api,
    pivot_views as pivot_views_api,
    pockets as pockets_api,
    refresh as refresh_api,
    row_security as row_security_api,
    sources as sources_api,
    table_preview as table_preview_api,
    targets as targets_api,
)
from src.api._scope import ensure_model_in_project, resolve_source_connection
from src.auth import rbac
from src.auth.model_access import ensure_model_access

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]


@asynccontextmanager
async def _isolated_session(pool):
    async with pool.schema(_DB_URL) as schema:
        engine = create_async_engine(
            _DB_URL,
            future=True,
            connect_args={"server_settings": {"search_path": schema}},
        )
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


async def _seed_two_projects(db):
    ids: dict[str, uuid.UUID] = {}
    creds = encrypt_json({"host": "pg-host", "port": 5432, "database": "analytics"})
    for suffix in ("a", "b"):
        pid = uuid.uuid4()
        cid = uuid.uuid4()
        mid = uuid.uuid4()
        vid = uuid.uuid4()
        sid = uuid.uuid4()
        tid = uuid.uuid4()
        tbl_id = uuid.uuid4()
        col_id = uuid.uuid4()
        meas_id = uuid.uuid4()
        dim_id = uuid.uuid4()
        hier_id = uuid.uuid4()
        agg_id = uuid.uuid4()
        pkt_id = uuid.uuid4()
        pers_id = uuid.uuid4()
        rls_id = uuid.uuid4()
        llm_id = uuid.uuid4()
        bind_id = uuid.uuid4()

        db.add(Project(id=pid, slug=f"proj-{suffix}-{pid.hex[:6]}", display_name=f"Project {suffix}"))
        await db.flush()
        db.add(ProjectConnection(
            id=cid, project_id=pid, display_name=f"Conn {suffix}",
            connection_type="postgresql", encrypted_credentials=creds, config={},
        ))
        db.add(Model(
            id=mid, project_id=pid, slug=f"mod-{suffix}-{mid.hex[:6]}",
            display_name=f"Model {suffix}", seed=f"seed-{suffix}",
        ))
        await db.flush()
        await acquire_model_definition_lock(db, mid)
        db.add(ModelVersion(
            id=vid, model_id=mid, version_number=1, created_by="seed",
            snapshot_json={
                "measures": [{"id": str(meas_id), "name": f"rev_{suffix}"}],
                "dimensions": [{"id": str(dim_id), "name": f"dim_{suffix}"}],
                "model_parameters": [{"name": f"@param_{suffix}", "param_type": "string"}],
            },
        ))
        db.add(DataSource(
            id=sid, model_id=mid, project_connection_id=cid,
            source_type="jdbc", display_name=f"Source {suffix}", config={},
        ))
        db.add(DataTarget(
            id=tid, model_id=mid, project_connection_id=cid,
            target_type="postgresql", display_name=f"Target {suffix}", config={},
        ))
        await db.flush()
        db.add(ModelTable(
            id=tbl_id, model_id=mid, source_id=sid, table_type="fact",
            physical_name=f"public.fact_{suffix}", alias=f"fact_{suffix}",
            display_name=f"Fact {suffix}",
        ))
        await db.flush()
        db.add(ModelColumn(
            id=col_id, model_table_id=tbl_id, column_name=f"amount_{suffix}",
            data_type="numeric",
        ))
        db.add(Measure(
            id=meas_id, model_id=mid, name=f"secret_measure_{suffix}",
            measure_type="standard", data_type="numeric", default_agg="sum",
        ))
        db.add(Dimension(
            id=dim_id, model_id=mid, name=f"secret_dim_{suffix}",
        ))
        db.add(HierarchyDefinition(
            id=hier_id, model_id=mid, name=f"secret_hier_{suffix}", type="explicit",
        ))
        db.add(AggregateDefinition(
            id=agg_id, model_id=mid, target_id=tid,
            physical_table_name=f"agg_{suffix}", status="active",
        ))
        db.add(PocketDefinition(
            id=pkt_id, model_id=mid, target_id=tid,
            physical_table_name=f"pkt_{suffix}",
            defining_sql=f"SELECT * FROM mod_{suffix}",
            query_fingerprint=f"fp-{suffix}",
            predicate_set_hash=f"ph-{suffix}",
        ))
        db.add(Persona(
            id=pers_id, model_id=mid, name=f"Persona {suffix}",
            slug=f"persona-{suffix}", included_measure_ids=[str(meas_id)],
            included_dimension_ids=[str(dim_id)],
            included_hierarchy_ids=[str(hier_id)],
        ))
        db.add(RowSecurityRule(
            id=rls_id, model_id=mid, name=f"Rule {suffix}",
            dimension_path=f"fact_{suffix}.region", rule_type="role_predicate",
            predicate_expression="dimension_equals('fact.region', 'US')",
            applies_to_roles=["*"],
        ))
        db.add(LLMProviderConfig(
            id=llm_id, project_id=pid, provider="openai",
            display_name=f"LLM {suffix}", model_name="gpt-4o-mini",
        ))
        db.add(UserAccessBinding(
            id=bind_id, project_id=pid, user_identity=f"viewer-{suffix}@example.com",
            role="viewer",
        ))
        ids.update({
            f"project_{suffix}": pid, f"conn_{suffix}": cid, f"model_{suffix}": mid,
            f"version_{suffix}": vid, f"source_{suffix}": sid, f"target_{suffix}": tid,
            f"table_{suffix}": tbl_id, f"measure_{suffix}": meas_id,
            f"dim_{suffix}": dim_id, f"hier_{suffix}": hier_id,
            f"agg_{suffix}": agg_id, f"pocket_{suffix}": pkt_id,
            f"persona_{suffix}": pers_id, f"rls_{suffix}": rls_id,
            f"llm_{suffix}": llm_id, f"binding_{suffix}": bind_id,
        })
    ids["legacy_target"] = uuid.uuid4()
    db.add(DataTarget(
        id=ids["legacy_target"], model_id=ids["model_a"], project_connection_id=ids["conn_b"],
        target_type="postgresql", display_name="Imported target", config={},
    ))
    await db.commit()
    return types.SimpleNamespace(**ids)


@pytest.mark.asyncio
async def test_platform_routes_exclude_foreign_rows_before_materialization(
    tenant_schema_pool, monkeypatch
):
    """Cross-project and cross-model reads never load foreign rows into the session."""
    async with _isolated_session(tenant_schema_pool) as factory:
        async with factory() as seed_db:
            f = await _seed_two_projects(seed_db)

        user = _admin_user()
        unknown = uuid.uuid4()

        async with factory() as db:
            db.info["tenant_id"] = "test"
            loaded: list[object] = []
            event.listen(db.sync_session, "loaded_as_persistent", lambda _, row: loaded.append(row))

            async def _tenant_db(_tenant_id):
                yield db

            for mod in (
                access_api, aggregates_api, connections_api,
                personas_api, pockets_api, sources_api, table_preview_api, targets_api,
            ):
                monkeypatch.setattr(mod, "get_tenant_db", _tenant_db)

            imported = await load_scoped_record(db, DataTarget, f.legacy_target, model_id=f.model_a)
            assert imported is not None
            refusal = await pockets_api._pocket_combo_error(
                db, f.model_a, imported, project_id=f.project_a
            )
            assert refusal
            assert not any(isinstance(r, ProjectConnection) and r.id == f.conn_b for r in loaded)

            # Access & model scope owners: foreign model/binding indistinguishable from missing.
            for bad_model in (f.model_b, unknown):
                with pytest.raises(HTTPException) as e1:
                    await ensure_model_in_project(db, project_id=f.project_a, model_id=bad_model)
                with pytest.raises(HTTPException) as e2:
                    await ensure_model_access(f.project_a, bad_model, user, db)
                with pytest.raises(HTTPException) as e3:
                    await load_authorized_model(
                        db, user, model_id=bad_model, project_id=f.project_a
                    )
                assert (e1.value.status_code, e2.value.status_code, e3.value.status_code) == (404, 404, 404)

            assert not any(isinstance(r, Model) and r.id == f.model_b for r in loaded)

            refusal_pairs = []
            for bad_binding in (f.binding_b, unknown):
                with pytest.raises(HTTPException) as exc:
                    await access_api.revoke_access(f.project_a, bad_binding, user)
                refusal_pairs.append((exc.value.status_code, exc.value.detail))
            assert refusal_pairs[0] == refusal_pairs[1] == (404, "Binding not found")
            assert not any(isinstance(r, UserAccessBinding) and r.id == f.binding_b for r in loaded)

            # Connections, sources, targets, table preview.
            conn_refusals = []
            for bad_conn in (f.conn_b, unknown):
                with pytest.raises(HTTPException) as exc:
                    await connections_api.get_connection(f.project_a, bad_conn, user)
                conn_refusals.append((exc.value.status_code, exc.value.detail))
            assert conn_refusals[0] == conn_refusals[1] == (404, "Connection not found")

            src_conn_refusals = []
            tgt_conn_refusals = []
            for bad_conn in (f.conn_b, unknown):
                with pytest.raises(HTTPException) as se:
                    await sources_api._validate_source_connection(db, f.project_a, bad_conn)
                src_conn_refusals.append((se.value.status_code, se.value.detail))
                with pytest.raises(HTTPException) as te:
                    await targets_api._validate_target_connection(db, f.project_a, f.model_a, bad_conn)
                tgt_conn_refusals.append((te.value.status_code, te.value.detail))
            assert src_conn_refusals[0] == src_conn_refusals[1]
            assert tgt_conn_refusals[0] == tgt_conn_refusals[1]
            assert not any(isinstance(r, ProjectConnection) and r.id == f.conn_b for r in loaded)

            # A stored source that names a foreign connection reads like one
            # that names no connection at all, and builds nothing from it.
            source_refusals = []
            for bad_conn in (f.conn_b, unknown):
                stored = types.SimpleNamespace(model_id=f.model_a, project_connection_id=bad_conn)
                with pytest.raises(HTTPException) as exc:
                    await resolve_source_connection(db, stored, expected_project_id=f.project_a)
                source_refusals.append((exc.value.status_code, exc.value.detail))
            assert source_refusals == [(404, CONNECTION_NOT_IN_PROJECT)] * 2
            own_source = types.SimpleNamespace(model_id=f.model_a, project_connection_id=f.conn_a)
            assert (await resolve_source_connection(
                db, own_source, expected_project_id=f.project_a
            )).id == f.conn_a
            assert (await resolve_model_source(f.model_a, db)).id == f.conn_a
            await acquire_model_definition_lock(db, f.model_a)
            await db.execute(
                update(DataSource).where(DataSource.id == f.source_a)
                .values(project_connection_id=f.conn_b)
            )
            with pytest.raises(CrossProjectConnectionError):
                await resolve_model_source(f.model_a, db)
            await db.execute(
                update(DataSource).where(DataSource.id == f.source_a)
                .values(project_connection_id=f.conn_a)
            )
            assert not any(isinstance(r, ProjectConnection) and r.id == f.conn_b for r in loaded)

            for bad_src in (f.source_b, unknown):
                with pytest.raises(HTTPException) as exc:
                    await sources_api.get_source(f.project_a, f.model_a, bad_src, user)
                assert (exc.value.status_code, exc.value.detail) == (404, "DataSource not found")
            assert not any(isinstance(r, DataSource) and r.id == f.source_b for r in loaded)

            for bad_tgt in (f.target_b, unknown):
                with pytest.raises(HTTPException) as exc:
                    await targets_api.get_target(f.project_a, f.model_a, bad_tgt, user)
                assert (exc.value.status_code, exc.value.detail) == (404, "DataTarget not found")
            assert not any(isinstance(r, DataTarget) and r.id == f.target_b for r in loaded)

            router = AsyncMock(side_effect=[([{"id": 3}, {"id": 4}], ["id"]), ([{"cnt": 4}], ["cnt"])])
            monkeypatch.setattr(table_preview_api, "_introspect_via_router", router)
            monkeypatch.setattr(table_preview_api, "_extract_bearer", lambda request: "token")

            async def preview(table_id):
                return await table_preview_api.preview_table(
                    None, f.project_a, f.model_a, table_id, page=2, page_size=1,
                    count=True, current_user=user,
                )

            for bad_tbl in (f.table_b, unknown):
                ctx = await table_preview_api._resolve_table_context(
                    db, bad_tbl, expected_project_id=f.project_a
                )
                assert ctx == (None, None, None, "Table not found.")
                with pytest.raises(HTTPException) as exc:
                    await preview(bad_tbl)
                assert exc.value.status_code == 404
            assert not any(isinstance(r, ModelTable) and r.id == f.table_b for r in loaded)

            # Keep the malformed source reference out of the single-source pocket checks.
            async with db.begin_nested() as preview_data:
                await acquire_model_definition_lock(db, f.model_a)
                imported_table = uuid.uuid4()
                db.add(ModelTable(
                    id=imported_table, model_id=f.model_a, source_id=f.source_b,
                    table_type="fact", physical_name="public.imported",
                    alias="imported", display_name="Imported",
                ))
                await db.flush()
                with pytest.raises(HTTPException) as exc:
                    await preview(imported_table)
                assert exc.value.status_code == 422
                assert not any(isinstance(r, DataSource) and r.id == f.source_b for r in loaded)
                await preview_data.rollback()
            router.assert_not_called()

            table_reads = 0

            @event.listens_for(db.sync_session, "do_orm_execute")
            def observe_preview(state):
                nonlocal table_reads
                if state.is_select and state.bind_mapper is ModelTable.__mapper__:
                    table_reads += 1

            result = await preview(f.table_a)
            event.remove(db.sync_session, "do_orm_execute", observe_preview)
            assert table_reads == 1
            assert result.columns == ["id"] and result.rows == [{"id": 3}]
            assert (result.page, result.page_size, result.has_more, result.total_rows) == (2, 1, True, 4)
            assert [call.kwargs["source_id"] for call in router.await_args_list] == [str(f.source_a)] * 2

            # Aggregates, refresh, pockets.
            for bad_agg in (f.agg_b, unknown):
                with pytest.raises(HTTPException) as exc:
                    await refresh_api._get_scoped_aggregate(db, f.project_a, f.model_a, bad_agg)
                assert (exc.value.status_code, exc.value.detail) == (404, "Aggregate not found")
            assert not any(isinstance(r, AggregateDefinition) and r.id == f.agg_b for r in loaded)

            for bad_pkt in (f.pocket_b, unknown):
                with pytest.raises(HTTPException) as exc:
                    await pockets_api.list_pocket_runs(f.project_a, f.model_a, bad_pkt, user)
                assert (exc.value.status_code, exc.value.detail) == (404, "Pocket not found")
            assert not any(isinstance(r, PocketDefinition) and r.id == f.pocket_b for r in loaded)

            # Row security, personas, LLM config, pivot views.
            for bad_rls in (f.rls_b, unknown):
                with pytest.raises(HTTPException) as exc:
                    await row_security_api._get_scoped_rule(db, f.project_a, f.model_a, bad_rls)
                assert (exc.value.status_code, exc.value.detail) == (404, "Row-security rule not found")
            assert not any(isinstance(r, RowSecurityRule) and r.id == f.rls_b for r in loaded)

            for bad_tbl in (f.table_b, unknown):
                with pytest.raises(HTTPException) as exc:
                    await row_security_api._validate_mapping_table_in_model(db, f.model_a, bad_tbl)
                assert exc.value.status_code == 400
            assert not any(isinstance(r, ModelTable) and r.id == f.table_b for r in loaded)

            for bad_llm in (f.llm_b, unknown):
                with pytest.raises(HTTPException) as exc:
                    await llm_config_api._project_config(db, f.project_a, bad_llm)
                assert (exc.value.status_code, exc.value.detail) == (404, "LLM config not found")
            assert not any(isinstance(r, LLMProviderConfig) and r.id == f.llm_b for r in loaded)

            persona_a = await load_scoped_record(db, Persona, f.persona_a, model_id=f.model_a)
            assert persona_a is not None
            allowed, reason = await personas_api._resolve_object(
                db, persona_a, "measure", f.measure_b
            )
            assert allowed is False
            assert "secret_measure_b" not in (reason or "")
            assert not any(isinstance(r, Measure) and r.id == f.measure_b for r in loaded)

            model_a = await ensure_model_in_project(db, project_id=f.project_a, model_id=f.model_a)
            with pytest.raises(HTTPException) as p_exc:
                await pivot_views_api._validate_pivot_refs(
                    db, model_a, str(f.measure_b), [], []
                )
            assert p_exc.value.status_code == 422
            assert not any(isinstance(r, Measure) and r.id == f.measure_b for r in loaded)

            # Warm-session isolation: loading project B's rows under project B must not
            # satisfy a subsequent scoped read under project A.
            assert (await connections_api.get_connection(f.project_b, f.conn_b, user)).id == f.conn_b
            assert await pockets_api._pocket_combo_error(
                db, f.model_a, imported, project_id=f.project_a
            ) == refusal
            with pytest.raises(HTTPException) as warm_exc:
                await connections_api.get_connection(f.project_a, f.conn_b, user)
            assert warm_exc.value.status_code == 404

            # Positive controls for project A succeed.
            owned = await load_scoped_record(db, DataTarget, f.target_a, model_id=f.model_a)
            assert owned is not None
            assert await pockets_api._pocket_combo_error(
                db, f.model_a, owned, project_id=f.project_a
            ) is None
            assert (await connections_api.get_connection(f.project_a, f.conn_a, user)).id == f.conn_a
            assert (await sources_api.get_source(f.project_a, f.model_a, f.source_a, user)).id == f.source_a
            assert (await targets_api.get_target(f.project_a, f.model_a, f.target_a, user)).id == f.target_a
            assert (await llm_config_api._project_config(db, f.project_a, f.llm_a)).id == f.llm_a

            # Bug-13981 / Bug-19084: create_target verifies model ownership before
            # locking and reuses a single fresh Model SELECT under the lock for
            # connection validation and default-target assignment.
            from shared.schemas.pydantic_models import DataTargetCreate

            lock_events: list[str] = []
            post_lock_model_selects = 0
            locked = False
            real_lock = targets_api.acquire_model_definition_lock

            async def _tracked_lock(session, model_id):
                nonlocal locked
                lock_events.append("lock")
                locked = True
                return await real_lock(session, model_id)

            monkeypatch.setattr(targets_api, "acquire_model_definition_lock", _tracked_lock)

            # Unauthorized model is refused 404 before locking or connection validation.
            with pytest.raises(HTTPException) as unauth_exc:
                await targets_api.create_target(
                    f.project_a, f.model_b,
                    DataTargetCreate(
                        project_connection_id=f.conn_b,
                        target_type="postgresql",
                        display_name="Unauthorized",
                        config={},
                    ),
                    user,
                )
            assert unauth_exc.value.status_code == 404
            assert lock_events == []

            # Foreign and unknown connections return the same 422.
            create_conn_refusals = []
            for bad_conn in (f.conn_b, unknown):
                with pytest.raises(HTTPException) as c_exc:
                    await targets_api.create_target(
                        f.project_a, f.model_a,
                        DataTargetCreate(
                            project_connection_id=bad_conn,
                            target_type="postgresql",
                            display_name="Bad conn",
                            config={},
                        ),
                        user,
                    )
                create_conn_refusals.append((c_exc.value.status_code, c_exc.value.detail))
            assert create_conn_refusals[0] == create_conn_refusals[1]
            assert create_conn_refusals[0][0] == 422
            await db.rollback()

            @event.listens_for(db.sync_session, "do_orm_execute")
            def observe_target_create_models(state):
                nonlocal post_lock_model_selects
                if locked and state.is_select and state.bind_mapper is Model.__mapper__:
                    post_lock_model_selects += 1

            try:
                locked = False
                post_lock_model_selects = 0
                first_created = await targets_api.create_target(
                    f.project_a, f.model_a,
                    DataTargetCreate(
                        project_connection_id=f.conn_a,
                        target_type="postgresql",
                        display_name="Default target",
                        config={},
                    ),
                    user,
                )
                assert post_lock_model_selects == 1

                async with factory() as verify_db:
                    m_after_first = await verify_db.get(Model, f.model_a)
                    assert m_after_first is not None
                    assert m_after_first.target_id == first_created.id

                locked = False
                post_lock_model_selects = 0
                second_created = await targets_api.create_target(
                    f.project_a, f.model_a,
                    DataTargetCreate(
                        project_connection_id=f.conn_a,
                        target_type="postgresql",
                        display_name="Secondary target",
                        config={},
                    ),
                    user,
                )
                assert post_lock_model_selects == 1
                assert second_created.id != first_created.id

                async with factory() as verify_db:
                    m_after_second = await verify_db.get(Model, f.model_a)
                    assert m_after_second is not None
                    assert m_after_second.target_id == first_created.id

                # Freshness under lock: clearing target_id in a separate session while
                # ``db`` holds a warm cached Model must still populate_existing under the lock.
                async with factory() as other_db:
                    m_other = await other_db.get(Model, f.model_a)
                    assert m_other is not None
                    m_other.target_id = None
                    await other_db.commit()

                locked = False
                post_lock_model_selects = 0
                third_created = await targets_api.create_target(
                    f.project_a, f.model_a,
                    DataTargetCreate(
                        project_connection_id=f.conn_a,
                        target_type="postgresql",
                        display_name="Refreshed default target",
                        config={},
                    ),
                    user,
                )
                assert post_lock_model_selects == 1

                async with factory() as verify_db:
                    m_after_third = await verify_db.get(Model, f.model_a)
                    assert m_after_third is not None
                    assert m_after_third.target_id == third_created.id
            finally:
                event.remove(db.sync_session, "do_orm_execute", observe_target_create_models)


@pytest.mark.asyncio
async def test_private_pivot_mutations_filter_by_creator_before_materialization(
    client, override_auth, tenant_schema_pool, monkeypatch,
):
    """Bug-13986 / Bug-19092. Private pivots never enter another user's session."""
    async with _isolated_session(tenant_schema_pool) as factory:
        async with factory() as db:
            f = await _seed_two_projects(db)
            binding = UserAccessBinding(
                user_identity=override_auth.user_id, project_id=f.project_a, role="viewer",
            )
            bob = "bob@example.com"
            config = json.dumps({"emptyCellMode": "dash"})
            own, private, shared = [
                SavedPivotView(
                    model_id=f.model_a, created_by=creator, name=name, is_shared=is_shared,
                    measure_id=str(f.measure_a), row_dim_ids=json.dumps([str(f.dim_a)]),
                    config_json=config,
                )
                for creator, name, is_shared in (
                    (override_auth.email, "Mine", False),
                    (bob, "Private", False),
                    (bob, "Shared", True),
                )
            ]
            db.add_all([
                binding, UserAccessBinding(user_identity=bob, project_id=f.project_a, role="viewer"),
                own, private, shared,
            ])
            await db.commit()

        loaded = []

        async def tenant_db(_tenant_id):
            async with factory() as db:
                @event.listens_for(db.sync_session, "loaded_as_persistent")
                def observe(_, row):
                    if isinstance(row, SavedPivotView):
                        loaded.append(row.id)

                yield db

        for module in (rbac, pivot_views_api):
            monkeypatch.setattr(module, "get_tenant_db", tenant_db)

        base = f"/api/v1/projects/{f.project_a}/models/{f.model_a}/pivot-views"
        for role in ("viewer", "modeler"):
            if role == "modeler":
                async with factory() as db:
                    (await db.get(UserAccessBinding, binding.id)).role = role
                    await db.commit()
            for view_id in (private.id, uuid.uuid4()):
                url = f"{base}/{view_id}"
                for response in (await client.patch(url, json={"name": "Changed"}), await client.delete(url)):
                    assert response.status_code == 404
                    assert response.json()["detail"] == "Pivot view not found"
            assert loaded == []

        response = await client.patch(f"{base}/{own.id}", json={"name": "Renamed"})
        assert response.status_code == 200 and response.json()["name"] == "Renamed"
        assert (await client.delete(f"{base}/{own.id}")).status_code == 204
        # Even a modeler needs a deployed recipient surface to edit a shared view.
        assert (await client.delete(f"{base}/{shared.id}")).status_code == 404
        assert shared.id in loaded
        async with factory() as db:
            unchanged = await db.get(SavedPivotView, private.id)
            assert (unchanged.name, unchanged.config_json, unchanged.is_shared) == ("Private", config, False)
            assert await db.get(SavedPivotView, own.id) is None


def _route_to(monkeypatch, factory, *modules):
    async def tenant_db(_tenant_id):
        async with factory() as db:
            db.info["tenant_id"] = "test"
            yield db

    for module in modules:
        monkeypatch.setattr(module, "get_tenant_db", tenant_db)


@pytest.mark.asyncio
async def test_deletes_refuse_foreign_users_without_naming_them(tenant_schema_pool, monkeypatch):
    """Bug-19085, Bug-19086, Bug-19079: another project's rows block a delete and stay unnamed."""
    user = _admin_user()
    async with _isolated_session(tenant_schema_pool) as factory:
        async with factory() as db:
            f = await _seed_two_projects(db)
            await acquire_model_definition_lock(db, f.model_a)
            borrowed_table = ModelTable(
                model_id=f.model_a, source_id=f.source_b, table_type="fact",
                physical_name="public.borrowed", alias="borrowed", display_name="Borrowed",
            )
            db.add_all([
                borrowed_table,
                AggregateDefinition(
                    model_id=f.model_a, target_id=f.target_b, physical_table_name="agg_foreign", status="active",
                ),
                PocketDefinition(
                    model_id=f.model_a, target_id=f.target_b, physical_table_name="pkt_foreign",
                    defining_sql="SELECT 1", query_fingerprint="fp-foreign", predicate_set_hash="ph-foreign",
                ),
            ])
            await db.commit()
        _route_to(monkeypatch, factory, sources_api, targets_api, connections_api)

        async def refused(call):
            with pytest.raises(HTTPException) as exc:
                await call
            assert exc.value.status_code == 409
            return str(exc.value.detail)

        detail = await refused(sources_api.delete_source(f.project_b, f.model_b, f.source_b, user))
        assert "outside this model" in detail and "borrowed" not in detail.lower()

        detail = await refused(targets_api.delete_target(f.project_b, f.model_b, f.target_b, user))
        assert "agg_b" in detail and "pkt_b" in detail and "outside this model" in detail
        assert "agg_foreign" not in detail and "pkt_foreign" not in detail

        # Model A's imported target uses project B's connection.
        detail = await refused(connections_api.delete_connection(f.project_b, f.conn_b, True, user))
        assert "Model b" in detail and "Model a" not in detail

        async with factory() as db:
            await acquire_model_definition_lock(db, f.model_a)
            for row in (
                await db.get(ModelTable, borrowed_table.id),
                *(await db.scalars(select(AggregateDefinition).where(AggregateDefinition.target_id == f.target_b))),
                *(await db.scalars(select(PocketDefinition).where(PocketDefinition.target_id == f.target_b))),
            ):
                await db.delete(row)
            await db.commit()
        await targets_api.delete_target(f.project_b, f.model_b, f.target_b, user)
        await sources_api.delete_source(f.project_b, f.model_b, f.source_b, user)
        # Only the other project uses the connection now: refused, nothing named.
        detail = await refused(connections_api.delete_connection(f.project_b, f.conn_b, True, user))
        assert "Model a" not in detail
        async with factory() as db:
            assert await db.get(DataSource, f.source_b) is None
            assert await db.get(DataTarget, f.target_b) is None
            await db.delete(await db.get(DataTarget, f.legacy_target))
            await db.commit()
        await connections_api.delete_connection(f.project_b, f.conn_b, True, user)


@pytest.mark.asyncio
async def test_hierarchy_routes_ignore_foreign_attributes_and_calendars(tenant_schema_pool, monkeypatch):
    """Bug-19013, Bug-19009: a legacy reference neither deletes nor reads another project's metadata."""
    user = _admin_user()
    async with _isolated_session(tenant_schema_pool) as factory:
        async with factory() as db:
            f = await _seed_two_projects(db)
            await acquire_model_definition_lock(db, f.model_a)
            await acquire_model_definition_lock(db, f.model_b)
            own, foreign = [
                UserDefinedAttribute(
                    model_id=model, table_id=table, name="order_year", output_data_type="integer",
                    expression="EXTRACT(YEAR FROM order_date)", validated=True, is_generated=True,
                )
                for model, table in ((f.model_a, f.table_a), (f.model_b, f.table_b))
            ]
            db.add_all([own, foreign])
            await db.flush()
            db.add_all([
                HierarchyLevel(
                    hierarchy_id=f.hier_a, name=name, ordinal=ordinal, key_attribute_id=attribute.id,
                    key_attribute_source="user_defined_attribute",
                )
                for ordinal, (name, attribute) in enumerate((("Own", own), ("Foreign", foreign)))
            ])
            own_calendar, foreign_calendar = [
                CalendarTable(
                    data_source_id=source, table_name="public.dates", dialect="postgresql",
                    calendar_type="standard", date_column="date_key", year_column="year_no",
                )
                for source in (f.source_a, f.source_b)
            ]
            db.add_all([own_calendar, foreign_calendar])
            await db.flush()
            spine = ModelTable(
                model_id=f.model_a, source_id=f.source_a, table_type="calendar", physical_name="public.dates",
                alias="dates", display_name="Dates", calendar_table_id=foreign_calendar.id,
            )
            order_date = ModelColumn(model_table_id=f.table_a, column_name="order_date", data_type="date")
            db.add_all([spine, order_date])
            await db.flush()
            db.add_all([
                ModelColumn(model_table_id=spine.id, column_name="date_key", data_type="date"),
                ModelColumn(model_table_id=spine.id, column_name="year_no", data_type="integer"),
            ])
            await db.commit()
        _route_to(monkeypatch, factory, hierarchies_api)

        await hierarchies_api.delete_hierarchy(f.project_a, f.model_a, f.hier_a, user)
        async with factory() as db:
            assert await db.get(UserDefinedAttribute, own.id) is None
            assert await db.get(UserDefinedAttribute, foreign.id) is not None

        request = HierarchyBatchDateRequest(calendar_table_id=spine.id, column_ids=[order_date.id])
        with pytest.raises(HTTPException) as unregistered:
            await hierarchies_api.batch_create_date_hierarchies(f.project_a, f.model_a, request, user)
        assert unregistered.value.status_code == 422
        assert "no registered calendar" in str(unregistered.value.detail)

        async with factory() as db:
            await acquire_model_definition_lock(db, f.model_a)
            (await db.get(ModelTable, spine.id)).calendar_table_id = own_calendar.id
            await db.commit()
        created = await hierarchies_api.batch_create_date_hierarchies(f.project_a, f.model_a, request, user)
        assert created.created_hierarchies == 1


@pytest.mark.asyncio
async def test_glossary_draft_sends_only_this_models_metadata(tenant_schema_pool, monkeypatch):
    """Bug-19008: names and values another project owns never reach the language model."""
    async with _isolated_session(tenant_schema_pool) as factory:
        async with factory() as db:
            f = await _seed_two_projects(db)
            await acquire_model_definition_lock(db, f.model_a)
            columns = {
                suffix: await db.scalar(select(ModelColumn.id).where(ModelColumn.model_table_id == table))
                for suffix, table in (("a", f.table_a), ("b", f.table_b))
            }
            # A row rule withholds every statistic; this model has none.
            await db.delete(await db.get(RowSecurityRule, f.rls_a))
            (await db.get(Measure, f.measure_a)).source_column_id = columns["a"]
            (await db.get(Dimension, f.dim_a)).source_column_id = columns["b"]
            db.add(Join(
                model_id=f.model_a, left_table_id=f.table_a, right_table_id=f.table_b,
                left_column_id=columns["a"], right_column_id=columns["b"], join_type="left",
            ))
            for suffix, source, table in (("a", f.source_a, f.table_a), ("b", f.source_b, f.table_b)):
                statistics = SourceStatistics(data_source_id=source, model_table_id=table)
                db.add(statistics)
                await db.flush()
                db.add(SourceColumnStatistics(
                    source_statistics_id=statistics.id, model_column_id=columns[suffix],
                    distinct_count=7, null_ratio=0, min_value=f"low_{suffix}", max_value=f"high_{suffix}",
                    top_values=[],
                ))
            await db.commit()
        _route_to(monkeypatch, factory, glossary_api)
        sent = []

        async def generate(_client, _url, *, json, **_kwargs):
            sent.append(json)
            return httpx.Response(200, json={"definitions": []})

        monkeypatch.setattr(httpx.AsyncClient, "post", generate)
        await glossary_api.bootstrap(f.project_a, f.model_a, _admin_user())

        items = {item["id"]: item for item in sent[0]["items"]}
        assert items[str(f.measure_a)]["table_name"] == "fact_a"
        assert items[str(f.dim_a)]["table_name"] == ""
        payload = json.dumps(sent[0])
        assert "low_a" in payload
        for foreign in ("fact_b", "low_b", "high_b"):
            assert foreign not in payload
