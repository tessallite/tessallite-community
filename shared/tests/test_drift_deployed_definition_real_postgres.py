"""Schema drift stales the aggregates of the DEPLOYED definition, on real PostgreSQL.

A fresh aggregate was built from the published snapshot. Drift classification
must therefore follow the published calculated measures, user-defined
attributes and secondary bindings, not an unpublished draft edit, so the change
is breaking. When the published snapshot cannot be read, or holds a reference
to a column or attribute it does not hold, classification treats every column
as bound. Withdrawal is by build footprint (Bug-17372, owner's table-level
rule): every aggregate built from the changed table stops serving. The snapshot is produced by the real serialiser
and stored in a real ``model_versions`` row, so the producer's field names
reach the drift consumer unchanged.

Each case creates and drops its own tenant schema in the disposable database
named by ``TESSALLITE_VERSIONING_DB_URL``.
"""
from __future__ import annotations

import uuid
from copy import deepcopy

import pytest
from sqlalchemy import select

from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    AggregateDefinition,
    Dimension,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    SchemaChangeEvent,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
)
from shared.schema_drift.comparison import critical_columns_by_table, diff_schemas
from shared.schema_drift.remediation import apply_remediation, enrich_discovered_column_type
from shared.tests.drift_deployed_fixtures import (
    fresh_aggregate, publish, seed_fact_table, tenant_schema,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(("snapshot", "new_type"), [
    ("complete", "text"),
    ("complete", None),
    ("complete", "numeric(6,1)"),
    ("unresolved", "text"),
    ("unresolved", None),
    ("empty", "text"),
    ("empty", None),
])
async def test_drift_stales_aggregates_of_the_deployed_calculation(snapshot, new_type):
    """Bug-17368: a compatible retype also withdraws results of the published calculation."""
    (project_id, model_id, table_id, target_id,
     gross_col, net_col, gross_id, net_id, calc_id) = (uuid.uuid4() for _ in range(9))
    async with tenant_schema() as factory:
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model_id)
            await seed_fact_table(db, project_id, model_id, table_id, target_id, gross_col, net_col)
            db.add_all([
                Measure(id=gross_id, model_id=model_id, name="gross", default_agg="sum",
                        source_column_id=gross_col),
                Measure(id=net_id, model_id=model_id, name="net", default_agg="sum",
                        source_column_id=net_col),
                Measure(id=calc_id, model_id=model_id, name="reported", measure_type="calculated",
                        expression='measure("gross") * 2', calc_agg_mode="per_row_then_aggregate"),
            ])
            await db.flush()
            await publish(
                db, model_id, snapshot != "empty",
                withheld=[gross_col] if snapshot == "unresolved" else (),
            )
            # Saved but unpublished: no draft field reads gross any more.
            (await db.get(Measure, calc_id)).expression = 'measure("net") * 2'
            (await db.get(Measure, gross_id)).source_column_id = net_col
            aggregates = {
                name: fresh_aggregate(model_id, target_id, name, measure_id)
                for name, measure_id in (("reported", calc_id), ("net", net_id))
            }
            db.add_all(aggregates.values())

        after = {"net": "numeric"}
        if new_type is not None:
            after["gross"] = new_type
        change = "column_removed" if new_type is None else "type_changed"
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model_id)
            table = await db.get(ModelTable, table_id)
            critical = await critical_columns_by_table(model_id, db)
            events = diff_schemas(
                table, {"gross": "numeric", "net": "numeric"}, after, critical.get(table_id, set()),
            )
            assert [(e.change_type, e.is_breaking) for e in events] == [(change, True)]
            db.add_all(events)
            await apply_remediation(model_id, events, db)

        async with factory() as db:
            stale = {
                name: (await db.get(AggregateDefinition, aggregate.id)).is_stale
                for name, aggregate in aggregates.items()
            }
            recorded = (await db.scalars(select(SchemaChangeEvent.is_breaking).where(
                SchemaChangeEvent.model_id == model_id,
            ))).all()
    # The published calculation still reads gross, so the change is breaking although
    # no draft field reads it; both aggregates are built from the changed table.
    assert stale == {"reported": True, "net": True}
    assert recorded == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["column_removed", "type_changed"])
