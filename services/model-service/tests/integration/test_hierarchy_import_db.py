"""Hierarchy import behaviour on a migrated tenant database."""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    CalendarTable, HierarchyDefinition, HierarchyLevel, HierarchyLevelAttribute, ModelColumn, ModelTable, Persona,
)
from shared.model_snapshot.rehydrator import RehydrationMode, SnapshotSchemaError, rehydrate_into_live
from shared.model_snapshot.serialiser import snapshot_model
from shared.schemas.pydantic_models import HierarchyCreate, HierarchyUpdate, ModelImportRequest
from shared.security.persona_resolver import NO_ACCESS_ID, persona_allowed_ids
from shared.semantic.variant_date import hierarchy_built_on
from src.api import export, hierarchies

from .test_bug8388_export_import_revert_db import _admin
from .test_phase1_declarations_db import _migrated_db, _seed_declarations  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.fixture
async def calendar_model(_migrated_db, monkeypatch):
    factory, _schema = _migrated_db
    admin = _admin(factory.kw["info"]["tenant_id"])

    async def tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    monkeypatch.setattr(export, "get_tenant_db", tenant_db)
    monkeypatch.setattr(hierarchies, "get_tenant_db", tenant_db)
    monkeypatch.setattr(hierarchies, "acquire_model_definition_lock", acquire_model_definition_lock)
    monkeypatch.setattr(export, "emit_webhook", AsyncMock())

    async with factory() as db:
        ids = await _seed_declarations(db)
        await acquire_model_definition_lock(db, ids.model_id)
        calendar = CalendarTable(
            data_source_id=ids.source_id, table_name="reporting_dates",
            dialect="postgresql", calendar_type="standard", date_column="reporting_date",
        )
        db.add(calendar)
        await db.flush()
        table = ModelTable(
            model_id=ids.model_id, source_id=ids.source_id, table_type="calendar",
            physical_name=calendar.table_name, alias=calendar.table_name,
            display_name="Reporting dates", calendar_table_id=calendar.id,
        )
        db.add(table)
        await db.flush()
        period, year, quarter, month, label, next_label = [
            ModelColumn(
                id=UUID("abcdef12-3456-4789-abcd-ef1234567890") if kind == "date" else uuid4(),
                model_table_id=table.id, column_name=name, data_type=kind,
            )
            for name, kind in (
                ("reporting_date", "date"), ("year_key", "integer"),
                ("quarter_key", "integer"), ("month_key", "integer"),
                ("old_label", "text"), ("new_label", "text"),
            )
        ]
        db.add_all([period, year, quarter, month, label, next_label])
        await db.flush()
        hierarchy = HierarchyDefinition(
            model_id=ids.model_id, name="Reporting date", type="date_embedded",
            dimension_kind="time", calendar_type="standard",
            date_config={
                "calendar_table_id": str(calendar.id), "source_attribute_id": str(period.id),
                "source_attribute_source": "physical_column",
            },
        )
        db.add(hierarchy)
        await db.flush()
        levels = [
            HierarchyLevel(
                hierarchy_id=hierarchy.id, name=unit.title(), ordinal=ordinal, time_unit=unit,
                key_attribute_id=attribute.id, key_attribute_source="physical_column",
            )
            for ordinal, (unit, attribute) in enumerate((("year", year), ("quarter", quarter), ("month", month)))
        ]
        db.add_all(levels)
        await db.flush()
        hierarchies._record_calendar_generation(hierarchy, levels[:2], [])
        await hierarchies._declare_year_level_caption(
            db, level=levels[0], label_column_id=label.id, history_capture=None,
        )
        persona = Persona(
            model_id=ids.model_id, name="Reporting reader", slug="reporting_reader", audience_roles=["viewer"],
            included_hierarchy_ids=[str(hierarchy.id)],
        )
        db.add(persona)
        await db.commit()

    return SimpleNamespace(
        factory=factory, admin=admin, ids=ids, calendar=calendar, hierarchy=hierarchy,
        levels=levels, persona_id=persona.id, next_label_id=next_label.id,
    )


async def _exported(context):
    result = await export.export_model(context.ids.project_id, context.ids.model_id, context.admin)
    return result.hierarchies


async def _import(context, definitions, *, replace=True):
    return await export.import_model_hierarchies(
        context.ids.project_id, context.ids.model_id,
        ModelImportRequest(hierarchies=definitions, replace_hierarchies=replace),
        context.admin,
    )


