"""Shared-dimension and payment-only row policies on real PostgreSQL.

Payments and refunds each join Channel. Three payments per channel expose any
refund fan-out. Shared Channel policies must govern refund totals and detail
rows without scanning payments, with declared join cardinality or inferred
keys. A payment-only policy can govern member discovery driven by payments,
but must refuse a refund read if its declared owner cannot be joined safely.
"""
from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from fastapi import HTTPException
from shared.tests.real_pg import registered_tenant_authority
from shared.tests.schema_setup import reusable_tenant_schema
import sqlglot
from sqlglot import exp
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db.models import (
    DataSource,
    Dimension,
    Join,
    Measure,
    Model,
    ModelColumn,
    ModelTable,
    ModelVersion,
    Project,
    ProjectConnection,
    RowSecurityRule,
)
from shared.model_snapshot.serialiser import snapshot_model
from shared.auth.middleware import CurrentUser
from shared.security.credential_crypto import encrypt_json
from shared.security.predicate_compiler import Principal
from shared.source_pool import close_all_pools, reset_pool_manager_state

from src.execution.dispatcher import execute_on_connection
from src.parsing.sql_parser import parse_sql_to_ir
from src.routing.router import route_query
from src.semantic.binder import bind_query_to_model

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.real_snapshot_resolver,
    pytest.mark.real_population_resolvers,
]

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ.get(
    "TESSALLITE_IMPORTER_REHYDRATION_DB_URL"
)

MODEL_SLUG = "bug9930model"

_CHANNELS = [("WEB", "Web"), ("MOBILE", "Mobile"), ("BRANCH", "Branch")]
# Three payments per channel: a fan-out through the shared dimension is x3.
_PAYMENTS = {"WEB": [100, 110, 120], "MOBILE": [200, 210, 220], "BRANCH": [300, 310, 320]}
# Refunds exist in WEB and MOBILE only, all distinct amounts.
_REFUNDS = {"WEB": [Decimal("7.50"), Decimal("8.25")], "MOBILE": [Decimal("9.75")]}
_REFUND_TOTAL = sum((a for amounts in _REFUNDS.values() for a in amounts), Decimal(0))
_WEB_TOTAL = sum(_REFUNDS["WEB"], Decimal(0))

_TOTAL_SQL = f'SELECT SUM("refund_amount") AS "refund_amount" FROM "{MODEL_SLUG}"'
_DETAIL_SQL = f'SELECT "refund_amount" FROM "{MODEL_SLUG}"'
_BY_CHANNEL_SQL = (
    f'SELECT "channel_name", SUM("refund_amount") AS "refund_amount" '
    f'FROM "{MODEL_SLUG}" GROUP BY "channel_name"'
)
_CHANNEL_MEMBERS_SQL = (
    f'SELECT "channel_name" FROM "{MODEL_SLUG}" GROUP BY "channel_name"'
)
# A bare measure in a grouped query is the measure at its default aggregation.
# ``Refund_Amount`` is another accepted spelling of the measure refund_amount.
_BY_CHANNEL_BARE_SPELLING_SQL = (
    f'SELECT "channel_name", Refund_Amount FROM "{MODEL_SLUG}" GROUP BY "channel_name"'
)
_UNGROUPED_CHANNEL_SQL = (
    f'SELECT "channel_name", "channel", Refund_Amount FROM "{MODEL_SLUG}" '
    'GROUP BY "channel_name"'
)


@asynccontextmanager
async def _isolated_schema():
    if not _DB_URL:
        pytest.skip("no versioning/importer Postgres URL configured")
    boot = create_async_engine(_DB_URL, future=True)
    async with boot.begin() as conn:
        # Every tenant table, empty; built once per run and emptied per test.
        schema = await reusable_tenant_schema(conn, "bug9930")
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
            async with registered_tenant_authority(_DB_URL, authority, tenant_id="bug9930-tenant"):
                yield factory, schema
    finally:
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


