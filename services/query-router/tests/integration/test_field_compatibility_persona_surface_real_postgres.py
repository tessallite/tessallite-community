"""Field compatibility is evaluated over the calling persona's own model, on
real PostgreSQL.

Which fields a persona has is decided in one place: the query router binds
over the persona's own model (its lists of measures and dimensions, column
security, row security). Field compatibility (which dimensions a measure can
be combined with) is computed over that bound surface. It keeps no list of
allowed or restricted fields, compares no ids of its own, and has no refusal
reason of its own for access.

What this file drives, against a real model deployed from a real snapshot:

* the matrix the web builder, the Measures screen and the Excel add-in read:
  the query router's bound field surface for the caller
  (``persona_field_surface``, what ``GET /models/{id}/field-surface`` serves
  and the model service's field-compatibility endpoint asks for) handed to the
  evaluator, over the deployed model rows;
* the check on a query (``/explain``, the preparation ``/execute`` and
  ``/validate`` share): the real parser, persona surface bind, persona check
  and field-compatibility step.

Known answers, by persona. ``_MATRIX`` holds, for each, the dimensions each
measure can be combined with. They are the answers the removed id-list rule
gave for the same personas, with the differences listed in ``_CHANGED`` and
explained there.

Requires ``TESSALLITE_VERSIONING_DB_URL``; ``scripts/run-like-ci.sh
query-router`` provides it.

Test escape: the persona rule of field compatibility was tested only against
its own id lists, never against what the router binds for the same persona.
Guard: this file. Tier: T3 (persona visibility).
"""
from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, insert, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.auth.identity import embed_user_identity
from shared.auth.middleware import CurrentUser, _build_user_from_payload, get_current_user
from shared.auth.roles import MODEL_TECHNICAL_ROLE
from shared.auth.service_principal import KPI_EVALUATOR_ROLE, KPI_SNAPSHOT_PRINCIPAL, create_service_access_token
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    ConformedDimension,
    DataSource,
    DataTag,
    Dimension,
    FactGroup,
    FactGroupDimensionBinding,
    FactGroupTableBinding,
    HierarchyDefinition,
    HierarchyLevel,
    HierarchyLevelAttribute,
    Join,
    Measure,
    Model,
    ModelColumn,
    ModelTable,
    ModelVersion,
    Persona,
    PersonaTagRestriction,
    Project,
    ProjectConnection,
    RowSecurityRule,
    UserAccessBinding,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
    data_tag_columns,
)
from shared.model_snapshot.serialiser import snapshot_model
from shared.security.credential_crypto import encrypt_json
from shared.security.predicate_compiler import (
    Principal,
    compile_row_security,
    has_active_rules,
)
from shared.semantic.field_compatibility import evaluate_field_compatibility
from shared.source_pool import close_all_pools, reset_pool_manager_state
from shared.tests.real_pg import require_real_pg_urls, registered_tenant_authority
from shared.tests.schema_setup import create_tenant_tables, empty_reused_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.real_snapshot_resolver,
    pytest.mark.real_population_resolvers,
]

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL", "").strip()
_SHARED_SCHEMA: str | None = None

MODEL_SLUG = "fieldcompatmodel"
_TENANT = "field-compat-tenant"


@asynccontextmanager
async def _isolated_schema(*, system_settings=None):
    require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    from shared.db.runtime import close_runtime_database

    # Receipt and workarea sessions use a process-local async pool. Each test
    # has its own event loop, so discard any prior case's pool before serving.
    await close_runtime_database()
    # The product tables are built once per run; a later case starts from the
    # same tables, emptied, with the previous case's source tables dropped.
    global _SHARED_SCHEMA
    boot = create_async_engine(_DB_URL, future=True)
    async with boot.begin() as conn:
        if _SHARED_SCHEMA is None:
            schema = f"fieldcompat_{uuid.uuid4().hex}"
            await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            await conn.exec_driver_sql(f'SET search_path TO "{schema}"')
            await create_tenant_tables(conn)
            _SHARED_SCHEMA = schema
        else:
            schema = _SHARED_SCHEMA
            await empty_reused_schema(conn, schema)
    await boot.dispose()

    engine = create_async_engine(_DB_URL, future=True)

    @event.listens_for(engine.sync_engine, "checkout")
    def _set_search_path(dbapi_connection, _record, _proxy):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        cursor.execute(f'SET search_path TO "{schema}"')
        cursor.close()

    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        with pytest.MonkeyPatch.context() as authority:
            async with registered_tenant_authority(
                _DB_URL, authority, tenant_id=_TENANT, system_settings=system_settings,
            ):
                yield factory, schema
    finally:
        await close_runtime_database()
        await close_all_pools()
        reset_pool_manager_state()
        await engine.dispose()


def _real_encrypted_credentials() -> bytes:
    parsed = urlparse((_DB_URL or "").replace("+asyncpg", ""))
    return encrypt_json({
        "host": parsed.hostname or "localhost",
        "port": parsed.port or 5432,
        "database": (parsed.path or "/").lstrip("/"),
        "user": parsed.username or "tessallite",
        "password": parsed.password or "",
    })