@pytest.mark.parametrize("snapshot", ["complete", "unresolved"])
async def test_drift_stales_aggregates_of_the_deployed_attribute(change, snapshot):
    """A published attribute over gross keeps the change breaking after the draft
    attribute is moved to net, also when the published fields name attributes the
    snapshot does not hold; every aggregate built from the table stops serving."""
    (project_id, model_id, table_id, target_id, gross_col, net_col,
     adjusted_id, band_id, adjusted_total_id, net_id, calc_id) = (uuid.uuid4() for _ in range(11))
    async with tenant_schema() as factory:
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model_id)
            await seed_fact_table(db, project_id, model_id, table_id, target_id, gross_col, net_col)
            db.add_all([
                UserDefinedAttribute(
                    id=adjusted_id, model_id=model_id, table_id=table_id, name="adjusted",
                    expression="gross * 1", output_data_type="numeric", validated=True,
                    column_refs=[UserDefinedAttributeColumnRef(column_id=gross_col)],
                ),
                UserDefinedAttribute(
                    id=band_id, model_id=model_id, table_id=table_id, name="band",
                    expression="CASE WHEN gross > 100 THEN 'high' ELSE 'low' END",
                    output_data_type="text", validated=True,
                    column_refs=[UserDefinedAttributeColumnRef(column_id=gross_col)],
                ),
            ])
            await db.flush()
            db.add_all([
                Measure(id=adjusted_total_id, model_id=model_id, name="adjusted_total",
                        default_agg="sum", user_defined_attribute_id=adjusted_id),
                Measure(id=net_id, model_id=model_id, name="net", default_agg="sum",
                        source_column_id=net_col),
                Measure(id=calc_id, model_id=model_id, name="reported", measure_type="calculated",
                        expression='measure("adjusted_total") * 2',
                        calc_agg_mode="per_row_then_aggregate"),
                Dimension(model_id=model_id, name="band", user_defined_attribute_id=band_id),
            ])
            await db.flush()
            await publish(
                db, model_id, withheld=[adjusted_id, band_id] if snapshot == "unresolved" else (),
            )
            # Saved but unpublished: both draft attributes now read net only.
            for attribute_id, expression in (
                (adjusted_id, "net * 1"),
                (band_id, "CASE WHEN net > 100 THEN 'high' ELSE 'low' END"),
            ):
                (await db.get(UserDefinedAttribute, attribute_id)).expression = expression
                (await db.scalars(select(UserDefinedAttributeColumnRef).where(
                    UserDefinedAttributeColumnRef.attribute_id == attribute_id,
                ))).one().column_id = net_col
            aggregates = {
                "reported": fresh_aggregate(model_id, target_id, "reported", calc_id),
                "adjusted_total": fresh_aggregate(model_id, target_id, "adjusted_total", adjusted_total_id),
                "band": fresh_aggregate(model_id, target_id, "band", net_id, grain=["band"]),
                "net": fresh_aggregate(model_id, target_id, "net", net_id),
            }
            db.add_all(aggregates.values())

        after = {"gross": "text", "net": "numeric"} if change == "type_changed" else {"net": "numeric"}
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model_id)
            table = await db.get(ModelTable, table_id)
            critical = await critical_columns_by_table(model_id, db)
            events = diff_schemas(
                table, {"gross": "numeric", "net": "numeric"}, after, critical.get(table_id, set()),
            )
            assert [(e.change_type, e.is_breaking) for e in events] == [(change, True)]
            db.add_all(events)
            await apply_remediation(model_id, events, db)

        async with factory() as db:
            stale = {
                name: (await db.get(AggregateDefinition, aggregate.id)).is_stale
                for name, aggregate in aggregates.items()
            }
            draft = (await db.get(UserDefinedAttribute, adjusted_id)).expression
    assert stale == {"reported": True, "adjusted_total": True, "band": True, "net": True}
    assert draft == "net * 1"


