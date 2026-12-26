"""Drill-through detail rows are built from the calling persona's own model,
on real PostgreSQL.

A drill-through (the rows behind a number) is a derived query: an outer
``SELECT`` over the model query as the calling persona sees it. Its columns are
the detail columns that bind over that persona's surface; a column the persona
cannot see is simply not part of the answer. Nothing here is a refusal because
a list exists, and nothing is decided by comparing names or ids against the
full model after binding.

What this file drives is the production ``POST /measures/{id}/drill-through``
handler end to end: persona resolution, the persona field surface, the drill
SQL builder, the persona gate, the binder, the router, the rewriter and the
source executor, against a real model deployed from a real snapshot and real
rows. Only the tenant and runtime session factories are replaced.

Rules asserted, each with the numbers a caller is served:

* a persona that has a dimension list can drill through (it used to be refused
  outright: the measure's value column of the detail query was judged against
  the dimension list);
* the measure's value is governed by the persona's MEASURE list: a persona
  whose measure list leaves the measure out is still refused;
* a detail column outside the persona's model is left out, whether it comes
  from the measure's own column set or from the fallback; when none of the
  configured columns is left the caller is told so;
* the persona's default filter narrows the detail rows;
* with no column set and no model default, the columns are every attribute of
  the model that can be listed beside a row of the measure's table: attributes
  of joined tables are included, an attribute reached through a join that
  repeats the measure's rows is not, and the rows still add up to the cell.

A Named Query follows the same rule. It carries no persona of its own: it
runs as an outer ``SELECT`` over the model as the calling persona sees it, so
a row listing returns exactly the columns that bind over that persona's
surface. A measure the persona may use stays a column of the listing whether
or not the persona has a dimension list; a measure outside its measure list
and a dimension outside its dimension list are not columns of it; the
persona's default filter narrows its rows.

Requires ``TESSALLITE_VERSIONING_DB_URL`` (catalogue and source) and
``RUNTIME_DATABASE_URL`` (the receipt store every served answer is recorded
in); ``scripts/run-like-ci.sh query-router`` provides both.

Test escape: the persona rule of drill-through was covered only by tests that
handed the builder a ready-made list of visible names; no test ran a detail
query for a persona with a dimension list through the real gate, so the gate
refusing every such query was invisible.
Guard: this file. Tier: T3 (persona visibility and reconciling numbers).
"""
from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

import pytest
from fastapi import HTTPException, Request
from sqlalchemy import delete, event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.auth.middleware import CurrentUser
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    DataSource,
    DataTag,
    Dimension,
    DrillThroughSet,
    HierarchyDefinition,
    HierarchyLevel,
    Join,
    Measure,
    Model,
    ModelColumn,
    ModelParameter,
    ModelTable,
    ModelVersion,
    NamedQuery,
    Persona,
    PersonaTagRestriction,
    Project,
    ProjectConnection,
    RowSecurityRule,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
    data_tag_columns,
)
from shared.model_snapshot.serialiser import snapshot_model
from shared.db.runtime import close_runtime_database
from shared.middleware.internal_bypass import internal_request_headers
from shared.security.credential_crypto import encrypt_json
from shared.source_pool import close_all_pools, reset_pool_manager_state
from shared.tests.real_pg import registered_tenant_authority, require_real_pg_urls
from shared.tests.schema_setup import reusable_tenant_schema
from test_kpi_epoch_serve_live import _runtime_receipt_store

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.real_snapshot_resolver,
    pytest.mark.real_population_resolvers,
]

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL", "").strip()

MODEL_SLUG = "drillpersonamodel"
_TENANT = "drill-persona-tenant"

_REGIONS = [("N", "North", "Nadia"), ("S", "South", "Sami")]
# payment_id, region_code, merchant, amount. All amounts distinct.
_PAYMENTS = [
    (1, "N", "Alpha", Decimal("10.50")),
    (2, "N", "Beta", Decimal("20.25")),
    (3, "N", "Alpha", Decimal("30.00")),
    (4, "S", "Gamma", Decimal("40.75")),
    (5, "S", "Beta", Decimal("50.10")),
]
# Two lines per payment: joining them repeats every payment row twice.
_LINES = [
    (line, payment, f"SKU-{line}")
    for line, payment in enumerate(
        [p[0] for p in _PAYMENTS for _ in range(2)], start=1,
    )
]
_NORTH_TOTAL = sum(a for _id, region, _m, a in _PAYMENTS if region == "N")
_ALL_TOTAL = sum(a for _id, _r, _m, a in _PAYMENTS)


@asynccontextmanager
async def _isolated_schema():
    require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL", "RUNTIME_DATABASE_URL")
    boot = create_async_engine(_DB_URL, future=True)
    async with boot.begin() as conn:
        # Every tenant table, empty; built once per run and emptied per test.
        schema = await reusable_tenant_schema(conn, "drillpersona")
    await boot.dispose()

    engine = create_async_engine(_DB_URL, future=True)

    @event.listens_for(engine.sync_engine, "checkout")
    def _set_search_path(dbapi_connection, _record, _proxy):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        cursor.execute(f'SET search_path TO "{schema}"')
        cursor.close()

    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with _runtime_receipt_store():
            with pytest.MonkeyPatch.context() as authority:
                async with registered_tenant_authority(_DB_URL, authority, tenant_id=_TENANT):
                    yield factory, schema
    finally:
        # The receipt store and the source pools are process-wide and bound to
        # this test's event loop.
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


