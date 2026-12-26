"""Named Query and named-list references across committed changes to live metadata."""

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.auth.middleware import CurrentUser
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import Model, ModelVersion, NamedQuery, NamedSet, Project, UserAccessBinding
from shared.tests.real_pg import require_real_pg_urls
from src.api import routes
from src.api.named_query_execution import resolve_named_query_definition
from src.api.query_contracts import ExecuteRequest
from src.api.query_parameters import _bind_query_parameters
from src.params.named_list_resolver import (
    invalidate_named_list_cache,
    load_named_lists,
    record_named_list_caller,
)
from src.routing.named_query_resolver import invalidate_named_query_cache, named_query_reference

import src.api.named_object_routes as qr_named_object_routes

pytestmark = pytest.mark.integration


async def test_deleted_named_query_reference_is_refused_across_publications(tenant_schema_pool, monkeypatch):
    """Bug-14197, Bug-16444. Exact names stay bound to the live identity in the deployed snapshot."""
    (db_url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    model_id, version_id, query_id, base_id = (uuid.uuid4() for _ in range(4))
    deployed_sql = "SELECT customer FROM sales"
    base_sql = "SELECT customer, region FROM sales"
    body = ExecuteRequest(model_id=str(model_id), raw_query="SELECT * FROM @Customers_sales")

    async with tenant_schema_pool.schema(db_url) as schema:
        engine = create_async_engine(
            db_url, connect_args={"server_settings": {"search_path": schema}},
        )
        sessions = async_sessionmaker(engine)
        try:
            async with sessions.begin() as db:
                model = Model(
                    id=model_id, project=Project(slug="sales", display_name="Sales"),
                    slug="sales", display_name="Sales", seed="sales",
                )
                db.add(model)
                await db.flush()
                await acquire_model_definition_lock(db, model_id)
                db.add_all([
                    ModelVersion(
                        id=version_id, model_id=model_id, version_number=1,
                        created_by="modeller",
                        snapshot_json={
                            "dimensions": [{"id": str(uuid.uuid4()), "name": "customer"}],
                            "named_queries": [
                                {"id": str(query_id), "name": "Customers_sales", "definition_sql": deployed_sql},
                                {"id": str(base_id), "name": "Customers", "definition_sql": base_sql},
                            ],
                        },
                    ),
                    NamedQuery(
                        id=query_id, model_id=model_id, name="DraftCustomers_sales",
                        definition_sql=base_sql,
                    ),
                    NamedQuery(
                        id=base_id, model_id=model_id, name="Customers", definition_sql=base_sql,
                    ),
                ])
                await db.flush()
                model.deployed_version_id = version_id

            async with sessions() as db:
                deployed = await resolve_named_query_definition(db, body, "Customers_sales")
                assert deployed.definition_sql == deployed_sql
                with pytest.raises(HTTPException, match="Unknown Named Query reference"):
                    await resolve_named_query_definition(
                        db, body, "@Customers_sales",
                        named_query_aliases={"@Customers_sales": "@Customers"},
                    )

            async with sessions.begin() as db:
                await acquire_model_definition_lock(db, model_id)
                await db.execute(delete(NamedQuery).where(NamedQuery.id == query_id))
                db.add(NamedQuery(
                    model_id=model_id, name="Customers_sales", definition_sql=deployed_sql,
                ))

            async with sessions() as db:
                with pytest.raises(HTTPException) as refusal:
                    await resolve_named_query_definition(db, body, "Customers_sales")
                assert refusal.value.status_code == 400
                assert "Unknown Named Query reference: @Customers_sales" in refusal.value.detail
                base = await resolve_named_query_definition(db, body, "Customers")
                assert base.definition_sql == base_sql

                for sql in ('SELECT * FROM "@Customers_sales"', "SELECT * FROM @customers_sales"):
                    jdbc = ExecuteRequest(
                        model_id=str(model_id), raw_query=sql, protocol="jdbc",
                        relation_aliases={"@Customers_sales": "@Customers"},
                    )
                    reference = named_query_reference(sql, relation_aliases=jdbc.relation_aliases)
                    with pytest.raises(HTTPException, match="Unknown Named Query reference") as refusal:
                        await resolve_named_query_definition(
                            db, jdbc, reference.name, named_query_aliases=jdbc.relation_aliases,
                        )
                    assert refusal.value.status_code == 400

                alias_sql = 'SELECT * FROM "sales__@Customers_sales"'
                jdbc = ExecuteRequest(
                    model_id=str(model_id), raw_query=alias_sql, protocol="jdbc",
                    relation_aliases={"sales__@Customers_sales": "@Customers"},
                )
                reference = named_query_reference(alias_sql, relation_aliases=jdbc.relation_aliases)
                with pytest.raises(HTTPException, match="Unknown Named Query reference"):
                    await resolve_named_query_definition(
                        db, jdbc, reference.name, named_query_aliases=jdbc.relation_aliases,
                    )

                # This fixture only publishes query identities, not a source
                # model. Supply a positive projection so this checks that
                # deletion still wins over catalogue admission.
                async def bound_projection(*_args, **_kwargs):
                    return ()

                monkeypatch.setattr(qr_named_object_routes, "_bind_named_object_for_persona", bound_projection)
                public = await routes._build_deployed_named_objects(str(model_id), db)
                assert [query.name for query in public.named_queries] == ["Customers"]
                assert public.withdrawn_named_queries is None
                internal = await routes._build_deployed_named_objects(
                    str(model_id), db, include_withdrawn=True,
                )
                assert [query.name for query in internal.named_queries] == ["Customers"]
                assert internal.withdrawn_named_queries == {"Customers_sales": str(query_id)}

            async with sessions.begin() as db:
                await acquire_model_definition_lock(db, model_id)
                model = await db.get(Model, model_id)
                deployed = await db.get(ModelVersion, version_id)
                replacement = ModelVersion(
                    model_id=model_id, version_number=2, created_by="modeller",
                    snapshot_json={
                        **deployed.snapshot_json,
                        "named_queries": deployed.snapshot_json["named_queries"][1:],
                    },
                )
                db.add(replacement)
                await db.flush()
                model.deployed_version_id = replacement.id
                model.deploy_epoch += 1

            async with sessions() as db:
                for sql in (
                    'SELECT * FROM "@Customers_sales"',
                    'SELECT * FROM @"Customers "',
                    'SELECT * FROM "@Customers "',
                ):
                    reference = named_query_reference(sql)
                    with pytest.raises(HTTPException, match="Unknown Named Query reference"):
                        await resolve_named_query_definition(db, body, reference.name)
                base = await resolve_named_query_definition(db, body, "@customers")
                assert base.definition_sql == base_sql
        finally:
            invalidate_named_query_cache(str(model_id))
            await engine.dispose()


@pytest.mark.real_snapshot_resolver
async def test_named_lists_serve_a_consumer_only_eligible_publications(tenant_schema_pool, monkeypatch):
    """A deployed draft list is not served to a consumer, on a cold
    and a warm cache, through SQL expansion and the catalogue alike; a modeller
    of the model may use it. A deleted set is no longer served. A certified
    list over a hierarchy level that only the deployed hierarchy metadata
    supplies is admitted for a persona the binder allows and refused for one
    it does not (Bug-15917, Bug-17622)."""
    (db_url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    model_id, version_id, project_id, certified_id, draft_id = (uuid.uuid4() for _ in range(5))
    deployed = [
        {"id": str(set_id), "model_id": str(model_id), "name": name, "expression": "",
         "list_type": "sql_fixed", "certification_status": status,
         "builder_definition": {
             "type": "fixedMembers", "dimension": dimension, "data_type": "string", "members": [member],
         }}
        for set_id, name, status, dimension, member in [
            (certified_id, "Regions", "certified", "Geography.Area", "north"),
            (draft_id, "Channels", "draft", "region", "web"),
        ]
    ]
    hierarchies = [{
        "id": str(uuid.uuid4()), "name": "Geography", "levels": [{
            "id": str(uuid.uuid4()), "name": "Area", "ordinal": 0,
            "key_attribute_source": "physical_column", "key_attribute_id": str(uuid.uuid4()),
        }],
    }]
    viewer = CurrentUser("viewer@lists.test", "lists", "viewer@lists.test", role="viewer")
    modeller = CurrentUser("modeller@lists.test", "lists", "modeller@lists.test", role="viewer")
    allowed = SimpleNamespace(id=uuid.uuid4(), default_filters={})
    restricted = SimpleNamespace(id=uuid.uuid4(), default_filters={})

    # The fixture publishes no source model, so the router's explain stands
    # in: it refuses the hierarchy level for the restricted persona only.
    async def persona_binding(_model_id, _db, persona, sql, *_args, **_kwargs):
        if persona is restricted and '"Geography.Area"' in sql:
            return None
        return ()

    monkeypatch.setattr(qr_named_object_routes, "_bind_named_object_for_persona", persona_binding)

    async def bound(db, name, persona=allowed):
        body = ExecuteRequest(
            model_id=str(model_id), protocol="jdbc",
            raw_query=f"SELECT region FROM lists WHERE region IN (@{name})",
        )
        await _bind_query_parameters(body, db, None, persona=persona)
        return body.raw_query

    async def catalogue(db, persona):
        named = await routes._build_deployed_named_objects(str(model_id), db, persona=persona)
        return [entry.name for entry in named.named_sets]

    async with tenant_schema_pool.schema(db_url) as schema:
        engine = create_async_engine(
            db_url, connect_args={"server_settings": {"search_path": schema}},
        )
        # As every product session factory: binding commits a read-only
        # transaction before its proofs, and loaded objects stay usable.
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        invalidate_named_list_cache(str(model_id))
        try:
            async with sessions.begin() as db:
                model = Model(
                    id=model_id, project=Project(id=project_id, slug="lists", display_name="Lists"),
                    slug="lists", display_name="Lists", seed="lists",
                )
                db.add(model)
                await db.flush()
                await acquire_model_definition_lock(db, model_id)
                db.add_all([
                    ModelVersion(
                        id=version_id, model_id=model_id, version_number=1, created_by="modeller",
                        snapshot_json={
                            "dimensions": [{"id": str(uuid.uuid4()), "name": "region"}],
                            "hierarchies": hierarchies,
                            "named_sets": deployed,
                        },
                    ),
                    *(NamedSet(**{**row, "id": uuid.UUID(row["id"]), "model_id": model_id}) for row in deployed),
                    UserAccessBinding(user_identity=viewer.user_id, project_id=project_id, role="viewer"),
                    UserAccessBinding(user_identity=modeller.user_id, project_id=project_id, role="modeler"),
                ])
                await db.flush()
                model.deployed_version_id = version_id

            for caller in (None, viewer):
                async with sessions() as db:
                    if caller is not None:
                        record_named_list_caller(model_id, caller)
                    assert set(await load_named_lists(str(model_id), db)) == {"@regions"}
                    assert "IN ('north')" in await bound(db, "Regions")
                    if caller is viewer:
                        reference = ExecuteRequest(model_id=str(model_id), raw_query="SELECT * FROM @Regions")
                        with pytest.raises(HTTPException) as wrong_type:
                            await resolve_named_query_definition(db, reference, "Regions", persona=allowed)
                        assert wrong_type.value.status_code == 400
                        assert "is a named list" in wrong_type.value.detail
                    for name, persona in (("Channels", allowed), ("Regions", restricted)):
                        with pytest.raises(HTTPException) as refusal:
                            await bound(db, name, persona)
                        assert refusal.value.status_code == 400
                    assert await catalogue(db, allowed) == ["Regions"]
                    assert await catalogue(db, restricted) == []

            async with sessions() as db:
                record_named_list_caller(model_id, modeller)
                assert set(await load_named_lists(str(model_id), db)) == {"@regions", "@channels"}
                assert "IN ('web')" in await bound(db, "Channels")

            async with sessions.begin() as db:
                await acquire_model_definition_lock(db, model_id)
                await db.delete(await db.get(NamedSet, certified_id))

            async with sessions() as db:
                assert set(await load_named_lists(str(model_id), db)) == {"@channels"}
        finally:
            invalidate_named_list_cache(str(model_id))
            await engine.dispose()
