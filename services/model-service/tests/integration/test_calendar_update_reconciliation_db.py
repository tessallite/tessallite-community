"""Editing a bound calendar keeps its model metadata in step.

Real Postgres, real ``update_calendar`` handler. Only the source probes
(connection lookup, physical column check, storage identity, date range and
join-key uniqueness) are stubbed; the reconciliation of tenant metadata is the
boundary under test.

- Bug-11594: changing or clearing the declared year caption moves or removes
  the caption on hierarchies generated over the calendar; a modeller's own
  hierarchy is untouched.
- Bug-11689: a calendar_type change is accepted, triggers Generate and warns
  until the mapping is redone (replacing the Bug-11596 refusal).
- Bug-11597: a remapped period column is advertised on the calendar alias and
  the previously mapped column (and its references) is kept.
- Bug-11637: binding the registered table again (Bind existing) reconciles the
  same metadata as an edit.
- Bug-11694: a caption change onto a column the level already uses in another
  role is refused; the caption is kept.

Skipped unless ``TESSALLITE_VERSIONING_DB_URL`` points at a reachable Postgres.
"""
from __future__ import annotations

import types
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from shared.schemas.pydantic_models import HierarchyBatchDateRequest, ModelImportRequest

from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    CalendarHistoryProvenance,
    CalendarTable,
    ConformedDimension,
    DataSource,
    Dimension,
    FactGroup,
    FactGroupDimensionBinding,
    FactGroupTableBinding,
    HierarchyDefinition,
    HierarchyLevel,
    HierarchyLevelAttribute,
    Join,
    Model,
    ModelColumn,
    ModelTable,
    Persona,
    Project,
    ProjectConnection,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
)
from src.api import calendar as calendar_api
from src.api import export as export_api
from src.api import hierarchies as hierarchies_api
from shared.security.persona_resolver import persona_allowed_ids

from .test_bug8388_export_import_revert_db import _admin

from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no DB URL configured"),
]

_USER = types.SimpleNamespace(tenant_id="acme", user_id="u@test", role="admin", is_embed=False)


_CALENDAR_PROBE_RESULTS = {
    "cal": ([{"lo": "2024-01-01", "hi": "2024-12-31"}], ["lo", "hi"], None),
    # No duplicate calendar date key.
    "calendar_join_key": ([], ["duplicate_key"], None),
}


async def _calendar_source_probes(_model_id, queries, _bearer, **_kwargs):
    return {name: _CALENDAR_PROBE_RESULTS[name] for name, _sql in queries}