async def _seed(factory, schema: str, *, measure_set: bool = False,
                configured_child: str | None = None, alternate_line_path: bool = False,
                line_cardinality: str = "one_to_many", region_cardinality: str = "many_to_one",
                model_slug: str = MODEL_SLUG):
    """Create the physical tables, the model that describes them, and deploy it.

    ``measure_set`` gives the measure its own drill-through column set:
    the merchant (a column of the measure's table) and the region manager (a
    joined dimension).
    """
    ids = SimpleNamespace(
        project=uuid.uuid4(), model=uuid.uuid4(), connection=uuid.uuid4(),
        source=uuid.uuid4(), version=uuid.uuid4(),
        fact=uuid.uuid4(), region=uuid.uuid4(), line=uuid.uuid4(),
        c_pay_id=uuid.uuid4(), c_pay_region=uuid.uuid4(),
        c_pay_merchant=uuid.uuid4(), c_pay_amount=uuid.uuid4(),
        c_pay_fee=uuid.uuid4(),
        c_reg_code=uuid.uuid4(), c_reg_name=uuid.uuid4(),
        c_reg_manager=uuid.uuid4(),
        c_line_id=uuid.uuid4(), c_line_payment=uuid.uuid4(),
        c_line_sku=uuid.uuid4(),
        d_payment_id=uuid.uuid4(), d_merchant=uuid.uuid4(),
        d_region_name=uuid.uuid4(), d_region_manager=uuid.uuid4(),
        d_sku=uuid.uuid4(), d_line_id=uuid.uuid4(),
        m_amount=uuid.uuid4(), m_fee=uuid.uuid4(),
        bridge=uuid.uuid4(), c_bridge_payment=uuid.uuid4(), c_bridge_line=uuid.uuid4(),
        j_bridge=uuid.uuid4(), j_bridge_line=uuid.uuid4(),
    )
    async with factory() as db:
        await db.execute(text(
            f'CREATE TABLE "{schema}"."fact_payment" ('
            "payment_id integer PRIMARY KEY, region_code text NOT NULL, "
            "merchant text NOT NULL, amount numeric(12,2) NOT NULL, "
            "fee numeric(12,2) NOT NULL)"
        ))
        await db.execute(text(
            f'CREATE TABLE "{schema}"."dim_region" ('
            "region_code text PRIMARY KEY, region_name text NOT NULL, "
            "region_manager text NOT NULL)"
        ))
        await db.execute(text(
            f'CREATE TABLE "{schema}"."payment_line" ('
            "line_id integer PRIMARY KEY, payment_id integer NOT NULL, "
            "sku text NOT NULL)"
        ))
        if alternate_line_path:
            await db.execute(text(
                f'CREATE TABLE "{schema}"."chosen_line" ('
                'payment_id integer PRIMARY KEY, line_id integer UNIQUE NOT NULL)'
            ))
            for payment_id, _r, _m, _a in _PAYMENTS:
                await db.execute(
                    text(f'INSERT INTO "{schema}"."chosen_line" VALUES (:p, :l)'),
                    {"p": payment_id, "l": payment_id * 2 - 1},
                )
        for code, name, manager in _REGIONS:
            await db.execute(
                text(f'INSERT INTO "{schema}"."dim_region" VALUES (:c, :n, :m)'),
                {"c": code, "n": name, "m": manager},
            )
        for payment_id, region, merchant, amount in _PAYMENTS:
            await db.execute(
                text(
                    f'INSERT INTO "{schema}"."fact_payment" VALUES '
                    "(:i, :r, :m, :a, 1)"
                ),
                {"i": payment_id, "r": region, "m": merchant, "a": amount},
            )
        for line_id, payment_id, sku in _LINES:
            await db.execute(
                text(f'INSERT INTO "{schema}"."payment_line" VALUES (:l, :p, :s)'),
                {"l": line_id, "p": payment_id, "s": sku},
            )

        db.add(Project(
            id=ids.project, slug="drill-persona-project",
            display_name="Drill persona",
        ))
        db.add(ProjectConnection(
            id=ids.connection, project_id=ids.project,
            display_name="same-db", connection_type="postgresql",
            encrypted_credentials=_real_encrypted_credentials(),
            config={"schema": schema},
        ))
        db.add(Model(
            id=ids.model, project_id=ids.project, slug=model_slug,
            display_name="Drill persona model", seed="drillpersonaseed",
        ))
        await db.flush()
        await acquire_model_definition_lock(db, ids.model)
        db.add(DataSource(
            id=ids.source, model_id=ids.model,
            project_connection_id=ids.connection, source_type="postgresql",
            display_name="source", default_schema=schema, config={},
        ))
        await db.flush()

        if alternate_line_path:
            db.add(ModelTable(
                id=ids.bridge, model_id=ids.model, source_id=ids.source,
                table_type="dim_aggregate", physical_name=f"{schema}.chosen_line",
                alias="chosen_line", display_name="Chosen line",
            ))
            await db.flush()
        db.add_all([
            ModelTable(
                id=ids.fact, model_id=ids.model, source_id=ids.source,
                table_type="fact", physical_name=f"{schema}.fact_payment",
                alias="fact_payment", display_name="Payments",
            ),
            ModelTable(
                id=ids.region, model_id=ids.model, source_id=ids.source,
                table_type="dim_aggregate",
                physical_name=f"{schema}.dim_region",
                alias="dim_region", display_name="Region",
            ),
            ModelTable(
                id=ids.line, model_id=ids.model, source_id=ids.source,
                table_type="dim_aggregate",
                physical_name=f"{schema}.payment_line",
                alias="payment_line", display_name="Payment lines",
            ),
        ])
        await db.flush()

        def _column(column_id, table_id, name, data_type, *, pk=False):
            return ModelColumn(
                id=column_id, model_table_id=table_id, column_name=name,
                data_type=data_type, is_nullable=False, is_primary_key=pk,
            )

        db.add_all([
            _column(ids.c_pay_id, ids.fact, "payment_id", "integer", pk=True),
            _column(ids.c_pay_region, ids.fact, "region_code", "text"),
            _column(ids.c_pay_merchant, ids.fact, "merchant", "text"),
            _column(ids.c_pay_amount, ids.fact, "amount", "numeric"),
            _column(ids.c_pay_fee, ids.fact, "fee", "numeric"),
            _column(ids.c_reg_code, ids.region, "region_code", "text", pk=True),
            _column(ids.c_reg_name, ids.region, "region_name", "text"),
            _column(ids.c_reg_manager, ids.region, "region_manager", "text"),
            _column(ids.c_line_id, ids.line, "line_id", "integer", pk=True),
            _column(ids.c_line_payment, ids.line, "payment_id", "integer"),
            _column(ids.c_line_sku, ids.line, "sku", "text"),
        ])
        if alternate_line_path:
            db.add_all([
                _column(ids.c_bridge_payment, ids.bridge, "payment_id", "integer", pk=True),
                _column(ids.c_bridge_line, ids.bridge, "line_id", "integer"),
            ])
        await db.flush()
        db.add_all([
            Join(
                model_id=ids.model,
                left_table_id=ids.fact, right_table_id=ids.region,
                join_type="left", cardinality=region_cardinality,
                left_column_id=ids.c_pay_region, right_column_id=ids.c_reg_code,
                population_participation="preserve_base_rows",
                population_participation_source="manual",
            ),
            # One payment has many lines: listing a line attribute beside a
            # payment repeats the payment's amount.
            Join(
                model_id=ids.model,
                left_table_id=ids.fact, right_table_id=ids.line,
                join_type="left", cardinality="many_to_many" if alternate_line_path else line_cardinality,
                left_column_id=ids.c_pay_id, right_column_id=ids.c_line_payment,
                population_participation="preserve_base_rows",
                population_participation_source="manual",
            ),
            Dimension(
                id=ids.d_payment_id, model_id=ids.model, name="payment_id",
                source_column_id=ids.c_pay_id,
            ),
            Dimension(
                id=ids.d_merchant, model_id=ids.model, name="merchant",
                source_column_id=ids.c_pay_merchant,
            ),
            Dimension(
                id=ids.d_region_name, model_id=ids.model, name="region_name",
                source_column_id=ids.c_reg_name,
            ),
            Dimension(
                id=ids.d_region_manager, model_id=ids.model,
                name="region_manager", source_column_id=ids.c_reg_manager,
            ),
            Dimension(
                id=ids.d_sku, model_id=ids.model, name="sku",
                source_column_id=ids.c_line_sku,
            ),
            Measure(
                id=ids.m_amount, model_id=ids.model, name="amount",
                source_column_id=ids.c_pay_amount, measure_type="standard",
                data_type="numeric", default_agg="sum",
            ),
            Measure(
                id=ids.m_fee, model_id=ids.model, name="fee",
                source_column_id=ids.c_pay_fee, measure_type="standard",
                data_type="numeric", default_agg="sum",
            ),
        ])
        if alternate_line_path:
            db.add_all([
                Dimension(
                    id=ids.d_line_id, model_id=ids.model, name="line_id",
                    source_column_id=ids.c_line_id,
                ),
                Join(
                    id=ids.j_bridge, model_id=ids.model,
                    left_table_id=ids.fact, right_table_id=ids.bridge,
                    left_column_id=ids.c_pay_id, right_column_id=ids.c_bridge_payment,
                    join_type="left", cardinality=(
                        "one_to_one" if configured_child == "override" else "many_to_one"
                    ),
                ),
                Join(
                    id=ids.j_bridge_line, model_id=ids.model,
                    left_table_id=ids.bridge, right_table_id=ids.line,
                    left_column_id=ids.c_bridge_line, right_column_id=ids.c_line_id,
                    join_type="left", cardinality="one_to_one",
                ),
            ])
        # A row listing of the whole model, as a modeller saves it.
        db.add(NamedQuery(
            model_id=ids.model, name="payment_listing",
            definition_sql=f'SELECT * FROM "{MODEL_SLUG}"', shape="projection",
        ))
        if measure_set:
            await db.flush()
            db.add(DrillThroughSet(
                measure_id=ids.m_amount,
                detail_columns=[str(ids.c_pay_merchant)],
                joined_dimension_ids=[str(ids.d_region_manager)],
            ))
        if configured_child == "default":
            model = await db.get(Model, ids.model)
            model.default_drill_dimension_ids = [str(ids.d_sku)]
        elif configured_child == "joined":
            await db.flush()
            db.add(DrillThroughSet(
                measure_id=ids.m_amount,
                detail_columns=[str(ids.c_pay_merchant)],
                joined_dimension_ids=[str(ids.d_sku)],
            ))
        elif configured_child == "override":
            db.add(DrillThroughSet(
                measure_id=ids.m_amount, source_table_id=ids.line,
                source_join_path=[str(ids.j_bridge_line), str(ids.j_bridge)],
                # Continuation requires the key to be explicitly curated.
                detail_columns=[str(ids.c_line_sku), str(ids.c_line_id)],
            ))
        await db.commit()

    async with factory() as db:
        await acquire_model_definition_lock(db, ids.model)
        snapshot = await snapshot_model(ids.model, db)
        db.add(ModelVersion(
            id=ids.version, model_id=ids.model, version_number=1,
            snapshot_json=snapshot, summary="drill persona fixture deploy",
            created_by="drill-persona-test",
        ))
        await db.flush()
        model = await db.get(Model, ids.model)
        model.deployed_version_id = ids.version
        model.deploy_epoch = 1
        await db.commit()
    return ids


async def _add_persona(factory, ids, **fields) -> str:
    persona_id = uuid.uuid4()
    async with factory() as db:
        await acquire_model_definition_lock(db, ids.model)
        db.add(Persona(
            id=persona_id, model_id=ids.model,
            name=f"persona {persona_id.hex[:6]}",
            slug=f"persona-{persona_id.hex[:10]}",
            **fields,
        ))
        await db.commit()
    return str(persona_id)


