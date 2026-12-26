"""Generated hierarchy levels preserve their meaning through model storage."""
from __future__ import annotations

from datetime import date
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text

from shared.db.models import (
    CalendarTable, Dimension, FactGroup, FactGroupTableBinding, HierarchyDefinition,
    HierarchyLevel, Join, ModelColumn, ModelTable, UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
)
from shared.db.model_lock import acquire_model_definition_lock
from shared.model_snapshot.rehydrator import RehydrationMode, SnapshotSchemaError, rehydrate_into_live
from shared.model_snapshot.serialiser import snapshot_model
from shared.semantic.calendar_build import emit_calendar_build
from src.api import hierarchies, tables, versions
from src.api.hierarchy_health import _check_hierarchy_health
from tests.integration.test_table_classification_db import _seed, _patch_sessions
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")]


@pytest.mark.asyncio
async def test_generated_segment_reports_unpublished_fields_then_accepts_their_publication(client, monkeypatch, tenant_schema_pool):
    """A generated hierarchy also stays protected from invalid segment edits (Bug-14709)."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, source, table, columns, *_ = await _seed(db)
        _patch_sessions(monkeypatch, factory)
        monkeypatch.setattr(hierarchies, "get_tenant_db", tables.get_tenant_db)
        monkeypatch.setattr(hierarchies, "acquire_model_definition_lock", acquire_model_definition_lock)
        base = f"/api/v1/projects/{project}/models/{model}"
        result = await client.post(base + "/hierarchies/generate-segment", json={
            "name": "Segment levels", "source_attribute_id": str(columns[0]),
            "source_attribute_source": "physical_column", "mode": "delimiter",
            "delimiter": "-", "levels": [{"name": "Group"}, {"name": "Detail"}],
        })
        assert result.status_code == 201, result.text
        body = result.json()
        catalogue_path = f"{base}/hierarchies"
        hierarchy_path = f"{catalogue_path}/{body['hierarchy']['id']}"
        for config, code in (
            ({"mode": "regex"}, "S1"),
            ({"mode": "delimiter", "delimiter": "--"}, "S3"),
            ({"mode": "positional", "segments": [
                {"name": "Detail", "start": 2, "length": 2},
                {"name": "Group", "start": 1, "length": 2},
            ]}, "S2"),
            ({"mode": "positional", "segments": [{"name": "Only", "start": 0, "length": 1}]}, "S2"),
        ):
            creation = await client.post(catalogue_path, json={
                "name": "Invalid segments", "type": "segment", "segment_config": config,
            })
            edit = await client.put(hierarchy_path, json={"segment_config": config})
            for refusal in (creation, edit):
                assert refusal.status_code == 422, refusal.text
                assert refusal.json()["detail"]["code"] == code

        # Adjacent segments are valid and retain their display order.
        segments = [{"name": "Detail", "start": 3, "length": 2}, {"name": "Group", "start": 1, "length": 2}]
        authored = await client.post(catalogue_path, json={"name": "Authored segments", "type": "segment"})
        assert authored.status_code == 201, authored.text
        authored_path = f"{catalogue_path}/{authored.json()['id']}"
        changed = await client.put(authored_path, json={
            "segment_config": {"mode": "positional", "segments": segments},
        })
        assert changed.status_code == 200, changed.text
        assert changed.json()["segment_config"] == {"mode": "positional", "segments": segments}
        generated = body["generated_attributes"]
        assert len(generated) == 2
        level_ids = {level["key_attribute"]["id"] for level in body["hierarchy"]["levels"]}
        assert level_ids == {row["id"] for row in generated}
        async with factory() as check:
            configurations = dict((await check.execute(select(
                HierarchyDefinition.name, HierarchyDefinition.segment_config,
            ).where(HierarchyDefinition.model_id == model))).all())
            assert configurations == {
                "Segment levels": body["hierarchy"]["segment_config"],
                "Authored segments": changed.json()["segment_config"],
            }
            for row in generated:
                attribute = await check.get(UserDefinedAttribute, UUID(row["id"]))
                assert attribute.table_id == table and attribute.model_id == model
            assert (await check.execute(select(Dimension).where(Dimension.model_id == model))).scalars().all() == []
        preview = await client.get(base + f"/hierarchies/{body['hierarchy']['id']}/preview", headers={"Authorization": "Bearer test-token"})
        assert preview.status_code == 200, preview.text
        assert preview.json()["members"] == []
        assert any(warning["type"] == "level_not_published_as_dimension" for warning in preview.json()["warnings"])
        for row in generated:
            published = await client.post(base + "/dimensions", json={
                "name": row["name"], "user_defined_attribute_id": row["id"],
            })
            assert published.status_code == 201, published.text
            assert published.json()["user_defined_attribute_id"] == row["id"]
        async with factory() as check:
            dimensions = (await check.execute(select(Dimension).where(Dimension.model_id == model))).scalars().all()
            assert {str(row.user_defined_attribute_id) for row in dimensions} == level_ids


async def test_iso_hierarchy_groups_year_end_dates_under_their_iso_week(
    client, monkeypatch, tenant_schema_pool,
):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, schema):
        async with factory() as db:
            project, model, source, fact_table_id, columns, *_ = await _seed(db)
            await acquire_model_definition_lock(db, model)
            fact_group = FactGroup(model_id=model, name="Shipping", slug="shipping")
            db.add(fact_group)
            await db.flush()
            db.add(FactGroupTableBinding(fact_group_id=fact_group.id, model_table_id=fact_table_id))
            await db.commit()
        _patch_sessions(monkeypatch, factory)
        url = f"/api/v1/projects/{project}/models/{model}/hierarchies/generate-date"
        body = {
            "name": "Shipping weeks", "source_attribute_id": str(columns[2]),
            "source_attribute_source": "physical_column", "calendar_type": "iso",
        }
        for template in ("y_m_d", "y_q_m_d", "y_h_q_m_d", "y_m_w_d"):
            refused = await client.post(url, json={**body, "template": template})
            assert refused.status_code == 422, refused.text
            assert refused.json()["detail"]["code"] == "C1"
        for calendar in (None, "standard", "fiscal", "thai_buddhist"):
            for template in ("y_w_d", "y_m_w_d"):
                refused = await client.post(url, json={
                    **body, "template": template, "calendar_type": calendar,
                    "fiscal_year_start_month": 4 if calendar == "fiscal" else None,
                })
                assert refused.status_code == 422, refused.text
                assert refused.json()["detail"]["code"] == "C1"

        result = await client.post(url, json={**body, "template": "y_w_d"})
        assert result.status_code == 201, result.text
        hierarchy_id = result.json()["hierarchy"]["id"]
        levels = result.json()["hierarchy"]["levels"]
        assert [level["time_unit"] for level in levels] == ["year", "week", "day"]
        # The ISO week keeps its ISO year directly above it through later edits.
        levels_url = url.replace("/generate-date", f"/{hierarchy_id}/levels")
        for method, edit_url, edit in (
            ("DELETE", f"{levels_url}/{levels[0]['id']}", None),
            ("POST", levels_url, {
                "name": "Month", "ordinal": 1, "time_unit": "month",
                "key_attribute_source": "physical_column", "key_attribute_id": str(columns[1]),
            }),
            ("POST", levels_url, {
                "name": "Another week", "ordinal": 2, "time_unit": "week",
                "key_attribute_source": "physical_column", "key_attribute_id": str(columns[1]),
            }),
        ):
            refused = await client.request(method, edit_url, json=edit)
            assert refused.status_code == 422, refused.text
            assert refused.json()["detail"]["code"] == "C1"
        async with factory() as db:
            stored = await hierarchies._levels_for_hierarchy(db, UUID(hierarchy_id))
            assert [str(level.id) for level in stored] == [level["id"] for level in levels]
            for level in levels:
                assert await db.get(UserDefinedAttribute, UUID(level["key_attribute"]["id"])) is not None
        async with factory() as db:
            expressions = [
                hierarchies._transpile_uda_expression(
                    (await db.get(UserDefinedAttribute, UUID(level["key_attribute"]["id"]))).expression,
                    "postgresql",
                )
                for level in levels
            ]
            table = f"{schema}.iso_calendar"
            build = emit_calendar_build(
                "postgresql", table, date(2025, 12, 28), date(2026, 1, 4), calendar_type="iso_week",
            )
            conn = await db.connection()
            raw = await conn.get_raw_connection()
            await raw.driver_connection.execute(build.create + build.fill)
            rows = (await db.execute(text(
                f"SELECT iso_year, iso_week, iso_day_of_week, {', '.join(expressions)} "
                f"FROM (SELECT date_key AS business_date, * FROM {table}) dates ORDER BY business_date"
            ))).all()
            assert [row[:3] for row in rows] == [
                (2025, 52, 7), *((2026, 1, weekday) for weekday in range(1, 8)),
            ]
            assert [row[3:] for row in rows] == [row[:3] for row in rows]

            await acquire_model_definition_lock(db, model)
            calendar_table = ModelTable(
                model_id=model, source_id=source, physical_name=table, alias="iso_spine",
                display_name="ISO spine", table_type="calendar",
            )
            db.add(calendar_table)
            await db.flush()
            keys = {
                name: ModelColumn(model_table_id=calendar_table.id, column_name=name,
                                  data_type="date" if name == "date_key" else "integer")
                for name in build.columns
            }
            db.add_all(keys.values())
            await db.flush()
            hierarchy = await hierarchies._create_date_hierarchy_for_alias(
                db, model_id=model, table_id=calendar_table.id, date_key_col_id=keys["date_key"].id,
                date_key_col_name="date_key", grain="y_w_d", name="Physical ISO weeks",
                calendar_type="iso_week", column_id_map={name: column.id for name, column in keys.items()},
            )
            physical_levels = (await db.scalars(
                select(HierarchyLevel).where(HierarchyLevel.hierarchy_id == hierarchy.id)
                .order_by(HierarchyLevel.ordinal)
            )).all()
            assert [(level.time_unit, level.key_attribute_id) for level in physical_levels] == [
                ("year", keys["iso_year"].id), ("week", keys["iso_week"].id),
                ("day", keys["iso_day_of_week"].id),
            ]

            # A week left without its year is reported on the existing hierarchy.
            await db.delete(await db.get(HierarchyLevel, UUID(levels[0]["id"])))
            await db.flush()
            issues = await _check_hierarchy_health(
                db, await db.get(HierarchyDefinition, UUID(hierarchy_id)), project_id=project,
            )
            assert any(
                issue["issue_type"] == "time_level_order" and "ISO Week" in issue["detail"]["reason"]
                for issue in issues
            )

        async with factory() as db:
            valid_snapshot = await snapshot_model(model, db)
            versions._validate_snapshot_for_deploy(valid_snapshot, uuid4(), 1)
            saved_hierarchy, = valid_snapshot["hierarchies"]
            invalid_snapshot = {
                **valid_snapshot,
                "hierarchies": [{
                    **saved_hierarchy,
                    "levels": [
                        {**level, "ordinal": ordinal}
                        for ordinal, level in enumerate(saved_hierarchy["levels"][1:])
                    ],
                }],
            }
            with pytest.raises(HTTPException, match="week with no year") as refused:
                versions._validate_snapshot_for_deploy(invalid_snapshot, uuid4(), 2)
            assert refused.value.status_code == 409
            await acquire_model_definition_lock(db, model)
            for mode in (RehydrationMode.IMPORT, RehydrationMode.RESTORE):
                with pytest.raises(SnapshotSchemaError, match="week with no year"):
                    await rehydrate_into_live(model, invalid_snapshot, db, mode=mode)
            stored = await hierarchies._levels_for_hierarchy(db, UUID(hierarchy_id))
            assert [str(level.id) for level in stored] == [level["id"] for level in levels]


@pytest.mark.parametrize("calendar_type", ["standard", "retail_445", None])
async def test_batch_calendar_uses_the_selected_calculated_date(
    client, monkeypatch, tenant_schema_pool, calendar_type,
):
    """Bug-16343 and Bug-16793: only date anchors generate calendar periods."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as db:
            project, model, source, fact, columns, *_ = await _seed(db)
            calculated_date = UserDefinedAttribute(
                model_id=model, table_id=fact, name="reporting_date",
                expression="business_date + 1", output_data_type="date", validated=True,
            )
            db.add(calculated_date)
            clock_column = ModelColumn(model_table_id=fact, column_name="check_in_time", data_type="TIME(6)")
            clock_attribute = UserDefinedAttribute(
                model_id=model, table_id=fact, name="reporting_time",
                expression="CAST(business_date AS TIME)", output_data_type="TIME(6)", validated=True,
            )
            db.add_all([clock_column, clock_attribute])
            calendar = None
            if calendar_type:
                calendar = CalendarTable(
                    data_source_id=source, table_name="date_spine", dialect="postgresql",
                    calendar_type=calendar_type, date_column="date_key",
                    year_column="retail_year", week_column="retail_week",
                )
                db.add(calendar)
            await db.flush()
            spine = ModelTable(
                model_id=model, source_id=source, table_type="calendar",
                physical_name="date_spine", alias="date_spine", display_name="Date spine",
                calendar_table_id=calendar.id if calendar else None,
            )
            db.add(spine)
            await db.flush()
            db.add(UserDefinedAttributeColumnRef(attribute_id=calculated_date.id, column_id=columns[2]))
            db.add_all([
                ModelColumn(model_table_id=spine.id, column_name=name, data_type=kind)
                for name, kind in (("date_key", "date"), ("retail_year", "integer"), ("retail_week", "integer"))
            ])
            await db.commit()

        _patch_sessions(monkeypatch, factory)
        path = f"/api/v1/projects/{project}/models/{model}"
        date_ids = {str(calculated_date.id), str(columns[2])}
        if calendar_type == "standard":
            discovery = await client.get(f"{path}/columns/unassigned-dates")
            assert discovery.status_code == 200, discovery.text
            assert {item["column_id"] for item in discovery.json()} == date_ids
        response = await client.post(
            f"{path}/hierarchies/batch-date",
            json={
                "calendar_table_id": str(spine.id),
                "column_ids": [str(attr.id) for attr in (calculated_date, clock_column, clock_attribute)],
                # A registered calendar brings its own levels; a bare spine needs a grain.
                **({} if calendar_type else {"grain": "y_m_d"}),
            },
        )
        async with factory() as db:
            assert (await db.scalars(select(Join).where(Join.model_id == model))).all() == []
            definitions = (await db.scalars(
                select(HierarchyDefinition).where(HierarchyDefinition.model_id == model),
            )).all()
            if calendar_type != "standard":
                assert response.status_code == 422, response.text
                assert "physical date column" in response.json()["detail"]["message"]
                assert definitions == []
                return
            assert response.status_code == 201, response.text
            hierarchy, = definitions
            levels = (await db.scalars(
                select(HierarchyLevel).where(
                    HierarchyLevel.hierarchy_id == hierarchy.id,
                    HierarchyLevel.time_unit.in_(["year", "month"]),
                ).order_by(HierarchyLevel.ordinal),
            )).all()
            expressions = [
                (await db.get(UserDefinedAttribute, level.key_attribute_id)).expression
                for level in levels
            ]
            result = (await db.execute(text(
                f"SELECT {', '.join(expressions)} FROM (VALUES (DATE '2025-12-31')) sales(business_date)"
            ))).one()
            assert tuple(result) == (2026, 1)
            assert hierarchy.date_config["source_attribute_id"] == str(calculated_date.id)
            assert hierarchy.date_config["source_attribute_source"] == "user_defined_attribute"
            for level in levels:
                assert (await db.scalars(select(UserDefinedAttributeColumnRef.column_id).where(
                    UserDefinedAttributeColumnRef.attribute_id == level.key_attribute_id,
                ))).all() == [columns[2]]