async def test_hierarchy_import_refuses_invalid_names_and_segments_before_replacement(calendar_model):
    """Portable hierarchy authoring applies Bug-14709 and Bug-14710 before replacing rows."""
    ctx = calendar_model
    original, = await _exported(ctx)
    bad_level = original.levels[0].model_copy(update={"name": " \t"})
    for invalid in (
        original.model_copy(update={"name": ""}),
        original.model_copy(update={"levels": [bad_level, *original.levels[1:]]}),
    ):
        with pytest.raises(ValidationError, match="hierarchies"):
            await _import(ctx, [invalid])
    with pytest.raises(HTTPException) as refusal:
        await _import(ctx, [original.model_copy(update={
            "type": "segment", "segment_config": {"mode": "regex"},
        })])
    assert refusal.value.status_code == 422
    assert refusal.value.detail["code"] == "S1"
    assert await _exported(ctx) == [original]


async def test_import_validates_the_period_date_before_writing(calendar_model):
    """Bug-16450 and Bug-16794: refuse invalid dates on import and restore."""
    ctx = calendar_model
    original, = await _exported(ctx)
    async with ctx.factory() as db:
        snapshot = await snapshot_model(ctx.ids.model_id, db)
    invalid_dates = [
        ({"source_attribute_id": str(uuid4())}, 404),
        ({"source_attribute_id": str(ctx.ids.second_column_id)}, 404),
        ({"source_attribute_id": str(ctx.levels[0].key_attribute_id)}, 422),
        *[({"source_attribute_source": kind}, 422) for kind in (" physical_column ", "", None)],
    ]
    for invalid, status in invalid_dates:
        config = {**original.date_config, **invalid}
        bad = original.model_copy(update={"date_config": config})
        with pytest.raises(HTTPException) as error:
            await _import(ctx, [bad])
        assert error.value.status_code == status
        with pytest.raises(HTTPException) as error:
            await _import(ctx, [bad.model_copy(update={"name": "New calendar"})], replace=False)
        assert error.value.status_code == status
        async with ctx.factory() as db:
            invalid_snapshot = {**snapshot, "hierarchies": [{**snapshot["hierarchies"][0], "date_config": config}]}
            with pytest.raises(SnapshotSchemaError, match="period date"):
                await rehydrate_into_live(ctx.ids.model_id, invalid_snapshot, db, mode=RehydrationMode.RESTORE)
            assert persona_allowed_ids(await db.get(Persona, ctx.persona_id), "hierarchy") == [str(original.id)]
        assert await _exported(ctx) == [original]


async def test_snapshot_restore_checks_hierarchy_names_and_segments_before_replacement(calendar_model):
    """Bug-18006, Bug-14710 and Bug-14709: refusal leaves the definition and grants intact."""
    ctx = calendar_model
    original, = await _exported(ctx)
    async with ctx.factory() as db:
        snapshot = await snapshot_model(ctx.ids.model_id, db)

    # Slice order defines level order independently of each slice's start.
    segments = [
        {"name": " First ", "start": 3, "length": 2},
        {"name": "Second", "start": 1, "length": 2},
        {"name": "Third", "start": 5, "length": 2},
    ]
    config = {"mode": " POSITIONAL ", "segments": segments}
    valid = deepcopy(snapshot)
    hierarchy, = valid["hierarchies"]
    hierarchy.update(
        name=" Account ", type="segment", dimension_kind="entity",
        date_config=None, calendar_type=None, segment_config=config,
    )
    for level, segment in zip(hierarchy["levels"], segments, strict=True):
        level.update(name=segment["name"], time_unit=None)

    invalid_definitions = [
        ({"name": ""}, "name", "at least 1 character"),
        ({"levels": [{**hierarchy["levels"][0], "name": " \t"}, *hierarchy["levels"][1:]]},
         "levels[0].name", "non-whitespace character"),
        ({"segment_config": {"mode": "regex"}}, "segment_config.mode", "delimiter, positional"),
        ({"segment_config": {"mode": "delimiter", "delimiter": "--"}},
         "segment_config.delimiter", "single character"),
        ({"segment_config": {**config, "segments": [segments[0], {**segments[1], "start": 2}, segments[2]]}},
         "segment_config.segments", "must not overlap"),
        ({"segment_config": {**config, "segments": segments[:1]}},
         "segment_config.segments", "at least two segments"),
        ({"segment_config": []}, "segment_config", "must be an object"),
    ]
    for changes, field, rule in invalid_definitions:
        invalid = deepcopy(valid)
        invalid["hierarchies"][0].update(changes)
        async with ctx.factory() as db:
            await acquire_model_definition_lock(db, ctx.ids.model_id)
            with pytest.raises(SnapshotSchemaError) as refusal:
                await rehydrate_into_live(ctx.ids.model_id, invalid, db, mode=RehydrationMode.RESTORE)
            message = str(refusal.value)
            assert f"hierarchies[0].{field}:" in message
            assert rule in message
            # A caller that catches the refusal may still commit its transaction.
            await db.commit()
            persona = await db.get(Persona, ctx.persona_id)
            assert persona_allowed_ids(persona, "hierarchy") == [str(original.id)]
        assert await _exported(ctx) == [original]

    async with ctx.factory() as db:
        await acquire_model_definition_lock(db, ctx.ids.model_id)
        await rehydrate_into_live(ctx.ids.model_id, valid, db, mode=RehydrationMode.RESTORE)
        await db.commit()
        persona = await db.get(Persona, ctx.persona_id)
        assert persona_allowed_ids(persona, "hierarchy") == [str(original.id)]
    restored, = await _exported(ctx)
    assert restored.id == original.id
    assert restored.name == " Account "
    assert restored.segment_config == config
    assert [(level.id, level.name) for level in restored.levels] == [
        (level.id, segment["name"]) for level, segment in zip(original.levels, segments, strict=True)
    ]