def _admin() -> CurrentUser:
    return CurrentUser(
        user_id="drill-admin", tenant_id=_TENANT, email="admin@drill.test",
        role="tenant_admin", roles=["tenant_admin"], raw_token="drill-token",
    )


async def _drill(factory, ids, *, persona_id: str | None = None, cell=None,
                 measure_id=None, force_route="source", limit=None, cursor=None, fact_group_id=None,
                 grouping_alternatives=None, detail_rows=True, expected_deployed_version_id=None, session_vars=None, options=False):
    """Call the production drill-through handler for a cell of the measure."""
    import src.api.drill_routes as drill_routes

    async def _db(_tenant):
        async with factory() as db:
            db.info["tenant_id"] = _TENANT
            yield db
            await db.commit()

    body = drill_routes.DrillThroughRequest(
        grouping_levels=[
            drill_routes.DrillThroughFilter(column=column, op="eq", value=value)
            for column, value in (cell or {}).items()
        ],
        grouping_alternatives=grouping_alternatives or [],
        persona_id=persona_id,
        fact_group_id=fact_group_id,
        detail_rows=detail_rows,
        expected_deployed_version_id=expected_deployed_version_id,
        force_route=force_route,
        limit=limit, cursor=cursor, session_vars=session_vars,
    )
    with patch.object(drill_routes, "get_tenant_db", _db):
        handler = drill_routes.drill_options if options else drill_routes.drill_through
        return await handler(
            body,
            measure_id=measure_id or ids.m_amount,
            current_user=_admin(),
            x_simulate_principal=None,
            x_simulate_roles=None,
            x_simulate_groups=None,
            x_simulate_claims=None,
        )


def _amounts(response) -> list[Decimal]:
    return sorted(Decimal(str(row["amount"])) for row in response.rows)


async def test_published_measure_survives_draft_deletion_and_cursor_binds_parameters():
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.model)
            await db.delete(await db.get(Measure, ids.m_amount))
            await db.commit()
        first = await _drill(factory, ids, limit=1)
        assert first.rows and first.page.next_cursor
        with pytest.raises(HTTPException) as stale:
            await _drill(factory, ids, limit=1, cursor=first.page.next_cursor,
                         session_vars={"app.region": "North"})
        assert stale.value.status_code == 409
        assert stale.value.detail["error_code"] == "STALE_CURSOR"
        second = await _drill(factory, ids, limit=1, cursor=first.page.next_cursor)
        assert second.rows and second.rows != first.rows


async def test_agent_execution_records_implicit_persona_and_base_access(monkeypatch):
    from shared.db.models import UserAccessBinding
    from src.api import routes
    from src.semantic.snapshot_resolver import reset_request_pins

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        viewer = CurrentUser(user_id="analyst", email="analyst", tenant_id=_TENANT,
                             role="viewer", roles=["west"])
        async with factory.begin() as db:
            db.add(UserAccessBinding(user_identity=viewer.user_id, project_id=ids.project, role="viewer"))

        async def tenant_db(_tenant):
            reset_request_pins()
            async with factory() as db:
                db.info["tenant_id"] = _TENANT
                yield db

        monkeypatch.setattr(routes._owner_db_session, "get_tenant_db", tenant_db)

        async def execute():
            headers = internal_request_headers()
            result = await routes.execute_query(
                routes.ExecuteRequest(model_id=str(ids.model), client_kind="agent", protocol="jdbc",
                                      raw_query=f'SELECT SUM("amount") AS "amount" FROM "{MODEL_SLUG}"'),
                request=Request({"type": "http", "headers": [
                    (key.lower().encode(), value.encode()) for key, value in headers.items()
                ]}),
                current_user=viewer, x_simulate_principal=None, x_simulate_roles=None,
                x_simulate_groups=None, x_simulate_claims=None,
            )
            return result.model_dump(mode="json")["executed_persona"]

        assert await execute() == {"persona_id": None}
        west = await _add_persona(factory, ids, audience_roles=["west"])
        assert await execute() == {"persona_id": west}
        await _add_persona(factory, ids, audience_roles=["east"])
        for expected_base, roles, requested in [(True, ["west"], None), (False, ["east"], west)]:
            viewer.roles = roles
            with patch("src.api.drill_routes.get_tenant_db", tenant_db), pytest.raises(HTTPException) as refused:
                from src.api import drill_routes
                await drill_routes.drill_options(
                    drill_routes.DrillThroughRequest(persona_id=requested, expect_base_persona=expected_base),
                    measure_id=ids.m_amount, current_user=viewer, x_simulate_principal=None,
                    x_simulate_roles=None, x_simulate_groups=None, x_simulate_claims=None,
                )
            assert refused.value.status_code == 403


async def test_byte_probe_below_model_row_budget():
    from src.execution.dispatcher import source_byte_limit
    from shared.db.models import ModelSetting

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory.begin() as db:
            db.add(ModelSetting(model_id=ids.model, key="result.max_rows", value_json=2))
        cell = {"merchant": "Beta"}
        first = await _drill(factory, ids, cell=cell, limit=1)
        assert len(first.rows) == 1 and first.page.next_cursor
        with source_byte_limit(120):
            bounded = await _drill(factory, ids, cell=cell, limit=1)
        assert bounded.rows == first.rows and bounded.truncated and not bounded.complete
        assert bounded.page.has_more and not bounded.page.next_cursor
        with source_byte_limit(1), pytest.raises(HTTPException) as refused:
            await _drill(factory, ids, cell=cell, limit=1)
        assert refused.value.status_code == 413
        assert refused.value.detail["error_type"] == "result_too_large"


async def test_single_row_budget_pages_only_visible_rows():
    from src.execution.dispatcher import source_byte_limit
    from shared.db.models import ModelSetting
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory.begin() as db:
            db.add(ModelSetting(model_id=ids.model, key="result.max_rows", value_json=1))
        empty = await _drill(factory, ids, cell={"merchant": "Absent"}, limit=1)
        assert empty.complete and not empty.rows and not empty.page.has_more
        single = await _drill(factory, ids, cell={"merchant": "Gamma"}, limit=1)
        assert single.complete and _amounts(single) == [Decimal("40.75")]
        cell = {"merchant": "Beta"}
        first = await _drill(factory, ids, cell=cell)
        assert len(first.rows) == 1 and first.page.has_more and first.page.next_cursor
        last = await _drill(factory, ids, cell=cell, cursor=first.page.next_cursor, limit=1)
        assert last.complete and not last.page.next_cursor
        assert sorted(_amounts(first) + _amounts(last)) == [Decimal("20.25"), Decimal("50.10")]

        with source_byte_limit(120):
            bounded = await _drill(factory, ids, cell=cell)
        assert bounded.rows == first.rows and not bounded.complete and bounded.truncated
        assert bounded.page.has_more and not bounded.page.next_cursor

        async with factory.begin() as db:
            db.add(RowSecurityRule(
                id=uuid.uuid4(), model_id=ids.model, name="North details",
                dimension_path="region_name", rule_type="role_predicate",
                predicate_expression="in('region_name', 'North')",
                applies_to_roles=["tenant_admin"], is_enabled=True,
            ))
            await db.flush()
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)
            (await db.get(Model, ids.model)).deploy_epoch += 1
        allowed = await _drill(factory, ids, cell=cell, limit=1)
        assert allowed.complete and not allowed.page.has_more
        assert _amounts(allowed) == [Decimal("20.25")]


async def test_drill_validates_fields_in_redundant_alternatives():
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.model)
            db.add(HierarchyDefinition(
                model_id=ids.model, name="Region", type="explicit",
                levels=[
                    HierarchyLevel(name=name, ordinal=ordinal, key_attribute_id=key,
                                   key_attribute_source="physical_column")
                    for ordinal, (name, key) in enumerate([
                        ("Name", ids.c_reg_name), ("Manager", ids.c_reg_manager),
                    ])
                ],
            ))
            await db.flush()
            published = uuid.uuid4()
            db.add(ModelVersion(
                id=published, model_id=ids.model, version_number=2,
                snapshot_json=await snapshot_model(ids.model, db), created_by="drill-persona-test",
            ))
            await db.flush()
            model = await db.get(Model, ids.model)
            model.deployed_version_id = published
            model.deploy_epoch += 1
            await db.commit()

        cell = {"region_name": "North"}
        for options in (True, False):
            for coordinates in (None, cell):
                with pytest.raises(HTTPException) as stale:
                    await _drill(factory, ids, options=options, cell=coordinates,
                                 expected_deployed_version_id=str(ids.version))
                assert stale.value.status_code == 409
                assert "Deployed model changed" in str(stale.value.detail)
        catalogue = await _drill(factory, ids, options=True, cell=cell, expected_deployed_version_id=str(published))
        assert [h.hierarchy_name for h in catalogue.hierarchies] == ["Region"]
        result = await _drill(factory, ids, cell=cell, detail_rows=False, expected_deployed_version_id=str(published), grouping_alternatives=[
            [], [{"column": "merchant", "value": "Alpha"}],
        ])
        assert result.drill_mode == "hierarchy"
        assert _amounts(result) == [_NORTH_TOTAL]

        with pytest.raises(HTTPException) as refused:
            await _drill(factory, ids, cell=cell, detail_rows=False, grouping_alternatives=[
                [], [{"column": "unknown_region", "value": "North"}],
            ])
        assert refused.value.status_code == 422
        assert "unknown_region" in str(refused.value.detail)


