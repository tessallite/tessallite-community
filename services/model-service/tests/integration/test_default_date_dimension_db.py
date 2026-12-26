"""Default date dimension of a measure: eligibility, save rules and guards.

Bug-10929. Real Postgres, real handlers. The model has one fact table with
dates of every kind, one joined table and one table with no join:

* eligible: a DATE column, a TIMESTAMP column, a DATE column on the joined
  table, and a user-defined attribute of type date;
* not eligible: an integer date key, a text date, a time of day, a
  user-defined attribute of type varchar, a calculated dimension with no
  typed source, and a DATE column on the table that is not joined.

Skipped unless ``TESSALLITE_VERSIONING_DB_URL`` points at a reachable Postgres.
"""
from __future__ import annotations

import types
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    AggregateColumn,
    AggregateDefinition,
    DataSource,
    DataTarget,
    Dimension,
    FactGroup,
    FactGroupTableBinding,
    HierarchyDefinition,
    HierarchyLevel,
    Join,
    Measure,
    Model,
    ModelColumn,
    ModelTable,
    ModelVersion,
    Project,
    ProjectConnection,
    UserAccessBinding,
    UserDefinedAttribute,
)
from shared.schemas.pydantic_models import (
    CalculatedExpressionValidateRequest,
    DimensionUpdate,
    MeasureCreate,
    MeasureUpdate,
    ModelTableUpdate,
    UserDefinedAttributeUpdate,
)
from shared.semantic.model_alerts import CATEGORY_INVALID_MEASURE, list_open_alerts
from shared.semantic.model_validator import revalidate_model
from src.api._default_date_dimension import (
    REASON_NO_BACKING,
    REASON_NOT_DATE_TYPE,
    REASON_NOT_JOINED,
    classify_candidates,
)
from src.api.measures import (
    create_measure,
    delete_measure,
    get_measure,
    list_available_variants,
    list_default_date_dimensions,
    update_measure,
    validate_calculated_expression,
)
from src.api.dimensions import update_dimension
from src.api.sources import delete_source
from src.api.table_attributes import delete_table_attribute
from src.api.tables import (
    ApplyClassificationRequest,
    ClassificationOverride,
    apply_classification,
    delete_table,
    update_table,
)
from src.api.user_defined_attributes import update_user_defined_attribute
from src.api.validation import validate_model

from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no DB URL configured"),
]

_USER = types.SimpleNamespace(
    tenant_id="acme", raw_token="t", user_id="u@test", email="u@test",
    role="admin", is_embed=False,
)


@dataclass(frozen=True)
class _Model:
    project: uuid.UUID
    model: uuid.UUID
    fact: uuid.UUID
    columns: dict[str, uuid.UUID]
    udas: dict[str, uuid.UUID]


async def _seed(db) -> _Model:
    project, model, conn, source = (uuid.uuid4() for _ in range(4))
    db.add(Project(id=project, slug=f"p-{project.hex[:8]}", display_name="P"))
    db.add(ProjectConnection(
        id=conn, project_id=project, display_name="C",
        connection_type="postgresql", encrypted_credentials=b"x", config={},
    ))
    db.add(Model(
        id=model, project_id=project, slug=f"m-{model.hex[:8]}",
        display_name="M", seed=uuid.uuid4().hex,
    ))
    await db.flush()
    await acquire_model_definition_lock(db, model)
    db.add(DataSource(
        id=source, model_id=model, project_connection_id=conn,
        source_type="postgresql", display_name="S", config={},
    ))
    await db.flush()
    tables = {}
    for name, kind in (("txn", "fact"), ("account", "dim_detail"), ("orphan", "dim_detail")):
        tables[name] = uuid.uuid4()
        db.add(ModelTable(
            id=tables[name], model_id=model, source_id=source, table_type=kind,
            physical_name=name, alias=name, display_name=name,
        ))
    await db.flush()
    columns: dict[str, uuid.UUID] = {}
    for table, name, data_type in (
        ("txn", "amount", "numeric"),
        ("txn", "account_id", "integer"),
        ("txn", "business_date", "date"),
        ("txn", "posted_at", "timestamp without time zone"),
        ("txn", "date_key", "integer"),
        ("txn", "date_text", "varchar"),
        ("txn", "at_time", "time"),
        ("account", "id", "integer"),
        ("account", "opened_on", "date"),
        ("orphan", "d", "date"),
    ):
        columns[name] = uuid.uuid4()
        db.add(ModelColumn(
            id=columns[name], model_table_id=tables[table], column_name=name,
            data_type=data_type,
        ))
    await db.flush()
    db.add(Join(
        model_id=model, left_table_id=tables["txn"], right_table_id=tables["account"],
        left_column_id=columns["account_id"], right_column_id=columns["id"],
        join_type="left",
    ))
    udas: dict[str, uuid.UUID] = {}
    for name, expression, output in (
        ("biz_day", "CAST(date_text AS DATE)", "date"),
        ("label", "UPPER(date_text)", "varchar"),
    ):
        udas[name] = uuid.uuid4()
        db.add(UserDefinedAttribute(
            id=udas[name], model_id=model, table_id=tables["txn"], name=name,
            expression=expression, output_data_type=output, validated=True,
        ))
    await db.flush()
    for name in ("business_date", "posted_at", "date_key", "date_text", "at_time",
                 "opened_on", "d"):
        db.add(Dimension(model_id=model, name=name, source_column_id=columns[name]))
    for name in ("biz_day", "label"):
        db.add(Dimension(model_id=model, name=name, user_defined_attribute_id=udas[name]))
    db.add(Dimension(
        model_id=model, name="calc_only", calc_expression="1",
    ))
    await db.commit()
    return _Model(project, model, tables["txn"], columns, udas)


@asynccontextmanager
async def _routes_on(db):
    async def _tenant_db(_tenant_id):
        yield db

    with (
        patch("src.api.measures.get_tenant_db", new=_tenant_db),
        patch("src.api.user_defined_attributes.get_tenant_db", new=_tenant_db),
        patch("src.api.table_attributes.get_tenant_db", new=_tenant_db),
        patch("src.api.dimensions.get_tenant_db", new=_tenant_db),
        patch("src.api.tables.get_tenant_db", new=_tenant_db),
        patch("src.api.sources.get_tenant_db", new=_tenant_db),
        patch("src.api.hierarchies.get_tenant_db", new=_tenant_db),
        patch("src.api.validation.get_tenant_db", new=_tenant_db),
        patch("src.api.measures.enforce_model_scope", new=lambda *a, **k: None),
    ):
        yield