async def test_date_hierarchy_reuses_only_validated_integer_keys(client, monkeypatch, tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, _, table, columns, *_ = await _seed(db)
        _patch_sessions(monkeypatch, factory)
        url = f"/api/v1/projects/{project}/models/{model}/hierarchies/generate-date"
        body = {
            "name": "Business date", "source_attribute_id": str(columns[2]),
            "source_attribute_source": "physical_column", "template": "y_m_d",
        }
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model)
            candidate = UserDefinedAttribute(
                model_id=model, table_id=table, name="business_date_year",
                expression='CAST(EXTRACT(YEAR FROM ("business_date")) AS INTEGER)',
                output_data_type="varchar", validated=True,
                column_refs=[UserDefinedAttributeColumnRef(column_id=columns[2])],
            )
            db.add(candidate)
            await db.flush()
            candidate_id = candidate.id

        for declared_type, validated in (("varchar", True), ("integer", False)):
            async with factory.begin() as db:
                await acquire_model_definition_lock(db, model)
                candidate = await db.get(UserDefinedAttribute, candidate_id)
                candidate.output_data_type = declared_type
                candidate.validated = validated
            refused = await client.post(url, json=body)
            assert refused.status_code == 409, refused.text
            assert "business_date_year" in refused.json()["detail"]["message"]
            async with factory() as db:
                assert await db.scalar(select(HierarchyDefinition).where(
                    HierarchyDefinition.model_id == model,
                )) is None
                assert not (await db.get(UserDefinedAttribute, candidate_id)).is_generated

        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model)
            candidate = await db.get(UserDefinedAttribute, candidate_id)
            candidate.validated = True
            legacy_month = UserDefinedAttribute(
                model_id=model, table_id=table, name="business_date_month",
                expression='EXTRACT(MONTH FROM ("business_date"))',
                output_data_type="integer", validated=True, is_generated=True,
                column_refs=[UserDefinedAttributeColumnRef(column_id=columns[2])],
            )
            db.add(legacy_month)
            await db.flush()
            month_id = legacy_month.id

        created = await client.post(url, json=body)
        assert created.status_code == 201, created.text
        levels = {level["time_unit"]: level["key_attribute"]["id"] for level in created.json()["hierarchy"]["levels"]}
        assert levels["year"] == str(candidate_id)
        assert levels["month"] == str(month_id)

        # Bug-14176: a reused calculated field stays the modeller's own; deleting
        # the hierarchy removes only what generation owns.
        deleted = await client.delete(
            f"/api/v1/projects/{project}/models/{model}/hierarchies/{created.json()['hierarchy']['id']}"
        )
        assert deleted.status_code == 204, deleted.text
        async with factory() as db:
            assert not (await db.get(UserDefinedAttribute, candidate_id)).is_generated
            assert await db.get(UserDefinedAttribute, month_id) is None