@pytest.mark.parametrize("configured_child", ["default", "joined"])
@pytest.mark.parametrize("force_route", [None, "source", "raw"])
async def test_configured_child_drill_columns_refuse_nonreconciling_details(configured_child, force_route):
    """The only available path repeats the payment on each line."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, configured_child=configured_child)
        with pytest.raises(HTTPException) as refused:
            await _drill(factory, ids, force_route=force_route)
        assert refused.value.status_code == 400
        assert refused.value.detail["error_code"] == "DRILL_DIMENSION_MULTIPLIES_MEASURE"


async def test_safe_configured_default_drill_columns_reconcile_under_persona_filters():
    """Bug-11187: a child column outside the persona cannot alter its rows."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            model = await db.get(Model, ids.model)
            model.default_drill_dimension_ids = [str(ids.d_merchant), str(ids.d_region_name), str(ids.d_sku)]
            await db.flush()
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)
            await db.commit()
        persona = await _add_persona(factory, ids,
            included_dimension_ids=[str(ids.d_merchant), str(ids.d_region_name)],
            default_filters={str(ids.d_region_name): "North"})
        response = await _drill(factory, ids, persona_id=persona)
        assert "sku" not in response.columns
        assert set(response.columns) == {"merchant", "region_name", "amount"}
        assert _amounts(response) == sorted(a for _i, region, _m, a in _PAYMENTS if region == "N")
        assert sum(_amounts(response)) == _NORTH_TOTAL


@pytest.mark.parametrize("direction", ["DESC", "ASC"])
async def test_explicit_null_ranking_keeps_measured_boundary_peers_on_governed_source(direction):
    """Bug-11199: the existing raw-order owner preserves metric NULLS LAST."""
    import src.api.routes as routes

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            await db.execute(text(f'ALTER TABLE "{schema}".fact_payment ALTER COLUMN amount DROP NOT NULL'))
            await db.execute(text(f'DELETE FROM "{schema}".fact_payment'))
            await db.execute(text(
                f'INSERT INTO "{schema}".fact_payment VALUES '
                "(1,'N','A',NULL,1),(2,'N','B',NULL,1),(3,'N','C',100,1),"
                "(4,'N','D',90,1),(5,'N','E',90,1),(6,'N','F',80,1)"
            ))
            await db.commit()
        persona = await _add_persona(factory, ids,
            included_dimension_ids=[str(ids.d_merchant)],
            included_measure_ids=[str(ids.m_amount)])
        async with factory() as db:
            db.info["tenant_id"] = _TENANT
            response = await routes._handle_execute(
                routes.ExecuteRequest(
                    model_id=str(ids.model), persona_id=persona, force_route="source", protocol="jdbc",
                    raw_query=f'SELECT merchant, SUM(amount) AS amount FROM "{MODEL_SLUG}" '
                              f'GROUP BY merchant ORDER BY amount {direction} NULLS LAST LIMIT 3',
                ), db, user_identity="admin@drill.test", persona_id=persona, tenant_id=_TENANT,
            )
            await db.commit()
        assert [Decimal(str(r["amount"])) for r in response.rows] == (
            [Decimal(100), Decimal(90), Decimal(90)] if direction == "DESC"
            else [Decimal(80), Decimal(90), Decimal(90)]
        )


async def test_anchor_only_nested_answers_keep_the_deployed_population():
    """C6-F4: an orphan fact cannot enter an anchor-only SUM or fieldless COUNT."""
    import src.api.routes as routes

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            from sqlalchemy import select

            join = (await db.execute(select(Join).where(
                Join.model_id == ids.model, Join.right_table_id == ids.region,
            ))).scalar_one()
            join.join_type = "inner"
            join.population_participation = "population_defining"
            await db.execute(text(f'INSERT INTO "{schema}".fact_payment VALUES (99,\'X\',\'Orphan\',1000,1)'))
            await db.flush()
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)
            await db.commit()
            oracle = (await db.execute(text(
                f'SELECT SUM(p.amount), COUNT(*) FROM "{schema}".fact_payment p '
                f'JOIN "{schema}".dim_region r ON p.region_code=r.region_code'
            ))).one()
        queries = [
            (f'SELECT SUM(amount) AS answer FROM (SELECT amount FROM "{MODEL_SLUG}") q', oracle[0]),
            (f'SELECT COUNT(*) AS answer FROM "{MODEL_SLUG}"', oracle[1]),
            (f'SELECT COUNT(*) AS answer FROM (SELECT amount FROM "{MODEL_SLUG}") q', oracle[1]),
            (f'SELECT COUNT(*) AS answer FROM (SELECT 1 FROM "{MODEL_SLUG}") q', oracle[1]),
        ]
        for query, expected in queries:
            async with factory() as db:
                db.info["tenant_id"] = _TENANT
                response = await routes._handle_execute(
                    routes.ExecuteRequest(model_id=str(ids.model), raw_query=query,
                        protocol="jdbc", force_route="source"),
                    db, user_identity="admin@drill.test", tenant_id=_TENANT,
                )
                await db.commit()
            assert len(response.rows) == 1
            assert Decimal(str(response.rows[0]["answer"])) == Decimal(str(expected))


async def test_a_persona_with_a_dimension_list_drills_through_its_own_model():
    """The persona's list holds three of the five dimensions. It gets the
    detail rows with those columns and the amount; the region manager, which
    is outside its model, is not a column of the answer."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        persona_id = await _add_persona(
            factory, ids,
            included_dimension_ids=[
                str(ids.d_payment_id), str(ids.d_merchant),
                str(ids.d_region_name),
            ],
        )
        response = await _drill(
            factory, ids, persona_id=persona_id, cell={"region_name": "North"},
        )
        unrestricted = await _drill(
            factory, ids, cell={"region_name": "North"},
        )

    assert response.columns == ["merchant", "payment_id", "region_name", "amount"]
    assert sum(_amounts(response)) == _NORTH_TOTAL
    assert {row["payment_id"] for row in response.rows} == {1, 2, 3}
    # The same cell without a persona carries the manager: the difference is
    # the persona's model, not the cell.
    assert "region_manager" in unrestricted.columns
    assert _amounts(unrestricted) == _amounts(response)


@pytest.mark.parametrize("security", ["included", "default", "rls"])
@pytest.mark.parametrize("force_route", ["source", "raw"])
async def test_secured_leaf_continuation_retains_filters_rows_and_composite_key(security, force_route):
    """C6-F2: every offered page continues on the same governed persona surface."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            # The complete physical PK is already in the fallback projection.
            merchant = await db.get(ModelColumn, ids.c_pay_merchant)
            merchant.is_primary_key = True
            await db.execute(text(f'ALTER TABLE "{schema}".fact_payment DROP CONSTRAINT fact_payment_pkey'))
            await db.execute(text(f'ALTER TABLE "{schema}".fact_payment ADD PRIMARY KEY (payment_id, merchant)'))
            if security == "rls":
                db.add(RowSecurityRule(
                    id=uuid.uuid4(), model_id=ids.model, name="North details",
                    dimension_path="region_name", rule_type="role_predicate",
                    predicate_expression="in('region_name', 'North')",
                    applies_to_roles=["tenant_admin"], is_enabled=True,
                ))
            await db.flush()
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)
            await db.commit()
            oracle = list((await db.execute(text(
                f'SELECT payment_id, merchant, amount FROM "{schema}".fact_payment '
                + ("WHERE region_code='N'" if security != "included" else "")
            ))).all())
        fields = {"included_measure_ids": [str(ids.m_amount)]}
        if security == "included":
            fields["included_dimension_ids"] = [str(ids.d_payment_id), str(ids.d_merchant)]
        elif security == "default":
            fields["default_filters"] = {str(ids.d_region_name): "North"}
        persona = await _add_persona(factory, ids, **fields)
        rows = []
        cursor = None
        while True:
            page = await _drill(factory, ids, persona_id=persona, force_route=force_route,
                                limit=2, cursor=cursor)
            assert {"payment_id", "merchant", "amount"} <= set(page.columns)
            assert page.project_id == str(ids.project)
            assert page.model_id == str(ids.model)
            assert page.model_name == "Drill persona model"
            assert page.persona_id == persona
            assert page.persona_name == f"persona {persona[:6]}"
            rows.extend(page.rows)
            assert page.complete == (len(rows) == len(oracle))
            if not page.page.has_more:
                assert page.page.next_cursor is None
                break
            assert page.page.next_cursor and page.page.next_cursor != cursor
            cursor = page.page.next_cursor
            assert len(rows) <= len(oracle)
        assert sorted((r["payment_id"], r["merchant"], Decimal(str(r["amount"]))) for r in rows) == sorted(oracle)
        assert sum(_amounts(SimpleNamespace(rows=rows))) == (_ALL_TOTAL if security == "included" else _NORTH_TOTAL)