@asynccontextmanager
async def _model(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            seeded = await _seed(db)
            async with _routes_on(db):
                yield db, seeded


def _balance(m: _Model, **fields) -> MeasureCreate:
    return MeasureCreate(
        name=fields.pop("name", "balance"), source_table_id=m.fact,
        source_column_name="amount", default_agg="sum", **fields,
    )


async def test_one_rule_decides_which_dimensions_are_offered(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, m):
        rows = await classify_candidates(db, m.model, measure_table=m.fact)
        verdict = {c.dimension_name: c.reason for c in rows}
        assert verdict == {
            "business_date": None,
            "posted_at": None,
            "opened_on": None,
            "biz_day": None,
            "date_key": REASON_NOT_DATE_TYPE,
            "date_text": REASON_NOT_DATE_TYPE,
            "at_time": REASON_NOT_DATE_TYPE,
            "label": REASON_NOT_DATE_TYPE,
            "d": REASON_NOT_JOINED,
            "calc_only": REASON_NO_BACKING,
        }
        by_name = {c.dimension_name: c for c in rows}
        assert by_name["business_date"].column_id == m.columns["business_date"]
        assert by_name["business_date"].uda_id is None
        assert by_name["biz_day"].uda_id == m.udas["biz_day"]
        assert by_name["biz_day"].column_id is None


async def test_pick_list_endpoint_returns_the_same_verdicts(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, m):
        result = await list_default_date_dimensions(
            m.project, m.model, measure_id=None, source_table_id=m.fact,
            user_defined_attribute_id=None, current_user=_USER, _=None,
        )
        assert sorted(o.dimension_name for o in result.eligible) == [
            "biz_day", "business_date", "opened_on", "posted_at",
        ]
        assert {o.dimension_name: o.reason for o in result.ineligible} == {
            "date_key": REASON_NOT_DATE_TYPE,
            "date_text": REASON_NOT_DATE_TYPE,
            "at_time": REASON_NOT_DATE_TYPE,
            "label": REASON_NOT_DATE_TYPE,
            "d": REASON_NOT_JOINED,
            "calc_only": REASON_NO_BACKING,
        }


async def test_measure_without_a_table_is_offered_every_date_dimension(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, m):
        result = await list_default_date_dimensions(
            m.project, m.model, measure_id=None, source_table_id=None,
            user_defined_attribute_id=None, current_user=_USER, _=None,
        )
        assert "d" in {o.dimension_name for o in result.eligible}


async def test_semi_additive_behaviour_needs_a_default_date(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, m):
        with pytest.raises(HTTPException) as refused:
            await create_measure(
                m.project, m.model,
                _balance(m, semi_additive_behavior="last_non_empty"),
                current_user=_USER,
            )
        assert refused.value.status_code == 422
        assert "Default date dimension" in refused.value.detail
        assert "balance" in refused.value.detail
        assert (await db.execute(select(Measure))).scalars().all() == []


@pytest.mark.parametrize("behaviour", [
    "last_non_empty", "first_non_empty", "min", "max", "avg_of_children",
])
async def test_create_stores_a_column_default_date(tenant_schema_pool, behaviour):
    async with _model(tenant_schema_pool) as (db, m):
        resp = await create_measure(
            m.project, m.model,
            _balance(
                m, semi_additive_behavior=behaviour,
                date_dimension_column_id=m.columns["business_date"],
            ),
            current_user=_USER,
        )
        assert resp.date_dimension_column_id == m.columns["business_date"]
        assert resp.date_dimension_uda_id is None
        row = await db.get(Measure, resp.id)
        assert row.date_dimension_column_id == m.columns["business_date"]


async def test_create_stores_a_date_attribute_default_date(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, m):
        resp = await create_measure(
            m.project, m.model,
            _balance(
                m, semi_additive_behavior="last_non_empty",
                date_dimension_uda_id=m.udas["biz_day"],
            ),
            current_user=_USER,
        )
        assert resp.date_dimension_uda_id == m.udas["biz_day"]
        assert resp.date_dimension_column_id is None


@pytest.mark.parametrize("field,key,fragment", [
    ("date_dimension_column_id", "date_key", "not a date or timestamp"),
    ("date_dimension_column_id", "date_text", "not a date or timestamp"),
    ("date_dimension_column_id", "at_time", "not a date or timestamp"),
    ("date_dimension_column_id", "d", "not joined"),
    ("date_dimension_column_id", "amount", "must be one of the model's date dimensions"),
    ("date_dimension_uda_id", "label", "not a date or timestamp"),
])
async def test_save_rejects_what_the_pick_list_does_not_offer(
    tenant_schema_pool, field, key, fragment,
):
    async with _model(tenant_schema_pool) as (db, m):
        ref = (m.udas if field.endswith("uda_id") else m.columns)[key]
        with pytest.raises(HTTPException) as refused:
            await create_measure(
                m.project, m.model, _balance(m, **{field: ref}), current_user=_USER,
            )
        assert refused.value.status_code == 422
        assert fragment in refused.value.detail
        assert (await db.execute(select(Measure))).scalars().all() == []


async def test_default_date_picker_and_writes_refuse_a_date_on_another_fact(tenant_schema_pool):
    """Bug-14534: a shared dimension join cannot make one fact date another fact."""
    async with _model(tenant_schema_pool) as (db, m):
        await acquire_model_definition_lock(db, m.model)
        fact = await db.get(ModelTable, m.fact)
        account_date = await db.get(ModelColumn, m.columns["opened_on"])
        inventory = ModelTable(
            model_id=m.model, source_id=fact.source_id, table_type="fact",
            alias="inventory", physical_name="inventory", display_name="Inventory",
        )
        sales_group = FactGroup(model_id=m.model, name="Sales", slug="sales")
        stock_group = FactGroup(model_id=m.model, name="Stock", slug="stock")
        db.add_all([inventory, sales_group, stock_group])
        await db.flush()
        inventory_date = ModelColumn(
            model_table_id=inventory.id, column_name="snapshot_date", data_type="date",
        )
        db.add(inventory_date)
        await db.flush()
        db.add_all([
            Dimension(model_id=m.model, name="snapshot_date", source_column_id=inventory_date.id),
            FactGroupTableBinding(fact_group_id=sales_group.id, model_table_id=m.fact),
            FactGroupTableBinding(fact_group_id=stock_group.id, model_table_id=inventory.id),
            FactGroupTableBinding(fact_group_id=sales_group.id, model_table_id=account_date.model_table_id),
            FactGroupTableBinding(fact_group_id=stock_group.id, model_table_id=account_date.model_table_id),
            Join(
                model_id=m.model, left_table_id=inventory.id, right_table_id=account_date.model_table_id,
                left_column_id=inventory_date.id, right_column_id=account_date.id,
                join_type="left", cardinality="many_to_one",
            ),
        ])
        await db.commit()
        inventory_date_id = inventory_date.id
        options = await list_default_date_dimensions(
            m.project, m.model, measure_id=None, source_table_id=m.fact,
            user_defined_attribute_id=None, current_user=_USER, _=None,
        )
        assert "opened_on" in {option.dimension_name for option in options.eligible}
        assert any(o.column_id == inventory_date_id and o.reason == "other_fact_table" for o in options.ineligible)
        with pytest.raises(HTTPException, match="different fact table") as create_refused:
            await create_measure(
                m.project, m.model, _balance(m, date_dimension_column_id=inventory_date_id),
                current_user=_USER,
            )
        assert create_refused.value.status_code == 422
        await db.rollback()
        base = await create_measure(
            m.project, m.model, _balance(m, date_dimension_column_id=m.columns["business_date"]),
            current_user=_USER,
        )
        base_id = base.id
        with pytest.raises(HTTPException, match="different fact table") as update_refused:
            await update_measure(
                m.project, m.model, base_id,
                MeasureUpdate(date_dimension_column_id=inventory_date_id), current_user=_USER,
            )
        assert update_refused.value.status_code == 422
        await db.rollback()
        stored = await db.get(Measure, base_id)
        assert stored.date_dimension_column_id == m.columns["business_date"]
        # A version saved before the write guard cannot publish the invalid date.
        from shared.model_snapshot.serialiser import snapshot_model
        from src.api.versions import _validate_snapshot_for_deploy

        snapshot = await snapshot_model(m.model, db)
        snapshot["measures"][0]["date_dimension_column_id"] = str(inventory_date_id)
        with pytest.raises(HTTPException, match="different fact table") as deploy_refused:
            _validate_snapshot_for_deploy(snapshot, uuid.uuid4(), 1)
        assert deploy_refused.value.status_code == 409


async def test_selected_alias_proves_canonical_default_dates_for_its_fact(tenant_schema_pool):
    from shared.schema_drift.remediation import copy_registered_column
    from src.api._default_date_dimension import default_date_findings

    async with _model(tenant_schema_pool) as (db, m):
        await acquire_model_definition_lock(db, m.model)
        opened = await db.get(ModelColumn, m.columns["opened_on"])
        account = await db.get(ModelTable, opened.model_table_id)
        group = FactGroup(model_id=m.model, name="Sales", slug="sales")
        day = UserDefinedAttribute(
            model_id=m.model, table_id=account.id, name="opening_day",
            expression="CAST(opened_on AS DATE)", output_data_type="date", validated=True,
        )
        db.add_all([group, day])
        await db.flush()
        db.add_all([
            Dimension(model_id=m.model, name=day.name, user_defined_attribute_id=day.id),
            FactGroupTableBinding(fact_group_id=group.id, model_table_id=m.fact),
        ])

        async def add_role(name):
            alias = ModelTable(
                model_id=m.model, source_id=account.source_id, table_type=account.table_type,
                alias_of_table_id=account.id, physical_name=account.physical_name,
                alias=name, display_name=name.title(),
            )
            db.add(alias)
            await db.flush()
            key = copy_registered_column(
                await db.get(ModelColumn, m.columns["id"]), alias.id, source_column_id=m.columns["id"],
            )
            date = copy_registered_column(opened, alias.id, source_column_id=opened.id)
            db.add_all([key, date])
            await db.flush()
            binding = FactGroupTableBinding(fact_group_id=group.id, model_table_id=alias.id)
            role_join = Join(
                model_id=m.model, left_table_id=m.fact, right_table_id=alias.id,
                left_column_id=m.columns["account_id"], right_column_id=key.id,
                join_type="left", cardinality="many_to_one",
            )
            db.add_all([
                binding, role_join,
                Dimension(model_id=m.model, name=f"{name}_opened_on", source_column_id=date.id),
            ])
            await db.flush()
            return date, role_join, binding

        copied, join, _ = await add_role("buyer")
        await db.commit()

        async def offered():
            options = await list_default_date_dimensions(
                m.project, m.model, measure_id=None, source_table_id=m.fact,
                user_defined_attribute_id=None, current_user=_USER, _=None,
            )
            return {option.dimension_name for option in options.eligible}

        dates = {"opened_on", "opening_day"}
        all_dates = dates | {"buyer_opened_on"}
        assert all_dates <= await offered()
        base = await create_measure(
            m.project, m.model, _balance(m, date_dimension_column_id=opened.id), current_user=_USER,
        )
        assert (await db.get(Measure, base.id)).date_dimension_column_id == opened.id
        await update_measure(
            m.project, m.model, base.id, MeasureUpdate(date_dimension_uda_id=day.id), current_user=_USER,
        )
        stored = await db.get(Measure, base.id)
        assert stored.date_dimension_uda_id == day.id and stored.date_dimension_column_id is None
        assert not await default_date_findings(db, m.model)

        buyer = await create_measure(
            m.project, m.model,
            _balance(m, name="buyer_balance", semi_additive_behavior="last_non_empty",
                     date_dimension_column_id=copied.id),
            current_user=_USER,
        )
        assert (await db.get(Measure, buyer.id)).date_dimension_column_id == copied.id
        assert not await default_date_findings(db, m.model)

        await acquire_model_definition_lock(db, m.model)
        original = FactGroupTableBinding(fact_group_id=group.id, model_table_id=account.id)
        db.add(original)
        await db.flush()
        assert all_dates <= await offered()
        assert not await default_date_findings(db, m.model)
        await update_measure(
            m.project, m.model, base.id, MeasureUpdate(date_dimension_column_id=opened.id),
            current_user=_USER,
        )
        await db.refresh(stored)
        assert stored.date_dimension_column_id == opened.id and stored.date_dimension_uda_id is None
        assert (await db.get(Measure, buyer.id)).date_dimension_column_id == copied.id
        assert not await default_date_findings(db, m.model)

        await acquire_model_definition_lock(db, m.model)
        copied.alias_of_column_id = None
        await db.flush()
        options = await offered()
        assert dates <= options
        assert "buyer_opened_on" not in options
        copied.alias_of_column_id = opened.id

        original_join = (await db.scalars(select(Join).where(
            Join.left_table_id == m.fact, Join.right_table_id == account.id,
        ))).one()
        await db.delete(original_join)
        await db.flush()
        options = await offered()
        assert dates.isdisjoint(options)
        assert "buyer_opened_on" in options
        findings = await default_date_findings(db, m.model)
        assert {mid for mid, _, _ in findings} == {base.id}

        await db.delete(original)
        _, _, seller = await add_role("seller")
        options = await offered()
        assert dates.isdisjoint(options)
        assert {"buyer_opened_on", "seller_opened_on"} <= options
        await db.delete(seller)
        await db.flush()
        assert all_dates <= await offered()

        copied.alias_of_column_id = None
        await db.flush()
        assert all_dates.isdisjoint(await offered())
        copied.alias_of_column_id = opened.id
        await db.delete(join)
        await db.flush()
        assert all_dates.isdisjoint(await offered())
        findings = await default_date_findings(db, m.model)
        assert {base.id, buyer.id} <= {mid for mid, _, reason in findings if "not joined" in reason}

        # Both disconnected choices must be changes from the stored default.
        await update_measure(
            m.project, m.model, base.id,
            MeasureUpdate(date_dimension_column_id=m.columns["business_date"]), current_user=_USER,
        )
        for column_id in (copied.id, opened.id):
            with pytest.raises(HTTPException, match="not joined") as refused:
                await update_measure(
                    m.project, m.model, base.id, MeasureUpdate(date_dimension_column_id=column_id),
                    current_user=_USER,
                )
            assert refused.value.status_code == 422
            await db.rollback()
            await db.refresh(stored)
            assert stored.date_dimension_column_id == m.columns["business_date"]


async def test_a_measure_has_one_default_date_not_two(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (_db, m):
        with pytest.raises(ValidationError):
            _balance(
                m, date_dimension_column_id=m.columns["business_date"],
                date_dimension_uda_id=m.udas["biz_day"],
            )
        with pytest.raises(ValidationError):
            MeasureUpdate(
                date_dimension_column_id=m.columns["business_date"],
                date_dimension_uda_id=m.udas["biz_day"],
            )


async def test_update_swaps_the_backing_and_carries_it_to_variants(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, m):
        base = await create_measure(
            m.project, m.model,
            _balance(m, date_dimension_column_id=m.columns["business_date"]),
            current_user=_USER,
        )
        variant_id = uuid.uuid4()
        db.add(Measure(
            id=variant_id, model_id=m.model, name="balance_lag",
            source_column_id=m.columns["amount"], variant_kind="lag_n",
            variant_of_measure_id=base.id,
            date_dimension_column_id=m.columns["business_date"],
        ))
        await db.commit()

        update = MeasureUpdate(date_dimension_uda_id=m.udas["biz_day"])
        with pytest.raises(HTTPException) as warning:
            await update_measure(m.project, m.model, base.id, update, current_user=_USER)
        await db.rollback()
        resp = await update_measure(
            m.project, m.model, base.id, update, current_user=_USER,
            request=_confirmed(warning.value.detail),
        )
        assert resp.date_dimension_uda_id == m.udas["biz_day"]
        assert resp.date_dimension_column_id is None
        variant = await db.get(Measure, variant_id)
        await db.refresh(variant)
        assert variant.date_dimension_uda_id == m.udas["biz_day"]
        assert variant.date_dimension_column_id is None


async def test_update_to_semi_additive_needs_a_default_date(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, m):
        base = await create_measure(
            m.project, m.model, _balance(m), current_user=_USER,
        )
        with pytest.raises(HTTPException) as refused:
            await update_measure(
                m.project, m.model, base.id,
                MeasureUpdate(semi_additive_behavior="max"), current_user=_USER,
            )
        assert refused.value.status_code == 422
        assert "Default date dimension" in refused.value.detail
        await db.rollback()

        resp = await update_measure(
            m.project, m.model, base.id,
            MeasureUpdate(
                semi_additive_behavior="max",
                date_dimension_column_id=m.columns["posted_at"],
            ),
            current_user=_USER,
        )
        assert resp.semi_additive_behavior == "max"
        assert resp.date_dimension_column_id == m.columns["posted_at"]

        with pytest.raises(HTTPException) as cleared:
            await update_measure(
                m.project, m.model, base.id,
                MeasureUpdate(date_dimension_column_id=None), current_user=_USER,
            )
        assert cleared.value.status_code == 422


@pytest.mark.parametrize("measure_type", ["calculated", "composite"])
async def test_derived_measure_cannot_save_a_period_rule(tenant_schema_pool, measure_type):
    async with _model(tenant_schema_pool) as (db, m):
        fields = (
            {"expression": 'measure("balance")', "calc_agg_mode": "expression_as_written"}
            if measure_type == "calculated" else {"composite_program": {}}
        )
        period_rule = {
            "semi_additive_behavior": "last_non_empty",
            "date_dimension_column_id": m.columns["business_date"],
        }
        with pytest.raises(ValidationError, match=f"{measure_type.capitalize()} measures cannot use semi-additive"):
            MeasureCreate(name="derived", measure_type=measure_type, **fields, **period_rule)

        row_id = uuid.uuid4()
        db.add(Measure(id=row_id, model_id=m.model, name="derived", measure_type=measure_type))
        await db.commit()
        with pytest.raises(HTTPException) as refused:
            await update_measure(
                m.project, m.model, row_id, MeasureUpdate(**period_rule), current_user=_USER,
            )
        assert refused.value.status_code == 422
        assert "cannot use semi-additive" in refused.value.detail
        await db.rollback()
        assert (await db.get(Measure, row_id)).semi_additive_behavior is None


@pytest.mark.parametrize("backing", ["column", "attribute"])
async def test_measure_source_must_be_a_fact_table(tenant_schema_pool, backing):
    async with _model(tenant_schema_pool) as (db, m):
        dimension_column = await db.get(ModelColumn, m.columns["id"])
        if backing == "column":
            source = {
                "source_table_id": dimension_column.model_table_id,
                "source_column_name": dimension_column.column_name,
            }
        else:
            attribute_id = uuid.uuid4()
            db.add(UserDefinedAttribute(
                id=attribute_id, model_id=m.model, table_id=dimension_column.model_table_id,
                name="account_number", expression="id", output_data_type="integer",
                validated=True,
            ))
            await db.commit()
            source = {"user_defined_attribute_id": attribute_id}

        with pytest.raises(HTTPException) as refused:
            await create_measure(
                m.project, m.model, MeasureCreate(name="invalid", **source), current_user=_USER,
            )
        assert refused.value.status_code == 422
        assert "'account' is not a fact table" in refused.value.detail
        await db.rollback()
        assert (await db.scalars(select(Measure).where(Measure.model_id == m.model))).all() == []

        base = await create_measure(m.project, m.model, _balance(m), current_user=_USER)
        with pytest.raises(HTTPException) as refused:
            await update_measure(
                m.project, m.model, base.id, MeasureUpdate(**source), current_user=_USER,
            )
        assert refused.value.status_code == 422
        assert "'account' is not a fact table" in refused.value.detail
        await db.rollback()
        saved = await db.get(Measure, base.id)
        assert saved.source_column_id == m.columns["amount"]
        assert saved.user_defined_attribute_id is None


async def test_existing_measure_without_a_date_stays_editable(tenant_schema_pool):
    """No back-fill: an older semi-additive measure with no default date is not
    blocked from an unrelated edit. It is refused at query time and listed by
    model health instead."""
    async with _model(tenant_schema_pool) as (db, m):
        legacy = uuid.uuid4()
        db.add(Measure(
            id=legacy, model_id=m.model, name="legacy_balance",
            source_column_id=m.columns["amount"],
            semi_additive_behavior="last_non_empty", is_additive=False,
        ))
        await db.commit()
        resp = await update_measure(
            m.project, m.model, legacy,
            MeasureUpdate(display_name="Legacy balance"), current_user=_USER,
        )
        assert resp.display_name == "Legacy balance"
        assert resp.semi_additive_behavior == "last_non_empty"
        assert resp.date_dimension_column_id is None


async def test_date_attribute_cannot_stop_being_a_date_while_in_use(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, m):
        await create_measure(
            m.project, m.model,
            _balance(m, date_dimension_uda_id=m.udas["biz_day"]),
            current_user=_USER,
        )
        with pytest.raises(HTTPException) as refused:
            await update_user_defined_attribute(
                m.project, m.model, m.fact, m.udas["biz_day"],
                UserDefinedAttributeUpdate(
                    expression="date_text", output_data_type="varchar",
                ),
                current_user=_USER,
            )
        assert refused.value.status_code == 409
        assert "Default date dimension" in refused.value.detail
        assert "balance" in refused.value.detail


async def test_referenced_column_and_attribute_cannot_be_deleted(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, m):
        await create_measure(
            m.project, m.model,
            _balance(m, date_dimension_column_id=m.columns["posted_at"]),
            current_user=_USER,
        )
        await create_measure(
            m.project, m.model,
            _balance(m, name="balance_2", date_dimension_uda_id=m.udas["biz_day"]),
            current_user=_USER,
        )
        # Remove the dimensions so the measure reference is the only one left.
        for dim in (await db.execute(select(Dimension).where(
            Dimension.name.in_(("posted_at", "biz_day"))
        ))).scalars().all():
            await db.delete(dim)
        await db.commit()

        with pytest.raises(HTTPException) as column_refused:
            await delete_table_attribute(
                m.project, m.model, m.fact, m.columns["posted_at"],
                kind="physical", current_user=_USER,
            )
        assert column_refused.value.status_code == 409
        assert "measures: balance" in column_refused.value.detail
        await db.rollback()

        with pytest.raises(HTTPException) as attribute_refused:
            await delete_table_attribute(
                m.project, m.model, m.fact, m.udas["biz_day"],
                kind="user_defined", current_user=_USER,
            )
        assert attribute_refused.value.status_code == 409
        assert "measures: balance_2" in attribute_refused.value.detail


async def test_model_health_lists_missing_and_broken_default_dates(tenant_schema_pool):
    from src.api._default_date_dimension import default_date_findings

    async with _model(tenant_schema_pool) as (db, m):
        good = await create_measure(
            m.project, m.model,
            _balance(
                m, name="good", semi_additive_behavior="last_non_empty",
                date_dimension_column_id=m.columns["business_date"],
            ),
            current_user=_USER,
        )
        retyped = await create_measure(
            m.project, m.model,
            _balance(m, name="retyped", date_dimension_column_id=m.columns["posted_at"]),
            current_user=_USER,
        )
        legacy = uuid.uuid4()
        db.add(Measure(
            id=legacy, model_id=m.model, name="legacy",
            source_column_id=m.columns["amount"],
            semi_additive_behavior="avg_of_children", is_additive=False,
        ))
        # A plain measure with no date is not a finding.
        db.add(Measure(
            model_id=m.model, name="plain", source_column_id=m.columns["amount"],
        ))
        # The source column changes type after the measure was saved.
        (await db.get(ModelColumn, m.columns["posted_at"])).data_type = "varchar"
        await db.commit()

        findings = {name: (mid, reason) for mid, name, reason in
                    await default_date_findings(db, m.model)}
        assert set(findings) == {"legacy", "retyped"}
        assert findings["legacy"][0] == legacy
        assert "has no Default date dimension" in findings["legacy"][1]
        assert findings["retyped"][0] == retyped.id
        assert "not a date or timestamp" in findings["retyped"][1]
        assert good.id not in {mid for mid, _reason in findings.values()}


# ---------------------------------------------------------------------------
# Time variants work from their base measure's default date dimension
# (Bug-10950, Bug-10951, Bug-10983)
# ---------------------------------------------------------------------------


async def _hierarchy(db, m: _Model, name, *, date_column=None, date_uda=None):
    """A time hierarchy with a year level, built on the given period date."""
    await acquire_model_definition_lock(db, m.model)
    config = None
    if date_column is not None:
        config = {"source_attribute_id": str(date_column),
                  "source_attribute_source": "physical_column"}
    elif date_uda is not None:
        config = {"source_attribute_id": str(date_uda),
                  "source_attribute_source": "user_defined_attribute"}
    hierarchy = HierarchyDefinition(
        id=uuid.uuid4(), model_id=m.model, name=name, type="explicit",
        dimension_kind="time", calendar_type="standard", date_config=config,
    )
    db.add(hierarchy)
    await db.flush()
    db.add(HierarchyLevel(
        hierarchy_id=hierarchy.id, name="Year", ordinal=0,
        key_attribute_id=m.columns["date_key"], key_attribute_source="physical_column",
        time_unit="year",
        allowed_time_calcs=["lag", "parallel_period", "period_to_date", "moving_window"],
    ))
    await db.commit()
    return hierarchy.id


def _variant(m: _Model, base_id, kind, name, **fields) -> MeasureCreate:
    return MeasureCreate(
        name=name, default_agg="sum", variant_kind=kind,
        variant_of_measure_id=base_id, **fields,
    )


@pytest.mark.parametrize("kind", ["trailing_n", "moving_avg_n"])
async def test_window_stays_invalid_until_its_size_is_repaired(tenant_schema_pool, kind):
    from shared.model_snapshot.serialiser import snapshot_model

    async with _model(tenant_schema_pool) as (db, m):
        base = await create_measure(
            m.project, m.model, _balance(m, date_dimension_column_id=m.columns["business_date"]),
            current_user=_USER,
        )
        window = await create_measure(
            m.project, m.model, _variant(m, base.id, kind, "rolling_balance", variant_n=3),
            current_user=_USER,
        )
        await acquire_model_definition_lock(db, m.model)
        source = await db.scalar(select(DataSource).where(DataSource.model_id == m.model))
        target = DataTarget(
            model_id=m.model, project_connection_id=source.project_connection_id,
            target_type="postgresql", display_name="Published balances",
        )
        db.add(target)
        await db.flush()
        model = await db.get(Model, m.model)
        model.target_id = target.id
        await db.flush()
        version = ModelVersion(
            model_id=m.model, version_number=1, created_by=_USER.email,
            snapshot_json=await snapshot_model(m.model, db),
        )
        db.add(version)
        await db.flush()
        model.deployed_version_id, model.deploy_epoch = version.id, 1
        aggregate = AggregateDefinition(
            model_id=m.model, target_id=target.id, physical_table_name="daily_balance",
            grain=["business_date"], status="fresh", is_stale=False,
            built_for_version_id=version.id, built_for_epoch=1,
        )
        db.add(aggregate)
        await db.flush()
        db.add(AggregateColumn(
            aggregate_definition_id=aggregate.id, measure_id=base.id,
            physical_col_name="balance_sum", stat_type="sum",
        ))
        await db.commit()

        # Only the draft has renamed the grain. A full validation would withdraw daily_balance.
        await acquire_model_definition_lock(db, m.model)
        day = await db.scalar(select(Dimension).where(
            Dimension.model_id == m.model, Dimension.name == "business_date",
        ))
        day.name = "draft_day"
        row = await db.get(Measure, window.id)
        row.variant_n = None
        row.is_invalid = True
        row.invalid_reason = "Missing window size"
        await db.commit()

        async def assert_still_fresh():
            await db.refresh(aggregate)
            assert (aggregate.status, aggregate.invalid_reason) == ("fresh", None)

        async def window_alerts():
            return [
                alert for alert in await list_open_alerts(db, model_id=m.model)
                if alert.category == CATEGORY_INVALID_MEASURE and alert.related_object_id == window.id
            ]

        await update_measure(m.project, m.model, base.id, MeasureUpdate(is_additive=False), current_user=_USER)
        await db.refresh(row)
        assert row.variant_n is None and row.is_invalid and "variant_n" in row.invalid_reason
        await assert_still_fresh()
        alert, = await window_alerts()
        assert "variant_n" in alert.detail

        await update_measure(m.project, m.model, window.id, MeasureUpdate(variant_n=5), current_user=_USER)
        await db.refresh(row)
        assert row.variant_n == 5 and not row.is_invalid and row.invalid_reason is None
        assert await window_alerts() == []
        await assert_still_fresh()

        await delete_measure(m.project, m.model, window.id, request=None, current_user=_USER)
        await assert_still_fresh()

        # Bug-18264: the other draft edits leave the deployed aggregate alone too.
        await update_dimension(
            m.project, m.model, day.id,
            DimensionUpdate(source_table_id=m.fact, source_column_name="posted_at"), current_user=_USER,
        )
        await db.refresh(day)
        assert day.source_column_id == m.columns["posted_at"]
        await assert_still_fresh()

        account = await db.scalar(select(ModelTable).where(
            ModelTable.model_id == m.model, ModelTable.alias == "account",
        ))
        await update_table(
            m.project, m.model, account.source_id, account.id,
            ModelTableUpdate(table_type="dim_aggregate"), current_user=_USER,
        )
        await assert_still_fresh()
        applied = await apply_classification(
            m.project, m.model, account.source_id, account.id,
            ApplyClassificationRequest(table_type="dim_detail", overrides=[
                ClassificationOverride(column_id=str(m.columns["id"]), role="ignore"),
            ]),
            request=None, current_user=_USER,
        )
        assert (applied.dimensions_created, applied.measures_created) == (0, 0)
        await db.refresh(account)
        assert account.table_type == "dim_detail"
        await assert_still_fresh()

        # Bug-19450: so does deleting a table, or the source with every table, from the draft.
        source_id = account.source_id
        orphan_id = await db.scalar(select(ModelTable.id).where(
            ModelTable.model_id == m.model, ModelTable.alias == "orphan",
        ))
        await delete_table(m.project, m.model, source_id, orphan_id, current_user=_USER)
        await assert_still_fresh()
        await delete_source(m.project, m.model, source_id, current_user=_USER)
        assert (await db.scalars(select(ModelTable.id).where(ModelTable.model_id == m.model))).all() == []
        await assert_still_fresh()


async def test_base_definition_edits_revalidate_dependents(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, m):
        base = await create_measure(
            m.project, m.model,
            _balance(m, date_dimension_column_id=m.columns["business_date"]),
            current_user=_USER,
        )
        trailing = await create_measure(
            m.project, m.model, _variant(m, base.id, "trailing_n", "trailing", variant_n=12),
            current_user=_USER,
        )
        lag = await create_measure(
            m.project, m.model, _variant(m, base.id, "lag", "previous_balance"),
            current_user=_USER,
        )
        calculation = await create_measure(
            m.project, m.model,
            MeasureCreate(
                name="double_balance", measure_type="calculated",
                expression='measure("balance") * 2', calc_agg_mode="expression_as_written",
            ),
            current_user=_USER,
        )

        async def verdict(measure_id):
            measure = await db.get(Measure, measure_id, populate_existing=True)
            return measure.is_invalid, measure.invalid_reason

        async def edit(**fields):
            await update_measure(
                m.project, m.model, base.id, MeasureUpdate(**fields), current_user=_USER,
            )

        async def alerted_measures():
            return {
                alert.related_object_id for alert in await list_open_alerts(db, model_id=m.model)
                if alert.category == CATEGORY_INVALID_MEASURE
            }

        await edit(default_agg="avg")
        invalid, reason = await verdict(trailing.id)
        assert invalid and "avg" in reason
        assert (await db.get(Measure, trailing.id)).default_agg == "avg"
        assert await verdict(lag.id) == (False, None)
        assert await verdict(calculation.id) == (False, None)
        assert await alerted_measures() == {trailing.id}
        await edit(default_agg="sum")
        assert await verdict(trailing.id) == (False, None)
        assert await alerted_measures() == set()

        await edit(semi_additive_behavior="last_non_empty")
        invalid, reason = await verdict(trailing.id)
        assert invalid and "semi-additive" in reason
        invalid, reason = await verdict(calculation.id)
        assert invalid and "semi-additive" in reason and "balance" in reason
        assert await verdict(lag.id) == (False, None)
        for variant in (trailing, lag):
            row = await db.get(Measure, variant.id, populate_existing=True)
            assert row.semi_additive_behavior == "last_non_empty"

        await edit(semi_additive_behavior=None)
        assert await verdict(calculation.id) == (False, None)
        assert await verdict(trailing.id) == (False, None)
        for variant in (trailing, lag):
            row = await db.get(Measure, variant.id, populate_existing=True)
            assert row.semi_additive_behavior is None

        with pytest.raises(HTTPException, match="no source mapping") as refused:
            await edit(source_table_id=None, source_column_name=None)
        assert refused.value.status_code == 422
        await db.rollback()
        assert (await db.get(Measure, base.id)).source_column_id == m.columns["amount"]
        assert await alerted_measures() == set()

        # Older drafts could persist a measure with no source mapping.
        await acquire_model_definition_lock(db, m.model)
        (await db.get(Measure, base.id)).source_column_id = None
        await db.flush()
        await revalidate_model(m.model, db)
        await db.commit()
        invalid, reason = await verdict(calculation.id)
        assert invalid and "'balance'" in reason and "no source mapping" in reason
        assert await alerted_measures() == {base.id, calculation.id, trailing.id, lag.id}

        expression = 'measure("balance") * 3'
        preview = await validate_calculated_expression(
            m.project, m.model, CalculatedExpressionValidateRequest(expression=expression),
            current_user=_USER,
        )
        assert not preview.valid and "'balance'" in preview.error and "no source mapping" in preview.error
        with pytest.raises(HTTPException) as create_refusal:
            await create_measure(
                m.project, m.model,
                MeasureCreate(
                    name="triple_balance", measure_type="calculated",
                    expression=expression, calc_agg_mode="expression_as_written",
                ),
                current_user=_USER,
            )
        assert create_refusal.value.status_code == 400
        assert create_refusal.value.detail == preview.error
        await db.rollback()
        with pytest.raises(HTTPException) as update_refusal:
            await update_measure(
                m.project, m.model, calculation.id, MeasureUpdate(expression=expression),
                current_user=_USER,
            )
        assert update_refusal.value.status_code == 400
        assert update_refusal.value.detail == preview.error
        await db.rollback()
        stored = await db.get(Measure, calculation.id)
        assert stored.expression == calculation.expression

        await edit(source_table_id=m.fact, source_column_name="amount")
        assert await verdict(calculation.id) == (False, None)
        assert await alerted_measures() == set()


@pytest.mark.parametrize("kind", ["lag", "trailing_n", "ytd", "prior_year"])
async def test_a_variant_needs_its_base_to_have_a_default_date(tenant_schema_pool, kind):
    async with _model(tenant_schema_pool) as (db, m):
        base = await create_measure(m.project, m.model, _balance(m), current_user=_USER)
        on_date = await _hierarchy(db, m, "biz calendar", date_column=m.columns["business_date"])
        with pytest.raises(HTTPException) as refused:
            await create_measure(
                m.project, m.model,
                _variant(m, base.id, kind, f"balance_{kind}", hierarchy_id=on_date,
                         variant_n=3 if kind == "trailing_n" else None),
                current_user=_USER,
            )
        assert refused.value.status_code == 422
        detail = refused.value.detail
        assert f"balance_{kind}" in detail and "'balance'" in detail
        assert "Default date dimension" in detail and "not set" in detail


@pytest.mark.parametrize("backing", ["column", "attribute"])
async def test_a_variant_takes_its_date_and_source_from_its_base(tenant_schema_pool, backing):
    async with _model(tenant_schema_pool) as (db, m):
        date = (
            {"date_dimension_column_id": m.columns["business_date"]} if backing == "column"
            else {"date_dimension_uda_id": m.udas["biz_day"]}
        )
        base = await create_measure(
            m.project, m.model, _balance(m, **date), current_user=_USER,
        )
        lag = await create_measure(
            m.project, m.model, _variant(m, base.id, "lag", "balance_lag"),
            current_user=_USER,
        )
        assert lag.date_dimension_column_id == base.date_dimension_column_id
        assert lag.date_dimension_uda_id == base.date_dimension_uda_id
        assert lag.source_column_id == base.source_column_id == m.columns["amount"]
        # Naming the base's own date again changes nothing.
        same = await create_measure(
            m.project, m.model,
            _variant(m, base.id, "trailing_n", "balance_trailing", variant_n=3, **date),
            current_user=_USER,
        )
        assert same.date_dimension_column_id == base.date_dimension_column_id
        # A variant cannot name a date of its own.
        with pytest.raises(HTTPException) as refused:
            await create_measure(
                m.project, m.model,
                _variant(m, base.id, "moving_avg_n", "balance_moving", variant_n=3,
                         date_dimension_column_id=m.columns["posted_at"]),
                current_user=_USER,
            )
        assert refused.value.status_code == 422
        assert "no Default date dimension of its own" in refused.value.detail
        assert "'balance'" in refused.value.detail


async def test_unvalidated_source_attribute_blocks_variant_authoring(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, m):
        db.add(UserAccessBinding(
            project_id=m.project, model_id=m.model, user_identity=_USER.user_id, role="modeler",
        ))
        attribute_id = m.udas["label"]
        base = await create_measure(
            m.project, m.model,
            MeasureCreate(
                name="label_count", default_agg="count", user_defined_attribute_id=attribute_id,
                date_dimension_column_id=m.columns["business_date"],
            ),
            current_user=_USER,
        )
        attribute = await db.get(UserDefinedAttribute, attribute_id)
        attribute.validated = False
        attribute.validation_error = "Source column removed"
        await db.commit()

        async def available():
            result = await list_available_variants(
                m.project, m.model, base.id, persona_id=None, hierarchy_id=None, current_user=_USER,
            )
            return {option["kind"]: option for option in result["variants"]}

        options = await available()
        reason = options["lag"]["reason"]
        assert "label_count" in reason and "Source column removed" in reason
        assert not any(option["eligible"] for option in options.values())
        detail = await get_measure(m.project, m.model, base.id, persona_id=None, current_user=_USER)
        assert detail.eligible_variant_kinds == []
        body = _variant(m, base.id, "lag", "previous_label_count")
        with pytest.raises(HTTPException) as refused:
            await create_measure(m.project, m.model, body, current_user=_USER)
        assert refused.value.status_code == 422
        assert refused.value.detail == reason
        await db.rollback()

        attribute = await db.get(UserDefinedAttribute, attribute_id)
        attribute.validated = True
        attribute.validation_error = None
        await db.commit()
        assert (await available())["lag"]["eligible"]
        variant = await create_measure(m.project, m.model, body, current_user=_USER)
        assert variant.user_defined_attribute_id == attribute_id
        assert not variant.is_invalid


async def test_a_variants_hierarchy_must_be_built_on_the_bases_default_date(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, m):
        base = await create_measure(
            m.project, m.model,
            _balance(m, date_dimension_column_id=m.columns["business_date"]),
            current_user=_USER,
        )
        on_date = await _hierarchy(db, m, "biz calendar", date_column=m.columns["business_date"])
        other = await _hierarchy(db, m, "posting calendar", date_column=m.columns["posted_at"])
        attribute = await _hierarchy(db, m, "biz day calendar", date_uda=m.udas["biz_day"])
        undeclared = await _hierarchy(db, m, "undeclared calendar")
        # A calendar table whose date key the model joins to the business date.
        calendar_table, calendar_key = uuid.uuid4(), uuid.uuid4()
        source_id = (await db.execute(select(ModelTable.source_id).where(
            ModelTable.id == m.fact))).scalar_one()
        db.add(ModelTable(
            id=calendar_table, model_id=m.model, source_id=source_id,
            table_type="dim_detail", physical_name="cal", alias="cal", display_name="cal",
        ))
        await db.flush()
        db.add(ModelColumn(
            id=calendar_key, model_table_id=calendar_table, column_name="date_key",
            data_type="date",
        ))
        await db.flush()
        db.add(Join(
            model_id=m.model, left_table_id=m.fact, right_table_id=calendar_table,
            left_column_id=m.columns["business_date"], right_column_id=calendar_key,
            join_type="left",
        ))
        await db.commit()
        joined = await _hierarchy(db, m, "joined calendar", date_column=calendar_key)

        for name, hierarchy in (("balance_ytd", on_date), ("balance_prior_year", joined)):
            kind = name.removeprefix("balance_")
            created = await create_measure(
                m.project, m.model, _variant(m, base.id, kind, name, hierarchy_id=hierarchy),
                current_user=_USER,
            )
            assert created.hierarchy_id == hierarchy
            assert created.date_dimension_column_id == m.columns["business_date"]

        for hierarchy, label, why in (
            (other, "posting calendar", "is not built on the Default date dimension"),
            (attribute, "biz day calendar", "is not built on the Default date dimension"),
            (undeclared, "undeclared calendar", "declares no period date"),
        ):
            with pytest.raises(HTTPException) as refused:
                await create_measure(
                    m.project, m.model,
                    _variant(m, base.id, "qtd", "balance_qtd", hierarchy_id=hierarchy),
                    current_user=_USER,
                )
            assert refused.value.status_code == 422
            detail = refused.value.detail
            assert "balance_qtd" in detail and "'balance'" in detail
            assert f"'{label}'" in detail and why in detail
        # A window variant that names a hierarchy follows the same rule.
        with pytest.raises(HTTPException) as refused:
            await create_measure(
                m.project, m.model,
                _variant(m, base.id, "lag", "balance_lag", hierarchy_id=other),
                current_user=_USER,
            )
        assert "'posting calendar'" in refused.value.detail


async def test_a_calendar_reached_through_a_dimension_alias_is_built_on_the_date_its_alias_joins(
    tenant_schema_pool,
):
    """Bug-11012. A calendar table that a fact reaches through a dimension
    alias: its hierarchy supplies the periods of the date the alias is joined
    to, and of no other date. Fact groups share one calendar this way.

    Test escape: the calendar case joined the table itself. Guard: this test
    and ``tests/unit/test_variant_date_rule.py``. Tier: T3.
    """
    async with _model(tenant_schema_pool) as (db, m):
        source_id = (await db.execute(select(ModelTable.source_id).where(
            ModelTable.id == m.fact))).scalar_one()
        calendar_table, calendar_key = uuid.uuid4(), uuid.uuid4()
        alias_table, alias_key = uuid.uuid4(), uuid.uuid4()
        db.add(ModelTable(
            id=calendar_table, model_id=m.model, source_id=source_id,
            table_type="dim_detail", physical_name="cal", alias="cal", display_name="cal",
        ))
        await db.flush()
        db.add(ModelTable(
            id=alias_table, model_id=m.model, source_id=source_id,
            table_type="dim_detail", physical_name="cal", alias="cal_posting",
            display_name="cal posting", alias_of_table_id=calendar_table,
        ))
        await db.flush()
        db.add_all([
            ModelColumn(id=calendar_key, model_table_id=calendar_table,
                        column_name="date_key", data_type="date"),
            ModelColumn(id=alias_key, model_table_id=alias_table,
                        column_name="date_key", data_type="date"),
        ])
        await db.flush()
        # Only the alias is joined, and to the posting date.
        db.add(Join(
            model_id=m.model, left_table_id=m.fact, right_table_id=alias_table,
            left_column_id=m.columns["posted_at"], right_column_id=alias_key,
            join_type="left",
        ))
        await db.commit()
        calendar = await _hierarchy(db, m, "calendar", date_column=calendar_key)

        posted = await create_measure(
            m.project, m.model,
            _balance(m, date_dimension_column_id=m.columns["posted_at"]),
            current_user=_USER,
        )
        created = await create_measure(
            m.project, m.model,
            _variant(m, posted.id, "prior_year", "balance_prior_year", hierarchy_id=calendar),
            current_user=_USER,
        )
        assert created.hierarchy_id == calendar
        assert created.date_dimension_column_id == m.columns["posted_at"]

        # A measure on the business date is not joined to any occurrence of
        # the calendar: the same hierarchy is refused for it.
        business = await create_measure(
            m.project, m.model,
            _balance(m, name="balance_business",
                     date_dimension_column_id=m.columns["business_date"]),
            current_user=_USER,
        )
        with pytest.raises(HTTPException) as refused:
            await create_measure(
                m.project, m.model,
                _variant(m, business.id, "prior_year", "balance_business_prior_year",
                         hierarchy_id=calendar),
                current_user=_USER,
            )
        assert refused.value.status_code == 422
        assert "'calendar'" in refused.value.detail
        assert "is not built on the Default date dimension" in refused.value.detail


def _confirmed(detail):
    return types.SimpleNamespace(headers={"X-Impact-Acknowledged": detail["analysis_id"]})


async def test_a_base_date_change_with_variants_is_accepted_after_a_confirmation(
    tenant_schema_pool,
):
    """Clearing or changing a base measure's date is accepted when the measure
    has time variants, but only after the modeller confirms a warning that
    names the variants and says what happens to them. The confirm step is the
    service's: without it nothing is changed. Bug-14529 also covers a period
    variant without a selected hierarchy when the new date has no year level."""
    async with _model(tenant_schema_pool) as (db, m):
        base = await create_measure(
            m.project, m.model,
            _balance(m, date_dimension_column_id=m.columns["business_date"]),
            current_user=_USER,
        )
        on_date = await _hierarchy(db, m, "biz calendar", date_column=m.columns["business_date"])
        ytd = await create_measure(
            m.project, m.model,
            _variant(m, base.id, "ytd", "balance_ytd", hierarchy_id=on_date),
            current_user=_USER,
        )
        implicit_ytd = await create_measure(
            m.project, m.model,
            _variant(m, base.id, "ytd", "implicit_ytd"),
            current_user=_USER,
        )
        lag = await create_measure(
            m.project, m.model, _variant(m, base.id, "lag", "balance_lag"),
            current_user=_USER,
        )
        trailing = await create_measure(
            m.project, m.model,
            _variant(m, base.id, "trailing_n", "trailing_balance", variant_n=3),
            current_user=_USER,
        )

        base_id, ytd_id, implicit_ytd_id, lag_id, trailing_id = (
            base.id, ytd.id, implicit_ytd.id, lag.id, trailing.id,
        )
        variant_ids = (ytd_id, implicit_ytd_id, lag_id, trailing_id)

        async def _dates():
            dates = set()
            for row_id in (base_id, *variant_ids):
                row = await db.get(Measure, row_id, populate_existing=True)
                dates.add(row.date_dimension_column_id)
            return dates

        async def _variant_alerts():
            return [
                alert for alert in await list_open_alerts(db, model_id=m.model)
                if alert.related_object_id in set(variant_ids)
            ]

        async def _assert_variant_verdicts(expected):
            for variant_id in variant_ids:
                row = await db.get(Measure, variant_id, populate_existing=True)
                assert row.is_invalid is (variant_id in expected)
                if variant_id in expected:
                    assert expected[variant_id] in row.invalid_reason
                else:
                    assert row.invalid_reason is None
            alerts = await _variant_alerts()
            assert len(alerts) == len(expected)
            assert {alert.related_object_id for alert in alerts} == set(expected)
            for alert in alerts:
                assert expected[alert.related_object_id] in alert.detail

        move = MeasureUpdate(date_dimension_column_id=m.columns["posted_at"], default_agg="avg")
        with pytest.raises(HTTPException) as asked:
            await update_measure(m.project, m.model, base_id, move, current_user=_USER)
        assert asked.value.status_code == 409
        detail = asked.value.detail
        assert detail["code"] == "IMPACT_ACKNOWLEDGEMENT_REQUIRED"
        assert {v["name"]: v["effect"] for v in detail["affected_variants"]} == {
            "balance_ytd": "refused_until_hierarchy_rebuilt",
            "implicit_ytd": "refused_until_hierarchy_rebuilt",
            "balance_lag": "moves_to_new_date",
            "trailing_balance": "refused_until_base_compatible",
        }
        message = detail["message"]
        assert "'balance_ytd' will be refused after the change" in message and "'biz calendar'" in message
        assert "'implicit_ytd' will be refused after the change" in message
        assert "has a level whose time unit is 'year'" in message
        assert "'trailing_balance' will be refused after the change" in message
        assert "an average (avg)" in message
        assert "'balance_lag'" in message and "calculated over the new date" in message
        assert "when the model is deployed" in message
        await db.rollback()
        assert await _dates() == {m.columns["business_date"]}
        assert (await db.get(Measure, base_id)).default_agg == "sum"

        await update_measure(
            m.project, m.model, base_id, move, current_user=_USER, request=_confirmed(detail),
        )
        assert await _dates() == {m.columns["posted_at"]}
        await _assert_variant_verdicts({
            ytd_id: "is not built on the Default date dimension",
            implicit_ytd_id: "has a level whose time unit is 'year'",
            trailing_id: "an average (avg)",
        })
        from src.api._default_date_dimension import default_date_findings

        assert {name for _id, name, _reason in await default_date_findings(db, m.model)} == {
            "balance_ytd", "implicit_ytd", "trailing_balance",
        }

        # Clearing the date: every variant is named; confirmed, it is applied.
        clear = MeasureUpdate(date_dimension_column_id=None)
        with pytest.raises(HTTPException) as asked:
            await update_measure(m.project, m.model, base_id, clear, current_user=_USER)
        assert asked.value.status_code == 409
        assert {v["effect"] for v in asked.value.detail["affected_variants"]} == {
            "refused_until_date_set",
        }
        assert "'balance_lag'" in asked.value.detail["message"]
        assert "'balance_ytd'" in asked.value.detail["message"]
        assert "will be refused until a Default date dimension is set again" in (
            asked.value.detail["message"]
        )
        await db.rollback()
        await update_measure(
            m.project, m.model, base_id, clear, current_user=_USER, request=_confirmed(asked.value.detail),
        )
        assert await _dates() == {None}
        missing_date = {variant_id: "which is not set" for variant_id in variant_ids}
        await _assert_variant_verdicts(missing_date)
        await update_measure(
            m.project, m.model, base_id, MeasureUpdate(name="renamed_balance"), current_user=_USER,
        )
        await _assert_variant_verdicts(missing_date)
        validation = await validate_model(m.project, m.model, current_user=_USER)
        assert {
            uuid.UUID(violation.object_id) for violation in validation.violations
            if violation.object_type == "measure"
        } == set(missing_date)

        # Setting a date where there was none needs no confirmation.
        await update_measure(
            m.project, m.model, base_id,
            MeasureUpdate(date_dimension_column_id=m.columns["business_date"], default_agg="sum"),
            current_user=_USER,
        )
        assert await _dates() == {m.columns["business_date"]}
        await _assert_variant_verdicts({})

        level = (await db.execute(
            select(HierarchyLevel).where(HierarchyLevel.hierarchy_id == on_date)
        )).scalar_one()
        level.time_unit = None
        await db.commit()
        await update_measure(
            m.project, m.model, base_id, MeasureUpdate(hierarchy_id=on_date), current_user=_USER,
        )
        await _assert_variant_verdicts({
            ytd_id: "level whose time unit is 'year'",
            implicit_ytd_id: "level whose time unit is 'year'",
        })
        level.time_unit = "year"
        await db.commit()
        await update_measure(
            m.project, m.model, base_id, MeasureUpdate(hierarchy_id=None), current_user=_USER,
        )
        await _assert_variant_verdicts({})

        # The new date has a year level: every variant can be calculated over
        # it. Only the hierarchy stored on 'balance_ytd' is on the old date, and
        # a variant's hierarchy cannot be edited, so that variant is named apart.
        await _hierarchy(db, m, "posting calendar", date_column=m.columns["posted_at"])
        move = MeasureUpdate(date_dimension_column_id=m.columns["posted_at"])
        with pytest.raises(HTTPException) as asked:
            await update_measure(m.project, m.model, base_id, move, current_user=_USER)
        assert {v["name"]: v["effect"] for v in asked.value.detail["affected_variants"]} == {
            "balance_ytd": "hierarchy_selection_on_old_date",
            "implicit_ytd": "moves_to_new_date",
            "balance_lag": "moves_to_new_date",
            "trailing_balance": "moves_to_new_date",
        }
        message = asked.value.detail["message"]
        assert "'balance_ytd' has the period levels it needs on the new date" in message
        assert "'biz calendar', is not built on the new date" in message
        assert "delete 'balance_ytd' and add it again" in message
        assert "'balance_ytd' will be refused" not in message
        await db.rollback()
        await update_measure(
            m.project, m.model, base_id, move, current_user=_USER, request=_confirmed(asked.value.detail),
        )
        await _assert_variant_verdicts({ytd_id: "is not built on the Default date dimension"})
        assert {name for _id, name, _reason in await default_date_findings(db, m.model)}.isdisjoint(
            {"balance_ytd", "implicit_ytd", "balance_lag", "trailing_balance"}
        )

        # A variant cannot be given a date through an update either.
        with pytest.raises(HTTPException) as refused:
            await update_measure(
                m.project, m.model, lag.id,
                MeasureUpdate(date_dimension_column_id=m.columns["posted_at"]),
                current_user=_USER,
            )
        assert refused.value.status_code == 400
        assert "inherit" in refused.value.detail


async def test_model_health_lists_variants_without_a_usable_date(tenant_schema_pool):
    """Rows written before the rule: variants whose base has no default date.
    Setting the base's date for the first time is allowed and leaves only the
    variant whose kind has no level of its unit on that date. The hierarchy
    stored on a variant row does not decide what a report can calculate; a
    stored hierarchy on another date makes the row invalid instead."""
    from src.api._default_date_dimension import default_date_findings

    async with _model(tenant_schema_pool) as (db, m):
        other = await _hierarchy(db, m, "posting calendar", date_column=m.columns["posted_at"])
        on_date = await _hierarchy(db, m, "biz calendar", date_column=m.columns["business_date"])
        base = await create_measure(m.project, m.model, _balance(m), current_user=_USER)
        rows = {}
        for name, kind, hierarchy in (
            ("old_lag", "lag", None), ("old_ytd", "ytd", on_date),
            ("old_qtd", "qtd", None), ("posting_ytd", "ytd", other),
        ):
            rows[name] = uuid.uuid4()
            db.add(Measure(
                id=rows[name], model_id=m.model, name=name,
                source_column_id=m.columns["amount"], is_additive=False,
                variant_kind=kind, variant_of_measure_id=base.id,
                hierarchy_id=hierarchy,
            ))
        await db.commit()

        findings = {name: reason for _id, name, reason in
                    await default_date_findings(db, m.model)}
        assert set(findings) == set(rows)
        for reason in findings.values():
            assert "Default date dimension of 'balance', which is not set" in reason
            assert "refused" in reason

        await update_measure(
            m.project, m.model, base.id,
            MeasureUpdate(date_dimension_column_id=m.columns["business_date"]),
            current_user=_USER,
        )
        for row_id in rows.values():
            row = await db.get(Measure, row_id)
            await db.refresh(row)
            assert row.date_dimension_column_id == m.columns["business_date"]
        findings = {name: reason for _id, name, reason in
                    await default_date_findings(db, m.model)}
        # The business calendar has a year level and no quarter level.
        assert set(findings) == {"old_qtd"}
        assert "compares by quarter" in findings["old_qtd"]
        assert "level whose time unit is 'quarter'" in findings["old_qtd"]
        stale = await db.get(Measure, rows["posting_ytd"], populate_existing=True)
        assert stale.is_invalid
        assert "'posting calendar' is not built on the Default date dimension" in stale.invalid_reason



async def test_a_revert_brings_back_a_refused_time_comparison_and_health_says_how_to_fix_it(
    tenant_schema_pool,
):
    """Owner decision (Bug-11019): a model version saved before the rule can
    hold a trailing sum on an averaged measure. Reverting to it is accepted;
    model health lists the measure as a problem, naming it, its aggregation
    and the kinds that are allowed, and says how to fix it. Importing the
    same definition as a new model, and saving such a measure, stay refused.
    (That a query on the measure is refused is asserted on the query router:
    ``test_a_trailing_sum_on_an_average_is_refused_and_a_moving_average_answers``.)
    """
    from shared.model_snapshot.rehydrator import (
        RehydrationMode,
        SnapshotSchemaError,
        rehydrate_into_live,
    )
    from shared.model_snapshot.serialiser import snapshot_model
    from src.api._default_date_dimension import default_date_findings
    from src.api.versions import prepare_model_publication

    from shared.db.models import FactGroup, FactGroupTableBinding

    async with _model(tenant_schema_pool) as (db, m):
        # A version can be restored only for a model whose fact has an owner.
        await acquire_model_definition_lock(db, m.model)
        group = FactGroup(id=uuid.uuid4(), model_id=m.model, name="Facts", slug="facts")
        db.add(group)
        await db.flush()
        db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=m.fact))
        # Keep the joined account in scope and omit the picker's deliberately
        # disconnected dimension so publication reaches the variant rule.
        account_key = await db.get(ModelColumn, m.columns["id"])
        db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=account_key.model_table_id))
        orphan = (await db.scalars(select(Dimension).where(
            Dimension.model_id == m.model, Dimension.source_column_id == m.columns["d"],
        ))).one()
        await db.delete(orphan)
        await _hierarchy(db, m, "biz calendar", date_column=m.columns["business_date"])
        base = await create_measure(
            m.project, m.model,
            MeasureCreate(
                name="avg_amount", source_table_id=m.fact, source_column_name="amount",
                default_agg="avg", date_dimension_column_id=m.columns["business_date"],
            ),
            current_user=_USER,
        )
        # Saved before the rule: written as a row, the save check would refuse it.
        await acquire_model_definition_lock(db, m.model)
        db.add(Measure(
            id=uuid.uuid4(), model_id=m.model, name="avg_amount_trailing",
            default_agg="avg", is_additive=False, variant_kind="trailing_n", variant_n=3,
            variant_of_measure_id=base.id, source_column_id=m.columns["amount"],
            date_dimension_column_id=m.columns["business_date"],
        ))
        await db.commit()
        old_version = await snapshot_model(m.model, db)

        # The model moves on without the measure, then is reverted.
        row = (await db.execute(
            select(Measure).where(Measure.model_id == m.model, Measure.name == "avg_amount_trailing")
        )).scalar_one()
        await acquire_model_definition_lock(db, m.model)
        await db.delete(row)
        await db.commit()
        await acquire_model_definition_lock(db, m.model)
        await rehydrate_into_live(m.model, old_version, db, mode=RehydrationMode.RESTORE)
        await db.commit()
        names = set((await db.execute(
            select(Measure.name).where(Measure.model_id == m.model)
        )).scalars().all())
        assert "avg_amount_trailing" in names

        findings = {name: reason for _id, name, reason in await default_date_findings(db, m.model)}
        reason = findings["avg_amount_trailing"]
        assert "'avg_amount'" in reason and "average (avg)" in reason
        assert "Moving Average N" in reason
        assert "To fix it, delete 'avg_amount_trailing'" in reason
        assert "refused until this is fixed" in reason

        # A new definition coming in is still refused, by the same rule.
        with pytest.raises(SnapshotSchemaError, match="cannot be imported"):
            await rehydrate_into_live(m.model, old_version, db, mode=RehydrationMode.IMPORT)
        await db.rollback()
        with pytest.raises(HTTPException, match="avg_amount_trailing.*cannot be published") as rejected:
            await prepare_model_publication(
                db, await db.get(Model, m.model),
                types.SimpleNamespace(snapshot_json=old_version, id=uuid.uuid4(), version_number=1),
                current_user=_USER, system_db=None,
            )
        assert rejected.value.status_code == 409
        variant_snapshot = {
            **old_version,
            "measures": [
                {
                    **row, "variant_kind": "moving_avg_n",
                    "date_dimension_column_id": str(m.columns["posted_at"]),
                }
                if row["variant_kind"] else row
                for row in old_version["measures"]
            ],
        }
        before = [dict(row) for row in variant_snapshot["measures"]]
        with pytest.raises(SnapshotSchemaError, match="differs from its base measure"):
            await rehydrate_into_live(m.model, variant_snapshot, db, mode=RehydrationMode.IMPORT)
        with pytest.raises(HTTPException, match="differs from its base measure") as conflict:
            await prepare_model_publication(
                db, await db.get(Model, m.model),
                types.SimpleNamespace(snapshot_json=variant_snapshot, id=uuid.uuid4(), version_number=1),
                current_user=_USER, system_db=None,
            )
        assert conflict.value.status_code == 409
        assert variant_snapshot["measures"] == before
        with pytest.raises(HTTPException) as refused:
            await create_measure(
                m.project, m.model,
                _variant(m, base.id, "trailing_n", "another_trailing", variant_n=3),
                current_user=_USER,
            )
        assert refused.value.status_code == 422