@asynccontextmanager
async def _bound_fiscal_calendar(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, conn, source = (uuid.uuid4() for _ in range(4))
            db.add(Project(id=project, slug=f"p-{project.hex[:8]}", display_name="P"))
            db.add(ProjectConnection(
                id=conn, project_id=project, display_name="C",
                connection_type="postgresql", encrypted_credentials=b"x", config={},
            ))
            await db.flush()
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
            cal = CalendarTable(
                data_source_id=source, table_name="reporting.dates", dialect="postgresql",
                calendar_type="fiscal", fiscal_year_start_month=4,
                date_column="business_day", year_column="fy", month_column="period",
                year_caption_column="fy_old", autocreated=False,
            )
            db.add(cal)
            await db.flush()
            spine = ModelTable(
                model_id=model, source_id=source, table_type="calendar",
                physical_name="reporting.dates", alias="calendar", display_name="Calendar",
                calendar_table_id=cal.id,
            )
            db.add(spine)
            await db.flush()
            cols = {
                name: ModelColumn(model_table_id=spine.id, column_name=name, data_type=kind)
                for name, kind in (
                    ("business_day", "date"), ("fy", "integer"),
                    ("period", "integer"), ("fy_old", "string"),
                )
            }
            db.add_all(cols.values())
            await db.flush()

            async def _hierarchy(name, date_config):
                hierarchy = HierarchyDefinition(
                    model_id=model, name=name, type="date_embedded",
                    dimension_kind="time", calendar_type="fiscal", fiscal_year_start_month=4,
                    date_config=date_config,
                )
                db.add(hierarchy)
                await db.flush()
                level = HierarchyLevel(
                    hierarchy_id=hierarchy.id, name="Year", ordinal=0, time_unit="year",
                    key_attribute_id=cols["fy"].id, key_attribute_source="physical_column",
                )
                db.add(level)
                await db.flush()
                db.add(HierarchyLevelAttribute(
                    level_id=level.id, attribute_id=cols["fy_old"].id,
                    attribute_source="physical_column", role="display",
                ))
                await db.flush()
                return level.id

            generated = await _hierarchy("Fiscal", {"calendar_table_id": str(cal.id)})
            authored = await _hierarchy("My Fiscal", None)
            generated_level_row = await db.get(HierarchyLevel, generated)
            generated_hierarchy = (await db.execute(select(HierarchyDefinition).where(
                HierarchyDefinition.name == "Fiscal",
            ))).scalar_one()
            generated_caption = (await db.execute(select(HierarchyLevelAttribute).where(
                HierarchyLevelAttribute.level_id == generated,
            ))).scalar_one()
            generated_hierarchy.date_config = {
                **generated_hierarchy.date_config,
                "generated_level_keys": [{
                    "id": str(generated_level_row.id),
                    "key_attribute_id": str(generated_level_row.key_attribute_id),
                    "key_attribute_source": generated_level_row.key_attribute_source,
                    "time_unit": generated_level_row.time_unit,
                }],
                "generated_dimension_ids": [],
            }
            db.add(CalendarHistoryProvenance(
                token=uuid.uuid4(), model_id=model, data_source_id=source,
                calendar_id=cal.id, physical_table=cal.table_name,
                generated_metadata={"generated_level_attribute_ids": [str(generated_caption.id)]},
            ))
            await db.flush()
            generated_time = Dimension(
                model_id=model, name="Fiscal year companion", source_column_id=cols["fy"].id,
                is_time_dim=True, time_grain="year",
            )
            authored_time = Dimension(
                model_id=model, name="Authored year", source_column_id=cols["fy"].id,
                is_time_dim=True, time_grain="year",
            )
            db.add_all([generated_time, authored_time])
            await db.flush()
            generated_hierarchy.date_config = {
                **generated_hierarchy.date_config,
                "generated_dimension_ids": [str(generated_time.id)],
            }
            await db.commit()

            async def _tenant_db(_tenant_id):
                yield db

            with (
                patch.object(calendar_api, "get_tenant_db", new=_tenant_db),
                patch.object(calendar_api, "acquire_model_definition_lock", new=acquire_model_definition_lock),
                patch.object(calendar_api, "_extract_bearer", new=lambda _r: "token"),
                patch.object(
                    calendar_api, "_load_source_with_connection",
                    new=AsyncMock(return_value=(
                        types.SimpleNamespace(id=source),
                        types.SimpleNamespace(connection_type="postgresql", config={}),
                    )),
                ),
                patch.object(calendar_api, "_verify_calendar_columns", new=AsyncMock(return_value={
                    name: {"data_type": kind, "is_nullable": True}
                    for name, kind in (("business_day", "date"), ("fy", "integer"),
                        ("period", "integer"), ("fiscal_period", "integer"),
                        ("fy_new", "text"), ("fy_old", "text"), ("caption_next", "text"),
                        ("fiscal_year", "integer"))
                })),
                patch.object(calendar_api, "_verify_table_exists", new=AsyncMock()),
                patch.object(calendar_api, "qualify_physical_name", new=lambda name, *_a: name),
                patch.object(calendar_api, "physical_table_storage_key", new=AsyncMock(
                    return_value=("source", "reporting.dates"),
                )),
                patch.object(calendar_api, "_introspect_batch_via_router", new=AsyncMock(
                    side_effect=_calendar_source_probes,
                )),
                patch.object(hierarchies_api, "_introspect_batch_via_router", new=AsyncMock(
                    return_value={"fiscal_keys": ([], ["mismatch"], None)},
                )),
            ):
                yield types.SimpleNamespace(
                    db=db, project=project, model=model, source=source, cal_id=cal.id,
                    spine_id=spine.id, generated_level=generated, authored_level=authored,
                    generated_time=generated_time.id, authored_time=authored_time.id,
                )


async def _update(ctx, **body):
    return await calendar_api.update_calendar(
        request=MagicMock(), project_id=ctx.project, model_id=ctx.model,
        source_id=ctx.source, calendar_id=ctx.cal_id,
        body=calendar_api.CalendarUpdateRequest(**body), current_user=_USER,
    )


async def _spine_columns(ctx) -> dict[str, str]:
    ctx.db.expire_all()
    return {
        row.column_name: row.data_type
        for row in (await ctx.db.execute(
            select(ModelColumn).where(ModelColumn.model_table_id == ctx.spine_id)
        )).scalars().all()
    }


async def _display_columns(ctx, level_id) -> list[str]:
    ctx.db.expire_all()
    rows = await ctx.db.execute(
        select(ModelColumn.column_name)
        .join(HierarchyLevelAttribute, HierarchyLevelAttribute.attribute_id == ModelColumn.id)
        .where(HierarchyLevelAttribute.level_id == level_id, HierarchyLevelAttribute.role == "display")
    )
    return list(rows.scalars().all())


async def test_replacing_the_caption_moves_the_generated_year_caption(tenant_schema_pool):
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        caption_id = (await ctx.db.execute(select(HierarchyLevelAttribute.id).where(
            HierarchyLevelAttribute.level_id == ctx.generated_level,
            HierarchyLevelAttribute.role == "display",
        ))).scalar_one()
        await _update(ctx, year_caption_column="fy_new")
        assert await _display_columns(ctx, ctx.generated_level) == ["fy_new"]
        assert await _display_columns(ctx, ctx.authored_level) == ["fy_old"]
        assert (await ctx.db.get(HierarchyLevelAttribute, caption_id)).attribute_id == (
            await ctx.db.execute(select(ModelColumn.id).where(
                ModelColumn.model_table_id == ctx.spine_id, ModelColumn.column_name == "fy_new",
            ))).scalar_one()


async def test_hierarchy_export_carries_history_owned_captions_through_reimport(tenant_schema_pool, monkeypatch):
    """Bug-16792: mapping changes follow the generated caption after reimport."""
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        async def tenant_db(_tenant_id):
            yield ctx.db

        monkeypatch.setattr(export_api, "get_tenant_db", tenant_db)
        monkeypatch.setattr(export_api, "emit_webhook", AsyncMock())
        admin = _admin(_USER.tenant_id)
        args = (ctx.project, ctx.model)
        await acquire_model_definition_lock(ctx.db, ctx.model)
        authored_year = await ctx.db.get(HierarchyLevel, ctx.authored_level)
        authored_row = await ctx.db.get(HierarchyDefinition, authored_year.hierarchy_id)
        authored_row.date_config = {"calendar_table_id": str(ctx.cal_id)}
        hierarchies_api._record_calendar_generation(authored_row, [authored_year], [])
        await ctx.db.commit()
        initial = (await export_api.export_model(*args, admin)).hierarchies
        generated, authored = initial
        copy = generated.model_copy(update={"name": "Imported Fiscal"})
        authored_copy = authored.model_copy(update={"name": "Imported authored Fiscal"})
        await export_api.import_model_hierarchies(
            *args, ModelImportRequest(hierarchies=[copy, authored_copy], replace_hierarchies=False), admin,
        )
        exported = (await export_api.export_model(*args, admin)).hierarchies
        copies = {item.name: item for item in exported}
        imported = copies[copy.name]
        assert imported.levels[0].id != generated.levels[0].id

        await acquire_model_definition_lock(ctx.db, ctx.model)
        persona = Persona(
            model_id=ctx.model, name="Reporting reader", slug="reporting_reader", audience_roles=["viewer"],
            included_hierarchy_ids=[str(generated.id), str(imported.id)],
        )
        ctx.db.add(persona)
        await ctx.db.commit()
        persona_id = persona.id
        await export_api.import_model_hierarchies(*args, ModelImportRequest(hierarchies=exported), admin)
        ctx.db.expire_all()
        assert persona_allowed_ids(await ctx.db.get(Persona, persona_id), "hierarchy") == [
            str(generated.id), str(imported.id),
        ]

        await _update(ctx, year_caption_column="fy_new")
        assert await _display_columns(ctx, generated.levels[0].id) == ["fy_new"]
        assert await _display_columns(ctx, imported.levels[0].id) == ["fy_new"]
        assert await _display_columns(ctx, authored.levels[0].id) == ["fy_old"]
        assert await _display_columns(ctx, copies[authored_copy.name].levels[0].id) == ["fy_old"]


async def test_imported_calendar_keeps_caption_and_companion_ownership(tenant_schema_pool):
    """Bug-16449 and Bug-16792: native import preserves generated ownership."""
    from shared.model_snapshot.rehydrator import SnapshotSchemaError, import_model_snapshot
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.semantic.variant_date import hierarchy_built_on

    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        await acquire_model_definition_lock(ctx.db, ctx.model)
        ctx.db.add(ModelColumn(model_table_id=ctx.spine_id, column_name="fy_new", data_type="string"))
        fiscal = (await ctx.db.execute(select(HierarchyDefinition).where(
            HierarchyDefinition.model_id == ctx.model, HierarchyDefinition.name == "Fiscal",
        ))).scalar_one()
        period_date = (await ctx.db.execute(select(ModelColumn.id).where(
            ModelColumn.model_table_id == ctx.spine_id, ModelColumn.column_name == "business_day",
        ))).scalar_one()
        fiscal.date_config = {**fiscal.date_config, "source_attribute_id": str(period_date)}
        await ctx.db.commit()
        await acquire_model_definition_lock(ctx.db, ctx.model)
        snapshot = await snapshot_model(ctx.model, ctx.db, include_aggregates=True)
        connection_id = snapshot["data_sources"][0]["project_connection_id"]
        import_options = {
            "project_id": ctx.project, "target_slug": "calendar_copy",
            "target_display_name": "Calendar copy", "connection_mapping": {connection_id: connection_id},
        }
        date_id = str(period_date)
        malformed_id = "{" + date_id + "}"
        invalid = {
            **snapshot,
            "columns": [
                {**column, "id": malformed_id} if column["id"] == date_id else column
                for column in snapshot["columns"]
            ],
            "hierarchies": [
                {**row, "date_config": {**row["date_config"], "source_attribute_id": malformed_id}}
                if row["id"] == str(fiscal.id) else row
                for row in snapshot["hierarchies"]
            ],
        }
        existing_models = set(await ctx.db.scalars(select(Model.id)))
        with pytest.raises(SnapshotSchemaError, match=r"date_config.*source_attribute_id"):
            await import_model_snapshot(invalid, ctx.db, **import_options)
        assert set(await ctx.db.scalars(select(Model.id))) == existing_models
        imported, _ = await import_model_snapshot(snapshot, ctx.db, **import_options)
        imported_id = imported.id
        await ctx.db.commit()
        await acquire_model_definition_lock(ctx.db, imported.id)
        imported_hierarchy = (await ctx.db.execute(select(HierarchyDefinition).where(
            HierarchyDefinition.model_id == imported.id, HierarchyDefinition.name == "Fiscal",
        ))).scalar_one()
        imported_level = (await ctx.db.execute(select(HierarchyLevel).where(
            HierarchyLevel.hierarchy_id == imported_hierarchy.id,
        ))).scalar_one()
        imported_calendar = (await ctx.db.execute(select(CalendarTable).join(DataSource).where(
            DataSource.model_id == imported.id,
        ))).scalar_one()
        imported_date = (await ctx.db.execute(select(ModelColumn.id).join(ModelTable).where(
            ModelTable.model_id == imported.id,
            ModelTable.calendar_table_id == imported_calendar.id,
            ModelColumn.column_name == imported_calendar.date_column,
        ))).scalar_one()
        assert hierarchy_built_on(imported_hierarchy, ("column", imported_date))
        imported_companion = (await ctx.db.execute(select(Dimension).where(
            Dimension.model_id == imported.id, Dimension.name == "Fiscal year companion",
        ))).scalar_one()
        imported_caption = (await ctx.db.execute(select(HierarchyLevelAttribute).where(
            HierarchyLevelAttribute.level_id == imported_level.id,
        ))).scalar_one()
        assert imported_hierarchy.date_config["generated_dimension_ids"] == [str(imported_companion.id)]
        assert imported_hierarchy.date_config["generated_year_caption_attribute_ids"] == [str(imported_caption.id)]
        changed = await hierarchies_api.retarget_calendar_year_captions(
            ctx.db, model_id=imported.id, calendar_table_id=imported_calendar.id,
            old_caption_column="fy_old", new_caption_column="fy_new",
        )
        assert changed == 1
        await ctx.db.flush()
        await ctx.db.refresh(imported_caption)
        assert (await ctx.db.get(ModelColumn, imported_caption.attribute_id)).column_name == "fy_new"
        assert (await ctx.db.execute(select(ModelColumn.column_name).join(
            HierarchyLevelAttribute, HierarchyLevelAttribute.attribute_id == ModelColumn.id,
        ).where(HierarchyLevelAttribute.level_id == ctx.generated_level))).scalars().all() == ["fy_old"]
        assert await hierarchies_api.retarget_calendar_year_captions(
            ctx.db, model_id=imported.id, calendar_table_id=imported_calendar.id,
            old_caption_column="fy_new", new_caption_column=None,
        ) == 1
        pruned = await hierarchies_api.prune_generated_calendar_levels(
            ctx.db, model_id=imported.id, calendar_table_id=imported_calendar.id,
            retained_column_names={"business_day", "period", "fy_old", "fy_new"},
        )
        assert pruned == ["Fiscal.Year"]
        imported_companion_id, imported_level_id = imported_companion.id, imported_level.id
        await ctx.db.commit()
        ctx.db.expire_all()
        assert await ctx.db.get(HierarchyLevel, imported_level_id) is None
        assert await ctx.db.get(Dimension, imported_companion_id) is None
        assert (await ctx.db.execute(select(Dimension.name).where(
            Dimension.model_id == imported_id,
        ))).scalars().all() == ["Authored year"]
        assert await ctx.db.get(HierarchyLevel, ctx.generated_level) is not None
        assert await ctx.db.get(Dimension, ctx.generated_time) is not None


async def test_clearing_the_caption_removes_the_generated_year_caption(tenant_schema_pool):
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        await _update(ctx, year_caption_column=None)
        assert await _display_columns(ctx, ctx.generated_level) == []
        assert await _display_columns(ctx, ctx.authored_level) == ["fy_old"]


async def test_type_change_without_rebuild_capability_preserves_definition(tenant_schema_pool):
    """F1: a source that cannot rebuild cannot commit different calendar semantics."""
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        with pytest.raises(HTTPException) as refused:
            await _update(ctx, calendar_type="standard", confirm_rebuild=True)
        assert refused.value.status_code == 501
        await ctx.db.rollback()
        cal = await ctx.db.get(CalendarTable, ctx.cal_id)
        assert cal.calendar_type == "fiscal"
        assert cal.year_caption_column == "fy_old"
        assert await _display_columns(ctx, ctx.generated_level) == ["fy_old"]
        assert await _display_columns(ctx, ctx.authored_level) == ["fy_old"]


async def test_remapped_period_column_is_advertised_on_the_alias(tenant_schema_pool):
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        await _update(ctx, month_column="fiscal_period")
        columns = await _spine_columns(ctx)
        assert columns["fiscal_period"] == "integer"
        assert "period" in columns  # still referenced physically; never dropped


async def test_calendar_remap_refuses_to_move_a_shared_key(tenant_schema_pool):
    """Bug-14537: calendar reconciliation cannot silently retarget a shared dimension."""
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        await acquire_model_definition_lock(ctx.db, ctx.model)
        identity = ConformedDimension(project_id=ctx.project, owner_model_id=ctx.model, name="Fiscal year")
        group = FactGroup(model_id=ctx.model, name="Finance", slug="finance")
        ctx.db.add_all([identity, group])
        await ctx.db.flush()
        ctx.db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=ctx.spine_id))
        ctx.db.add(FactGroupDimensionBinding(
            model_id=ctx.model, conformed_dimension_id=identity.id,
            fact_group_id=group.id, dimension_id=ctx.generated_time,
        ))
        dimension = await ctx.db.get(Dimension, ctx.generated_time)
        before = dimension.source_column_id
        await ctx.db.commit()

        with pytest.raises(HTTPException, match="conformed binding") as refused:
            await _update(ctx, year_column="fiscal_year")
        assert refused.value.status_code == 409
        await ctx.db.rollback()
        assert (await ctx.db.get(Dimension, ctx.generated_time)).source_column_id == before
        assert (await ctx.db.get(CalendarTable, ctx.cal_id)).year_column == "fy"