@pytest.mark.parametrize(("limit", "pages"), [
    (10000, [[5, 4, 2], [1, 3]]),  # full three-row model budget
    (2, [[5, 4], [2, 1], [3]]),  # a page ends on a NULL time
    (3, [[5, 4, 2], [1, 3]]),    # a page ends between two equal binary keys
])
async def test_detail_rows_page_over_binary_and_time_order_keys(limit, pages):
    """Binary and time detail columns are part of the order key and
    every page continues exactly after the last row of the previous one, with
    non-UTF-8 bytes, an empty value, repeated binary keys and SQL NULLs."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        if limit == 10000:
            from shared.db.models import ModelSetting
            async with factory.begin() as db:
                db.add(ModelSetting(model_id=ids.model, key="result.max_rows", value_json=3))
        c_token, c_time = uuid.uuid4(), uuid.uuid4()
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.model)
            await db.execute(text(
                f'ALTER TABLE "{schema}".fact_payment ADD COLUMN token bytea, ADD COLUMN paid_time time'
            ))
            for payment_id, token, paid_time in [
                (1, b"\x80\xff", time(9)), (2, b"\x80\xff", time(8, 30, 0, 500000)),
                (3, None, time(10)), (4, b"\x00", None), (5, b"", time(7)),
            ]:
                await db.execute(text(
                    f'UPDATE "{schema}".fact_payment SET token = :t, paid_time = :p '
                    "WHERE payment_id = :i"
                ), {"t": token, "p": paid_time, "i": payment_id})
            db.add_all([
                ModelColumn(id=c_token, model_table_id=ids.fact, column_name="token",
                            data_type="bytea", is_nullable=True),
                ModelColumn(id=c_time, model_table_id=ids.fact, column_name="paid_time",
                            data_type="time", is_nullable=True),
            ])
            await db.flush()
            db.add_all([
                Dimension(model_id=ids.model, name="token", source_column_id=c_token),
                Dimension(model_id=ids.model, name="paid_time", source_column_id=c_time),
                DrillThroughSet(
                    measure_id=ids.m_amount,
                    detail_columns=[str(c_token), str(c_time), str(ids.c_pay_id)],
                ),
            ])
            await db.flush()
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)
            await db.commit()
        served = []
        cursor = None
        while True:
            page = await _drill(factory, ids, limit=limit, cursor=cursor)
            assert page.columns == ["token", "paid_time", "payment_id", "amount"]
            served.append([int(row["payment_id"]) for row in page.rows])
            if not page.page.has_more:
                assert page.page.next_cursor is None
                break
            assert page.page.next_cursor
            cursor = page.page.next_cursor
            assert len(served) <= len(pages)
        assert served == pages


_PLUS_TWO = timezone(timedelta(hours=2))


@pytest.mark.parametrize(("column_type", "values"), [
    ("timetz", [time(10, tzinfo=_PLUS_TWO), time(9, tzinfo=timezone.utc),
                time(11, tzinfo=timezone.utc)]),
    ("timestamptz", [datetime(2026, 6, 1, 10, tzinfo=_PLUS_TWO),
                     datetime(2026, 6, 1, 9, tzinfo=timezone.utc),
                     datetime(2026, 6, 1, 11, tzinfo=timezone.utc)]),
])
@pytest.mark.parametrize("session_zone", ["UTC", "Europe/Paris"])
async def test_detail_rows_page_over_zoned_time_order_keys(column_type, values, session_zone):
    """A zoned time or timestamp order key continues after the same instant
    whatever the source session's time zone: one row per page returns the
    unpaged governed rows in the same order, each exactly once (Bug-17662, Bug-17663)."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        c_at = uuid.uuid4()
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.model)
            await db.execute(text(
                f'ALTER TABLE "{schema}".fact_payment ADD COLUMN paid_at {column_type}'
            ))
            # 10:00+02 is 08:00 UTC, so it sorts before 09:00 UTC; payments 4
            # and 5 have no value and follow, ordered by their key.
            for payment_id, paid_at in zip((1, 2, 3), values):
                await db.execute(text(
                    f'UPDATE "{schema}".fact_payment SET paid_at = :p WHERE payment_id = :i'
                ), {"p": paid_at, "i": payment_id})
            connection = await db.get(ProjectConnection, ids.connection)
            connection.config = {**connection.config, "time_zone": session_zone}
            db.add(ModelColumn(id=c_at, model_table_id=ids.fact, column_name="paid_at",
                               data_type=column_type, is_nullable=True))
            await db.flush()
            db.add_all([
                Dimension(model_id=ids.model, name="paid_at", source_column_id=c_at),
                DrillThroughSet(measure_id=ids.m_amount,
                                detail_columns=[str(c_at), str(ids.c_pay_id)]),
            ])
            await db.flush()
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)
            await db.commit()
        unpaged = await _drill(factory, ids)
        assert not unpaged.page.has_more
        expected = [int(row["payment_id"]) for row in unpaged.rows]
        assert expected == [1, 2, 3, 4, 5]
        served = []
        cursor = None
        while True:
            page = await _drill(factory, ids, limit=1, cursor=cursor)
            served.extend(int(row["payment_id"]) for row in page.rows)
            if not page.page.has_more:
                assert page.page.next_cursor is None
                break
            assert page.page.next_cursor
            cursor = page.page.next_cursor
            assert len(served) <= len(expected)
        assert served == expected


@pytest.mark.parametrize("force_route", ["source", "raw"])
@pytest.mark.parametrize("composite_key", [False, True])
async def test_curated_drill_without_the_complete_key_keeps_identifiers_out(force_route, composite_key):
    """C6-F5: cursor construction never restores an identifier removed by curation."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, measure_set=True)
        if composite_key:
            # One PK component is curated; the missing component stays absent.
            async with factory() as db:
                merchant = await db.get(ModelColumn, ids.c_pay_merchant)
                merchant.is_primary_key = True
                await db.execute(text(f'ALTER TABLE "{schema}".fact_payment DROP CONSTRAINT fact_payment_pkey'))
                await db.execute(text(f'ALTER TABLE "{schema}".fact_payment ADD PRIMARY KEY (payment_id, merchant)'))
                await db.flush()
                version = await db.get(ModelVersion, ids.version)
                version.snapshot_json = await snapshot_model(ids.model, db)
                await db.commit()
        response = await _drill(factory, ids, force_route=force_route, limit=2)
        assert response.columns == ["merchant", "region_manager", "amount"]
        assert len(response.rows) == 2
        assert all("payment_id" not in row for row in response.rows)
        assert response.page.has_more is True
        assert response.page.next_cursor is None


async def test_the_measure_value_is_governed_by_the_measure_list():
    """A dimension list never decides whether a measure may be read; the
    measure list does. A persona whose measure list leaves the measure out is
    refused, with or without a dimension list."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        fee_only = await _add_persona(
            factory, ids,
            included_measure_ids=[str(ids.m_fee)],
            included_dimension_ids=[str(ids.d_payment_id), str(ids.d_merchant)],
        )
        amount_only = await _add_persona(
            factory, ids,
            included_measure_ids=[str(ids.m_amount)],
            included_dimension_ids=[str(ids.d_payment_id), str(ids.d_merchant)],
        )
        with pytest.raises(HTTPException) as refused:
            await _drill(factory, ids, persona_id=fee_only)
        allowed = await _drill(factory, ids, persona_id=amount_only)

        # The same rule on the ordinary query path: the measure's own value
        # column, read ungrouped, for the two personas.
        import src.api.routes as routes

        async def _execute(persona_id: str):
            async with factory() as db:
                db.info["tenant_id"] = _TENANT
                response = await routes._handle_execute(
                    routes.ExecuteRequest(
                        model_id=str(ids.model),
                        raw_query=(
                            f'SELECT "payment_id", "amount" FROM "{MODEL_SLUG}" '
                            'ORDER BY "amount" DESC'
                        ),
                        protocol="jdbc", force_route="source",
                        persona_id=persona_id,
                    ),
                    db,
                    user_identity="admin@drill.test",
                    persona_id=persona_id,
                    tenant_id=_TENANT,
                )
                await db.commit()
                return response

        with pytest.raises(HTTPException) as refused_query:
            await _execute(fee_only)
        served = await _execute(amount_only)

    assert refused.value.status_code == 403
    assert allowed.columns == ["merchant", "payment_id", "amount"]
    assert sum(_amounts(allowed)) == _ALL_TOTAL
    assert refused_query.value.status_code == 403
    assert [Decimal(str(row["amount"])) for row in served.rows] == sorted(
        (a for _i, _r, _m, a in _PAYMENTS), reverse=True,
    )