async def _seed(factory, schema: str, *, two_facts: bool = False,
                unjoined_table: bool = False, calculated_fields: bool = False,
                catalogue: bool = False):
    """Create the physical tables, the model that describes them, and deploy it.

    One fact table of payments with a region lookup. ``two_facts`` adds a
    second fact table (refunds) with the same region lookup, and declares the
    two fact groups that share the region. ``unjoined_table`` adds a campaign
    table that nothing joins: no measure can be combined with its dimension.
    ``calculated_fields`` adds, on the region lookup, a calculated attribute
    and a calculated dimension over the region manager (which column security
    withholds) and one of each over the region name.
    """
    ids = SimpleNamespace(
        project=uuid.uuid4(), model=uuid.uuid4(), connection=uuid.uuid4(),
        source=uuid.uuid4(), version=uuid.uuid4(),
        payment=uuid.uuid4(), region=uuid.uuid4(), refund=uuid.uuid4(),
        campaign=uuid.uuid4(),
        payment_group=uuid.uuid4(), refund_group=uuid.uuid4(),
        shared_region=uuid.uuid4(),
        c_pay_region=uuid.uuid4(), c_pay_merchant=uuid.uuid4(),
        c_pay_amount=uuid.uuid4(), c_pay_fee=uuid.uuid4(),
        c_reg_code=uuid.uuid4(), c_reg_name=uuid.uuid4(),
        c_reg_manager=uuid.uuid4(),
        c_ref_region=uuid.uuid4(), c_ref_amount=uuid.uuid4(),
        c_camp_name=uuid.uuid4(),
        d_merchant=uuid.uuid4(), d_region_code=uuid.uuid4(),
        d_region_name=uuid.uuid4(), d_region_manager=uuid.uuid4(),
        d_campaign=uuid.uuid4(),
        m_amount=uuid.uuid4(), m_fee=uuid.uuid4(), m_net=uuid.uuid4(),
        m_refund=uuid.uuid4(),
        tag=uuid.uuid4(),
        a_initial=uuid.uuid4(), a_name_initial=uuid.uuid4(),
    )
    async with factory() as db:
        await db.execute(text(
            f'CREATE TABLE "{schema}"."fact_payment" ('
            "region_code text NOT NULL, merchant text NOT NULL, "
            "amount numeric(12,2) NOT NULL, fee numeric(12,2) NOT NULL)"
        ))
        await db.execute(text(
            f'CREATE TABLE "{schema}"."dim_region" ('
            "region_code text PRIMARY KEY, region_name text NOT NULL, "
            "region_manager text NOT NULL)"
        ))
        await db.execute(text(
            f'CREATE TABLE "{schema}"."fact_refund" ('
            "region_code text NOT NULL, refund_amount numeric(12,2) NOT NULL)"
        ))
        await db.execute(text(
            f'CREATE TABLE "{schema}"."dim_campaign" (campaign_name text NOT NULL)'
        ))
        await db.execute(text(
            f'INSERT INTO "{schema}"."dim_campaign" VALUES (\'Spring\')'
        ))
        await db.execute(text(
            f'INSERT INTO "{schema}"."dim_region" VALUES '
            "('N', 'North', 'Nadia'), ('S', 'South', 'Sami')"
        ))
        await db.execute(text(
            f'INSERT INTO "{schema}"."fact_payment" VALUES '
            "('N', 'Alpha', 10.50, 1), ('S', 'Beta', 20.25, 2)"
        ))
        await db.execute(text(
            f'INSERT INTO "{schema}"."fact_refund" VALUES (\'N\', 3.00)'
        ))

        db.add(Project(
            id=ids.project, slug="field-compat-project",
            display_name="Field compatibility",
        ))
        db.add(ProjectConnection(
            id=ids.connection, project_id=ids.project,
            display_name="same-db", connection_type="postgresql",
            encrypted_credentials=_real_encrypted_credentials(),
            config={"schema": schema},
        ))
        db.add(Model(
            id=ids.model, project_id=ids.project, slug=MODEL_SLUG,
            display_name="Field compatibility model", seed="fieldcompatseed",
        ))
        db.add(DataSource(
            id=ids.source, model_id=ids.model,
            project_connection_id=ids.connection, source_type="postgresql",
            display_name="source", default_schema=schema, config={},
        ))
        await db.flush()

        def _table(table_id, physical, table_type, label):
            return ModelTable(
                id=table_id, model_id=ids.model, source_id=ids.source,
                table_type=table_type, physical_name=f"{schema}.{physical}",
                alias=physical, display_name=label,
            )

        tables = [
            _table(ids.payment, "fact_payment", "fact", "Payments"),
            _table(ids.region, "dim_region", "dim_aggregate", "Region"),
        ]
        if two_facts:
            tables.append(_table(ids.refund, "fact_refund", "fact", "Refunds"))
        if unjoined_table:
            tables.append(
                _table(ids.campaign, "dim_campaign", "dim_aggregate", "Campaign")
            )
        db.add_all(tables)
        await db.flush()

        def _column(column_id, table_id, name, data_type, *, pk=False):
            return ModelColumn(
                id=column_id, model_table_id=table_id, column_name=name,
                data_type=data_type, is_nullable=False, is_primary_key=pk,
            )

        columns = [
            _column(ids.c_pay_region, ids.payment, "region_code", "text"),
            _column(ids.c_pay_merchant, ids.payment, "merchant", "text"),
            _column(ids.c_pay_amount, ids.payment, "amount", "numeric"),
            _column(ids.c_pay_fee, ids.payment, "fee", "numeric"),
            _column(ids.c_reg_code, ids.region, "region_code", "text", pk=True),
            _column(ids.c_reg_name, ids.region, "region_name", "text"),
            _column(ids.c_reg_manager, ids.region, "region_manager", "text"),
        ]
        if two_facts:
            columns += [
                _column(ids.c_ref_region, ids.refund, "region_code", "text"),
                _column(ids.c_ref_amount, ids.refund, "refund_amount", "numeric"),
            ]
        if unjoined_table:
            columns.append(
                _column(ids.c_camp_name, ids.campaign, "campaign_name", "text")
            )
        db.add_all(columns)
        await db.flush()

        def _join(left_table, left_column):
            return Join(
                model_id=ids.model,
                left_table_id=left_table, right_table_id=ids.region,
                join_type="left", cardinality="many_to_one",
                left_column_id=left_column, right_column_id=ids.c_reg_code,
                population_participation="preserve_base_rows",
                population_participation_source="manual",
            )

        def _dimension(dimension_id, name, column_id):
            return Dimension(
                id=dimension_id, model_id=ids.model, name=name,
                source_column_id=column_id,
            )

        def _measure(measure_id, name, column_id):
            return Measure(
                id=measure_id, model_id=ids.model, name=name,
                source_column_id=column_id, measure_type="standard",
                data_type="numeric", default_agg="sum",
            )

        rows = [
            _join(ids.payment, ids.c_pay_region),
            _dimension(ids.d_merchant, "merchant", ids.c_pay_merchant),
            _dimension(ids.d_region_code, "region_code", ids.c_pay_region),
            _dimension(ids.d_region_name, "region_name", ids.c_reg_name),
            _dimension(ids.d_region_manager, "region_manager", ids.c_reg_manager),
            _measure(ids.m_amount, "amount", ids.c_pay_amount),
            _measure(ids.m_fee, "fee", ids.c_pay_fee),
            Measure(
                id=ids.m_net, model_id=ids.model, name="net",
                measure_type="calculated", data_type="numeric",
                expression='measure("amount") - measure("fee")',
            ),
            # Row security for the role "north": the rows of region N.
            RowSecurityRule(
                model_id=ids.model, name="north rows",
                dimension_path="region_code", rule_type="role_predicate",
                predicate_expression="in('region_code', 'N')",
                applies_to_roles=["north"], is_enabled=True,
            ),
            # Column security: the tag "sensitive" marks one dimension column
            # (the region manager) and one measure column (the fee).
            DataTag(id=ids.tag, model_id=ids.model, tag_name="sensitive"),
        ]
        if two_facts:
            rows += [
                _join(ids.refund, ids.c_ref_region),
                _measure(ids.m_refund, "refund_amount", ids.c_ref_amount),
                FactGroup(
                    id=ids.payment_group, model_id=ids.model,
                    name="Payments", slug="payments",
                ),
                FactGroup(
                    id=ids.refund_group, model_id=ids.model,
                    name="Refunds", slug="refunds",
                ),
                ConformedDimension(
                    id=ids.shared_region, project_id=ids.project,
                    name="shared_region", display_name="Shared region",
                ),
            ]
        if unjoined_table:
            rows.append(_dimension(ids.d_campaign, "campaign_name", ids.c_camp_name))
        db.add_all(rows)
        if catalogue:
            ids.d_lookup_key = uuid.uuid4()
            ids.hierarchy = uuid.uuid4()
            db.add(_dimension(ids.d_lookup_key, "lookup_key", ids.c_reg_code))
            db.add(HierarchyDefinition(
                id=ids.hierarchy, model_id=ids.model, name="Geography", type="explicit",
            ))
            await db.flush()
            db.add_all([
                HierarchyLevel(
                    hierarchy_id=ids.hierarchy, ordinal=ordinal, name=name,
                    key_attribute_id=column, key_attribute_source="physical_column",
                )
                for ordinal, name, column in (
                    (0, "Region", ids.c_reg_name), (1, "Manager", ids.c_reg_manager)
                )
            ])
        await db.flush()
        if calculated_fields:
            for attribute_id, name, column_name, column_id in (
                (ids.a_initial, "manager_initial", "region_manager", ids.c_reg_manager),
                (ids.a_name_initial, "name_initial", "region_name", ids.c_reg_name),
            ):
                db.add(UserDefinedAttribute(
                    id=attribute_id, model_id=ids.model, table_id=ids.region,
                    name=name, expression=f'LEFT("{column_name}", 1)',
                    output_data_type="text", validated=True,
                ))
                await db.flush()
                db.add(UserDefinedAttributeColumnRef(
                    attribute_id=attribute_id, column_id=column_id,
                ))
                db.add(Dimension(
                    model_id=ids.model, name=name, user_defined_attribute_id=attribute_id,
                ))
            for name, column_name in (
                ("manager_upper", "region_manager"), ("name_upper", "region_name"),
            ):
                db.add(Dimension(
                    model_id=ids.model, name=name,
                    calc_expression=f"UPPER({column_name})",
                    calc_expression_tables=[str(ids.region)],
                ))
            await db.flush()
        if two_facts:
            db.add_all([
                FactGroupTableBinding(
                    fact_group_id=group, model_table_id=table,
                )
                for group, table in (
                    (ids.payment_group, ids.payment),
                    (ids.payment_group, ids.region),
                    (ids.refund_group, ids.refund),
                    (ids.refund_group, ids.region),
                )
            ] + [
                FactGroupDimensionBinding(
                    model_id=ids.model, fact_group_id=group,
                    dimension_id=ids.d_region_name,
                    conformed_dimension_id=ids.shared_region,
                )
                for group in (ids.payment_group, ids.refund_group)
            ])
            await db.flush()
        await db.execute(insert(data_tag_columns), [
            {"tag_id": ids.tag, "model_column_id": ids.c_reg_manager},
            {"tag_id": ids.tag, "model_column_id": ids.c_pay_fee},
        ])
        await db.commit()

    async with factory() as db:
        snapshot = await snapshot_model(ids.model, db)
        db.add(ModelVersion(
            id=ids.version, model_id=ids.model, version_number=1,
            snapshot_json=snapshot, summary="field compatibility fixture deploy",
            created_by="field-compat-test",
        ))
        await db.flush()
        model = await db.get(Model, ids.model)
        model.deployed_version_id = ids.version
        model.deploy_epoch = 1
        await db.commit()
    return ids


async def _add_persona(factory, ids, *, restricted_tag: bool = False, slug: str | None = None, **fields) -> str:
    persona_id = uuid.uuid4()
    async with factory() as db:
        db.add(Persona(
            id=persona_id, model_id=ids.model,
            name=f"persona {persona_id.hex[:6]}",
            slug=slug or f"persona-{persona_id.hex[:10]}",
            **fields,
        ))
        await db.flush()
        if restricted_tag:
            db.add(PersonaTagRestriction(persona_id=persona_id, data_tag_id=ids.tag))
        await db.commit()
    return str(persona_id)


async def test_public_glossary_surface_rechecks_live_column_security(monkeypatch):
    from src.api import routes
    from src.semantic.snapshot_resolver import reset_request_pins

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        persona_id = await _add_persona(factory, ids, audience_roles=["public"])
        async with factory() as db:
            model = await db.get(Model, ids.model)
            model.public_glossary_policy = {"persona_id": persona_id}
            await db.commit()

        async def tenant_db(tenant_id):
            assert tenant_id == _TENANT
            async with factory() as db:
                db.info["tenant_id"] = tenant_id
                reset_request_pins()
                yield db

        monkeypatch.setattr(routes._owner_db_session, "get_tenant_db", tenant_db)
        app = FastAPI()
        app.include_router(routes.router)
        token = create_service_access_token(
            principal="public-glossary", tenant_id=_TENANT, role=KPI_EVALUATOR_ROLE,
        )
        headers = {"Authorization": f"Bearer {token}"}
        path = f"/models/{ids.model}/public-glossary-surface"
        params = {"expected_persona_id": persona_id, "expected_deployed_version_id": str(ids.version)}

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(path, params=params)
            assert response.status_code == 401
            response = await client.get(
                f"/models/{ids.model}/field-surface", headers=headers,
            )
            assert response.status_code == 403
            response = await client.get(path, params={**params, "expected_persona_id": str(uuid.uuid4())},
                                        headers=headers)
            assert response.status_code == 409

            async def available_targets(audience_id=persona_id):
                response = await client.get(
                    path, params={**params, "expected_persona_id": audience_id}, headers=headers,
                )
                assert response.status_code == 200, response.text
                return {(row["kind"], row["id"]) for row in response.json()["targets"]
                        if row["status"] == "available"}

            visible = ("dimension", str(ids.d_region_name))
            restricted = ("dimension", str(ids.d_region_manager))
            column = ("column", str(ids.c_reg_manager))
            assert {visible, restricted, column} <= await available_targets()
            async with factory() as db:
                db.add(PersonaTagRestriction(persona_id=uuid.UUID(persona_id), data_tag_id=ids.tag))
                await db.commit()
            narrowed = await available_targets()
            assert visible in narrowed
            assert {restricted, column}.isdisjoint(narrowed)
            technical_id = await _add_persona(
                factory, ids, slug="technical", audience_roles=["public"],
                is_builtin_technical=True, includes_hidden_columns=True,
            )
            async with factory.begin() as db:
                model = await db.get(Model, ids.model)
                model.public_glossary_policy = {"persona_id": technical_id}
            assert await available_targets(technical_id) == set()
            async with factory() as db:
                model = await db.get(Model, ids.model)
                model.public_glossary_policy = {"persona_id": persona_id}
                audience = await db.get(Persona, uuid.UUID(persona_id))
                audience.no_dimension_access = True
                audience.no_measure_access = True
                await db.commit()
            assert await available_targets() == set()


def _user(*roles: str) -> CurrentUser:
    return CurrentUser(
        user_id="field-compat-user", tenant_id=_TENANT,
        email="analyst@fieldcompat.test",
        role=roles[0], roles=list(roles), raw_token="field-compat-token",
    )


_ADMIN = ("tenant_admin",)
# A viewer who holds the role the row-security rule is written for.
_NORTH = ("viewer", "north")