async def test_a_time_variant_inherits_the_base_definition_at_snapshot_admission(tenant_schema_pool):
    from copy import deepcopy

    from shared.model_snapshot.rehydrator import RehydrationMode, SnapshotSchemaError, rehydrate_into_live
    from shared.model_snapshot.serialiser import snapshot_model
    from src.api.versions import prepare_model_publication
    from shared.db.models import FactGroup, FactGroupTableBinding

    async with _model(tenant_schema_pool) as (db, m):
        await acquire_model_definition_lock(db, m.model)
        group = FactGroup(id=uuid.uuid4(), model_id=m.model, name="Facts", slug="facts")
        db.add(group)
        await db.flush()
        db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=m.fact))
        await _hierarchy(db, m, "biz calendar", date_column=m.columns["business_date"])
        base = await create_measure(
            m.project, m.model,
            MeasureCreate(
                name="amount", source_table_id=m.fact, source_column_name="amount",
                default_agg="sum", date_dimension_column_id=m.columns["business_date"],
            ),
            current_user=_USER,
        )
        variant = await create_measure(
            m.project, m.model,
            MeasureCreate(
                name="amount_prior_year", variant_kind="prior_year", variant_of_measure_id=base.id,
                default_agg="count", data_type="integer",
            ),
            current_user=_USER,
        )
        assert variant.default_agg == base.default_agg == "sum"
        snapshot = await snapshot_model(m.model, db)
        inherited_fields = {
            "default_agg": "count",
            "data_type": "integer",
            "semi_additive_behavior": "last_non_empty",
            "semi_additive_account_column_id": str(m.columns["amount"]),
            "source_column_id": str(m.columns["account_id"]),
            "user_defined_attribute_id": str(m.udas["biz_day"]),
        }
        await acquire_model_definition_lock(db, m.model)
        for field, value in inherited_fields.items():
            stale = deepcopy(snapshot)
            variant_row = next(row for row in stale["measures"] if row["id"] == str(variant.id))
            if field == "user_defined_attribute_id":
                variant_row.pop("source_column_id")
            variant_row[field] = value
            with pytest.raises(SnapshotSchemaError, match=f"must inherit {field}"):
                await rehydrate_into_live(m.model, stale, db, mode=RehydrationMode.IMPORT)
            with pytest.raises(HTTPException, match=f"must inherit {field}") as refused:
                await prepare_model_publication(
                    db, await db.get(Model, m.model),
                    types.SimpleNamespace(snapshot_json=stale, id=uuid.uuid4(), version_number=1),
                    current_user=_USER, system_db=None,
                )
            assert refused.value.status_code == 409
            assert variant_row[field] == value

        legacy = deepcopy(snapshot)
        next(row for row in legacy["measures"] if row["id"] == str(variant.id)).pop("source_column_id")
        await rehydrate_into_live(m.model, legacy, db, mode=RehydrationMode.IMPORT)
        await db.commit()
        rows = {row["name"]: row for row in (await snapshot_model(m.model, db))["measures"]}
        for field in inherited_fields:
            assert rows["amount_prior_year"][field] == rows["amount"][field]