async def test_time_level_writes_refuse_inversions_and_health_flags_existing_ones(
    client, monkeypatch, tenant_schema_pool,
):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, _, _, columns, *_ = await _seed(db)
        _patch_sessions(monkeypatch, factory)
        base = f"/api/v1/projects/{project}/models/{model}/hierarchies"
        result = await client.post(f"{base}/generate-date", json={
            "name": "Business date", "source_attribute_id": str(columns[2]),
            "source_attribute_source": "physical_column", "template": "y_m_d",
        })
        assert result.status_code == 201, result.text
        hierarchy = result.json()["hierarchy"]
        year, month, day = [level["id"] for level in hierarchy["levels"]]
        levels_url = f"{base}/{hierarchy['id']}/levels"
        requests = (
            ("POST", levels_url, {
                "name": "Hour", "ordinal": 0, "time_unit": "hour",
                "key_attribute_source": "physical_column", "key_attribute_id": str(columns[1]),
            }),
            ("PUT", f"{levels_url}/{day}", {"time_unit": "year"}),
            ("PUT", f"{levels_url}/reorder", {"level_ids_in_order": [day, month, year]}),
        )
        for method, url, body in requests:
            refused = await client.request(method, url, json=body)
            assert refused.status_code == 422, refused.text
            assert refused.json()["detail"]["code"] == "H5"
        # Bug-13699: a calendar year has no week level; only a calendar that
        # numbers its weeks (ISO week, retail) carries one.
        week = await client.post(levels_url, json={
            "name": "Week", "ordinal": 2, "time_unit": "week",
            "key_attribute_source": "physical_column", "key_attribute_id": str(columns[1]),
        })
        assert week.status_code == 422, week.text
        assert week.json()["detail"]["code"] == "C1"

        async with factory() as db:
            stored = await db.get(HierarchyDefinition, UUID(hierarchy["id"]))
            levels = await hierarchies._levels_for_hierarchy(db, stored.id)
            assert [(str(level.id), level.time_unit) for level in levels] == [
                (year, "year"), (month, "month"), (day, "day"),
            ]
            levels[0].time_unit = "day"
            await db.commit()
            issues = await _check_hierarchy_health(db, stored)
            issue = next(issue for issue in issues if issue["issue_type"] == "time_level_order")
            assert issue["detail"]["reason_params"] == {"level": "Month", "beforeLevel": "Year"}