@pytest.mark.parametrize("entry", ["append", "replace", "create", "update"])
async def test_hierarchy_writes_refuse_noncanonical_period_date_ids(calendar_model, entry):
    ctx = calendar_model
    original, = await _exported(ctx)
    source_id = original.date_config["source_attribute_id"]
    for malformed in (source_id.upper(), "{" + source_id + "}"):
        config = {**original.date_config, "source_attribute_id": malformed}
        with pytest.raises(HTTPException) as error:
            if entry == "create":
                await hierarchies.create_hierarchy(
                    ctx.ids.project_id, ctx.ids.model_id,
                    HierarchyCreate(name="Another calendar", type="date_embedded", date_config=config),
                    current_user=ctx.admin,
                )
            elif entry == "update":
                await hierarchies.update_hierarchy(
                    ctx.ids.project_id, ctx.ids.model_id, original.id,
                    HierarchyUpdate(date_config=config), current_user=ctx.admin,
                )
            else:
                name = original.name if entry == "replace" else "Another calendar"
                invalid = original.model_copy(update={"name": name, "date_config": config})
                await _import(ctx, [invalid], replace=entry == "replace")
        assert error.value.status_code == 422
        assert error.value.detail["field"] == "date_config"
        assert "source_attribute_id" in error.value.detail["message"]
        assert await _exported(ctx) == [original]
        async with ctx.factory() as db:
            assert persona_allowed_ids(await db.get(Persona, ctx.persona_id), "hierarchy") == [str(original.id)]


async def test_snapshot_restore_refuses_noncanonical_period_date_ids_before_writing(calendar_model):
    ctx = calendar_model
    original, = await _exported(ctx)
    source_id = original.date_config["source_attribute_id"]
    async with ctx.factory() as db:
        snapshot = await snapshot_model(ctx.ids.model_id, db)
    hierarchy, = snapshot["hierarchies"]
    for malformed in (source_id.upper(), "{" + source_id + "}"):
        config = {**hierarchy["date_config"], "source_attribute_id": malformed}
        invalid = {**snapshot, "hierarchies": [{**hierarchy, "date_config": config}]}
        async with ctx.factory() as db:
            await acquire_model_definition_lock(db, ctx.ids.model_id)
            with pytest.raises(SnapshotSchemaError, match=r"hierarchies\[0\]\.date_config.*source_attribute_id"):
                await rehydrate_into_live(ctx.ids.model_id, invalid, db, mode=RehydrationMode.RESTORE)
            stored = await db.get(HierarchyDefinition, original.id)
            assert stored.date_config == original.date_config
            assert persona_allowed_ids(await db.get(Persona, ctx.persona_id), "hierarchy") == [str(original.id)]
        assert await _exported(ctx) == [original]