@pytest.mark.asyncio
@pytest.mark.parametrize(("binding", "withhold"), [
    ("semi_additive_account_column_id", True),
    ("date_dimension_column_id", True),
    ("date_dimension_uda_id", True),
    ("semi_additive_account_column_id", False),
    ("resolved_date_col_id", False),
    ("date_dimension_column_id", False),
    ("date_dimension_uda_id", False),
    (None, False),
])
async def test_published_secondary_binding_keeps_a_compatible_retype_breaking(binding, withhold):
    """Bug-17368 and Bug-17394: check resolved and unresolved published secondary
    bindings after their draft removal and a compatible numeric retype."""
    (project_id, model_id, table_id, target_id, gross_col, net_col,
     attribute_id, amount_id) = (uuid.uuid4() for _ in range(8))
    async with tenant_schema() as factory:
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model_id)
            await seed_fact_table(db, project_id, model_id, table_id, target_id, gross_col, net_col)
            db.add(ModelColumn(model_table_id=table_id, column_name="unused", data_type="numeric"))
            withheld = []
            secondary = {}
            if binding == "date_dimension_uda_id":
                db.add(UserDefinedAttribute(
                    id=attribute_id, model_id=model_id, table_id=table_id, name="gross_day",
                    expression="gross", output_data_type="numeric", validated=True,
                    column_refs=[UserDefinedAttributeColumnRef(column_id=gross_col)],
                ))
                await db.flush()
                secondary, withheld = {binding: attribute_id}, [attribute_id]
            elif binding is not None:
                secondary, withheld = {binding: gross_col}, [gross_col]
            db.add(Measure(id=amount_id, model_id=model_id, name="amount", default_agg="sum",
                           source_column_id=net_col, **secondary))
            await db.flush()
            version = await publish(db, model_id, withheld=withheld if withhold else ())
            if binding == "date_dimension_uda_id" and not withhold:
                snapshot = deepcopy(version.snapshot_json)
                snapshot["uda_column_refs"][0]["attribute_id"] = attribute_id.hex
                version.snapshot_json = snapshot
            if binding is not None:
                # Saved but unpublished: the draft no longer reads gross.
                setattr(await db.get(Measure, amount_id), binding, None)

        async with factory() as db:
            table = await db.get(ModelTable, table_id)
            critical = await critical_columns_by_table(model_id, db)
            names = critical.get(table_id, set())
            events = diff_schemas(
                table, {"gross": "numeric", "net": "numeric"}, {"gross": "numeric(6,1)", "net": "numeric"},
                names,
            )
    assert [(e.change_type, e.is_breaking) for e in events] == [("type_changed", binding is not None)]
    assert ("unused" in names) is withhold