def _names_by_id(ids) -> dict[str, str]:
    return {
        str(value): key.split("_", 1)[1]
        for key, value in vars(ids).items()
        if key.startswith(("d_", "m_"))
    }


async def _matrix(factory, ids, *, persona_id: str | None, roles=_ADMIN,
                  asked_measures=None, asked_dimensions=None):
    """The compatibility matrix as the product builds it for one caller: the
    router's bound field surface for the persona, handed to the evaluator over
    the deployed model rows. With no persona the whole model is evaluated."""
    import src.api.routes as routes

    routes._field_surface_cache.clear()
    user = _user(*roles)
    async with factory() as db:
        db.info["tenant_id"] = _TENANT
        model = await db.get(Model, ids.model)
        measures, dimensions, tables, columns, joins, attributes = (
            await routes._load_field_compatibility_metadata(
                model.id, model.deployed_version_id, db,
            )
        )
        surface = None
        if persona_id is not None:
            persona = await db.get(Persona, uuid.UUID(persona_id))
            surface, _cacheable = await routes.persona_field_surface(
                db, current_user=user, model=model, persona=persona,
            )
        result = evaluate_field_compatibility(
            model_id=model.id,
            measures=measures, dimensions=dimensions, tables=tables,
            columns=columns, joins=joins, user_defined_attributes=attributes,
            surface_measure_ids=(
                None if surface is None else [uuid.UUID(i) for i in surface.measures]
            ),
            surface_dimension_ids=(
                None if surface is None else [uuid.UUID(i) for i in surface.dimensions]
            ),
            selected_measure_ids=asked_measures,
            selected_dimension_ids=asked_dimensions,
        )
        await db.rollback()
    return result


def _compatible(result, ids) -> dict[str, list[str]]:
    """measure name -> the dimension names it can be combined with."""
    name = _names_by_id(ids)
    return {
        name[str(measure_id)]: sorted(
            name[str(d)] for d in entry.compatible_dimension_ids
        )
        for measure_id, entry in result.measures.items()
    }


async def _explain(factory, ids, sql: str, *, persona_id: str | None, roles=_ADMIN):
    """The governed, non-executing preparation of one query for one caller."""
    import src.api.routes as routes

    user = _user(*roles)
    async with factory() as db:
        db.info["tenant_id"] = _TENANT
        persona = (
            await db.get(Persona, uuid.UUID(persona_id)) if persona_id else None
        )
        try:
            return await routes._handle_explain(
                routes.ExecuteRequest(
                    model_id=str(ids.model), raw_query=sql, protocol="jdbc",
                    persona_id=persona_id,
                ),
                db, principal=Principal.from_current_user(user),
                persona_id=persona_id, persona=persona, current_user=user,
            )
        finally:
            await db.rollback()


async def _validate(factory, ids, sql: str, *, persona_id: str):
    """What the web SQL editor's Validate shows for one query and one caller."""
    import src.api.routes as routes

    user = _user(*_ADMIN)
    async with factory() as db:
        db.info["tenant_id"] = _TENANT
        persona = await db.get(Persona, uuid.UUID(persona_id))
        try:
            return await routes._handle_validate(
                routes.ExecuteRequest(
                    model_id=str(ids.model), raw_query=sql, protocol="jdbc",
                    persona_id=persona_id,
                ),
                db, principal=Principal.from_current_user(user),
                persona_id=persona_id, persona=persona, current_user=user,
            )
        finally:
            await db.rollback()


def _by(dimension: str, measure: str = "amount") -> str:
    return (
        f'SELECT "{dimension}", SUM("{measure}") FROM "{MODEL_SLUG}" '
        f'GROUP BY "{dimension}"'
    )


async def test_grouping_uses_the_same_bound_dimension_for_each_spelling():
    """Return the requested groups with and without row security.

    Covers Bug-17684, Bug-17703 and Bug-13647.
    """
    from _fact_group_questions_fixture import execute, publish

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            await db.execute(text(f'DELETE FROM "{schema}".fact_payment'))
            await db.execute(text(
                f'INSERT INTO "{schema}".fact_payment VALUES '
                "('NORTH', 'Alpha', 10, 2), ('NORTH', 'Beta', 10, 3), ('SOUTH', 'Gamma', 7, 4)"
            ))
            await db.execute(text(f'UPDATE "{schema}".dim_region SET region_code = upper(region_name)'))
            (await db.get(Measure, ids.m_amount)).name = "revenue"
            (await db.get(Measure, ids.m_net)).expression = 'measure("revenue") - measure("fee")'
            db.add(Dimension(model_id=ids.model, name="Merchant", source_column_id=ids.c_pay_region))
            rule = await db.scalar(select(RowSecurityRule).where(RowSecurityRule.model_id == ids.model))
            rule.predicate_expression = "in('region_code', 'NORTH')"
            await db.commit()
        await publish(factory, ids)

        expected = {"NORTH": Decimal(20), "SOUTH": Decimal(7)}
        for roles, totals in ((_ADMIN, expected), (_NORTH, {"NORTH": expected["NORTH"]})):
            raw_groups = [(Decimal(10), Decimal(5))]
            if roles == _ADMIN:
                raw_groups.insert(0, (Decimal(7), Decimal(4)))
            for force_route in (None, "source"):
                for selected, grouped in (("Region_Code", "region_code"), ("region_code", "Region_Code")):
                    sql = (f"SELECT {selected}, SUM(revenue) AS total FROM {MODEL_SLUG} "
                           f"GROUP BY {grouped}")
                    result = await execute(factory, ids, sql, roles=roles, force_route=force_route)
                    assert result.route_type == "source"
                    assert result.columns == ["region_code", "total"]
                    assert sorted((row["region_code"], Decimal(str(row["total"]))) for row in result.rows) == (
                        sorted(totals.items())
                    )

                for selected, grouped in (("revenue", "Revenue"), ("Revenue", "revenue"), ("revenue", "revenue")):
                    sql = (f"SELECT {selected}, SUM(fee) AS total FROM {MODEL_SLUG} "
                           f"GROUP BY {grouped}")
                    result = await execute(factory, ids, sql, roles=roles, force_route=force_route)
                    assert result.route_type == "source"
                    assert result.columns == ["revenue", "total"]
                    assert result.column_roles == {"revenue": "dimension", "total": "measure"}
                    assert result.output_measures is not None
                    assert result.output_measures["revenue"].measure_id == str(ids.m_amount)
                    assert result.rows_returned == len(raw_groups)
                    assert sorted(
                        (Decimal(str(row["revenue"])), Decimal(str(row["total"]))) for row in result.rows
                    ) == raw_groups

                ungrouped = f"SELECT Region_Code, merchant, revenue FROM {MODEL_SLUG} GROUP BY region_code"
                with pytest.raises(HTTPException) as refused:
                    await execute(factory, ids, ungrouped, roles=roles, force_route=force_route)
                assert refused.value.status_code == 422
                assert "Dimension 'merchant' appears in SELECT but not in GROUP BY" in refused.value.detail

        repeated = (f'SELECT SUM(revenue) AS total, Region_Code AS "Region", '
                    f'region_code AS "Region again" FROM {MODEL_SLUG} GROUP BY 2, region_code')
        result = await execute(factory, ids, repeated)
        assert result.columns == ["total", "Region", "Region again"]
        assert sorted((row["Region"], row["Region again"], Decimal(str(row["total"]))) for row in result.rows) == [
            (region, region, total) for region, total in sorted(expected.items())
        ]

        repeated_raw = (f'SELECT SUM(revenue) AS total, Revenue AS "Raw revenue", '
                        f'revenue AS "Raw revenue again" FROM {MODEL_SLUG} GROUP BY 2, revenue')
        result = await execute(factory, ids, repeated_raw)
        assert result.columns == ["total", "Raw revenue", "Raw revenue again"]
        assert sorted(
            tuple(Decimal(str(row[column])) for column in result.columns) for row in result.rows
        ) == [(Decimal(7), Decimal(7), Decimal(7)), (Decimal(20), Decimal(10), Decimal(10))]

        distinct = f'SELECT "Merchant", revenue FROM {MODEL_SLUG} GROUP BY "merchant"'
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, distinct)
        assert refused.value.status_code == 422
        assert "Dimension 'Merchant' appears in SELECT but not in GROUP BY" in refused.value.detail


@pytest.mark.parametrize("same_source", [False, True])
async def test_validate_explain_execute_agree_on_rls_mapping_source(same_source, monkeypatch):
    """Bug-11777: Validate cannot approve a mapping that Execute cannot use."""
    from src.api import routes
    from src.semantic.snapshot_resolver import reset_request_pins
    from shared.db.runtime import close_runtime_database
    from _fact_group_questions_fixture import execute, publish

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        mapping_id = uuid.uuid4()
        user = _user(*_ADMIN)
        async with factory() as db:
            source_id = ids.source
            if not same_source:
                connection_id, source_id = uuid.uuid4(), uuid.uuid4()
                db.add(ProjectConnection(id=connection_id, project_id=ids.project,
                    display_name="mapping-source", connection_type="postgresql",
                    encrypted_credentials=_real_encrypted_credentials(), config={"schema": schema}))
                await db.flush()
                db.add(DataSource(id=source_id, model_id=ids.model,
                    project_connection_id=connection_id, source_type="postgresql",
                    display_name="mapping-source", default_schema=schema, config={}))
                await db.flush()
            db.add(ModelTable(id=mapping_id, model_id=ids.model, source_id=source_id,
                table_type="dim_detail", physical_name=f"{schema}.user_region_map",
                alias="user_region_map", display_name="User regions"))
            await db.flush()
            db.add(RowSecurityRule(model_id=ids.model, name="User regions",
                dimension_path="dim_region.region_name", rule_type="user_mapping",
                mapping_table_id=mapping_id, mapping_user_column="user_id",
                mapping_value_column="region_name", is_enabled=True))
            await db.execute(text(f'CREATE TABLE "{schema}".user_region_map '
                                  '(user_id text, region_name text)'))
            await db.execute(text(f'INSERT INTO "{schema}".user_region_map VALUES (:user, :region)'),
                             {"user": user.email, "region": "North"})
            await db.commit()
        await publish(factory, ids)
        sql = "SELECT SUM(amount) AS total FROM fieldcompatmodel"
        body = routes.ExecuteRequest(model_id=str(ids.model), raw_query=sql, protocol="jdbc")
        async with factory() as db:
            db.info["tenant_id"] = _TENANT
            reset_request_pins()
            validation = await routes._handle_validate(body, db,
                principal=Principal.from_current_user(user), current_user=user)
        if not same_source:
            assert validation.ok is False
            assert validation.error_type == routes.RLS_CROSS_SOURCE_MAPPING_ERROR_TYPE
            for invoke in (
                lambda: _explain(factory, ids, sql, persona_id=None),
                lambda: execute(factory, ids, sql),
            ):
                with pytest.raises(HTTPException) as failure:
                    await invoke()
                assert failure.value.status_code == 422
                assert failure.value.detail["error_type"] == validation.error_type
                assert failure.value.detail["message"] == validation.errors[0]
        else:
            assert validation.ok is True and validation.errors == []
            explanation = await _explain(factory, ids, sql, persona_id=None)
            assert explanation.security_rules_applied
            try:
                result = await execute(factory, ids, sql)
                assert float(result.rows[0]["total"]) == 10.5
                await _check_embed_mapping_grants(factory, schema, ids, user, monkeypatch)
            finally:
                await close_runtime_database()


