"""Physical-column deletion protects authored references through alias copies."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from shared.db.models import (
    DataSource, Dimension, HierarchyDefinition, HierarchyLevel,
    HierarchyLevelAttribute, Join, Measure, Model, ModelColumn, ModelTable,
    Project, ProjectConnection, UserDefinedAttribute, UserDefinedAttributeColumnRef,
)
from src.api._model_lock import acquire_model_definition_lock
from src.api.table_attributes import delete_table_attribute

from .test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no DB URL configured"),
]


async def _seed(db):
    project = Project(id=uuid4(), slug="p", display_name="P")
    model = Model(id=uuid4(), project_id=project.id, slug="m", display_name="M", seed="s")
    await acquire_model_definition_lock(db, model.id)
    connection = ProjectConnection(
        id=uuid4(), project_id=project.id, display_name="C", connection_type="postgresql",
        encrypted_credentials=b"unused", config={},
    )
    source = DataSource(
        id=uuid4(), model_id=model.id, project_connection_id=connection.id,
        source_type="postgresql", display_name="S", config={},
    )
    db.add_all([project, model, connection, source])
    await db.flush()
    canonical = ModelTable(
        id=uuid4(), model_id=model.id, source_id=source.id, table_type="dim_detail",
        physical_name="customer", alias="customer", display_name="Customer",
    )
    fact = ModelTable(
        id=uuid4(), model_id=model.id, source_id=source.id, table_type="fact",
        physical_name="orders", alias="orders", display_name="Orders",
    )
    db.add_all([canonical, fact])
    await db.flush()
    key = ModelColumn(
        id=uuid4(), model_table_id=canonical.id, column_name="customer_id", data_type="integer",
    )
    fact_key = ModelColumn(
        id=uuid4(), model_table_id=fact.id, column_name="customer_id", data_type="integer",
    )
    db.add_all([key, fact_key])
    await db.flush()
    aliases = []
    for name in ("billing_customer", "shipping_customer"):
        table = ModelTable(
            id=uuid4(), model_id=model.id, source_id=source.id, table_type="dim_detail",
            physical_name=canonical.physical_name, alias=name, display_name=name,
            alias_of_table_id=canonical.id,
        )
        db.add(table)
        await db.flush()
        copied_key = ModelColumn(
            id=uuid4(), model_table_id=table.id, alias_of_column_id=key.id,
            column_name=key.column_name, data_type=key.data_type,
        )
        db.add(copied_key)
        aliases.append(copied_key)
    await db.commit()
    return project, model, canonical, fact, key, fact_key, aliases


async def _add_reference(db, kind, model, fact_key, alias):
    await acquire_model_definition_lock(db, model.id)
    if kind in {"left_join", "right_join"}:
        left, right = (alias, fact_key) if kind == "left_join" else (fact_key, alias)
        reference = Join(
            model_id=model.id, left_table_id=left.model_table_id, right_table_id=right.model_table_id,
            left_column_id=left.id, right_column_id=right.id, join_type="left",
        )
    elif kind == "dimension":
        reference = Dimension(model_id=model.id, name="Alias key", source_column_id=alias.id)
    elif kind == "measure":
        reference = Measure(model_id=model.id, name="Alias total", source_column_id=alias.id)
    elif kind == "date_dimension":
        # Keep the persisted default-date reference valid as a date column.
        canonical_key = await db.get(ModelColumn, alias.alias_of_column_id)
        canonical_key.data_type = alias.data_type = "date"
        reference = Measure(
            model_id=model.id, name="Closing amount", source_column_id=fact_key.id,
            date_dimension_column_id=alias.id,
        )
    elif kind == "semi_additive_account":
        reference = Measure(
            model_id=model.id, name="Closing balance", source_column_id=fact_key.id,
            semi_additive_behavior="last_non_empty", semi_additive_account_column_id=alias.id,
        )
    elif kind == "resolved_date":
        reference = Measure(
            model_id=model.id, name="Period amount", source_column_id=fact_key.id,
            resolved_date_col_id=alias.id,
        )
    elif kind == "uda":
        reference = UserDefinedAttribute(
            id=uuid4(), model_id=model.id, table_id=alias.model_table_id, name="Alias expression",
            expression="customer_id + 1", output_data_type="integer", validated=True,
        )
        db.add(reference)
        await db.flush()
        db.add(UserDefinedAttributeColumnRef(attribute_id=reference.id, column_id=alias.id))
    else:
        hierarchy = HierarchyDefinition(id=uuid4(), model_id=model.id, name="Customers", type="explicit")
        db.add(hierarchy)
        await db.flush()
        reference = HierarchyLevel(
            id=uuid4(), hierarchy_id=hierarchy.id, name="Customer", ordinal=1,
            key_attribute_id=alias.id if kind == "hierarchy_key" else fact_key.id,
            key_attribute_source="physical_column",
        )
        db.add(reference)
        await db.flush()
        if kind == "hierarchy_attribute":
            db.add(HierarchyLevelAttribute(
                level_id=reference.id, attribute_id=alias.id,
                attribute_source="physical_column", role="display",
            ))
    db.add(reference)
    await db.commit()
    return reference


@pytest.mark.parametrize(("kind", "message"), [
    ("left_join", "joins: shipping_customer.customer_id ↔ Orders.customer_id"),
    ("right_join", "joins: Orders.customer_id ↔ shipping_customer.customer_id"),
    ("dimension", "dimensions: Alias key"), ("measure", "measures: Alias total"),
    ("date_dimension", "measures: Closing amount"),
    ("semi_additive_account", "measures: Closing balance"),
    ("resolved_date", "measures: Period amount"),
    ("uda", "user-defined attributes: Alias expression"),
    ("hierarchy_key", "hierarchy levels (key): Customers.Customer"),
    ("hierarchy_attribute", "hierarchy levels (attribute): Customers.Customer"),
])
async def test_canonical_delete_preserves_references_on_any_alias(tenant_schema_pool, kind, message):
    """Every authored reference to the column family refuses its deletion.

    Guards Bug-13704 (a measure's semi-additive account and resolved date
    columns) and Bug-14892 (a blocking join is named by its tables and
    columns, not by its id).
    """
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, table, fact, key, fact_key, aliases = await _seed(db)
            reference = await _add_reference(db, kind, model, fact_key, aliases[-1])

            async def tenant_db(_tenant_id):
                yield db

            with (
                patch("src.api.table_attributes.get_tenant_db", tenant_db),
                patch("src.api.table_attributes.acquire_model_definition_lock", acquire_model_definition_lock),
            ):
                with pytest.raises(HTTPException) as refused:
                    await delete_table_attribute(
                        project.id, model.id, table.id, key.id, kind="physical",
                        current_user=SimpleNamespace(tenant_id="isolated"),
                    )
            assert refused.value.status_code == 409
            assert message in refused.value.detail
            # Verify committed state through a fresh session, independent of the identity map.
            async with factory() as check:
                assert set((await check.scalars(select(ModelColumn.id))).all()) == {
                    key.id, fact_key.id, *(alias.id for alias in aliases),
                }
                assert await check.get(type(reference), reference.id) is not None


async def test_unreferenced_alias_family_can_be_deleted(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, table, _fact, key, fact_key, _aliases = await _seed(db)

            async def tenant_db(_tenant_id):
                yield db

            with patch("src.api.table_attributes.get_tenant_db", tenant_db):
                await delete_table_attribute(
                    project.id, model.id, table.id, key.id, kind="physical",
                    current_user=SimpleNamespace(tenant_id="isolated"),
                )
            async with factory() as check:
                assert (await check.scalars(select(ModelColumn.id))).all() == [fact_key.id]