async def test_a_configured_column_outside_the_personas_model_is_left_out():
    """The measure's own column set names the merchant and the region manager.
    A persona without the manager gets the merchant; a persona with neither is
    told that no detail column is available to it; the persona's default
    filter narrows the rows."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, measure_set=True)
        without_manager = await _add_persona(
            factory, ids,
            included_dimension_ids=[str(ids.d_merchant), str(ids.d_region_name)],
            default_filters={str(ids.d_region_name): "North"},
        )
        without_both = await _add_persona(
            factory, ids,
            included_dimension_ids=[str(ids.d_payment_id)],
        )
        configured = await _drill(factory, ids)
        narrowed = await _drill(factory, ids, persona_id=without_manager)
        with pytest.raises(HTTPException) as nothing_left:
            await _drill(factory, ids, persona_id=without_both)

    assert configured.columns[:2] == ["merchant", "region_manager"]
    assert sum(_amounts(configured)) == _ALL_TOTAL

    assert "region_manager" not in narrowed.columns
    assert narrowed.columns[0] == "merchant"
    # Default filter: North only.
    assert sum(_amounts(narrowed)) == _NORTH_TOTAL

    assert nothing_left.value.status_code == 403
    detail = nothing_left.value.detail
    assert detail["error_code"] == "DRILL_NO_COLUMN_AVAILABLE"
    assert "current access" in detail["detail"]
    # The message names no column the persona cannot see.
    assert "region_manager" not in detail["detail"]
    assert "merchant" not in detail["detail"]


async def test_multi_hop_calculated_details_bind_to_the_callers_model():
    """Bug-14880. Two lookup joins preserve values and a restricted input hides its calculation."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, measure_set=True, alternate_line_path=True)
        calculated_id = uuid.uuid4()
        tag_id = uuid.uuid4()
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.model)
            # Keep the declared payment → chosen line → line lookup chain.
            await db.execute(delete(Join).where(
                Join.model_id == ids.model, Join.left_table_id == ids.fact, Join.right_table_id == ids.line,
            ))
            db.add_all([
                Dimension(
                    id=calculated_id, model_id=ids.model, name="sku_lower",
                    calc_expression='LOWER("payment_line"."sku")', calc_expression_tables=[str(ids.line)],
                ),
                DataTag(id=tag_id, model_id=ids.model, tag_name="private_sku"),
            ])
            drill_set = (await db.execute(
                select(DrillThroughSet).where(DrillThroughSet.measure_id == ids.m_amount)
            )).scalar_one()
            drill_set.joined_dimension_ids = [str(ids.d_line_id), str(calculated_id)]
            await db.flush()
            await db.execute(data_tag_columns.insert().values(tag_id=tag_id, model_column_id=ids.c_line_sku))
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)
            await db.commit()

        persona_fields = dict(
            included_dimension_ids=[str(value) for value in (
                ids.d_merchant, ids.d_line_id, calculated_id, ids.d_region_name,
            )],
            default_filters={str(ids.d_region_name): "North"},
        )
        allowed = await _add_persona(factory, ids, **persona_fields)
        restricted = await _add_persona(factory, ids, **persona_fields)
        async with factory() as db:
            db.add(PersonaTagRestriction(persona_id=uuid.UUID(restricted), data_tag_id=tag_id))
            await db.commit()

        visible = await _drill(factory, ids, persona_id=allowed)
        limited = await _drill(factory, ids, persona_id=restricted)

    assert visible.columns == ["merchant", "line_id", "sku_lower", "amount"]
    assert {(row["line_id"], row["sku_lower"]) for row in visible.rows} == {(1, "sku-1"), (3, "sku-3"), (5, "sku-5")}
    assert limited.columns == ["merchant", "line_id", "amount"]
    assert limited.rows == [
        {name: value for name, value in row.items() if name != "sku_lower"}
        for row in visible.rows
    ]
    assert len(visible.rows) == 3
    assert sum(_amounts(visible)) == sum(_amounts(limited)) == _NORTH_TOTAL


@pytest.mark.parametrize("curation", ["implicit", "row_preserving", "expanding"])
async def test_attribute_backed_drill_keeps_contributing_payment_rows(curation):
    """Bug-17821, Bug-14546, Bug-14547, Bug-14880."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.model)
            attribute = UserDefinedAttribute(
                model_id=ids.model, table_id=ids.fact, name="double_amount",
                expression='"amount" * 2', output_data_type="numeric", validated=True,
            )
            db.add(attribute)
            await db.flush()
            measure = await db.get(Measure, ids.m_amount)
            measure.source_column_id = None
            measure.user_defined_attribute_id = attribute.id
            drill_set = DrillThroughSet(measure_id=ids.m_amount)
            db.add_all([
                drill_set,
                UserDefinedAttributeColumnRef(attribute_id=attribute.id, column_id=ids.c_pay_amount),
                RowSecurityRule(
                    model_id=ids.model, name="Alpha and Gamma payments",
                    dimension_path="merchant", rule_type="role_predicate",
                    predicate_expression="in('merchant', 'Alpha', 'Gamma')",
                    applies_to_roles=["tenant_admin"], is_enabled=True,
                ),
            ])
            dimension_ids = [ids.d_payment_id, ids.d_merchant, ids.d_region_name]
            if curation != "implicit":
                preserving = curation == "row_preserving"
                override_id = ids.region if preserving else ids.line
                join = (await db.execute(select(Join).where(
                    Join.model_id == ids.model,
                    Join.left_table_id == ids.fact, Join.right_table_id == override_id,
                ))).scalar_one()
                # Curation stores the path from the override to the measure.
                join.left_table_id, join.right_table_id = join.right_table_id, join.left_table_id
                join.left_column_id, join.right_column_id = join.right_column_id, join.left_column_id
                join.join_type = "right"
                join.cardinality = "one_to_many" if preserving else "many_to_one"
                drill_set.source_table_id = override_id
                drill_set.source_join_path = [str(join.id)]
                drill_set.detail_columns = [str(ids.c_reg_name if preserving else ids.c_line_sku)]
                drill_set.joined_dimension_ids = [str(ids.d_payment_id)]

            if curation == "row_preserving":
                calculated_id, tag_id = uuid.uuid4(), uuid.uuid4()
                db.add_all([
                    Dimension(
                        id=calculated_id, model_id=ids.model, name="manager_lower",
                        calc_expression='LOWER("dim_region"."region_manager")',
                        calc_expression_tables=[str(ids.region)],
                    ),
                    DataTag(id=tag_id, model_id=ids.model, tag_name="private_manager"),
                ])
                drill_set.joined_dimension_ids = [str(ids.d_payment_id), str(calculated_id)]
                dimension_ids.append(calculated_id)
                await db.flush()
                await db.execute(data_tag_columns.insert().values(
                    tag_id=tag_id, model_column_id=ids.c_reg_manager,
                ))
            await db.flush()
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)
            await db.commit()

        persona_fields = dict(
            included_dimension_ids=[str(value) for value in dimension_ids],
            included_measure_ids=[str(ids.m_amount)],
            default_filters={str(ids.d_region_name): "North"},
        )
        persona = await _add_persona(factory, ids, **persona_fields)
        if curation == "expanding":
            with pytest.raises(HTTPException) as refused:
                await _drill(factory, ids, persona_id=persona)
            assert refused.value.status_code == 400
            assert refused.value.detail["error_code"] == "DRILL_EXPANDING_OVERRIDE_MULTIPLIES_MEASURE"
            return

        if curation == "implicit":
            first = await _drill(factory, ids, persona_id=persona, limit=1)
            assert first.fact_table == f"{schema}.fact_payment"
            assert first.columns == ["merchant", "payment_id", "region_name", "amount"]
            assert len(first.rows) == 1
            assert first.page.has_more and first.page.next_cursor
            second = await _drill(factory, ids, persona_id=persona, limit=1, cursor=first.page.next_cursor)
            assert second.columns == first.columns
            assert len(second.rows) == 1
            assert not second.page.has_more and second.page.next_cursor is None
            rows = first.rows + second.rows
        else:
            restricted = await _add_persona(factory, ids, **persona_fields)
            async with factory() as db:
                db.add(PersonaTagRestriction(persona_id=uuid.UUID(restricted), data_tag_id=tag_id))
                await db.commit()
            visible = await _drill(factory, ids, persona_id=persona)
            limited = await _drill(factory, ids, persona_id=restricted)
            assert visible.fact_table == limited.fact_table == f"{schema}.dim_region"
            assert visible.columns == ["region_name", "payment_id", "manager_lower", "amount"]
            assert {row["manager_lower"] for row in visible.rows} == {"nadia"}
            assert limited.columns == ["region_name", "payment_id", "amount"]
            assert limited.rows == [
                {name: value for name, value in row.items() if name != "manager_lower"}
                for row in visible.rows
            ]
            rows = limited.rows

    expected = [(payment, amount * 2) for payment, region, merchant, amount in _PAYMENTS
                if region == "N" and merchant in {"Alpha", "Gamma"}]
    assert sorted((row["payment_id"], Decimal(str(row["amount"]))) for row in rows) == expected
    assert sum(Decimal(str(row["amount"])) for row in rows) == sum(amount for _, amount in expected)


async def test_the_fallback_columns_are_the_model_attributes_that_keep_the_rows():
    """With no column set and no model default the detail rows carry every
    attribute of the model that can be listed beside a row of the measure's
    table: the measure's own table and the tables it looks up. The line
    attribute, reached through a join that repeats each payment, is not one of
    them, so there is one row per payment and the rows add up to the cell."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        response = await _drill(factory, ids)

    assert response.columns == [
        "merchant", "payment_id", "region_manager", "region_name", "amount",
    ]
    assert len(response.rows) == len(_PAYMENTS)
    assert sum(_amounts(response)) == _ALL_TOTAL
    by_payment = {row["payment_id"]: row for row in response.rows}
    assert by_payment[4]["region_manager"] == "Sami"
    assert by_payment[1]["region_name"] == "North"