async def _check_embed_mapping_grants(factory, schema, ids, human, monkeypatch):
    from src.api import routes
    from src.semantic.snapshot_resolver import reset_request_pins

    async def tenant_db(tenant_id):
        assert tenant_id == _TENANT
        async with factory() as db:
            db.info["tenant_id"] = tenant_id
            reset_request_pins()
            yield db

    def embed_user():
        return _build_user_from_payload({
            "sub": human.email, "tenant_id": _TENANT, "aud": "embed",
            "jti": str(uuid.uuid4()), "capabilities": ["query"], "role": "north",
            "project_ids": [str(ids.project)], "model_ids": [str(ids.model)],
        })

    async def grant(identity, region):
        async with factory() as db:
            await db.execute(
                text(f'INSERT INTO "{schema}".user_region_map VALUES (:user, :region)'),
                {"user": identity, "region": region},
            )
            await db.commit()

    app = FastAPI()
    app.include_router(routes.router)
    monkeypatch.setattr(routes._owner_db_session, "get_tenant_db", tenant_db)
    actor = embed_user()
    app.dependency_overrides[get_current_user] = lambda: actor
    await grant(embed_user_identity("another-tenant", human.email), "North")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def rows():
            response = await client.post("/execute", json={
                "model_id": str(ids.model), "protocol": "jdbc",
                "raw_query": (
                    "SELECT region_name, SUM(amount) AS total FROM fieldcompatmodel GROUP BY region_name"
                ),
            })
            assert response.status_code == 200, response.text
            return [
                (row["region_name"], Decimal(str(row["total"]))) for row in response.json()["rows"]
            ]

        assert await rows() == []
        async with factory() as db:
            await db.execute(
                text(f'UPDATE "{schema}".user_region_map SET region_name = :region WHERE user_id = :user'),
                {"user": human.email, "region": "South"},
            )
            await db.commit()
        await grant(embed_user_identity(_TENANT, human.email), "North")
        assert await rows() == [("North", Decimal("10.50"))]
        actor = embed_user()
        assert await rows() == [("North", Decimal("10.50"))]
        actor = human
        assert await rows() == [("South", Decimal("20.25"))]


_ALL = ["merchant", "region_code", "region_manager", "region_name"]
# Without the region manager, which column security takes away.
_SECURED = ["merchant", "region_code", "region_name"]
# The two dimensions on the persona's own list.
_LISTED = ["merchant", "region_name"]

# persona -> measure -> the dimensions it can be combined with, for the model
# with one fact table (False) and with two fact groups (True). A measure that
# is absent is not part of that persona's model.
_MATRIX = {
    False: {
        "no persona": {"amount": _ALL, "fee": _ALL, "net": _ALL},
        "no lists": {"amount": _ALL, "fee": _ALL, "net": _ALL},
        "dimension list": {"amount": _LISTED, "fee": _LISTED, "net": _LISTED},
        "measure list": {"amount": _ALL},
        "column security": {"amount": _SECURED},
        "row security": {"amount": _ALL, "fee": _ALL, "net": _ALL},
    },
    True: {
        "no persona": {"amount": _ALL, "fee": _ALL, "net": _ALL, "refund": _ALL},
        "no lists": {"amount": _ALL, "fee": _ALL, "net": _ALL, "refund": _ALL},
        "dimension list": {
            "amount": _LISTED, "fee": _LISTED, "net": _LISTED, "refund": _LISTED,
        },
        "measure list": {"amount": _ALL},
        "column security": {"amount": _SECURED, "refund": _SECURED},
        # Row security is applied per fact group (Bug-11305): the rule is
        # written on a payments field, so the refunds, which do not hold that
        # field, are answered without it.
        "row security": {"amount": _ALL, "fee": _ALL, "net": _ALL, "refund": _ALL},
    },
}

# What the removed rule answered differently. It compared the persona's lists
# of measure and dimension ids, and the columns its restricted tags mark, with
# the model; every other entry of ``_MATRIX`` is what it answered too.
#
# * Column security: it offered ``net`` with the three secured dimensions. It
#   judged a measure by its own column, and a calculated measure has none.
#   ``net`` is built from the fee, which the persona may not read, so the
#   router refuses every query that names it.
_CHANGED = {
    (False, "column security"): {"net": _SECURED},
    (True, "column security"): {"net": _SECURED},
}

_REFUSAL = {
    "error_code": "OBJECT_NOT_AVAILABLE",
    "message": (
        "One or more requested objects are not available for this query. "
        "They may not exist or may not be accessible with your current access."
    ),
}


async def _personas(factory, ids) -> dict[str, str]:
    return {
        "no lists": await _add_persona(factory, ids),
        "dimension list": await _add_persona(
            factory, ids,
            included_dimension_ids=[str(ids.d_merchant), str(ids.d_region_name)],
        ),
        "measure list": await _add_persona(
            factory, ids, included_measure_ids=[str(ids.m_amount)],
        ),
        "column security": await _add_persona(factory, ids, restricted_tag=True),
    }


@pytest.mark.parametrize("two_facts", [False, True], ids=["one fact", "two fact groups"])
async def test_each_personas_matrix_is_computed_over_its_own_model(two_facts):
    """The dimensions each measure can be combined with, for a caller with no
    persona, a persona with no lists, one with a list of dimensions, one with
    a list of measures, one under column security (a dimension column and a
    measure column), and one under row security."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, two_facts=two_facts)
        personas = await _personas(factory, ids)
        answers = {
            "no persona": _compatible(
                await _matrix(factory, ids, persona_id=None), ids,
            ),
        }
        for label, persona_id in personas.items():
            answers[label] = _compatible(
                await _matrix(factory, ids, persona_id=persona_id), ids,
            )
        answers["row security"] = _compatible(
            await _matrix(
                factory, ids, persona_id=personas["no lists"], roles=_NORTH,
            ),
            ids,
        )
        async with factory() as db:
            compiled = await compile_row_security(
                ids.model, Principal.from_current_user(_user(*_NORTH)), db,
            )
            unrestricted = await compile_row_security(
                ids.model, Principal.from_current_user(_user(*_ADMIN)), db,
            )

    # The caller of the "row security" answer really is under a rule, and the
    # other callers are not.
    assert has_active_rules(compiled)
    assert not has_active_rules(unrestricted)
    assert answers == _MATRIX[two_facts]
    # Every difference from the removed rule is a measure the router refuses
    # for that caller; nothing was added to any persona's answer.
    for (variant, label), removed in _CHANGED.items():
        if variant is two_facts:
            assert not set(removed) & set(answers[label])


async def test_a_field_outside_the_personas_model_is_answered_as_not_in_the_model():
    """Asked for by id, a measure or a dimension that binding leaves out of
    the persona's model is answered like an id the model does not hold: it is
    not named, and the answer has no reason of its own for access."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        personas = await _personas(factory, ids)
        result = await _matrix(
            factory, ids, persona_id=personas["column security"],
            asked_measures=[ids.m_amount, ids.m_fee, ids.m_net],
            asked_dimensions=[ids.d_region_name, ids.d_region_manager],
        )

    assert result.status == "incompatible"
    amount = result.measures[ids.m_amount]
    assert amount.name == "amount"
    assert sorted(amount.incompatible_dimensions) == [ids.d_region_manager]
    outside = amount.incompatible_dimensions[ids.d_region_manager]
    assert outside.code == "UNKNOWN_FIELD"
    assert outside.message == "One or more selected fields cannot be found in this model."
    assert sorted(outside.compatible_dimension_names) == _SECURED
    for measure_id in (ids.m_fee, ids.m_net):
        entry = result.measures[measure_id]
        assert entry.name is None
        assert entry.compatible_dimension_ids == []
        assert {issue.code for issue in entry.incompatible_dimensions.values()} == {
            "UNKNOWN_FIELD",
        }
        assert {
            issue.message for issue in entry.incompatible_dimensions.values()
        } == {"One or more selected fields cannot be found in this model."}


@pytest.mark.parametrize("two_facts", [False, True], ids=["one fact", "two fact groups"])
async def test_a_query_outside_the_personas_model_is_refused_by_binding_alone(two_facts):
    """A query that names a field outside the persona's model gets the persona
    check's own refusal, which says nothing about the field. Field
    compatibility adds no refusal and no message of its own."""
    cases = [
        ("dimension list", "region_manager", "amount"),
        ("measure list", "merchant", "fee"),
        ("measure list", "merchant", "net"),
        ("column security", "region_manager", "amount"),
        ("column security", "merchant", "fee"),
        ("column security", "merchant", "net"),
    ]
    allowed = [
        (None, "region_manager", "fee"),
        ("no lists", "region_manager", "net"),
        ("dimension list", "merchant", "net"),
        ("measure list", "region_manager", "amount"),
        ("column security", "region_name", "amount"),
    ]
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, two_facts=two_facts)
        personas = await _personas(factory, ids)
        refusals = {}
        validations = {}
        for label, dimension, measure in cases:
            with pytest.raises(HTTPException) as refused:
                await _explain(
                    factory, ids, _by(dimension, measure),
                    persona_id=personas[label],
                )
            refusals[(label, dimension, measure)] = (
                refused.value.status_code, refused.value.detail,
            )
            validated = await _validate(
                factory, ids, _by(dimension, measure), persona_id=personas[label],
            )
            validations[(label, dimension, measure)] = (
                validated.ok, validated.errors, validated.requested_measures,
                validated.requested_dimensions, validated.field_compatibility,
            )
        for label, dimension, measure in allowed:
            explained = await _explain(
                factory, ids, _by(dimension, measure),
                persona_id=personas[label] if label else None,
            )
            assert explained.field_compatibility is None, (label, dimension, measure)
        for key in ('"region_manager"', 'UPPER("region_manager")'):
            with pytest.raises(HTTPException) as denied:
                await _explain(
                    factory, ids, f'SELECT "merchant" FROM "{MODEL_SLUG}" ORDER BY {key}',
                    persona_id=personas["dimension list"],
                )
            assert (denied.value.status_code, denied.value.detail) == (403, _REFUSAL)

    assert refusals == {case: (403, _REFUSAL) for case in cases}
    # Validate shows the same refusal, in the same words, and names no field.
    assert validations == {
        case: (False, [_REFUSAL["message"]], [], [], None) for case in cases
    }