@pytest.mark.asyncio
@pytest.mark.parametrize(("snapshot", "new_type", "repairing_attribute"), [
    ("missing-table-id", "numeric(6,1)", False),
    ("invalid-data-type", "text", True),
])
async def test_explicit_column_sync_finishes_with_unreadable_published_column(
    snapshot, new_type, repairing_attribute,
):
    """Bug-17837, Bug-17825 and Bug-17369: explicit sync persists a breaking
    retype and withdraws the aggregate when a published column is unreadable."""
    project_id, model_id, table_id, target_id, gross_col, net_col, measure_id = (
        uuid.uuid4() for _ in range(7)
    )
    async with tenant_schema() as factory:
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model_id)
            await seed_fact_table(db, project_id, model_id, table_id, target_id, gross_col, net_col)
            measure = Measure(id=measure_id, model_id=model_id, name="amount", default_agg="sum",
                              source_column_id=gross_col)
            db.add(measure)
            await db.flush()
            version = await publish(db, model_id)
            definition = deepcopy(version.snapshot_json)
            gross = next(row for row in definition["columns"] if row["id"] == str(gross_col))
            if snapshot == "missing-table-id":
                del gross["model_table_id"]
            else:
                gross["data_type"] = 17
            version.snapshot_json = definition
            measure.source_column_id = net_col
            aggregate = fresh_aggregate(model_id, target_id, "amount", measure_id)
            db.add(aggregate)

        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model_id)
            table = await db.get(ModelTable, table_id)
            column = await db.get(ModelColumn, gross_col)
            await enrich_discovered_column_type(
                column, new_type, db, table=table, repairing_attribute=repairing_attribute,
            )

        async with factory() as db:
            event = (await db.scalars(select(SchemaChangeEvent).where(
                SchemaChangeEvent.model_id == model_id,
            ))).one()
            assert (event.change_type, event.is_breaking) == ("type_changed", True)
            assert event.detail["column_name"] == "gross"
            assert (await db.get(ModelColumn, gross_col)).data_type == new_type
            stored = await db.get(AggregateDefinition, aggregate.id)
            assert stored.is_stale
            assert stored.source_update_epoch is not None
            assert (stored.status, stored.invalid_reason) == ("fresh", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("operand", ["attribute", "nested_attribute"])
@pytest.mark.parametrize("definition", ["draft", "deployed"])
async def test_calculated_join_key_column_is_a_breaking_dependency(operand, definition):
    """Bug-14006: a column read only through a calculated join key keeps its retype
    breaking, in the draft and in the deployed definition after the draft drops the
    relationship. Control: the unread column net stays harmless."""
    (project_id, model_id, table_id, target_id, gross_col, net_col,
     dim_id, code_col, base_id, key_id) = (uuid.uuid4() for _ in range(10))
    async with tenant_schema() as factory:
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model_id)
            await seed_fact_table(db, project_id, model_id, table_id, target_id, gross_col, net_col)
            source_id = (await db.get(ModelTable, table_id)).source_id
            db.add(ModelTable(id=dim_id, model_id=model_id, source_id=source_id, table_type="dim_detail",
                              physical_name="public.dim_code", alias="dim_code", display_name="Code"))
            await db.flush()
            db.add(ModelColumn(id=code_col, model_table_id=dim_id, column_name="code", data_type="numeric"))
            # The attribute producer records the expanded physical columns of a nested expression.
            attributes = [("key", key_id, "gross + 1")] if operand == "attribute" else [
                ("base", base_id, "gross * 1"), ("key", key_id, "base + 1"),
            ]
            for name, attribute_id, expression in attributes:
                db.add(UserDefinedAttribute(
                    id=attribute_id, model_id=model_id, table_id=table_id, name=name,
                    expression=expression, output_data_type="numeric", validated=True,
                    column_refs=[UserDefinedAttributeColumnRef(column_id=gross_col)],
                ))
                await db.flush()
            join = Join(model_id=model_id, left_table_id=table_id, right_table_id=dim_id, join_type="left",
                        key_pairs=[{"left": {"kind": "user_defined", "id": str(key_id)},
                                    "right": {"kind": "physical", "id": str(code_col)}}])
            db.add(join)
            await db.flush()
            if definition == "deployed":
                await publish(db, model_id)
                # Saved but unpublished: the draft no longer has the relationship.
                await db.delete(join)

        async with factory() as db:
            table = await db.get(ModelTable, table_id)
            critical = await critical_columns_by_table(model_id, db)
            events = diff_schemas(
                table, {"gross": "numeric", "net": "numeric"}, {"gross": "text", "net": "text"},
                critical.get(table_id, set()),
            )
    assert {e.detail["column_name"]: e.is_breaking for e in events} == {"gross": True, "net": False}