@pytest.mark.parametrize("configured_child", ["default", "joined"])
@pytest.mark.parametrize("force_route", ["source", "raw"])
async def test_a_declared_one_to_one_join_is_listed_as_the_data_joins(configured_child, force_route):
    """Constitution 7.17: a declaration is trusted, as in a database. Each
    payment has two lines although the join says one, so every payment is
    listed once per line, as a default column and as a saved one."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, configured_child=configured_child,
                          line_cardinality="one_to_one", region_cardinality="one_to_one")
        response = await _drill(factory, ids, force_route=force_route)
    assert "sku" in response.columns
    assert (len(response.rows), sum(_amounts(response))) == (len(_LINES), 2 * _ALL_TOTAL)


def _assert_ambiguous_line_paths(refused) -> None:
    """The refusal names both paths to the line table (constitution 7.2)."""
    assert refused.value.status_code == 422
    assert refused.value.detail.startswith("Ambiguous join path.")
    assert "fact_payment → payment_line" in refused.value.detail
    assert "fact_payment → chosen_line → payment_line" in refused.value.detail


@pytest.mark.parametrize("configured_child", ["default", "joined"])
@pytest.mark.parametrize("force_route", [None, "source", "raw"])
async def test_a_drill_over_two_paths_to_the_line_table_is_refused(configured_child, force_route):
    """Bug-11194: a safe alternative never proves the chosen direct edge. The
    measure's table reaches the line table directly and through the bridge, so
    the drill is refused as an ambiguous path, never answered over either."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, configured_child=configured_child,
                          alternate_line_path=True)
        with pytest.raises(HTTPException) as refused:
            await _drill(factory, ids, force_route=force_route)
    _assert_ambiguous_line_paths(refused)


@pytest.mark.parametrize("force_route", ["source", "raw"])
async def test_a_saved_drill_over_a_declared_one_to_one_bridge_is_refused(force_route):
    """A declared one-to-one join does not settle two paths (constitution 7.2
    and 7.17), so every drill on the measure is refused, with or
    without a persona and on each forced route."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, configured_child="override",
                          alternate_line_path=True)
        persona_id = await _add_persona(
            factory, ids, default_filters={str(ids.d_region_name): "North"},
        )
        restricted = await _add_persona(
            factory, ids, included_dimension_ids=[str(ids.d_line_id), str(ids.d_region_name)],
            default_filters={str(ids.d_region_name): "North"},
        )
        for caller in (persona_id, restricted, None):
            with pytest.raises(HTTPException) as refused:
                await _drill(factory, ids, persona_id=caller, force_route=force_route, limit=2)
            _assert_ambiguous_line_paths(refused)


async def _listing(factory, ids, persona_id: str | None):
    """Run the saved row listing through the production execute handler."""
    import src.api.routes as routes

    async with factory() as db:
        db.info["tenant_id"] = _TENANT
        response = await routes._handle_execute(
            routes.ExecuteRequest(
                model_id=str(ids.model),
                raw_query="SELECT * FROM @payment_listing",
                protocol="jdbc", persona_id=persona_id,
            ),
            db,
            user_identity="admin@drill.test",
            persona_id=persona_id,
            tenant_id=_TENANT,
        )
        await db.commit()
        return response


async def test_a_named_query_row_listing_returns_the_columns_of_the_personas_model():
    """The listing has no persona of its own. Each caller gets the columns
    that bind over its own model: the measures it may use stay, with or
    without a dimension list; what is outside its lists is not a column; its
    default filter narrows the rows."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        dimension_list = await _add_persona(
            factory, ids,
            included_dimension_ids=[str(ids.d_payment_id), str(ids.d_merchant)],
        )
        both_lists = await _add_persona(
            factory, ids,
            included_dimension_ids=[str(ids.d_payment_id), str(ids.d_region_name)],
            included_measure_ids=[str(ids.m_fee)],
            default_filters={str(ids.d_region_name): "North"},
        )
        everyone = await _listing(factory, ids, None)
        listed = await _listing(factory, ids, dimension_list)
        narrowed = await _listing(factory, ids, both_lists)

    assert {"payment_id", "merchant", "region_name", "amount", "fee"} <= set(everyone.columns)

    # A dimension list and no measure list: both measures stay; the dimensions
    # outside the list are gone.
    assert set(listed.columns) == {"payment_id", "merchant", "amount", "fee"}
    assert sorted(Decimal(str(r["amount"])) for r in listed.rows) == sorted(
        a for _i, _r, _m, a in _PAYMENTS
    )

    # Both lists and a default filter: the listed measure only, North only.
    assert set(narrowed.columns) == {"payment_id", "region_name", "fee"}
    assert {r["payment_id"] for r in narrowed.rows} == {1, 2, 3}
    assert {r["region_name"] for r in narrowed.rows} == {"North"}


async def test_saved_query_bind_resolves_deployed_references(monkeypatch):
    from src.api import routes
    from src.semantic.snapshot_resolver import reset_request_pins

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        parameter_sql = f'SELECT "merchant" FROM "{MODEL_SLUG}" WHERE "region_name" = @Region'
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            db.add_all([
                ModelParameter(model_id=ids.model, name="@Region", param_type="string", default_value="North"),
                NamedQuery(model_id=ids.model, name="@Merchants", definition_sql=parameter_sql),
            ])
            await db.flush()
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)
        narrow = await _add_persona(factory, ids, included_dimension_ids=[str(ids.d_region_name)])

        async def tenant_db(_tenant_id):
            reset_request_pins()
            async with factory() as db:
                db.info["tenant_id"] = _TENANT
                yield db

        monkeypatch.setattr(routes._owner_db_session, "get_tenant_db", tenant_db)
        request = routes.BatchExplainRequest(
            model_id=str(ids.model), saved_item=True, expected_deployed_version_id=str(ids.version),
            statements=[
                parameter_sql, "SELECT * FROM @Merchants LIMIT 5",
                parameter_sql.replace("@Region", "@Missing"), 'SELECT * FROM "other_model"',
            ],
        )
        verdicts = await routes.explain_batch(request, current_user=_admin())
        assert verdicts.verdicts == [True, True, False, False]
        narrowed = await routes.explain_batch(request.model_copy(update={"persona_id": narrow}), current_user=_admin())
        assert narrowed.verdicts == [False, False, False, False]