_M = f'"{MODEL_SLUG}"'
# Statements that read a column column security withholds (the fee or the
# region manager) without naming it as an output field.
_READS_A_WITHHELD_COLUMN = {
    "every field with an expression sort": (
        f'SELECT * FROM {_M} ORDER BY UPPER("region_manager") LIMIT 1'
    ),
    # Bug-13074: ``net`` aggregates the fee.
    "sort by a calculated measure": (
        f'SELECT "merchant", SUM("amount") FROM {_M} GROUP BY "merchant" ORDER BY "net"'
    ),
    "sort by the column": (
        f'SELECT "merchant", SUM("amount") FROM {_M} '
        f'GROUP BY "merchant", "region_manager" ORDER BY "region_manager"'
    ),
    "function in a filter": (
        f'SELECT "merchant", SUM("amount") FROM {_M} '
        f'WHERE UPPER("region_manager") = \'X\' GROUP BY "merchant"'
    ),
    "filter on the column": (
        f'SELECT "merchant", SUM("amount") FROM {_M} '
        f'WHERE "region_manager" = \'X\' GROUP BY "merchant"'
    ),
    "filter in another letter case": (
        f'SELECT merchant, SUM(amount) FROM {_M} '
        f'WHERE REGION_MANAGER = \'X\' GROUP BY merchant'
    ),
    "every field with a filter": (
        f'SELECT * FROM {_M} WHERE "region_manager" = \'X\''
    ),
    "arithmetic in a filter": (
        f'SELECT "merchant", SUM("amount") FROM {_M} '
        f'WHERE "fee" + 1 > 0 GROUP BY "merchant"'
    ),
    "sort by an aggregate of the column": (
        f'SELECT "merchant", SUM("amount") FROM {_M} '
        f'GROUP BY "merchant" ORDER BY SUM("fee")'
    ),
    "threshold on a dimension column": (
        f'SELECT "merchant", SUM("amount") AS a FROM {_M} '
        f'GROUP BY "merchant" HAVING MAX("region_manager") > \'A\''
    ),
    "function as the grain": (
        f'SELECT UPPER("region_manager"), SUM("amount") FROM {_M} '
        f'GROUP BY UPPER("region_manager")'
    ),
    "threshold on the column": (
        f'SELECT "merchant", SUM("amount") FROM {_M} '
        f'GROUP BY "merchant" HAVING SUM("fee") > 0'
    ),
    "derived table": (
        f'SELECT m."region_manager", m.a FROM (SELECT "region_manager", '
        f'SUM("amount") AS a FROM {_M} GROUP BY "region_manager") AS m'
    ),
    "window function": (
        f'SELECT "merchant", SUM("amount"), RANK() OVER (ORDER BY SUM("fee")) '
        f'FROM {_M} GROUP BY "merchant"'
    ),
}
# Plain and advanced SQL over the columns column security leaves.
_READS_SCOPED_COLUMNS = {
    "every field with an expression sort": (
        f'SELECT * FROM {_M} ORDER BY UPPER("merchant") LIMIT 1'
    ),
    "filter and sort": (
        f'SELECT "merchant", SUM("amount") FROM {_M} '
        f'WHERE "region_name" = \'North\' GROUP BY "merchant" ORDER BY SUM("amount")'
    ),
    "threshold": (
        f'SELECT "merchant", SUM("amount") FROM {_M} '
        f'GROUP BY "merchant" HAVING SUM("amount") > 0'
    ),
    "derived table": (
        f'SELECT m."merchant", m.a FROM (SELECT "merchant", '
        f'SUM("amount") AS a FROM {_M} GROUP BY "merchant") AS m'
    ),
    "window function": (
        f'SELECT "merchant", SUM("amount"), RANK() OVER (ORDER BY SUM("amount")) '
        f'FROM {_M} GROUP BY "merchant"'
    ),
}


async def test_a_calculated_field_over_a_withheld_column_fails_at_binding():
    """Constitution 1.3a / 1.27: a calculated attribute or calculated dimension
    is a calculation over the scoped model. Built over the region manager,
    which column security withholds, it is not in the persona's model: a query
    that names it fails at binding with the refusal for a field that does not
    exist, and it is not in the persona's field list. The same kinds built
    over the region name bind for that persona."""
    import src.api.routes as routes

    withheld = ["manager_initial", "manager_upper"]
    clean = ["name_initial", "name_upper"]
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, calculated_fields=True)
        personas = await _personas(factory, ids)
        secured = personas["column security"]
        refusals = {}
        for name in withheld:
            await _explain(factory, ids, _by(name), persona_id=None)
            with pytest.raises(HTTPException) as refused:
                await _explain(factory, ids, _by(name), persona_id=secured)
            refusals[name] = (refused.value.status_code, refused.value.detail)
        for name in clean:
            await _explain(factory, ids, _by(name), persona_id=secured)
        routes._field_surface_cache.clear()
        async with factory() as db:
            db.info["tenant_id"] = _TENANT
            model = await db.get(Model, ids.model)
            persona = await db.get(Persona, uuid.UUID(secured))
            surface, _ = await routes.persona_field_surface(
                db, current_user=_user(*_ADMIN), model=model, persona=persona,
            )
            listed = set(surface.dimension_names)
            await db.rollback()
    assert refusals == {name: (403, _REFUSAL) for name in withheld}
    assert not set(withheld) & listed
    assert set(clean) <= listed


async def test_a_statement_reading_a_withheld_column_fails_at_binding():
    """Constitution 1.3a: every statement binds over the persona's scoped model.
    A statement that reads a withheld column in any clause, advanced SQL
    included, fails at binding with the refusal for a field that does not
    exist: under row security, without it, and for a persona that skips row
    security (Bug-7044), so no route chosen later can serve it. The same
    statements bind for a caller without the persona, and advanced SQL over
    the scoped columns is not refused because it is advanced."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, two_facts=False)
        personas = await _personas(factory, ids)
        callers = {
            "column security": (personas["column security"], _ADMIN),
            "column and row security": (personas["column security"], _NORTH),
            "column security, row security skipped": (
                await _add_persona(
                    factory, ids, restricted_tag=True, bypass_row_security=True,
                ),
                _NORTH,
            ),
        }
        refusals = {}
        for shape, sql in _READS_A_WITHHELD_COLUMN.items():
            await _explain(factory, ids, sql, persona_id=None)
            for caller, (persona_id, roles) in callers.items():
                with pytest.raises(HTTPException) as refused:
                    await _explain(
                        factory, ids, sql, persona_id=persona_id, roles=roles,
                    )
                refusals[(shape, caller)] = (
                    refused.value.status_code, refused.value.detail,
                )
        for sql in _READS_SCOPED_COLUMNS.values():
            await _explain(factory, ids, sql, persona_id=personas["column security"])
    assert refusals == {
        (shape, caller): (403, _REFUSAL)
        for shape in _READS_A_WITHHELD_COLUMN for caller in callers
    }


async def test_a_refusal_for_a_missing_join_suggests_the_personas_own_dimensions():
    """The campaign table is joined to nothing, so no measure can be combined
    with its dimension. The refusal names the two fields the caller wrote and
    suggests the dimensions of the caller's own model: all of them with no
    persona, the ones on its list for a persona with a list of dimensions."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, unjoined_table=True)
        listed = await _add_persona(
            factory, ids,
            included_dimension_ids=[
                str(ids.d_merchant), str(ids.d_region_name), str(ids.d_campaign),
            ],
        )
        refusals = {}
        for label, persona_id in (("no persona", None), ("dimension list", listed)):
            with pytest.raises(HTTPException) as refused:
                await _explain(
                    factory, ids, _by("campaign_name"), persona_id=persona_id,
                )
            assert refused.value.status_code == 422
            detail = refused.value.detail
            assert detail["error_type"] == "field_compatibility"
            (issue,) = detail["field_compatibility"]["issues"]
            assert issue["code"] == "NO_JOIN_PATH"
            assert (issue["measure_name"], issue["dimension_name"]) == (
                "amount", "campaign_name",
            )
            refusals[label] = sorted(issue["compatible_dimension_names"])

    assert refusals == {"no persona": _ALL, "dimension list": _LISTED}