async def test_legacy_period_date_without_source_kind_imports_as_physical(calendar_model):
    ctx = calendar_model
    original, = await _exported(ctx)
    legacy_config = dict(original.date_config)
    del legacy_config["source_attribute_source"]
    legacy = original.model_copy(update={"date_config": legacy_config})
    await _import(ctx, [legacy])
    imported, = await _exported(ctx)
    assert imported.id == original.id
    assert imported.date_config["source_attribute_id"] == original.date_config["source_attribute_id"]
    assert "source_attribute_source" not in imported.date_config
    measure_date = ("column", UUID(original.date_config["source_attribute_id"]))
    assert hierarchy_built_on(imported, measure_date)
    async with ctx.factory() as db:
        await acquire_model_definition_lock(db, ctx.ids.model_id)
        snapshot = await snapshot_model(ctx.ids.model_id, db)
        await rehydrate_into_live(ctx.ids.model_id, snapshot, db, mode=RehydrationMode.RESTORE)
        restored = await db.get(HierarchyDefinition, imported.id)
        assert restored.date_config == imported.date_config
        assert hierarchy_built_on(restored, measure_date)
        assert persona_allowed_ids(await db.get(Persona, ctx.persona_id), "hierarchy") == [str(imported.id)]


async def test_equivalent_reimport_keeps_grants_and_replacement_revokes_them(calendar_model):
    """Bug-16476: a changed hierarchy must not inherit an existing scoped grant."""
    ctx = calendar_model
    original, = await _exported(ctx)
    await _import(ctx, [original])
    retained, = await _exported(ctx)
    assert retained.id == original.id
    async with ctx.factory() as db:
        assert persona_allowed_ids(await db.get(Persona, ctx.persona_id), "hierarchy") == [str(retained.id)]

    year, quarter, month = retained.levels
    changed = retained.model_copy(update={
        "is_default_time": True,
        "levels": [
            year.model_copy(update={"name": quarter.name}),
            quarter.model_copy(update={"name": year.name}),
            month,
        ],
    })
    second_default = changed.model_copy(update={"name": "Other calendar"})
    with pytest.raises(HTTPException, match="constraint conflict"):
        await _import(ctx, [changed, second_default])
    assert await _exported(ctx) == [retained]
    async with ctx.factory() as db:
        assert persona_allowed_ids(await db.get(Persona, ctx.persona_id), "hierarchy") == [str(retained.id)]

    await _import(ctx, [changed])
    replacement, = await _exported(ctx)
    assert replacement.id != retained.id
    assert [level.name for level in replacement.levels] == [quarter.name, year.name, month.name]
    async with ctx.factory() as db:
        persona = await db.get(Persona, ctx.persona_id)
        assert persona.included_hierarchy_ids == []
        assert persona_allowed_ids(persona, "hierarchy") == [NO_ACCESS_ID]


async def test_imported_calendar_can_prune_only_its_generated_levels(calendar_model):
    """Bug-16449: ownership follows newly allocated level IDs during import."""
    ctx = calendar_model
    original, = await _exported(ctx)
    copy = original.model_copy(update={"name": "Imported date"})
    await _import(ctx, [copy], replace=False)
    imported, unchanged = await _exported(ctx)
    assert unchanged.id == original.id
    assert imported.levels[0].id != original.levels[0].id
    async with ctx.factory() as db:
        await acquire_model_definition_lock(db, ctx.ids.model_id)
        assert await hierarchies.retarget_calendar_year_captions(
            db, model_id=ctx.ids.model_id, calendar_table_id=ctx.calendar.id,
            old_caption_column="old_label", new_caption_column="new_label",
        ) == 2
        attribute = await db.get(HierarchyLevelAttribute, imported.levels[0].attributes[0].id)
        assert attribute.attribute_id == ctx.next_label_id
        assert await hierarchies.retarget_calendar_year_captions(
            db, model_id=ctx.ids.model_id, calendar_table_id=ctx.calendar.id,
            old_caption_column="new_label", new_caption_column=None,
        ) == 2
        removed = await hierarchies.prune_generated_calendar_levels(
            db, model_id=ctx.ids.model_id, calendar_table_id=ctx.calendar.id,
            retained_column_names={"reporting_date", "quarter_key"},
        )
        await db.commit()
    assert removed == ["Imported date.Year", "Reporting date.Year"]
    for hierarchy in await _exported(ctx):
        assert [level.name for level in hierarchy.levels] == ["Quarter", "Month"]