async def test_binding_the_registered_table_again_reconciles_metadata(tenant_schema_pool):
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        await calendar_api.bind_calendar(
            request=MagicMock(), project_id=ctx.project, model_id=ctx.model,
            source_id=ctx.source,
            body=calendar_api.CalendarBindRequest(
                table_name="reporting.dates", calendar_type="fiscal",
                fiscal_year_start_month=4, date_column="business_day",
                year_column="fy", month_column="fiscal_period",
                year_caption_column="fy_new",
            ),
            current_user=_USER,
        )
        assert await _display_columns(ctx, ctx.generated_level) == ["fy_new"]
        assert await _display_columns(ctx, ctx.authored_level) == ["fy_old"]
        assert (await _spine_columns(ctx))["fiscal_period"] == "integer"


async def test_caption_column_already_used_by_the_level_is_refused(tenant_schema_pool):
    """Bug-11694: the year caption is never silently dropped."""
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        fy_new = ModelColumn(model_table_id=ctx.spine_id, column_name="fy_new", data_type="string")
        ctx.db.add(fy_new)
        await ctx.db.flush()
        ctx.db.add(HierarchyLevelAttribute(
            level_id=ctx.generated_level, attribute_id=fy_new.id,
            attribute_source="physical_column", role="filter",
        ))
        await ctx.db.commit()
        with pytest.raises(HTTPException) as refused:
            await _update(ctx, year_caption_column="fy_new")
        assert refused.value.status_code == 409
        assert "fy_new" in refused.value.detail
        await ctx.db.rollback()
        assert await _display_columns(ctx, ctx.generated_level) == ["fy_old"]
        assert (await ctx.db.get(CalendarTable, ctx.cal_id)).year_caption_column == "fy_old"