@pytest.mark.parametrize("narrowing", ["dimension list", "column security"])
async def test_a_table_joined_to_nothing_does_not_take_the_personas_fields_away(narrowing):
    """Bug-11085. The campaign table is joined to nothing. A persona whose
    narrowed model holds its dimension got no field list at all (the narrowed
    whole-model listing was refused). It keeps every field that can be queried;
    the campaign cannot be combined with the measure, as for any caller."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, unjoined_table=True)
        if narrowing == "dimension list":
            persona_id = await _add_persona(
                factory, ids,
                included_dimension_ids=[
                    str(ids.d_merchant), str(ids.d_region_name), str(ids.d_campaign),
                ],
            )
            expected = _LISTED
        else:
            persona_id = await _add_persona(factory, ids, restricted_tag=True)
            expected = _SECURED
        result = await _matrix(factory, ids, persona_id=persona_id)

    assert _compatible(result, ids)["amount"] == expected


@asynccontextmanager
async def _catalogue_client(factory, user=None, *, authenticate=False):
    from unittest.mock import patch

    import httpx

    from shared.auth.middleware import get_current_user
    from src.api import drill_routes, headless, routes
    from src.main import app

    async def tenant_db(_tenant_id):
        async with factory() as db:
            db.info["tenant_id"] = _TENANT
            yield db

    with (
        patch.object(headless, "get_tenant_db", tenant_db),
        patch.object(drill_routes, "get_tenant_db", tenant_db),
        patch.object(routes._owner_db_session, "get_tenant_db", tenant_db),
        patch.dict(app.dependency_overrides, {} if authenticate else {
            get_current_user: lambda: user or _user(*_ADMIN),
        }),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client


async def test_persona_requirement_applies_to_queries_and_field_discovery():
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        analyst_id = await _add_persona(
            factory, ids, audience_roles=["analyst"], included_measure_ids=[str(ids.m_amount)],
        )
        viewer = _user("viewer", "north")
        tenant_admin = _user("tenant_admin", "north")
        tenant_admin.user_id = tenant_admin.email = "admin@fieldcompat.test"
        modeller = _user("member", "north")
        modeller.user_id = modeller.email = "modeller@fieldcompat.test"
        async with factory() as db:
            technical = Persona(
                model_id=ids.model, slug="technical", name="Technical",
                audience_roles=[MODEL_TECHNICAL_ROLE], is_builtin_technical=True, includes_hidden_columns=True,
            )
            db.add_all([
                technical,
                UserAccessBinding(user_identity=viewer.user_id, project_id=ids.project,
                                  role="viewer", source="manual"),
                UserAccessBinding(user_identity=modeller.user_id, project_id=ids.project,
                                  model_id=ids.model, role="modeler", source="manual"),
            ])
            await db.commit()
            technical_id = str(technical.id)

        path = f"/api/v1/models/{ids.model}/field-surface"
        body = {
            "model_id": str(ids.model), "protocol": "jdbc",
            "raw_query": f'SELECT SUM("amount") AS total FROM "{MODEL_SLUG}"',
        }

        for user in (viewer, tenant_admin):
            async with _catalogue_client(factory, user) as client:
                available = await client.get(path)
                assert available.status_code == 200, available.text
        async with factory.begin() as db:
            (await db.get(Model, ids.model)).require_persona = True
        for user in (viewer, tenant_admin):
            async with _catalogue_client(factory, user) as client:
                for persona_id in (None, analyst_id, technical_id):
                    persona = {"persona_id": persona_id} if persona_id else {}
                    for response in (
                        await client.get(path, params=persona),
                        await client.post("/api/v1/execute", json={**body, **persona}),
                    ):
                        assert response.status_code == 403, response.text
                        assert response.json()["detail"]["error_code"] == "PERSONA_ASSIGNMENT_REQUIRED"

        async with _catalogue_client(factory, tenant_admin) as client:
            headers = {
                "X-Tessallite-Simulate-Principal": modeller.user_id,
                "X-Tessallite-Simulate-Roles": f"{MODEL_TECHNICAL_ROLE},north",
            }
            for endpoint in ("execute", "explain"):
                response = await client.post(f"/api/v1/{endpoint}", json=body, headers=headers)
                assert response.status_code == 403, response.text

        # Physical lineage follows the resolved persona and the authoring
        # entitlement, whether the persona was selected or resolved.
        disclosure = {"include_physical_disclosure": "true"}
        for user, expected_persona, physical in (
            (_user("viewer", "analyst", "north"), analyst_id, False),
            (_user(MODEL_TECHNICAL_ROLE, "north"), technical_id, False),
            (modeller, technical_id, True),
            (_user("tenant_admin", "analyst", "north"), analyst_id, False),
            (_user("tenant_admin", MODEL_TECHNICAL_ROLE, "north"), technical_id, True),
        ):
            async with _catalogue_client(factory, user) as client:
                available = await client.get(path, params=disclosure)
                assert available.status_code == 200, available.text
                assert available.json()["persona_id"] == expected_persona
                assert available.json()["physical_metadata_disclosed"] is physical
                result = await client.post("/api/v1/execute", json=body)
                assert result.status_code == 200, result.text
                assert float(result.json()["rows"][0]["total"]) == 10.5
        async with _catalogue_client(factory, modeller) as client:
            chosen = await client.get(path, params={**disclosure, "persona_id": analyst_id})
            assert chosen.status_code == 200, chosen.text
            assert chosen.json()["persona_id"] == analyst_id
            assert chosen.json()["physical_metadata_disclosed"] is False
            unrequested = await client.get(path)
            assert unrequested.json()["physical_metadata_disclosed"] is False

        async with factory.begin() as db:
            db.add(UserAccessBinding(
                user_identity=tenant_admin.user_id, project_id=ids.project, role="admin", source="manual",
            ))
        async with _catalogue_client(factory, tenant_admin) as client:
            result = await client.get(path)
            assert result.status_code == 200, result.text
            assert result.json()["persona_id"] == technical_id
            result = await client.post("/api/v1/execute", json=body)
            assert result.status_code == 200, result.text
            assert float(result.json()["rows"][0]["total"]) == 10.5


async def test_kpi_service_binds_and_executes_the_default_persona_of_its_model():
    from shared.middleware.internal_bypass import internal_request_headers

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory.begin() as db:
            (await db.get(Model, ids.model)).require_persona = True
            technical = Persona(
                model_id=ids.model, slug="technical", name="Technical", is_builtin_technical=True, includes_hidden_columns=True,
                audience_roles=[MODEL_TECHNICAL_ROLE], no_measure_access=True,
            )
            db.add_all([
                technical,
                RowSecurityRule(
                    model_id=ids.model, name="published north rows",
                    dimension_path="region_code", rule_type="role_predicate",
                    predicate_expression="in('region_code', 'N')",
                    applies_to_roles=["*"], is_enabled=True,
                ),
            ])
            await db.flush()
            technical_id = str(technical.id)
        sql = f'SELECT SUM("amount") AS total FROM "{MODEL_SLUG}"'
        body = {"model_id": str(ids.model), "client_kind": "kpi", "protocol": "jdbc", "raw_query": sql}

        def authorization(model_id):
            token = create_service_access_token(
                principal=KPI_SNAPSHOT_PRINCIPAL, tenant_id=_TENANT,
                role=KPI_EVALUATOR_ROLE, kpi_model_id=model_id,
            )
            return {"Authorization": f"Bearer {token}"}

        token_headers = authorization(ids.model)
        internal_headers = {**token_headers, **internal_request_headers()}
        async with _catalogue_client(factory, authenticate=True) as client:
            for endpoint, request in (
                ("execute", body), ("explain", body),
                ("explain/batch", {"model_id": str(ids.model), "statements": [sql], "client_kind": "kpi"}),
            ):
                path = f"/api/v1/{endpoint}"
                result = await client.post(path, json=request, headers=internal_headers)
                assert result.status_code == 200, result.text
                if endpoint == "execute":
                    assert float(result.json()["rows"][0]["total"]) == 10.5
                if endpoint == "explain/batch":
                    assert result.json()["verdicts"] == [True]
                for rejected_headers, rejected_request in (
                    (token_headers, request),
                    ({**authorization(uuid.uuid4()), **internal_request_headers()}, request),
                    (internal_headers, {**request, "persona_id": technical_id}),
                ):
                    refused = await client.post(path, json=rejected_request, headers=rejected_headers)
                    assert refused.status_code == 403, refused.text
async def test_catalogue_glossary_descriptions_require_all_attachments_to_bind():
    """Keep an admitted hierarchy while curating its backing column and glossary text."""
    from shared.auth.middleware import CurrentEmbedUser

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, catalogue=True)
        async with factory() as db:
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = {
                **version.snapshot_json,
                "columns": [
                    {**column, "is_hidden": True}
                    if column["id"] == str(ids.c_reg_manager) else column
                    for column in version.snapshot_json["columns"]
                ],
                "glossary_entries": [
                    {"status": "approved", "definition": "Sales total", "attachments": [
                        {"target_type": "measure", "target_id": str(ids.m_amount)},
                    ]},
                    {"status": "approved", "definition": "Region and manager", "attachments": [
                        {"target_type": "dimension", "target_id": str(ids.d_region_name)},
                        {"target_type": "column", "target_id": str(ids.c_reg_manager)},
                    ]},
                ],
            }
            await db.commit()

        clear = await _add_persona(factory, ids, slug="technical", is_builtin_technical=True, includes_hidden_columns=True)
        restricted = await _add_persona(factory, ids, restricted_tag=True)
        curated = await _add_persona(factory, ids)
        async with _catalogue_client(factory) as client:
            path = f"/api/v1/models/{ids.model}/field-surface"
            params = {
                "include_glossary_descriptions": "true",
                "expected_deployed_version_id": str(ids.version),
            }
            visible_dimensions = {
                str(ids.d_region_name): "Region and manager",
                str(ids.d_region_manager): "Region and manager",
            }
            for persona, dimensions, hierarchy_visible in (
                (clear, visible_dimensions, True), (restricted, {}, False), (curated, {}, True),
            ):
                response = await client.get(path, params={**params, "persona_id": persona})
                assert response.status_code == 200, response.text
                catalogue = response.json()
                assert (str(ids.hierarchy) in catalogue["hierarchies"]) == hierarchy_visible
                assert (str(ids.c_reg_manager) in catalogue["columns"]) == (persona == clear)
                assert catalogue["glossary_descriptions"] == {
                    "dimensions": dimensions, "measures": {str(ids.m_amount): "Sales total"},
                }
            stale = await client.get(path, params={**params, "expected_deployed_version_id": str(uuid.uuid4())})
            assert stale.status_code == 409, stale.text

        embed = CurrentEmbedUser(
            user_id="embedded-reader", tenant_id=_TENANT, email="embed@example.test",
            persona_id=restricted, model_ids=[str(ids.model)], capabilities=["explore"], rls_role="north",
        )
        async with _catalogue_client(factory, user=embed) as client:
            response = await client.get(path, params={**params, "include_hidden": "true"})
            assert response.status_code == 200, response.text
            assert response.json()["persona_id"] == restricted
            assert str(ids.c_reg_manager) not in response.json()["columns"]
            assert response.json()["glossary_descriptions"] == {
                "dimensions": {}, "measures": {str(ids.m_amount): "Sales total"},
            }
            denied_switch = await client.get(
                path, params={**params, "include_hidden": "true", "persona_id": clear},
            )
            assert denied_switch.status_code == 403, denied_switch.text
            embed.capabilities = ["query"]
            denied = await client.get(path, params=params)
            assert denied.status_code == 403, denied.text


async def test_hierarchy_uda_metadata_requires_a_standalone_persona_field():
    """Bug-14540: a permitted hierarchy does not grant its optional caption column."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, calculated_fields=True, catalogue=True)
        standalone_measure_id = uuid.uuid4()
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.model)
            leaf = await db.scalar(select(HierarchyLevel).where(
                HierarchyLevel.hierarchy_id == ids.hierarchy, HierarchyLevel.ordinal == 1,
            ))
            leaf.key_attribute_id = ids.a_name_initial
            leaf.key_attribute_source = "user_defined_attribute"
            db.add(HierarchyLevelAttribute(
                level_id=leaf.id, attribute_id=ids.c_reg_manager,
                attribute_source="physical_column", role="display",
            ))
            # Excluding a declared dimension also excludes the level that
            # shares its key. A standalone measure has its own allow-list.
            await db.delete(await db.scalar(select(Dimension).where(
                Dimension.user_defined_attribute_id == ids.a_name_initial,
            )))
            db.add(Measure(
                id=standalone_measure_id, model_id=ids.model, name="initial_count",
                user_defined_attribute_id=ids.a_name_initial, measure_type="standard",
                default_agg="count", data_type="bigint",
            ))
            await db.flush()
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)
            await db.commit()

        scope = {
            "included_hierarchy_ids": [str(ids.hierarchy)],
            "included_dimension_ids": [str(ids.d_region_name), str(ids.d_region_manager)],
        }
        hierarchy_only = await _add_persona(factory, ids, **scope, included_measure_ids=[str(ids.m_amount)])
        with_standalone = await _add_persona(
            factory, ids, **scope, included_measure_ids=[str(ids.m_amount), str(standalone_measure_id)],
        )
        without_caption = await _add_persona(
            factory, ids, **scope, included_measure_ids=[str(ids.m_amount), str(standalone_measure_id)],
            restricted_tag=True,
        )
        async with _catalogue_client(factory) as client:
            path = f"/api/v1/models/{ids.model}/field-surface"
            for persona, expected, caption_visible in (
                (hierarchy_only, [], True),
                (with_standalone, [str(ids.a_name_initial)], True),
                (without_caption, [str(ids.a_name_initial)], False),
            ):
                response = await client.get(path, params={"persona_id": persona})
                assert response.status_code == 200, response.text
                assert response.json()["hierarchies"] == [str(ids.hierarchy)]
                assert response.json()["user_defined_attributes"] == expected
                assert (str(ids.c_reg_manager) in response.json()["columns"]) == caption_visible

            members = await client.post("/api/v1/execute", json={
                "model_id": str(ids.model), "protocol": "jdbc", "persona_id": hierarchy_only,
                "force_route": "source", "client_kind": "hierarchy_preview",
                "raw_query": (
                    f'SELECT DISTINCT "Geography.Region", "Geography.Manager" FROM "{MODEL_SLUG}"'
                ),
            })
            assert members.status_code == 200, members.text
            assert {
                (row["Geography.Region"], row["Geography.Manager"]) for row in members.json()["rows"]
            } == {("North", "N"), ("South", "S")}