async def test_published_parameter_selects_the_exact_bigint_member():
    """Bug-17780: the restored default selects one exact row through governed execution."""
    from src.api import routes

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        original = await _drill(factory, ids, expected_deployed_version_id=str(ids.version))
        assert original.rows
        exact = 9007199254740993
        published_id = uuid.uuid4()
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            await db.execute(text(f'ALTER TABLE "{schema}".fact_payment ALTER COLUMN payment_id TYPE BIGINT'))
            await db.execute(
                text(f'UPDATE "{schema}".fact_payment SET payment_id = payment_id + :offset'),
                {"offset": exact - 2},
            )
            column = await db.get(ModelColumn, ids.c_pay_id)
            column.data_type = "bigint"
            db.add(ModelParameter(
                model_id=ids.model, name="@Threshold", param_type="number",
                default_value=exact, allowed_values=[str(exact), str(exact - 1)],
            ))
            await db.flush()
            db.add(ModelVersion(
                id=published_id, model_id=ids.model, version_number=2,
                snapshot_json=await snapshot_model(ids.model, db), created_by="drill-persona-test",
            ))
            await db.flush()
            model = await db.get(Model, ids.model)
            model.deployed_version_id = published_id
            model.deploy_epoch += 1

        async with factory() as db:
            db.info["tenant_id"] = _TENANT
            answer = await routes._handle_execute(
                routes.ExecuteRequest(
                    model_id=str(ids.model), expected_deployed_version_id=str(published_id),
                    raw_query=f'SELECT merchant FROM "{MODEL_SLUG}" WHERE payment_id = @Threshold',
                    force_route="source",
                ),
                db, user_identity="admin@drill.test", tenant_id=_TENANT,
            )
        assert answer.rows == [{"merchant": "Beta"}]

        with pytest.raises(HTTPException) as stale:
            await _drill(factory, ids, expected_deployed_version_id=str(ids.version))
        assert stale.value.status_code == 409
        assert "Deployed model changed" in str(stale.value.detail)


@pytest.mark.parametrize("delete_base", [False, True])
async def test_withdrawal_checks_the_jdbc_catalogue_target(monkeypatch, delete_base):
    from src.api import routes
    from src.semantic.snapshot_resolver import reset_request_pins

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, model_slug="customers")
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            sales = Persona(
                model_id=ids.model, name="Sales", slug="sales",
                default_filters={str(ids.d_region_name): "North"},
            )
            definitions = [
                NamedQuery(
                    model_id=ids.model, name="Customers",
                    definition_sql="SELECT merchant FROM customers",
                ),
                NamedQuery(
                    model_id=ids.model, name="Customers_sales",
                    definition_sql="SELECT payment_id FROM customers",
                ),
            ]
            db.add_all([sales, *definitions])
            await db.flush()
            sales_id = str(sales.id)
            retiring, surviving = definitions if delete_base else definitions[::-1]
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)

        async def tenant_db(_tenant_id):
            reset_request_pins()
            async with factory() as db:
                db.info["tenant_id"] = _TENANT
                yield db

        monkeypatch.setattr(routes._owner_db_session, "get_tenant_db", tenant_db)
        aliases = {"customers_sales": "customers"}

        def request(gateway=True):
            headers = internal_request_headers() if gateway else {}
            return Request({
                "type": "http",
                "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
            })

        async def execute(relation, *, gateway=True, projection="*"):
            return await routes.execute_query(
                routes.ExecuteRequest(
                    model_id=str(ids.model), raw_query=f'SELECT {projection} FROM "{relation}"',
                    persona_id=sales_id, protocol="jdbc", relation_aliases=aliases,
                ),
                request=request(gateway), current_user=_admin(),
                x_simulate_principal=None, x_simulate_roles=None,
                x_simulate_groups=None, x_simulate_claims=None,
            )

        relations = {
            "Customers": ("@Customers", "merchant", {"Alpha", "Beta"}),
            "Customers_sales": ("@Customers_sales", "payment_id", {1, 2, 3}),
        }
        for relation, column, values in relations.values():
            before = await execute(relation)
            assert {row[column] for row in before.rows} == values
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            await db.delete(await db.get(NamedQuery, retiring.id))

        catalogue = await routes.list_deployed_named_objects(
            str(ids.model), request(), persona_id=sales_id, current_user=_admin(),
        )
        assert [query.name for query in catalogue.named_queries] == [surviving.name]
        assert catalogue.withdrawn_named_queries == {retiring.name: str(retiring.id)}
        public_catalogue = await routes.list_deployed_named_objects(
            str(ids.model), request(False), persona_id=sales_id, current_user=_admin(),
        )
        assert [query.name for query in public_catalogue.named_queries] == [surviving.name]
        assert "withdrawn_named_queries" not in public_catalogue.model_dump(mode="json")

        relation, column, values = relations[surviving.name]
        result = await execute(relation)
        assert {row[column] for row in result.rows} == values
        ordinary = await execute("customers_sales", projection="payment_id")
        assert {row["payment_id"] for row in ordinary.rows} == {1, 2, 3}
        retired_relation = relations[retiring.name][0]
        for relation, gateway in ((retired_relation, True), (f"@{retiring.name}", False)):
            with pytest.raises(HTTPException, match="Unknown Named Query reference") as refusal:
                await execute(relation, gateway=gateway)
            assert refusal.value.status_code == 400


async def test_the_stored_listing_serves_a_persona_only_when_it_plans_the_query_as_built():
    """The stored result of a Named Query is built under no persona. It may
    serve a persona only when binding the definition over that persona's model
    gives the plan the build used (owner rule, 2026-10-14): a persona that
    restricts nothing the definition touches qualifies; a field list that
    removes a column, or a default filter that narrows the rows, does not."""
    import src.api.routes as routes

    definition = f'SELECT "payment_id", "amount" FROM "{MODEL_SLUG}"'
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        unrestricted = await _add_persona(factory, ids)
        untouched_list = await _add_persona(
            factory, ids,
            included_dimension_ids=[str(ids.d_payment_id), str(ids.d_merchant)],
        )
        removes_amount = await _add_persona(
            factory, ids,
            included_dimension_ids=[str(ids.d_payment_id)],
            included_measure_ids=[str(ids.m_fee)],
        )
        filtered = await _add_persona(
            factory, ids, default_filters={str(ids.d_region_name): "North"},
        )
        verdicts = {}
        async with factory() as db:
            db.info["tenant_id"] = _TENANT
            for label, persona_id in (
                ("unrestricted", unrestricted),
                ("untouched_list", untouched_list),
                ("removes_amount", removes_amount),
                ("filtered", filtered),
            ):
                persona = await db.get(Persona, uuid.UUID(persona_id))
                verdicts[label] = await routes._persona_leaves_named_query_unchanged(
                    str(ids.model), db, persona, definition,
                )

    assert verdicts == {
        "unrestricted": True,
        "untouched_list": True,
        "removes_amount": False,
        "filtered": False,
    }


@pytest.mark.parametrize("use_persona", [True, False])
async def test_conformed_coordinate_drills_over_the_personas_group_surface(use_persona):
    """Bug-12969: a shared-field cell retains its group's source rows for every caller."""
    from _fact_group_questions_fixture import execute, seed_questions
    from test_field_compatibility_persona_surface_real_postgres import MODEL_SLUG as group_model

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        persona_id = await _add_persona(
            factory, ids,
            included_measure_ids=[str(ids.m_amount)],
            included_dimension_ids=[str(ids.d_region_code), str(ids.d_merchant)],
            default_filters={str(ids.d_region_code): "N"},
        ) if use_persona else None
        async with factory() as db:
            expected = (await db.execute(text(
                f'SELECT merchant, amount FROM "{schema}".fact_payment '
                'WHERE region_code = :region ORDER BY merchant, amount'
            ), {"region": "N"})).all()
        assert expected
        cell = await execute(
            factory, ids,
            f'SELECT "shared_region", SUM(amount) AS amount FROM {group_model}'
            + ('' if use_persona else " WHERE shared_region='N'") + ' GROUP BY "shared_region"',
            persona_id=persona_id,
            tenant_id=_TENANT,
        )
        assert len(cell.rows) == 1
        assert Decimal(str(cell.rows[0]["amount"])) == sum(amount for _, amount in expected)
        explicit = await _drill(
            factory, ids, persona_id=persona_id, cell={"shared_region": "N"},
            fact_group_id=str(ids.payment_group),
        )
        assert sorted((row["merchant"], Decimal(str(row["amount"])))
                      for row in explicit.rows) == expected
        response = await _drill(
            factory, ids, persona_id=persona_id, cell={"shared_region": "N"},
        )
        assert sorted((row["merchant"], Decimal(str(row["amount"])))
                      for row in response.rows) == expected
        if use_persona:
            assert "region_manager" not in response.columns
        assert "refund_region" not in response.columns