async def test_remap_preserves_replaced_year_level_inside_generated_hierarchy(
    tenant_schema_pool,
):
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        hierarchy = (await ctx.db.execute(select(HierarchyDefinition).where(
            HierarchyDefinition.name == "Fiscal",
        ))).scalar_one()
        level = await ctx.db.get(HierarchyLevel, ctx.generated_level)
        original_key = level.key_attribute_id
        hierarchy.date_config = {**hierarchy.date_config, "generated_level_keys": []}
        authored_attr = (await ctx.db.execute(select(HierarchyLevelAttribute).where(
            HierarchyLevelAttribute.level_id == level.id,
        ))).scalar_one()
        authored_attr_id = authored_attr.id
        await ctx.db.commit()
        await _update(ctx, year_column="fiscal_year")
        await ctx.db.refresh(level)
        await ctx.db.refresh(authored_attr)
        assert level.key_attribute_id == original_key
        assert authored_attr.id == authored_attr_id
        assert authored_attr.attribute_id == (await ctx.db.execute(select(ModelColumn.id).where(
            ModelColumn.model_table_id == ctx.spine_id, ModelColumn.column_name == "fy_old",
        ))).scalar_one()


@pytest.mark.parametrize("entry", ["update", "bind"])
async def test_remap_retargets_only_recorded_generated_time_dimensions(tenant_schema_pool, entry):
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        if entry == "update":
            await _update(ctx, year_column="fiscal_year")
        else:
            await calendar_api.bind_calendar(
                request=MagicMock(), project_id=ctx.project, model_id=ctx.model,
                source_id=ctx.source,
                body=calendar_api.CalendarBindRequest(
                    table_name="reporting.dates", calendar_type="fiscal",
                    fiscal_year_start_month=4, date_column="business_day",
                    year_column="fiscal_year", month_column="period",
                    year_caption_column="fy_old",
                ),
                current_user=_USER,
            )
        ctx.db.expire_all()
        generated = await ctx.db.get(Dimension, ctx.generated_time)
        authored = await ctx.db.get(Dimension, ctx.authored_time)
        assert (await ctx.db.get(ModelColumn, generated.source_column_id)).column_name == "fiscal_year"
        assert (await ctx.db.get(ModelColumn, authored.source_column_id)).column_name == "fy"