async def test_headless_and_drill_catalogues_use_published_persona_fields():
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, calculated_fields=True, catalogue=True)
        persona_id = await _add_persona(
            factory, ids, restricted_tag=True,
            included_measure_ids=[str(ids.m_amount), str(ids.m_fee), str(ids.m_net)],
            included_dimension_ids=[str(ids.d_merchant), str(ids.d_region_code),
                                    str(ids.d_region_name), str(ids.d_region_manager)],
            included_hierarchy_ids=[str(ids.hierarchy)],
        )
        async with factory() as db:
            model = await db.get(Model, ids.model)
            model.display_name = "Unpublished model title"
            model.description = "Unpublished model description"
            (await db.get(Measure, ids.m_amount)).name = "draft_amount"
            (await db.get(Measure, ids.m_net)).expression = 'measure("amount")'
            viewer = _user("viewer")
            db.add(UserAccessBinding(
                user_identity=viewer.user_id, project_id=ids.project, role="viewer", source="manual",
            ))
            (await db.get(Dimension, ids.d_merchant)).name = "draft_merchant"
            (await db.get(HierarchyDefinition, ids.hierarchy)).name = "Draft geography"
            await db.commit()

        model_path = f"/api/v1/headless/models/{ids.model}"
        body = {"grouping_levels": [{"column": "region_name", "value": "North", "op": "eq"}]}
        surface_path = f"/api/v1/models/{ids.model}/field-surface"
        expression_params = {"include_measure_expressions": "true"}
        async with _catalogue_client(factory, viewer) as client:
            response = await client.get(surface_path, params=expression_params)
            assert response.status_code == 200, response.text
            assert str(ids.m_net) in response.json()["measures"]
            assert response.json()["measure_expressions"] == {}
            # The viewer sees the relationship, never its physical endpoints.
            response = await client.get(f"{model_path}/joins")
            assert response.status_code == 200, response.text
            viewer_join, = response.json()
            assert viewer_join["cardinality"] == "many_to_one"
            assert {
                viewer_join[f"{side}_{suffix}"]
                for side in ("left", "right") for suffix in ("table_id", "column_id", "column_name")
            } == {None}

        async with _catalogue_client(factory) as client:
            response = await client.get(surface_path, params=expression_params)
            assert response.status_code == 200, response.text
            assert response.json()["measure_expressions"] == {
                str(ids.m_net): 'measure("amount") - measure("fee")'
            }
            restricted = await client.get(surface_path, params={**expression_params, "persona_id": persona_id})
            assert restricted.status_code == 200, restricted.text
            assert set(restricted.json()["measures"]) == {str(ids.m_amount)}
            assert restricted.json()["measure_expressions"] == {}
            model = await client.get(model_path, params={"project_id": str(ids.project)})
            assert model.status_code == 200, model.text
            assert model.json()["display_name"] == "Field compatibility model"
            assert model.json()["description"] is None
            assert (await client.get(model_path, params={"project_id": str(uuid.uuid4())})).status_code == 404
            measures = await client.get(f"{model_path}/measures", params={"persona_id": persona_id})
            assert measures.status_code == 200, measures.text
            assert [(m["name"], m["aggregation_type"]) for m in measures.json()] == [("amount", "sum")]
            dimensions = await client.get(f"{model_path}/dimensions", params={"persona_id": persona_id})
            assert dimensions.status_code == 200, dimensions.text
            assert {(d["name"], d["data_type"]) for d in dimensions.json()} == {
                ("merchant", "text"), ("region_code", "text"), ("region_name", "text"),
            }
            for family, expected in (("hierarchies", "Geography"), ("joins", "many_to_one")):
                key = "name" if family == "hierarchies" else "cardinality"
                full = await client.get(f"{model_path}/{family}")
                scoped = await client.get(f"{model_path}/{family}", params={"persona_id": persona_id})
                assert full.status_code == scoped.status_code == 200
                assert [row[key] for row in full.json()] == [expected]
                if family == "hierarchies":
                    assert full.json()[0]["level_names"] == ["Region", "Manager"]
                    assert scoped.json() == []
                else:
                    full_join, = full.json()
                    scoped_join, = scoped.json()
                    assert full_join["left_column_name"] == full_join["right_column_name"] == "region_code"
                    assert scoped_join["id"] == full_join["id"]
                    assert scoped_join["cardinality"] == "many_to_one"
                    for side in ("left", "right"):
                        for suffix in ("table_id", "column_id", "column_name"):
                            assert scoped_join[f"{side}_{suffix}"] is None
            assert (await client.get(f"{model_path}/aggregates")).status_code == 404

            async with factory() as db:
                await db.delete(await db.get(Measure, ids.m_amount))
                await db.commit()
            drill_path = f"/api/v1/measures/{ids.m_amount}/drill-options"
            full = await client.post(drill_path, json=body)
            scoped = await client.post(drill_path, json={**body, "persona_id": persona_id})
            assert full.status_code == scoped.status_code == 200
            assert [h["hierarchy_name"] for h in full.json()["hierarchies"]] == ["Geography"]
            assert scoped.json() == {"hierarchies": []}

            allowed_null = await client.post(drill_path, json={
                "grouping_levels": [{"column": "region_name", "value": None}],
                "persona_id": persona_id,
            })
            assert allowed_null.status_code == 200, allowed_null.text
            refusals = []
            for column in ("region_manager", "nonexistent_dimension"):
                for field, value in (
                    ("filters", [{"column": column, "value": "North"}]),
                    ("grouping_levels", [{"column": column, "value": "North"}]),
                    ("grouping_alternatives", [[{"column": column, "value": "North"}]]),
                ):
                    refused = await client.post(drill_path, json={field: value, "persona_id": persona_id})
                    assert refused.status_code == 403, refused.text
                    assert refused.json()["detail"]["error_code"] == "OBJECT_NOT_AVAILABLE"
                    refusals.append(refused.json())
            assert all(result == refusals[0] for result in refusals)

            secured_fee = f"/api/v1/measures/{ids.m_fee}/drill-options"
            assert (await client.post(secured_fee, json={**body, "persona_id": persona_id})).status_code == 403

        await _explain(factory, ids, _by("merchant"), persona_id=persona_id)