async def test_a_hierarchy_period_date_change_names_the_time_variants_it_affects(
    tenant_schema_pool,
):
    """Bug-11013. A time variant takes its periods from the hierarchies built
    on its base measure's date. Moving a hierarchy to another date takes its
    levels away from those variants; the modeller confirms a warning that
    names them before the change is applied. A change that affects no variant
    needs no confirmation."""
    from shared.schemas.pydantic_models import HierarchyUpdate
    from src.api.hierarchies import update_hierarchy

    def _on(column: str) -> dict:
        return {"source_attribute_id": str(m.columns[column]),
                "source_attribute_source": "physical_column"}

    async with _model(tenant_schema_pool) as (db, m):
        base = await create_measure(
            m.project, m.model,
            _balance(m, date_dimension_column_id=m.columns["business_date"]),
            current_user=_USER,
        )
        used = await _hierarchy(db, m, "biz calendar", date_column=m.columns["business_date"])
        unused = await _hierarchy(db, m, "posting calendar", date_column=m.columns["posted_at"])
        await create_measure(
            m.project, m.model, _variant(m, base.id, "prior_year", "balance_prior_year"),
            current_user=_USER,
        )

        async def _period_date(hierarchy_id) -> str:
            row = await db.get(HierarchyDefinition, hierarchy_id)
            await db.refresh(row)
            return row.date_config["source_attribute_id"]

        move = HierarchyUpdate(date_config=_on("posted_at"))
        with pytest.raises(HTTPException) as asked:
            await update_hierarchy(m.project, m.model, used, move, current_user=_USER)
        assert asked.value.status_code == 409
        detail = asked.value.detail
        assert detail["code"] == "IMPACT_ACKNOWLEDGEMENT_REQUIRED"
        assert detail["affected_variants"] == [
            {"name": "balance_prior_year", "effect": "loses_hierarchy_levels"},
        ]
        assert "'biz calendar'" in detail["message"]
        assert "'balance_prior_year'" in detail["message"]
        await db.rollback()
        assert await _period_date(used) == str(m.columns["business_date"])

        await update_hierarchy(
            m.project, m.model, used, move, current_user=_USER, request=_confirmed(detail),
        )
        assert await _period_date(used) == str(m.columns["posted_at"])

        # A hierarchy no variant takes its periods from: no confirmation.
        await update_hierarchy(
            m.project, m.model, unused,
            HierarchyUpdate(date_config=_on("posted_at")), current_user=_USER,
        )
        # Moving a hierarchy ONTO the measure's date takes nothing away.
        await update_hierarchy(
            m.project, m.model, used,
            HierarchyUpdate(date_config=_on("business_date")), current_user=_USER,
        )
        assert await _period_date(used) == str(m.columns["business_date"])