async def test_caption_reconciliation_preserves_authored_attribute_inside_generated_hierarchy(
    tenant_schema_pool,
):
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        hierarchy = (await ctx.db.execute(select(HierarchyDefinition).where(
            HierarchyDefinition.name == "Fiscal",
        ))).scalar_one()
        authored_key = ModelColumn(
            model_table_id=ctx.spine_id, column_name="fy_authored", data_type="integer",
        )
        ctx.db.add(authored_key)
        await ctx.db.flush()
        authored_level = HierarchyLevel(
            hierarchy_id=hierarchy.id, name="Authored Year", ordinal=1,
            time_unit="year", key_attribute_id=authored_key.id,
            key_attribute_source="physical_column",
        )
        ctx.db.add(authored_level)
        await ctx.db.flush()
        authored_attribute = HierarchyLevelAttribute(
            level_id=authored_level.id,
            attribute_id=(await ctx.db.execute(select(ModelColumn.id).where(
                ModelColumn.model_table_id == ctx.spine_id, ModelColumn.column_name == "fy_old",
            ))).scalar_one(),
            attribute_source="physical_column", role="display",
        )
        ctx.db.add(authored_attribute)
        await ctx.db.commit()
        original_id = authored_attribute.id
        original_column_id = authored_attribute.attribute_id
        await _update(ctx, year_caption_column="fy_new")
        await ctx.db.refresh(authored_attribute)
        assert authored_attribute.id == original_id
        assert authored_attribute.role == "display"
        assert authored_attribute.attribute_id == original_column_id
        assert (await ctx.db.get(ModelColumn, authored_attribute.attribute_id)).column_name == "fy_old"