async def test_same_named_dates_on_two_tables_each_publish_their_own_levels(
    client, monkeypatch, tenant_schema_pool,
):
    """Bug-13706: a generated level key is published by its identity, never by its name."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, source, sales, columns, *_ = await _seed(db)
            returns = ModelTable(
                model_id=model, source_id=source, physical_name="returns_source",
                alias="returns_source", display_name="Returns", table_type="fact",
            )
            db.add(returns)
            await db.flush()
            returns_date = ModelColumn(model_table_id=returns.id, column_name="business_date", data_type="date")
            db.add(returns_date)
            await db.commit()
            returns_id, returns_date_id = returns.id, returns_date.id
        _patch_sessions(monkeypatch, factory)
        url = f"/api/v1/projects/{project}/models/{model}/hierarchies/generate-date"
        keys = {}
        for name, table_id, column_id in (
            ("Sales date", sales, columns[2]), ("Returns date", returns_id, returns_date_id),
        ):
            result = await client.post(url, json={
                "name": name, "source_attribute_id": str(column_id),
                "source_attribute_source": "physical_column", "template": "y_m_d",
            })
            assert result.status_code == 201, result.text
            keys[table_id] = [level["key_attribute"]["id"] for level in result.json()["hierarchy"]["levels"]]

        async with factory() as db:
            for table_id in (sales, returns_id):
                for key in keys[table_id]:
                    assert (await db.get(UserDefinedAttribute, UUID(key))).table_id == table_id
            published = {
                str(dimension.user_defined_attribute_id): dimension.name
                for dimension in (await db.scalars(select(Dimension).where(Dimension.model_id == model))).all()
            }
        assert [published.get(key) for key in keys[sales]] == [
            "business_date_year", "business_date_month", "business_date_day",
        ]
        assert [published.get(key) for key in keys[returns_id]] == [
            "returns_source_business_date_year", "returns_source_business_date_month",
            "returns_source_business_date_day",
        ]


async def test_calendar_change_rewrites_generated_keys_unless_they_cannot_follow(
    client, monkeypatch, tenant_schema_pool,
):
    """Bug-14536: a calendar change recomputes the generated level keys from the
    date, and is refused when a key cannot follow it. A generated key that a
    calculated field uses stays when its level is deleted."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, source, table, columns, *_ = await _seed(db)
            shipment = ModelColumn(model_table_id=table, column_name="shipment_date", data_type="date")
            calendar = CalendarTable(
                data_source_id=source, table_name="date_spine", dialect="postgresql",
                calendar_type="standard", date_column="date_key",
            )
            db.add_all([shipment, calendar])
            await db.flush()
            spine = ModelTable(
                model_id=model, source_id=source, table_type="calendar",
                physical_name="date_spine", alias="date_spine", display_name="Date spine",
                calendar_table_id=calendar.id,
            )
            db.add(spine)
            await db.commit()
            shipment_id, spine_id = shipment.id, spine.id
        _patch_sessions(monkeypatch, factory)
        base = f"/api/v1/projects/{project}/models/{model}/hierarchies"
        body = {
            "source_attribute_id": str(columns[2]), "source_attribute_source": "physical_column",
            "template": "y_q_m_d",
        }
        created = await client.post(f"{base}/generate-date", json={**body, "name": "Business date"})
        assert created.status_code == 201, created.text
        hierarchy = created.json()["hierarchy"]
        duplicate = await client.post(f"{base}/generate-date", json={**body, "name": "Business date"})
        assert duplicate.status_code == 409, duplicate.text
        assert duplicate.json()["detail"]["code"] == "H1"
        sibling = await client.post(f"{base}/generate-date", json={**body, "name": "Business date copy"})
        assert sibling.status_code == 201, sibling.text
        url = f"{base}/{hierarchy['id']}"
        fiscal = {"calendar_type": "fiscal", "fiscal_year_start_month": 4}

        async def level_keys():
            async with factory() as db:
                expressions = [
                    (await db.get(UserDefinedAttribute, UUID(level["key_attribute"]["id"]))).expression
                    for level in hierarchy["levels"]
                ]
                rows = (await db.execute(text(
                    f"SELECT {', '.join(expressions)} FROM (VALUES (DATE '2025-03-31'), "
                    "(DATE '2025-04-01')) sales(business_date) ORDER BY business_date"
                ))).all()
            return [tuple(row) for row in rows]

        gregorian = [(2025, 1, 3, 31), (2025, 2, 4, 1)]
        assert await level_keys() == gregorian
        # The sibling hierarchy reuses the same generated keys.
        shared = await client.put(url, json=fiscal)
        assert shared.status_code == 422, shared.text
        assert shared.json()["detail"]["code"] == "C1"
        assert await level_keys() == gregorian

        deleted = await client.delete(f"{base}/{sibling.json()['hierarchy']['id']}")
        assert deleted.status_code == 204, deleted.text
        # A calculated field built on a generated key would change meaning too.
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model)
            dependent = UserDefinedAttribute(
                model_id=model, table_id=table, name="year_quarter",
                expression="business_date_year * 10 + business_date_quarter",
                output_data_type="integer", validated=True,
            )
            db.add(dependent)
            await db.flush()
            dependent_id = dependent.id
        built_on = await client.put(url, json=fiscal)
        assert built_on.status_code == 422, built_on.text
        assert built_on.json()["detail"]["code"] == "C1"
        assert await level_keys() == gregorian
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model)
            await db.delete(await db.get(UserDefinedAttribute, dependent_id))

        # The period date remains bound to the generated keys, including
        # when the caller requests the date change in a separate edit.
        moved_config = {**hierarchy["date_config"], "source_attribute_id": str(shipment_id)}
        for calendar_changes in ({}, fiscal):
            moved = await client.put(url, json={**calendar_changes, "date_config": moved_config})
            assert moved.status_code == 422, moved.text
            assert moved.json()["detail"]["code"] == "C1"
        attached = await client.put(url, json={**fiscal, "date_config": {
            **hierarchy["date_config"], "calendar_table_id": str(calendar.id),
        }})
        assert attached.status_code == 422, attached.text
        assert attached.json()["detail"]["code"] == "C1"
        assert await level_keys() == gregorian
        async with factory() as db:
            stored = await db.get(HierarchyDefinition, UUID(hierarchy["id"]))
            assert stored.calendar_type in (None, "standard")
            assert stored.date_config["source_attribute_id"] == str(columns[2])
            key_ids = [UUID(level["key_attribute"]["id"]) for level in hierarchy["levels"]]
            references = (await db.execute(select(
                UserDefinedAttributeColumnRef.attribute_id, UserDefinedAttributeColumnRef.column_id,
            ).where(UserDefinedAttributeColumnRef.attribute_id.in_(key_ids)))).all()
            assert set(references) == {(key_id, columns[2]) for key_id in key_ids}

        # A hierarchy generated from a registered calendar keeps that calendar.
        batch = await client.post(f"{base}/batch-date", json={
            "calendar_table_id": str(spine_id), "column_ids": [str(shipment_id)],
        })
        assert batch.status_code == 201, batch.text
        async with factory() as db:
            registered = await db.scalar(select(HierarchyDefinition).where(
                HierarchyDefinition.model_id == model, HierarchyDefinition.name == "shipment_date Calendar",
            ))
            registered_keys = {
                level.key_attribute_id: (await db.get(UserDefinedAttribute, level.key_attribute_id)).expression
                for level in await hierarchies._levels_for_hierarchy(db, registered.id)
            }
        follow = await client.put(f"{base}/{registered.id}", json=fiscal)
        assert follow.status_code == 422, follow.text
        assert follow.json()["detail"]["code"] == "C1"
        detached_config = {
            key: value for key, value in registered.date_config.items() if key != "calendar_table_id"
        }
        for calendar_changes in ({}, fiscal):
            detached = await client.put(f"{base}/{registered.id}", json={
                **calendar_changes, "date_config": detached_config,
            })
            assert detached.status_code == 422, detached.text
            assert detached.json()["detail"]["code"] == "C1"
        async with factory() as db:
            stored = await db.get(HierarchyDefinition, registered.id)
            assert (stored.calendar_type, stored.date_config) == (registered.calendar_type, registered.date_config)
            for key_id, expression in registered_keys.items():
                assert (await db.get(UserDefinedAttribute, key_id)).expression == expression

        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model)
            stored = await db.get(HierarchyDefinition, registered.id)
            missing_config = {**stored.date_config, "calendar_table_id": str(uuid4())}
            stored.date_config = missing_config
        unavailable = await client.put(f"{base}/{registered.id}", json=fiscal)
        assert unavailable.status_code == 422, unavailable.text
        assert unavailable.json()["detail"]["code"] == "C1"
        async with factory() as db:
            stored = await db.get(HierarchyDefinition, registered.id)
            assert (stored.calendar_type, stored.date_config) == (registered.calendar_type, missing_config)
            for key_id, expression in registered_keys.items():
                assert (await db.get(UserDefinedAttribute, key_id)).expression == expression

        changed = await client.put(url, json=fiscal)
        assert changed.status_code == 200, changed.text
        april_start = [(2024, 4, 12, 31), (2025, 1, 1, 1)]
        assert await level_keys() == april_start

        for calendar in ("hijri", "retail_445", "iso_week"):
            refused = await client.put(url, json={"calendar_type": calendar, "fiscal_year_start_month": None})
            assert refused.status_code == 422, refused.text
            assert refused.json()["detail"]["code"] == "C1"
        assert await level_keys() == april_start
        async with factory() as db:
            stored = await db.get(HierarchyDefinition, UUID(hierarchy["id"]))
            assert (stored.calendar_type, stored.fiscal_year_start_month) == ("fiscal", 4)

        # Deleting a level keeps its generated key while a calculated field uses it.
        quarter = hierarchy["levels"][1]
        quarter_key = UUID(quarter["key_attribute"]["id"])
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model)
            db.add(UserDefinedAttribute(
                model_id=model, table_id=table, name="quarter_twice",
                expression="business_date_quarter * 2", output_data_type="integer", validated=True,
            ))
        deleted = await client.delete(f"{url}/levels/{quarter['id']}")
        assert deleted.status_code == 204, deleted.text
        async with factory() as db:
            assert await db.get(UserDefinedAttribute, quarter_key) is not None
            assert await db.scalar(select(Dimension.id).where(
                Dimension.user_defined_attribute_id == quarter_key,
            )) is not None