async def _seed(factory, schema: str, *, declare_cardinality: bool):
    cardinality = "many_to_one" if declare_cardinality else None
    ids = SimpleNamespace(
        project=uuid.uuid4(), model=uuid.uuid4(), connection=uuid.uuid4(),
        source=uuid.uuid4(),
        payments=uuid.uuid4(), refunds=uuid.uuid4(), dim=uuid.uuid4(),
        c_pay_channel=uuid.uuid4(), c_pay_amount=uuid.uuid4(),
        c_ref_channel=uuid.uuid4(), c_ref_amount=uuid.uuid4(),
        c_dim_code=uuid.uuid4(), c_dim_name=uuid.uuid4(),
        version=uuid.uuid4(),
    )
    async with factory() as db:
        await db.execute(text(
            f'CREATE TABLE "{schema}"."payment_transaction" ('
            "channel_code text NOT NULL, amount numeric NOT NULL)"
        ))
        await db.execute(text(
            f'CREATE TABLE "{schema}"."refunds" ('
            "channel_code text NOT NULL, refund_amount numeric NOT NULL)"
        ))
        await db.execute(text(
            f'CREATE TABLE "{schema}"."dim_channel_code" ('
            "channel_code text PRIMARY KEY, channel_name text NOT NULL)"
        ))
        for code, name in _CHANNELS:
            await db.execute(
                text(f'INSERT INTO "{schema}"."dim_channel_code" VALUES (:c, :n)'),
                {"c": code, "n": name},
            )
        for code, amounts in _PAYMENTS.items():
            for amount in amounts:
                await db.execute(
                    text(f'INSERT INTO "{schema}"."payment_transaction" VALUES (:c, :a)'),
                    {"c": code, "a": amount},
                )
        for code, amounts in _REFUNDS.items():
            for amount in amounts:
                await db.execute(
                    text(f'INSERT INTO "{schema}"."refunds" VALUES (:c, :a)'),
                    {"c": code, "a": amount},
                )

        db.add(Project(id=ids.project, slug="bug9930-project", display_name="Bug 9930"))
        db.add(ProjectConnection(
            id=ids.connection, project_id=ids.project,
            display_name="same-db", connection_type="postgresql",
            encrypted_credentials=_real_encrypted_credentials(),
            config={"schema": schema},
        ))
        db.add(Model(
            id=ids.model, project_id=ids.project, slug=MODEL_SLUG,
            display_name="Bug 9930 model", seed="bug9930seed",
        ))
        db.add(DataSource(
            id=ids.source, model_id=ids.model,
            project_connection_id=ids.connection, source_type="postgresql",
            display_name="source", default_schema=schema, config={},
        ))
        await db.flush()
        db.add_all([
            ModelTable(
                id=ids.payments, model_id=ids.model, source_id=ids.source,
                table_type="dim_aggregate",
                physical_name=f"{schema}.payment_transaction",
                alias="payment_transaction", display_name="Payments",
            ),
            ModelTable(
                id=ids.refunds, model_id=ids.model, source_id=ids.source,
                table_type="fact", physical_name=f"{schema}.refunds",
                alias="refunds", display_name="Refunds",
            ),
            ModelTable(
                id=ids.dim, model_id=ids.model, source_id=ids.source,
                table_type="dim_aggregate",
                physical_name=f"{schema}.dim_channel_code",
                alias="dim_channel_code", display_name="Channel",
            ),
        ])
        await db.flush()
        db.add_all([
            ModelColumn(id=ids.c_pay_channel, model_table_id=ids.payments,
                        column_name="channel_code", data_type="text", is_nullable=False),
            ModelColumn(id=ids.c_pay_amount, model_table_id=ids.payments,
                        column_name="amount", data_type="numeric", is_nullable=False),
            ModelColumn(id=ids.c_ref_channel, model_table_id=ids.refunds,
                        column_name="channel_code", data_type="text", is_nullable=False),
            ModelColumn(id=ids.c_ref_amount, model_table_id=ids.refunds,
                        column_name="refund_amount", data_type="numeric", is_nullable=False),
            ModelColumn(id=ids.c_dim_code, model_table_id=ids.dim,
                        column_name="channel_code", data_type="text",
                        is_nullable=False, is_primary_key=True),
            ModelColumn(id=ids.c_dim_name, model_table_id=ids.dim,
                        column_name="channel_name", data_type="text", is_nullable=False),
        ])
        await db.flush()
        db.add_all([
            Join(
                model_id=ids.model,
                left_table_id=ids.payments, right_table_id=ids.dim,
                join_type="left", cardinality=cardinality,
                left_column_id=ids.c_pay_channel, right_column_id=ids.c_dim_code,
                population_participation="preserve_base_rows",
                population_participation_source="manual",
            ),
            Join(
                model_id=ids.model,
                left_table_id=ids.refunds, right_table_id=ids.dim,
                join_type="left", cardinality=cardinality,
                left_column_id=ids.c_ref_channel, right_column_id=ids.c_dim_code,
                population_participation="preserve_base_rows",
                population_participation_source="manual",
            ),
            Dimension(model_id=ids.model, name="channel_code",
                      source_column_id=ids.c_pay_channel),
            Dimension(model_id=ids.model, name="channel",
                      source_column_id=ids.c_dim_code),
            Dimension(model_id=ids.model, name="channel_name",
                      source_column_id=ids.c_dim_name),
            Measure(model_id=ids.model, name="amount", source_column_id=ids.c_pay_amount,
                    measure_type="standard", data_type="numeric", default_agg="sum"),
            Measure(model_id=ids.model, name="refund_amount",
                    source_column_id=ids.c_ref_amount,
                    measure_type="standard", data_type="numeric", default_agg="sum"),
            RowSecurityRule(
                model_id=ids.model, name="Shared web and mobile",
                dimension_path="channel", rule_type="role_predicate",
                predicate_expression="in('channel', 'WEB', 'MOBILE')",
                applies_to_roles=["digital"], is_enabled=True,
            ),
            RowSecurityRule(
                model_id=ids.model, name="Shared web only",
                dimension_path="channel", rule_type="role_predicate",
                predicate_expression="in('channel', 'WEB')",
                applies_to_roles=["web"], is_enabled=True,
            ),
            RowSecurityRule(
                model_id=ids.model, name="Payments web only",
                dimension_path="channel_code", rule_type="role_predicate",
                predicate_expression="in('channel_code', 'WEB')",
                applies_to_roles=["payments_web"], is_enabled=True,
            ),
        ])
        await db.commit()

    async with factory() as db:
        snapshot = await snapshot_model(ids.model, db)
        db.add(ModelVersion(
            id=ids.version, model_id=ids.model, version_number=1,
            snapshot_json=snapshot, summary="bug-9930 fixture deploy",
            created_by="bug-9930-test",
        ))
        await db.flush()
        model = await db.get(Model, ids.model)
        model.deployed_version_id = ids.version
        model.deploy_epoch = 1
        await db.commit()
    return ids