async def test_batch_produced_caption_retargets_without_generate_history(tenant_schema_pool):
    """PER17-002: actual batch producer ownership survives caption change and clear."""
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        cal = await ctx.db.get(CalendarTable, ctx.cal_id)
        cal.calendar_type = "retail_445"
        cal.autocreated = False
        cal.year_caption_column = "fy_old"
        cal.date_column = "business_day"
        cal.year_column = "retail_year"
        cal.quarter_column = "retail_quarter"
        cal.month_column = "retail_period"
        cal.week_column = "retail_week"
        cal.half_column = None
        cal.day_column = None
        period_columns = {
            "retail_year": "integer", "retail_quarter": "integer",
            "retail_period": "integer", "retail_week": "integer",
        }
        for name, data_type in period_columns.items():
            ctx.db.add(ModelColumn(
                model_table_id=ctx.spine_id, column_name=name, data_type=data_type,
            ))
        fact = ModelTable(
            model_id=ctx.model, source_id=ctx.source, table_type="fact",
            physical_name="reporting.sales", alias="sales", display_name="Sales",
        )
        ctx.db.add(fact)
        await ctx.db.flush()
        sale_date = ModelColumn(model_table_id=fact.id, column_name="sale_date", data_type="date")
        ctx.db.add(sale_date)
        await ctx.db.commit()

        async def _tenant_db(_tenant_id):
            yield ctx.db

        with patch.object(hierarchies_api, "get_tenant_db", new=_tenant_db):
            await hierarchies_api.batch_create_date_hierarchies(
                project_id=ctx.project, model_id=ctx.model,
                body=HierarchyBatchDateRequest(
                    calendar_table_id=ctx.spine_id, column_ids=[sale_date.id],
                ), current_user=_USER,
            )
        hierarchy_id = (await ctx.db.execute(select(HierarchyDefinition.id).where(
            HierarchyDefinition.model_id == ctx.model,
            HierarchyDefinition.calendar_type == "retail_445",
        ))).scalar_one()
        level = (await ctx.db.execute(select(HierarchyLevel).where(
            HierarchyLevel.hierarchy_id == hierarchy_id, HierarchyLevel.time_unit == "year",
        ))).scalar_one()
        caption = (await ctx.db.execute(select(HierarchyLevelAttribute).where(
            HierarchyLevelAttribute.level_id == level.id,
            HierarchyLevelAttribute.role == "display",
        ))).scalar_one()
        history_rows = (await ctx.db.execute(select(CalendarHistoryProvenance.generated_metadata).where(
            CalendarHistoryProvenance.calendar_id == ctx.cal_id,
        ))).scalars().all()
        assert all(
            str(caption.id) not in (record or {}).get("generated_level_attribute_ids", [])
            for record in history_rows
        )
        config = (await ctx.db.execute(select(HierarchyDefinition.date_config).where(
            HierarchyDefinition.id == hierarchy_id,
        ))).scalar_one()
        assert config["generated_year_caption_attribute_ids"] == [str(caption.id)]
        alias_id = (await ctx.db.execute(select(ModelColumn.model_table_id).where(
            ModelColumn.id == level.key_attribute_id,
        ))).scalar_one()
        for table_id in {ctx.spine_id, alias_id}:
            ctx.db.add(ModelColumn(
                model_table_id=table_id, column_name="caption_next", data_type="string",
            ))
        await ctx.db.commit()
        await _update(ctx, year_caption_column="caption_next")
        caption_id = caption.id
        await ctx.db.refresh(caption)
        assert (await ctx.db.get(ModelColumn, caption.attribute_id)).column_name == "caption_next"
        await _update(ctx, year_caption_column=None)
        ctx.db.expire_all()
        assert await ctx.db.get(HierarchyLevelAttribute, caption_id) is None