async def test_batch_calendar_refuses_name_clashes_and_forgets_deleted_levels(
    client, monkeypatch, tenant_schema_pool,
):
    """Bug-14702, Bug-14703 and Bug-14705: batch generation refuses a clash with
    an existing attribute, column or hierarchy before writing, generates the
    registered calendar's levels of the requested grain, and a deleted level
    leaves no generated key behind."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, source, fact, columns, *_ = await _seed(db)
            calendar = CalendarTable(
                data_source_id=source, table_name="date_spine", dialect="postgresql",
                calendar_type="standard", date_column="date_key",
            )
            db.add(calendar)
            await db.flush()
            spine = ModelTable(
                model_id=model, source_id=source, table_type="calendar",
                physical_name="date_spine", alias="date_spine", display_name="Date spine",
                calendar_table_id=calendar.id,
            )
            other_calendar = CalendarTable(
                data_source_id=source, table_name="other_spine", dialect="postgresql",
                calendar_type="standard", date_column="date_key",
            )
            db.add_all([spine, other_calendar])
            await db.flush()
            other_spine = ModelTable(
                model_id=model, source_id=source, table_type="calendar",
                physical_name="other_spine", alias="other_spine", display_name="Other date spine",
                calendar_table_id=other_calendar.id,
            )
            db.add(other_spine)
            await db.commit()
            spine_id, other_spine_id = spine.id, other_spine.id
        _patch_sessions(monkeypatch, factory)
        path = f"/api/v1/projects/{project}/models/{model}/hierarchies"
        request = {"calendar_table_id": str(spine_id), "column_ids": [str(columns[2])], "grain": "y_m_d"}

        for clash in (
            UserDefinedAttribute(
                model_id=model, table_id=fact, name="business_date_calendar_year",
                expression="amount * 3", output_data_type="numeric", validated=True,
            ),
            ModelColumn(model_table_id=fact, column_name="business_date_calendar_month", data_type="integer"),
            HierarchyDefinition(model_id=model, name="business_date Calendar", type="explicit"),
        ):
            kind = type(clash)
            async with factory.begin() as db:
                await acquire_model_definition_lock(db, model)
                db.add(clash)
                await db.flush()
                clash_id = clash.id
            refused = await client.post(f"{path}/batch-date", json=request)
            assert refused.status_code == 409, refused.text
            assert refused.json()["detail"]["code"] == "H1"
            async with factory.begin() as db:
                assert (await db.scalars(select(HierarchyDefinition.id).where(
                    HierarchyDefinition.model_id == model,
                ))).all() == ([clash_id] if kind is HierarchyDefinition else [])
                assert (await db.scalars(select(UserDefinedAttribute.id).where(
                    UserDefinedAttribute.model_id == model, UserDefinedAttribute.is_generated.is_(True),
                ))).all() == []
                await acquire_model_definition_lock(db, model)
                await db.delete(await db.get(kind, clash_id))

        # The standard calendar has no week level for an ISO week grain.
        week = await client.post(f"{path}/batch-date", json={**request, "grain": "y_w_d"})
        assert week.status_code == 422, week.text
        assert week.json()["detail"]["code"] == "C1"

        created = await client.post(f"{path}/batch-date", json=request)
        assert created.status_code == 201, created.text
        repeated = await client.post(f"{path}/batch-date", json=request)
        assert repeated.status_code == 201, repeated.text
        assert repeated.json()["created_hierarchies"] == 0
        refused = await client.post(f"{path}/batch-date", json={
            **request, "calendar_table_id": str(other_spine_id),
        })
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["code"] == "H1"
        assert "different registered calendar" in refused.json()["detail"]["message"]
        async with factory() as db:
            hierarchy, = (await db.scalars(select(HierarchyDefinition).where(
                HierarchyDefinition.model_id == model,
            ))).all()
            levels = (await db.scalars(select(HierarchyLevel).where(
                HierarchyLevel.hierarchy_id == hierarchy.id,
            ).order_by(HierarchyLevel.ordinal))).all()
            keys = [await db.get(UserDefinedAttribute, level.key_attribute_id) for level in levels]
        assert [(level.ordinal, level.time_unit) for level in levels] == [(0, "year"), (1, "month"), (2, "day")]
        assert [key.name for key in keys] == [
            "business_date_calendar_year", "business_date_calendar_month", "business_date_calendar_day",
        ]
        assert hierarchy.date_config["template"] == "y_m_d"
        assert [key["id"] for key in hierarchy.date_config["generated_level_keys"]] == [
            str(level.id) for level in levels
        ]

        month = levels[1]
        deleted = await client.delete(f"{path}/{hierarchy.id}/levels/{month.id}")
        assert deleted.status_code == 204, deleted.text
        async with factory() as db:
            stored = await db.get(HierarchyDefinition, hierarchy.id)
            assert [key["id"] for key in stored.date_config["generated_level_keys"]] == [
                str(level.id) for level in levels if level.id != month.id
            ]
            assert await db.get(UserDefinedAttribute, month.key_attribute_id) is None