def _scanned_relations(sql: str) -> set[str]:
    tree = sqlglot.parse_one(sql, read="postgres")
    return {(t.name or "").lower() for t in tree.find_all(exp.Table) if t.name}


async def _serve(factory, ids, sql: str, principal: Principal | None, *, force_route=None):
    """Route and execute ONE query exactly as the product does."""
    async with factory() as db:
        db.info["tenant_id"] = "bug9930-tenant"
        logical = parse_sql_to_ir(sql, str(ids.model))
        bound = await bind_query_to_model(logical, db, include_hidden=False)
        decision = await route_query(bound, db, principal=principal, force_route=force_route)
        connection = await db.get(ProjectConnection, ids.connection)
        rows, _bytes, _columns = await execute_on_connection(
            decision.rewritten_query, connection, db,
        )
        await db.commit()
        return decision, rows


def _num(value) -> Decimal:
    return Decimal(str(value))


_ADMIN = Principal.from_current_user(
    CurrentUser("admin@bug9930.test", "tenant", "admin@bug9930.test", role="tenant_admin"),
)
_DIGITAL = Principal(user_identity="digital@bug9930.test", roles=frozenset({"digital"}))
_WEB = Principal(user_identity="web@bug9930.test", roles=frozenset({"web"}))
_PAYMENTS_WEB = Principal("payments@bug9930.test", roles=frozenset({"payments_web"}))


_SEED_VARIANTS = pytest.mark.parametrize(
    "declare_cardinality", [True, False], ids=["declared-cardinality", "keys-only"],
)