async def test_attribute_type_change_refuses_to_break_a_dependent_measure(tenant_schema_pool):
    async with _model(tenant_schema_pool) as (db, m):
        attribute_id = uuid.uuid4()
        db.add(UserDefinedAttribute(
            id=attribute_id, model_id=m.model, table_id=m.fact,
            name="amount_adjusted", expression="amount + 1",
            output_data_type="numeric", validated=True,
        ))
        await db.commit()
        measure = await create_measure(
            m.project, m.model,
            MeasureCreate(name="adjusted_total", user_defined_attribute_id=attribute_id),
            current_user=_USER,
        )
        with pytest.raises(HTTPException, match="adjusted_total.*incompatible"):
            await update_user_defined_attribute(
                m.project, m.model, m.fact, attribute_id,
                UserDefinedAttributeUpdate(expression="date_text", output_data_type="varchar"),
                current_user=_USER,
            )
        await db.rollback()
        assert (await db.get(UserDefinedAttribute, attribute_id)).output_data_type == "numeric"
        assert not (await db.get(Measure, measure.id)).is_invalid


async def test_table_classification_and_update_keep_measures_on_facts(tenant_schema_pool):
    from starlette.requests import Request

    from src.api.tables import (
        ApplyClassificationRequest, ClassificationOverride, apply_classification, update_table,
    )
    from shared.schemas.pydantic_models import ModelTableUpdate

    async with _model(tenant_schema_pool) as (db, m):
        async def tenant_db(_tenant_id):
            yield db

        lookup_column = await db.get(ModelColumn, m.columns["id"])
        lookup = await db.get(ModelTable, lookup_column.model_table_id)
        fact = await db.get(ModelTable, m.fact)
        lookup_id, lookup_source, fact_source = lookup.id, lookup.source_id, fact.source_id
        request = Request({"type": "http", "headers": []})
        with patch("src.api.tables.get_tenant_db", new=tenant_db):
            with pytest.raises(HTTPException, match="not a fact table"):
                await apply_classification(
                    m.project, m.model, lookup_source, lookup_id,
                    ApplyClassificationRequest(overrides=[
                        ClassificationOverride(column_id=str(m.columns["id"]), role="measure"),
                    ]),
                    request=request, current_user=_USER,
                )
            await db.rollback()
            response = await apply_classification(
                m.project, m.model, lookup_source, lookup_id, ApplyClassificationRequest(),
                request=request, current_user=_USER,
            )
            assert response.measures_created == 0
            await create_measure(m.project, m.model, _balance(m), current_user=_USER)
            with pytest.raises(HTTPException, match="Remove or repoint measure 'balance'"):
                await update_table(
                    m.project, m.model, fact_source, m.fact,
                    ModelTableUpdate(table_type="dim_detail"), current_user=_USER,
                )
            await db.rollback()
            with pytest.raises(HTTPException, match="Remove or repoint measure 'balance'"):
                await apply_classification(
                    m.project, m.model, fact_source, m.fact,
                    ApplyClassificationRequest(table_type="dim_detail"),
                    request=request, current_user=_USER,
                )
            await db.rollback()
            assert (await db.get(ModelTable, m.fact)).table_type == "fact"