async def test_headless_query_filters_pages_and_identifies_answers_over_the_persona_model():
    """Bug-14400, Bug-13900, Bug-13899: the REST query filters on a measure
    value through the add-in's contract, bound over the persona's model; pages
    follow an order every page repeats; and an answer's id belongs to its
    caller and persona."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory.begin() as db:
            await db.execute(text(
                f'INSERT INTO "{schema}"."fact_payment" VALUES '
                "('S', 'Delta', 10.50, 1), ('N', 'Gamma', 10.50, 1)"
            ))
            for rule in (await db.scalars(select(RowSecurityRule))).all():
                rule.is_enabled = False
        persona_id = await _add_persona(
            factory, ids, restricted_tag=True,
            included_measure_ids=[str(ids.m_amount), str(ids.m_fee)],
            included_dimension_ids=[str(ids.d_merchant)],
        )
        admin = _user(*_ADMIN)
        colleague = _user(*_ADMIN)
        colleague.user_id = colleague.email = "colleague@fieldcompat.test"

        def body(**fields):
            return {
                "project_id": str(ids.project), "model_id": str(ids.model),
                "measures": ["amount"], "dimensions": ["merchant"], **fields,
            }

        def above(measure_id, value):
            return [{"measure_id": str(measure_id), "operator": "gt", "value": value,
                     "effective_aggregation": "sum"}]

        async with _catalogue_client(factory, admin) as client:
            async def query(payload, status=200):
                response = await client.post("/api/v1/headless/query", json=payload)
                assert response.status_code == status, response.text
                return response.json()

            scoped = await query(body(persona_id=persona_id, measure_filters=above(ids.m_amount, 15)))
            assert scoped["rows"] == [{"merchant": "Beta", "amount": 20.25}]
            # The fee is withheld from the persona by column security, so a
            # filter on it fails at binding; the full model can filter on it.
            await query(body(persona_id=persona_id, measure_filters=above(ids.m_fee, 1.5)), status=422)
            full = await query(body(measure_filters=above(ids.m_fee, 1.5)))
            assert full["rows"] == [{"merchant": "Beta", "amount": 20.25}]

            await query(body(persona_id=persona_id, limit=2, offset=2), status=422)
            ordered = body(persona_id=persona_id, limit=2, order_by=[{"field": "amount", "direction": "desc"}])
            first = await query(ordered)
            second = await query({**ordered, "offset": 2})
            assert [row["merchant"] for row in first["rows"]] == ["Beta", "Alpha"]
            assert first["has_more"] and not first["complete"]
            assert [row["merchant"] for row in second["rows"]] == ["Delta", "Gamma"]
            assert second["complete"]

            repeat = await query(ordered)
            unscoped = await query({**ordered, "persona_id": None})
            assert unscoped["rows"] == first["rows"]
            assert repeat["query_id"] == first["query_id"]
            assert len({first["query_id"], second["query_id"], unscoped["query_id"]}) == 3

        async with _catalogue_client(factory, colleague) as client:
            response = await client.post("/api/v1/headless/query", json=ordered)
            assert response.status_code == 200, response.text
            assert response.json()["rows"] == first["rows"]
            assert response.json()["query_id"] != first["query_id"]

        # Bug-18897: one caller, one persona, one rule. Only the rows that the
        # rule permits decide whether two answers may share an id.
        async with _catalogue_client(factory, _user(*_ADMIN, "north")) as client:
            answers = {}
            for region, merchants in (("N", {"Alpha", "Gamma"}), ("S", {"Beta", "Delta"})):
                async with factory.begin() as db:
                    rule = await db.scalar(select(RowSecurityRule).where(RowSecurityRule.model_id == ids.model))
                    rule.is_enabled = True
                    rule.predicate_expression = f"in('region_code', '{region}')"
                replies = [await client.post("/api/v1/headless/query", json=ordered) for _ in range(2)]
                assert [reply.status_code for reply in replies] == [200, 200], replies[0].text
                assert {row["merchant"] for row in replies[0].json()["rows"]} == merchants
                query_id, repeated = (reply.json()["query_id"] for reply in replies)
                assert query_id == repeated
                answers[region] = query_id
            assert answers["N"] != answers["S"]


async def test_sql_detail_and_grouped_rows_agree_across_transports():
    from src.api import routes

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory.begin() as db:
            await db.execute(text(
                f'INSERT INTO "{schema}"."fact_payment" VALUES (\'N\', \'Alpha\', 3, 1)'
            ))

        async with _catalogue_client(factory) as client:
            for protocol in ("jdbc", "mcp"):
                routes._cache.clear()
                detail = await client.post("/api/v1/execute", json={
                    "model_id": str(ids.model), "protocol": protocol,
                    "raw_query": f'SELECT merchant FROM "{MODEL_SLUG}" ORDER BY merchant',
                })
                assert detail.status_code == 200, (protocol, detail.text)
                assert detail.json()["rows"] == [
                    {"merchant": "Alpha"}, {"merchant": "Alpha"}, {"merchant": "Beta"},
                ]
                # Every selected field has pinned source lineage, so the MCP
                # disclosure check releases the grouped rows as it does the
                # detail rows.
                grouped = await client.post("/api/v1/execute", json={
                    "model_id": str(ids.model), "protocol": protocol,
                    "raw_query": (
                        f'SELECT merchant, SUM(amount) AS total, COUNT(*) AS n FROM "{MODEL_SLUG}" '
                        'GROUP BY merchant ORDER BY merchant'
                    ),
                })
                assert grouped.status_code == 200, (protocol, grouped.text)
                assert [
                    (row["merchant"], Decimal(str(row["total"])), row["n"]) for row in grouped.json()["rows"]
                ] == [("Alpha", Decimal("13.50"), 2), ("Beta", Decimal("20.25"), 1)]


async def test_jdbc_disambiguated_relations_with_different_personas_are_refused():
    from shared.middleware.internal_bypass import internal_request_headers

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        first = await _add_persona(factory, ids)
        second = await _add_persona(factory, ids)
        aliases = {"workspace_sales": MODEL_SLUG, "workspace_finance": MODEL_SLUG}
        async with _catalogue_client(factory) as client:
            response = await client.post("/api/v1/execute", headers=internal_request_headers(), json={
                "model_id": str(ids.model), "protocol": "jdbc", "persona_id": first,
                "raw_query": "SELECT a.merchant FROM workspace_sales a CROSS JOIN workspace_finance b",
                "relation_aliases": aliases,
                "jdbc_relation_scopes": {
                    "workspace_sales": (str(ids.model), first, False),
                    "workspace_finance": (str(ids.model), second, False),
                },
            })
            assert response.status_code == 422, response.text
            assert response.json()["detail"]["sqlstate"] == "0A000"
            assert "one model and persona scope" in response.json()["detail"]["message"]


async def test_embed_capabilities_separate_catalogue_and_execution():
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path
    from unittest.mock import AsyncMock, patch

    from httpx import HTTPStatusError
    from src.api import headless

    client_path = Path(__file__).resolve().parents[4] / "mcp-server" / "src" / "client.py"
    spec = spec_from_file_location("mcp_headless_client", client_path)
    mcp_module = module_from_spec(spec)
    spec.loader.exec_module(mcp_module)

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, catalogue=True)
        async with factory() as db:
            other_project = uuid.uuid4()
            db.add(Project(id=other_project, slug="unrelated", display_name="Unrelated"))
            await db.flush()
            db.add(Model(
                project_id=other_project, slug="other-model", display_name="Other model",
                seed="other-model", deployed_version_id=ids.version,
            ))
            await db.commit()

        model_path = f"/api/v1/headless/models/{ids.model}"
        query_body = {
            "model_id": str(ids.model), "protocol": "mcp",
            "raw_query": f'SELECT SUM("amount") AS "amount" FROM "{MODEL_SLUG}"',
        }
        for capability in ("query", "explore"):
            user = _build_user_from_payload({
                "aud": "embed", "tenant_id": _TENANT, "sub": "embedded viewer",
                "capabilities": [capability], "role": "north",
            })
            async with _catalogue_client(factory, user) as client:
                mcp = mcp_module.TessalliteClient(
                    "http://test", "http://test", "http://test",
                    auth=SimpleNamespace(headers=AsyncMock(return_value={})),
                )
                mcp._http = client
                project = str(ids.project)
                model = str(ids.model)
                if capability == "query":
                    assert (await client.get("/api/v1/headless/models")).status_code == 403
                    assert (await client.get(model_path, params={"project_id": project})).status_code == 403
                    for family in ("measures", "dimensions", "hierarchies", "joins"):
                        assert (await client.get(f"{model_path}/{family}")).status_code == 403
                    with pytest.raises(HTTPStatusError) as catalogue_denial:
                        await mcp.list_models(project)
                    assert catalogue_denial.value.response.status_code == 403
                    mismatch = await client.post("/api/v1/execute", json=query_body,
                                                 params={"project_id": str(other_project)})
                    assert mismatch.status_code == 404
                    result = await client.post("/api/v1/execute", json=query_body,
                                               params={"project_id": project})
                    assert result.status_code == 200, result.text
                    assert Decimal(str(result.json()["rows"][0]["amount"])) == Decimal("10.50")
                    mcp_result = await mcp.execute_query(project, model, query_body["raw_query"])
                    assert Decimal(str(mcp_result["rows"][0]["amount"])) == Decimal("10.50")
                else:
                    with patch.object(headless, "require_deployed_shape",
                                      wraps=headless.require_deployed_shape) as load_publication:
                        for spelling in (project, project.upper(), ids.project.hex):
                            listing = await client.get("/api/v1/headless/models", params={"project_id": spelling})
                            assert listing.status_code == 200, listing.text
                            assert [model["id"] for model in listing.json()] == [str(ids.model)]
                        assert [call.args[0].id for call in load_publication.await_args_list] == [ids.model] * 3
                    detail = await client.get(model_path, params={"project_id": ids.project.hex})
                    assert detail.status_code == 200
                    assert [item["id"] for item in await mcp.list_models(project)] == [model]
                    for family in ("measures", "dimensions", "hierarchies", "joins"):
                        result = await client.get(f"{model_path}/{family}")
                        assert result.status_code == 200, result.text
                        assert result.json()
                    denied = await client.post("/api/v1/execute", json=query_body,
                                               params={"project_id": project})
                    assert denied.status_code == 403
                    with pytest.raises(HTTPStatusError) as execute_denial:
                        await mcp.execute_query(project, model, query_body["raw_query"])
                    assert execute_denial.value.response.status_code == 403


@pytest.mark.parametrize("publication", ["undeployed", "empty", "malformed"])
async def test_consumer_catalogues_refuse_models_without_a_usable_publication(publication):
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            if publication == "undeployed":
                (await db.get(Model, ids.model)).deployed_version_id = None
            else:
                version = await db.get(ModelVersion, ids.version)
                version.snapshot_json = {} if publication == "empty" else {
                    "measures": [{"id": "invalid-measure-id", "name": "amount"}],
                }
            await db.commit()

        model_path = f"/api/v1/headless/models/{ids.model}"
        async with _catalogue_client(factory) as client:
            assert (await client.get("/api/v1/headless/models")).json() == []
            for family in ("measures", "dimensions", "hierarchies", "joins"):
                result = await client.get(f"{model_path}/{family}")
                assert result.status_code == 409, result.text

            for mode in ("drill-options", "drill-through"):
                drill = await client.post(f"/api/v1/measures/{ids.m_amount}/{mode}", json={})
                assert drill.status_code == 409, drill.text
                expected = "MODEL_NOT_DEPLOYED" if publication == "undeployed" else "DEPLOYED_SNAPSHOT_INVALID"
                assert drill.json()["detail"]["error_code"] == expected