@_SEED_VARIANTS
async def test_fully_admitted_principal_gets_the_unmultiplied_refund_total(
    declare_cardinality,
):
    """The rule admits every refund channel, so the governed total must equal
    the unrestricted total and the hand sum -- not three times it."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, declare_cardinality=declare_cardinality)
        _, u_rows = await _serve(factory, ids, _TOTAL_SQL, _ADMIN)
        governed, g_rows = await _serve(factory, ids, _TOTAL_SQL, _DIGITAL)

    assert _num(u_rows[0]["refund_amount"]) == _REFUND_TOTAL
    assert governed.route_type == "source"
    assert _num(g_rows[0]["refund_amount"]) == _REFUND_TOTAL, (
        "the row-security owner join multiplied the refund total: "
        f"{g_rows[0]['refund_amount']} vs {_REFUND_TOTAL}\nSQL: {governed.rewritten_query}"
    )
    assert "payment_transaction" not in _scanned_relations(governed.rewritten_query), (
        governed.rewritten_query
    )
    assert "dim_channel_code" in _scanned_relations(governed.rewritten_query)


@_SEED_VARIANTS
async def test_shared_policy_restricts_refund_totals_to_the_admitted_channel(
    declare_cardinality,
):
    """Binding the predicate to the dimension owner must still filter: the
    web-only principal receives the WEB refunds, per channel and in total."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, declare_cardinality=declare_cardinality)
        total, t_rows = await _serve(factory, ids, _TOTAL_SQL, _WEB)
        by_channel, c_rows = await _serve(factory, ids, _BY_CHANNEL_SQL, _WEB)

    assert _num(t_rows[0]["refund_amount"]) == _WEB_TOTAL, total.rewritten_query
    assert {r["channel_name"]: _num(r["refund_amount"]) for r in c_rows} == {
        "Web": _WEB_TOTAL,
    }, by_channel.rewritten_query
    for decision in (total, by_channel):
        assert decision.route_type == "source"
        assert _scanned_relations(decision.rewritten_query) == {"refunds", "dim_channel_code"}


@_SEED_VARIANTS
async def test_payment_policy_governs_member_discovery_and_refuses_unsafe_refund_reads(
    declare_cardinality,
):
    """A measureless member query can start at the security owner fact.

    Its GROUP BY collapses repeated fact rows, so the owner-to-dimension join
    filters the visible member set without changing an aggregate value.
    """
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, declare_cardinality=declare_cardinality)
        decision, rows = await _serve(
            factory,
            ids,
            _CHANNEL_MEMBERS_SQL,
            _PAYMENTS_WEB,
        )
        for force_route in (None, "raw"):
            with pytest.raises(HTTPException) as refused:
                await _serve(factory, ids, _TOTAL_SQL, _PAYMENTS_WEB, force_route=force_route)
            assert refused.value.status_code == 403
            assert refused.value.detail["reason_code"] == "security_column_owner_not_scanned"

    assert [row["channel_name"] for row in rows] == ["Web"]
    assert _scanned_relations(decision.rewritten_query) == {
        "payment_transaction",
        "dim_channel_code",
    }


@_SEED_VARIANTS
async def test_shared_policy_returns_exact_refund_details_on_normal_and_forced_raw_reads(
    declare_cardinality,
):
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, declare_cardinality=declare_cardinality)
        for principal, channels in ((_DIGITAL, ("WEB", "MOBILE")), (_WEB, ("WEB",))):
            expected = sorted(amount for channel in channels for amount in _REFUNDS[channel])
            for force_route, sql in ((None, _DETAIL_SQL), ("raw", _TOTAL_SQL)):
                decision, rows = await _serve(factory, ids, sql, principal, force_route=force_route)
                assert decision.route_type == "raw"
                assert sorted(_num(row["refund_amount"]) for row in rows) == expected
                assert _scanned_relations(decision.rewritten_query) == {"refunds", "dim_channel_code"}


@pytest.mark.parametrize("force_route", [None, "source"], ids=["routed", "forced-source"])
async def test_bare_measure_spelling_is_grouped_alike_with_and_without_row_security(force_route):
    """A measure the binder bound under another spelling is a measure, not an
    ungrouped dimension, for a caller with or without row security and on a
    pinned source route; a genuinely ungrouped dimension is refused for both
    (Bug-17677, Bug-13647)."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema, declare_cardinality=True)
        served = {}
        for label, principal in (("open", _ADMIN), ("web", _WEB)):
            decision, rows = await _serve(
                factory, ids, _BY_CHANNEL_BARE_SPELLING_SQL, principal, force_route=force_route,
            )
            assert decision.route_type == "source", decision.reason
            served[label] = {
                row["channel_name"]: _num(next(v for k, v in row.items() if k != "channel_name"))
                for row in rows
            }
        for principal in (_ADMIN, _WEB):
            with pytest.raises(HTTPException) as refused:
                await _serve(factory, ids, _UNGROUPED_CHANNEL_SQL, principal, force_route=force_route)
            assert refused.value.status_code == 422
            assert "Dimension 'channel' appears in SELECT but not in GROUP BY" in refused.value.detail

    assert served["open"] == {"Web": _WEB_TOTAL, "Mobile": sum(_REFUNDS["MOBILE"], Decimal(0))}
    assert served["web"] == {"Web": _WEB_TOTAL}