async def test_legacy_caption_reconciliation_preserves_replaced_year_uda(tenant_schema_pool):
    """PER17-003: a modeller-replaced Year UDA key is not owned by calendar marker."""
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        level = await ctx.db.get(HierarchyLevel, ctx.generated_level)
        physical_year = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == ctx.spine_id, ModelColumn.column_name == "fy",
        ))).scalar_one()
        custom = UserDefinedAttribute(
            model_id=ctx.model, table_id=ctx.spine_id, name="custom_year_key",
            expression='"fy" + 1', output_data_type="integer", validated=True,
        )
        ctx.db.add(custom)
        await ctx.db.flush()
        ctx.db.add(UserDefinedAttributeColumnRef(attribute_id=custom.id, column_id=physical_year.id))
        level.key_attribute_id = custom.id
        level.key_attribute_source = "user_defined_attribute"
        level.key_encoding = "custom-key-encoding"
        before = (level.key_attribute_id, level.key_attribute_source, level.key_encoding)
        await ctx.db.commit()
        await _update(ctx, year_column="fiscal_year")
        await ctx.db.refresh(level)
        assert (level.key_attribute_id, level.key_attribute_source, level.key_encoding) == before


async def test_calendar_reconciliation_refuses_to_replace_a_calculated_date_join(tenant_schema_pool):
    """Bug-16343: an old calculated date cannot be replaced by its source column."""
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        level = await ctx.db.get(HierarchyLevel, ctx.generated_level)
        hierarchy = await ctx.db.get(HierarchyDefinition, level.hierarchy_id)
        physical_date = await ctx.db.scalar(select(ModelColumn).where(
            ModelColumn.model_table_id == ctx.spine_id, ModelColumn.column_name == "business_day",
        ))
        shifted_date = UserDefinedAttribute(
            model_id=ctx.model, table_id=ctx.spine_id, name="shifted_date",
            expression="business_day + 1", output_data_type="date", validated=True,
        )
        shifted_year = UserDefinedAttribute(
            model_id=ctx.model, table_id=ctx.spine_id, name="shifted_year",
            expression="EXTRACT(YEAR FROM (business_day + 1))::integer",
            output_data_type="integer", validated=True, is_generated=True,
        )
        ctx.db.add_all([shifted_date, shifted_year])
        await ctx.db.flush()
        for attribute in (shifted_date, shifted_year):
            ctx.db.add(UserDefinedAttributeColumnRef(attribute_id=attribute.id, column_id=physical_date.id))
        level.key_attribute_id = shifted_year.id
        level.key_attribute_source = "user_defined_attribute"
        hierarchy.date_config = {
            **hierarchy.date_config, "source_attribute_id": str(shifted_date.id),
            "source_attribute_source": "user_defined_attribute",
            "generated_level_keys": [hierarchies_api._calendar_level_key(level)],
        }
        year_id = shifted_year.id
        await ctx.db.commit()

        with pytest.raises(HTTPException, match="using its calculated date") as refused:
            await _update(ctx, year_caption_column="fy_new")
        assert refused.value.status_code == 409
        await ctx.db.rollback()
        cal = await ctx.db.get(CalendarTable, ctx.cal_id)
        level = await ctx.db.get(HierarchyLevel, ctx.generated_level)
        assert cal.year_caption_column == "fy_old"
        assert level.key_attribute_id == year_id
        assert (await ctx.db.scalars(select(Join).where(Join.model_id == ctx.model))).all() == []
