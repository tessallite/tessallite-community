"""Bug-8388: export(v2) -> import_project -> revert_to_version on real PostgreSQL.

The per-version snapshot restore path (Bug-7623) was guarded only by
mock-session unit tests. The defects it had (source primary keys, the
scheduler-LLM FK and the slug not made portable) lived in exactly the
same-tenant-duplicate revert path those tests do not exercise. This test drives
the whole chain against a real, fully migrated tenant schema:

1. a project whose model has two saved versions (v1 without, v2 with an extra
   measure) is exported as a project bundle (schema_version 2+, each version
   carrying its own snapshot);
2. the bundle is imported as a SECOND project in the SAME tenant (so every
   source primary key still exists and would collide if not re-keyed);
3. the imported model is reverted, through the production route, to its
   restored version 1.

Asserted: (a) no IntegrityError / error of any kind; (b) the live model has
exactly version 1's measures afterwards; (c) the imported model's data source
points at the imported project's own connection, never the source project's;
(d) the model slug is unchanged by the revert.

Run:
    cd tessallite/services/model-service
    TESSALLITE_TESTING=1 \
    TESSALLITE_VERSIONING_DB_URL=postgresql+asyncpg://user:pw@127.0.0.1:5432/db \
      pytest tests/integration/test_bug8388_export_import_revert_db.py -v
"""
from __future__ import annotations

import copy
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from shared.db.model_write_lock_guard import model_write_lock_exempt
from shared.db.models import (
    DataSource,
    Dimension,
    Measure,
    Model,
    ModelParameter,
    ModelVersion,
    Persona,
    ProjectConnection,
)
from shared.model_snapshot.project_rehydrator import import_project
from shared.model_snapshot.project_serialiser import export_project
from shared.model_snapshot.serialiser import snapshot_model
from shared.semantic.parameter_values import coerce_parameter_value
from src.api.versions import RevertBody, revert_to_version
from src.auth.middleware import CurrentUser

from tests.integration.test_phase1_declarations_db import (  # noqa: F401
    _migrated_db,
    _seed_declarations,
)

pytestmark = [pytest.mark.integration]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["import", "restore"])
async def test_snapshot_row_policy_is_checked_before_replacing_governance(_migrated_db, mode):
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import ModelColumn, RowSecurityRule
    from shared.model_snapshot.rehydrator import RehydrationMode, SnapshotSchemaError, rehydrate_into_live

    factory, _ = _migrated_db
    async with factory() as db:
        fixture = await _seed_declarations(db)
        await acquire_model_definition_lock(db, fixture.model_id)
        column = await db.get(ModelColumn, fixture.column_id)
        column.data_type = "smallint"
        rule_id = uuid.uuid4()
        valid = "in('Customer', '-32768', '32767')"
        db.add(RowSecurityRule(
            id=rule_id, model_id=fixture.model_id, name="Allowed customers",
            dimension_path="Customer", rule_type="role_predicate",
            predicate_expression=valid, applies_to_roles=["reader"], is_enabled=True,
        ))
        await db.commit()

        selected = await snapshot_model(fixture.model_id, db)
        for expression, reason in (
            ("in('Customer', '32768')", "must be a whole number"),
            ("dimension_in('Customer', ['1', '2'])", "uncompilable predicate"),
            ("", "predicate_expression is required"),
            (None, "predicate_expression is required"),
        ):
            invalid = copy.deepcopy(selected)
            invalid["row_security_rules"][0]["predicate_expression"] = expression
            await acquire_model_definition_lock(db, fixture.model_id)
            with pytest.raises(SnapshotSchemaError, match=reason):
                await rehydrate_into_live(fixture.model_id, invalid, db, mode=RehydrationMode(mode))
            # A caller that catches the refusal can still commit without losing the active rule.
            await db.commit()
            rule = await db.get(RowSecurityRule, rule_id, populate_existing=True)
            assert rule.predicate_expression == valid

        await acquire_model_definition_lock(db, fixture.model_id)
        await rehydrate_into_live(fixture.model_id, selected, db, mode=RehydrationMode(mode))
        await db.commit()
        assert (await db.get(RowSecurityRule, rule_id)).predicate_expression == valid


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["revert", "discard"])
async def test_definition_restore_checks_preserved_row_policy_against_saved_column(_migrated_db, monkeypatch, action):
    """Bug-16996. Revert and discard preserve compatible live policies atomically."""
    from fastapi import HTTPException

    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import ModelColumn, RowSecurityRule
    from src.api import versions

    factory, _ = _migrated_db
    admin = _admin(factory.kw["info"]["tenant_id"])
    version_id, rule_id = uuid.uuid4(), uuid.uuid4()
    async with factory() as db:
        fixture = await _seed_declarations(db)
        await acquire_model_definition_lock(db, fixture.model_id)
        column = await db.get(ModelColumn, fixture.column_id)
        column.data_type = "smallint"
        await db.flush()
        selected = await snapshot_model(fixture.model_id, db)
        db.add(ModelVersion(
            id=version_id, model_id=fixture.model_id, version_number=1,
            snapshot_json=selected, created_by=admin.email,
        ))
        column.data_type = "integer"
        out_of_range = "in('Customer', '32768')"
        db.add(RowSecurityRule(
            id=rule_id, model_id=fixture.model_id, name="Live customers",
            dimension_path="Customer", rule_type="role_predicate",
            predicate_expression=out_of_range, applies_to_roles=["reader"], is_enabled=True,
        ))
        await db.commit()
        before = await snapshot_model(fixture.model_id, db)
        before.pop("exported_at")

    async def tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    async def restore():
        if action == "discard":
            result = await versions.discard_draft(
                fixture.project_id, fixture.model_id, versions.DiscardDraftBody(), current_user=admin,
            )
            return result.status
        result = await revert_to_version(
            fixture.project_id, fixture.model_id, version_id, RevertBody(confirm=str(version_id)),
            current_user=admin, system_db=None,
        )
        return result["status"]

    monkeypatch.setattr(versions, "get_tenant_db", tenant_db)
    for external_call in ("_evict_query_router_cache", "emit_webhook", "_refresh_agent_context"):
        monkeypatch.setattr(versions, external_call, AsyncMock())

    with pytest.raises(HTTPException) as refused:
        await restore()
    assert refused.value.status_code == 400
    assert str(rule_id) in refused.value.detail and "must be a whole number" in refused.value.detail
    async with factory() as db:
        after = await snapshot_model(fixture.model_id, db)
        after.pop("exported_at")
        assert after == before
        version_ids = await db.scalars(select(ModelVersion.id).where(ModelVersion.model_id == fixture.model_id))
        assert list(version_ids) == [version_id]
        await acquire_model_definition_lock(db, fixture.model_id)
        rule = await db.get(RowSecurityRule, rule_id)
        rule.predicate_expression = "in('Customer', '32767')"
        await db.commit()
        current_rules = (await snapshot_model(fixture.model_id, db))["row_security_rules"]

    assert await restore() == "ok"
    async with factory() as db:
        assert (await db.get(ModelColumn, fixture.column_id)).data_type == "smallint"
        assert (await snapshot_model(fixture.model_id, db))["row_security_rules"] == current_rules


@pytest.mark.asyncio
@pytest.mark.parametrize("rule_first", [True, False], ids=["rule-first", "publication-first"])
async def test_publication_and_rule_authoring_keep_serving_policies_compatible(_migrated_db, monkeypatch, rule_first):
    """Bug-17011, Bug-18015. A refused policy or publication preserves the serving pair."""
    from fastapi import HTTPException

    from shared.config.settings import get_settings
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import ModelColumn, RowSecurityRule
    from shared.schemas.pydantic_models import RowSecurityRuleCreate, RowSecurityRuleUpdate
    from src.api import row_security, versions

    factory, _ = _migrated_db
    admin = _admin(factory.kw["info"]["tenant_id"])
    monkeypatch.setattr(get_settings(), "MODEL_WRITE_LOCK_GUARD_MODE", "strict")
    monkeypatch.setattr(row_security, "acquire_model_definition_lock", acquire_model_definition_lock)
    integer_version, smallint_version = uuid.uuid4(), uuid.uuid4()
    async with factory() as db:
        fixture = await _seed_declarations(db, with_shared_calculation=False)
        await acquire_model_definition_lock(db, fixture.model_id)
        column = await db.get(ModelColumn, fixture.column_id)
        for number, version_id, column_type in (
            (1, integer_version, "integer"), (2, smallint_version, "smallint"),
        ):
            column.data_type = column_type
            await db.flush()
            db.add(ModelVersion(
                id=version_id, model_id=fixture.model_id, version_number=number,
                snapshot_json=await snapshot_model(fixture.model_id, db), created_by=admin.email,
            ))
        column.data_type = "integer"
        await db.commit()

    async def tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    for api in (row_security, versions):
        monkeypatch.setattr(api, "get_tenant_db", tenant_db)
    monkeypatch.setattr(versions, "_evict_query_router_cache", AsyncMock())
    monkeypatch.setattr(row_security, "emit_webhook", AsyncMock())
    monkeypatch.setattr(versions, "finish_model_publication", AsyncMock())

    async def publish(version_id):
        return await versions.deploy_model(
            fixture.project_id, fixture.model_id, versions.DeployBody(version_id=version_id),
            current_user=admin, system_db=None,
        )

    async def create(name, expression, *, enabled=True):
        return await row_security.create_rule(
            fixture.project_id, fixture.model_id, RowSecurityRuleCreate(
                name=name, rule_type="role_predicate", dimension_path="Customer",
                predicate_expression=expression, applies_to_roles=["reader"], is_enabled=enabled,
            ),
            current_user=admin,
        )

    async def update(rule_id, **changes):
        return await row_security.update_rule(
            fixture.project_id, fixture.model_id, rule_id, RowSecurityRuleUpdate(**changes),
            current_user=admin,
        )

    async def serving_state():
        async with factory() as db:
            model = await db.get(Model, fixture.model_id)
            rules = await db.scalars(select(RowSecurityRule).where(
                RowSecurityRule.model_id == fixture.model_id,
            ))
            return model.deployed_version_id, model.deploy_epoch, {
                rule.id: (rule.predicate_expression, rule.is_enabled) for rule in rules
            }

    maximum = "in('Customer', '32767')"
    overflow = "in('Customer', '32768')"
    await publish(integer_version)
    active = await create("Active customers", overflow if rule_first else maximum)
    disabled = await create("Disabled customers", overflow, enabled=False)
    if rule_first:
        before = await serving_state()
        assert before[0] == integer_version
        assert before[2] == {active.id: (overflow, True), disabled.id: (overflow, False)}

        for selection in (smallint_version, None):
            with pytest.raises(HTTPException) as refused:
                await publish(selection)
            assert refused.value.status_code == 409
            assert str(active.id) in refused.value.detail
            assert "must be a whole number" in refused.value.detail
            assert await serving_state() == before

        await update(active.id, predicate_expression=maximum)
        await publish(smallint_version)
    else:
        async def publish_after_authoring_reads_model(db, model_id):
            await publish(smallint_version)
            await acquire_model_definition_lock(db, model_id)

        with monkeypatch.context() as race:
            race.setattr(row_security, "acquire_model_definition_lock", publish_after_authoring_reads_model)
            with pytest.raises(HTTPException) as refused:
                await create("New customers", overflow)
            assert refused.value.status_code == 422
            assert "must be a whole number" in refused.value.detail

    before = await serving_state()
    assert before[0] == smallint_version
    assert before[2] == {active.id: (maximum, True), disabled.id: (overflow, False)}
    if rule_first:
        return

    await update(disabled.id, dimension_path="Customer", predicate_expression=overflow, is_enabled=False)
    assert await serving_state() == before

    for rule_id, changes in (
        (active.id, {"predicate_expression": overflow}),
        (disabled.id, {"is_enabled": True}),
    ):
        with pytest.raises(HTTPException) as refused:
            await update(rule_id, **changes)
        assert refused.value.status_code == 422
        assert "must be a whole number" in refused.value.detail
        assert await serving_state() == before

    new = await create("New customers", maximum)
    await update(disabled.id, predicate_expression=maximum, is_enabled=True)
    assert await serving_state() == (
        smallint_version, before[1], {rule_id: (maximum, True) for rule_id in (active.id, disabled.id, new.id)},
    )


@pytest.mark.asyncio
async def test_revert_refuses_to_drop_a_preserved_column_tag_before_any_write(_migrated_db):
    """Bug-12136: a failed definition restore cannot silently lose live CLS."""
    from sqlalchemy import null
    from shared.db.models import DataTag, ModelColumn, ModelTable, RowSecurityRule, data_tag_columns
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.model_snapshot.rehydrator import RehydrationMode, SnapshotSchemaError, rehydrate_into_live

    factory, _schema = _migrated_db
    async with factory() as db:
        fixture = await _seed_declarations(db)
        selected = await snapshot_model(fixture.model_id, db)
        column_id, tag_id = uuid.uuid4(), uuid.uuid4()
        mapping_table_id, rule_id = uuid.uuid4(), uuid.uuid4()
        customer = next(row for row in selected["dimensions"] if row["id"] == str(fixture.dimension_id))
        await acquire_model_definition_lock(db, fixture.model_id)
        db.add(ModelColumn(id=column_id, model_table_id=fixture.table_id,
                           column_name="governed_extra", data_type="integer"))
        db.add(DataTag(id=tag_id, model_id=fixture.model_id, tag_name="Sensitive"))
        db.add(ModelTable(id=mapping_table_id, model_id=fixture.model_id,
                          source_id=fixture.source_id, table_type="dim_detail",
                          physical_name="access_map", alias="access_map", display_name="Access map"))
        await db.flush()
        db.add_all([
            ModelColumn(model_table_id=mapping_table_id, column_name="user_email", data_type="text"),
            ModelColumn(model_table_id=mapping_table_id, column_name="allowed_id", data_type="integer"),
        ])
        db.add(RowSecurityRule(id=rule_id, model_id=fixture.model_id,
                               name="Live mapped access", dimension_path=customer["name"],
                               rule_type="user_mapping", mapping_table_id=mapping_table_id,
                               mapping_user_column="user_email", mapping_value_column="allowed_id",
                               applies_to_roles=null(), is_enabled=True))
        await db.execute(data_tag_columns.insert().values(tag_id=tag_id, model_column_id=column_id))
        await db.commit()
        before = await snapshot_model(fixture.model_id, db)
        await acquire_model_definition_lock(db, fixture.model_id)
        with pytest.raises(SnapshotSchemaError, match="data_tag_columns"):
            await rehydrate_into_live(fixture.model_id, selected, db,
                                     mode=RehydrationMode.RESTORE, restore_governance=False)
        # Even a caller committing after the denial cannot persist partial work.
        await db.commit()
        after = await snapshot_model(fixture.model_id, db)
        before.pop("exported_at")
        after.pop("exported_at")
        assert after == before
        assert (await db.get(RowSecurityRule, rule_id)).mapping_table_id == mapping_table_id
        assert (await db.execute(select(data_tag_columns.c.model_column_id).where(
            data_tag_columns.c.tag_id == tag_id,
        ))).scalar_one() == column_id
        # A compatible definition still restores and retains the same security.
        await acquire_model_definition_lock(db, fixture.model_id)
        await rehydrate_into_live(fixture.model_id, before, db,
                                  mode=RehydrationMode.RESTORE, restore_governance=False)
        await db.commit()
        restored_rule = (await db.execute(select(RowSecurityRule).where(
            RowSecurityRule.id == rule_id,
        ))).scalar_one()
        assert restored_rule.mapping_table_id == mapping_table_id
        assert restored_rule.is_enabled is True
        assert restored_rule.applies_to_roles is None
        assert (await snapshot_model(fixture.model_id, db))["row_security_rules"] == before["row_security_rules"]
        assert (await db.execute(select(data_tag_columns.c.model_column_id).where(
            data_tag_columns.c.tag_id == tag_id,
        ))).scalar_one() == column_id


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["physical_column", "user_defined_attribute"])
@pytest.mark.parametrize("defect,reason", [
    ("multiple", "at most one"),
    ("reversed", "at most one"),
    ("other_table", "table of the level's key"),
    ("unpublished", "Publish it as a field first"),
    (None, None),
])
async def test_hierarchy_comparison_imports_validate_before_changing_state(_migrated_db, source, defect, reason):
    """Bug-11974/Bug-13105: hierarchy guards run under the fixture's real tenant authority."""
    from datetime import datetime, timezone
    from fastapi import HTTPException
    from sqlalchemy.exc import IntegrityError
    from shared.db.models import HierarchyDefinition, HierarchyLevel, HierarchyLevelAttribute, ModelColumn, ModelTable, UserDefinedAttribute
    from shared.model_snapshot.rehydrator import SnapshotSchemaError, rehydrate_into_live
    from shared.schemas.pydantic_models import ModelImportRequest
    from src.api import export, versions

    factory, _schema = _migrated_db
    admin = _admin(factory.kw["info"]["tenant_id"])
    async with factory() as db:
        ids = await _seed_declarations(db)
        async with model_write_lock_exempt(db, "test: comparison import fixture"):
            other_table = ModelTable(id=uuid.uuid4(), model_id=ids.model_id, source_id=ids.source_id,
                                    table_type="dim_detail", physical_name="other_calendar", alias="other_calendar",
                                    display_name="Other calendar")
            db.add(other_table)
            await db.flush()
            year, month = [ModelColumn(id=uuid.uuid4(), model_table_id=ids.table_id,
                                      column_name=name, data_type="integer") for name in ("year_key", "month_key")]
            db.add_all([year, month])
            comparisons = []
            for index in range(2):
                table = other_table.id if defect == "other_table" and index == 0 else ids.table_id
                if source == "physical_column":
                    attribute = ModelColumn(id=uuid.uuid4(), model_table_id=table, column_name=f"comparison_{index}",
                                            data_type="integer", is_hidden=True)
                else:
                    attribute = UserDefinedAttribute(id=uuid.uuid4(), model_id=ids.model_id, table_id=table,
                        name=f"comparison_{index}", expression="1", output_data_type="integer", validated=True)
                db.add(attribute)
                comparisons.append(attribute)
            await db.flush()
            for attribute in [year, month, *comparisons]:
                if defect == "unpublished" and attribute is comparisons[0]:
                    continue
                backing = "user_defined_attribute_id" if isinstance(attribute, UserDefinedAttribute) else "source_column_id"
                db.add(Dimension(model_id=ids.model_id, name=f"field_{attribute.id.hex}", **{backing: attribute.id}))
            hierarchy = HierarchyDefinition(id=uuid.uuid4(), model_id=ids.model_id, name="Calendar", type="explicit", dimension_kind="time")
            db.add(hierarchy)
            await db.flush()
            levels = [HierarchyLevel(id=uuid.uuid4(), hierarchy_id=hierarchy.id, name=name, ordinal=ordinal,
                                     key_attribute_id=key.id, key_attribute_source="physical_column", time_unit=unit)
                      for ordinal, (name, key, unit) in enumerate((("Year", year, "year"), ("Month", month, "month")))]
            db.add_all(levels)
            await db.commit()
        before = await snapshot_model(ids.model_id, db)
    bad = copy.deepcopy(before)
    level = bad["hierarchies"][0]["levels"][1]
    chosen = list(reversed(comparisons)) if defect == "reversed" else comparisons
    level["attributes"] = [
        {"id": str(uuid.uuid4()), "level_id": level["id"], "attribute_id": str(attribute.id),
         "attribute_source": source, "role": "comparison" if index == 0 or defect in ("multiple", "reversed") else "display"}
        for index, attribute in enumerate(chosen)
    ]
    bad["model"]["display_name"] = "Must not replace the original model"
    hierarchy_body = copy.deepcopy(bad["hierarchies"][0])
    now = datetime.now(timezone.utc)
    hierarchy_body.update(created_at=now, updated_at=now)
    for item in hierarchy_body["levels"]:
        item.update(created_at=now, updated_at=now)
    body = ModelImportRequest.model_validate({"replace_hierarchies": True, "hierarchies": [hierarchy_body]})

    async def tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    with patch.object(export, "get_tenant_db", tenant_db):
        if reason:
            with pytest.raises(HTTPException) as refused:
                await export.import_model_hierarchies(ids.project_id, ids.model_id, body, admin)
            assert refused.value.status_code == 422 and reason in str(refused.value.detail)
        else:
            imported = await export.import_model_hierarchies(ids.project_id, ids.model_id, body, admin)
            assert imported.imported_hierarchies == 1 and imported.imported_levels == 2

    if reason:
        async with factory() as db:
            with pytest.raises(SnapshotSchemaError, match=reason):
                await rehydrate_into_live(ids.model_id, bad, db)
            await db.rollback()
        async with factory() as db:
            version = ModelVersion(id=uuid.uuid4(), model_id=ids.model_id, version_number=100,
                                   snapshot_json=bad, created_by="test")
            db.add(version)
            await db.commit()
            version_id = version.id
        with patch.object(versions, "get_tenant_db", tenant_db):
            with pytest.raises(HTTPException) as refused:
                await versions.deploy_model(ids.project_id, ids.model_id,
                                            versions.DeployBody(version_id=version_id), admin, system_db=None)
            assert refused.value.status_code == 409 and reason in str(refused.value.detail)
        async with factory() as db:
            after = await snapshot_model(ids.model_id, db)
            before.pop("exported_at", None)
            after.pop("exported_at", None)
            assert after == before
            model = await db.get(Model, ids.model_id)
            assert model.deployed_version_id is None and model.deploy_epoch == 0
    else:
        # A hidden published comparison is valid; a display attribute on the
        # same level proves the index applies only to the comparison role.
        versions._validate_snapshot_for_deploy(bad, uuid.uuid4(), 1)
        async with factory() as db:
            comparison = (await db.execute(select(HierarchyLevelAttribute).where(
                HierarchyLevelAttribute.role == "comparison"))).scalar_one()
            assert comparison.attribute_id == comparisons[0].id
            with pytest.raises(IntegrityError, match="uq_hierarchy_level_comparison"):
                async with db.begin_nested():
                    db.add(HierarchyLevelAttribute(level_id=comparison.level_id, attribute_id=year.id,
                                                  attribute_source="physical_column", role="comparison"))
                    await db.flush()


def _admin(tenant_id: str) -> CurrentUser:
    return CurrentUser(
        user_id="b8388-admin",
        tenant_id=tenant_id,
        email="b8388-admin@example.test",
        role="tenant_admin",
        roles=["tenant_admin"],
        raw_token="b8388-token",
    )


@pytest.mark.asyncio
async def test_hierarchy_import_round_trips_fiscal_default_and_reports_measures(_migrated_db, monkeypatch):
    from fastapi import HTTPException

    from shared.db.models import HierarchyDefinition, HierarchyLevel, ModelColumn
    from shared.schemas.pydantic_models import ModelImportRequest
    from src.api import export

    factory, _schema = _migrated_db
    admin = _admin(factory.kw["info"]["tenant_id"])

    async def tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    monkeypatch.setattr(export, "get_tenant_db", tenant_db)
    monkeypatch.setattr(export, "emit_webhook", AsyncMock())

    async with factory() as db:
        ids = await _seed_declarations(db)
        async with model_write_lock_exempt(db, "test: seed fiscal hierarchy"):
            period_date = ModelColumn(
                model_table_id=ids.table_id, column_name="order_date", data_type="date",
            )
            year_key = ModelColumn(
                model_table_id=ids.table_id, column_name="fiscal_year_key", data_type="integer",
            )
            db.add_all([period_date, year_key])
            await db.flush()
            db.add(Dimension(model_id=ids.model_id, name="fiscal_year", source_column_id=year_key.id))
            hierarchy = HierarchyDefinition(
                model_id=ids.model_id, name="Fiscal", type="explicit", dimension_kind="time",
                calendar_type="fiscal", fiscal_year_start_month=2, is_default_time=True,
                date_config={
                    "source_attribute_id": str(period_date.id),
                    "source_attribute_source": "physical_column",
                },
            )
            db.add(hierarchy)
            await db.flush()
            db.add(HierarchyLevel(
                hierarchy_id=hierarchy.id, name="Fiscal Year", ordinal=0, time_unit="year",
                key_attribute_id=year_key.id, key_attribute_source="physical_column",
            ))
            base = await db.get(Measure, ids.measure_id)
            base.date_dimension_column_id = period_date.id
            db.add(Measure(
                model_id=ids.model_id, name="sales_ytd", hierarchy_id=hierarchy.id,
                variant_kind="ytd", variant_of_measure_id=base.id,
                date_dimension_column_id=period_date.id,
            ))
            db.add(HierarchyDefinition(
                model_id=ids.model_id, name="ISO Week", type="explicit", dimension_kind="time",
                calendar_type="iso_week",
            ))
            await db.commit()

    exported = await export.export_model(ids.project_id, ids.model_id, admin)
    payload = exported.model_dump(mode="json")
    payload["hierarchies"][0]["levels"][0]["name"] = "Reporting Year"
    payload["hierarchies"][1]["calendar_type"] = "iso"
    result = await export.import_model_hierarchies(
        ids.project_id, ids.model_id, ModelImportRequest.model_validate(payload), admin,
    )
    assert (result.imported_hierarchies, result.imported_levels) == (2, 1)
    assert exported.measures and len(result.warnings) == len(exported.measures)
    assert all(any(measure.name in warning for warning in result.warnings) for measure in exported.measures)

    round_trip = await export.export_model(ids.project_id, ids.model_id, admin)
    fiscal, iso = round_trip.hierarchies
    assert iso.calendar_type == "iso_week"
    assert (fiscal.calendar_type, fiscal.fiscal_year_start_month, fiscal.is_default_time) == ("fiscal", 2, True)
    assert fiscal.date_config == exported.hierarchies[0].date_config
    assert [level.name for level in fiscal.levels] == ["Reporting Year"]
    assert {measure.id for measure in round_trip.measures} == {measure.id for measure in exported.measures}
    original_variant, = [measure for measure in exported.measures if measure.name == "sales_ytd"]
    variant, = [measure for measure in round_trip.measures if measure.name == "sales_ytd"]
    assert variant.hierarchy_id == original_variant.hierarchy_id == fiscal.id
    assert fiscal.levels[0].id == exported.hierarchies[0].levels[0].id

    changed_calendar = copy.deepcopy(payload)
    changed_calendar["hierarchies"][0]["fiscal_year_start_month"] = 3
    omitted_hierarchy = {**payload, "hierarchies": payload["hierarchies"][1:]}
    for refused_payload in (omitted_hierarchy, changed_calendar):
        with pytest.raises(HTTPException, match="Fiscal.*bound to existing measures") as exc:
            await export.import_model_hierarchies(
                ids.project_id, ids.model_id, ModelImportRequest.model_validate(refused_payload), admin,
            )
        assert exc.value.status_code == 409
        after_refusal = await export.export_model(ids.project_id, ids.model_id, admin)
        assert after_refusal.hierarchies == round_trip.hierarchies
        assert after_refusal.measures == round_trip.measures

    measures_only = await export.import_model_hierarchies(
        ids.project_id, ids.model_id, ModelImportRequest.model_validate({"measures": payload["measures"]}), admin,
    )
    assert measures_only.imported_hierarchies == 0
    assert measures_only.warnings == result.warnings
    after_measures_only = await export.export_model(ids.project_id, ids.model_id, admin)
    assert after_measures_only.hierarchies == round_trip.hierarchies

    payload["hierarchies"][0]["levels"][0]["key_encoding"] = "year_integer"
    with pytest.raises(HTTPException, match="only on a standard") as exc:
        await export.import_model_hierarchies(
            ids.project_id, ids.model_id, ModelImportRequest.model_validate(payload), admin,
        )
    assert exc.value.status_code == 422
    after_refusal = await export.export_model(ids.project_id, ids.model_id, admin)
    assert after_refusal.hierarchies == round_trip.hierarchies


@pytest.mark.parametrize("defect,reason", [
    ("ordinal_gap", "contiguous integers"),
    ("time_order", "Time levels must go from coarser to finer"),
    ("disconnected", "No join path"),
])
async def test_invalid_hierarchy_structure_preserves_the_existing_hierarchy(_migrated_db, monkeypatch, defect, reason):
    from datetime import datetime, timezone

    from fastapi import HTTPException

    from shared.db.models import HierarchyDefinition, ModelColumn, ModelTable
    from shared.schemas.pydantic_models import ModelImportRequest
    from src.api import export

    factory, _ = _migrated_db
    admin = _admin(factory.kw["info"]["tenant_id"])

    async def tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    monkeypatch.setattr(export, "get_tenant_db", tenant_db)
    async with factory() as db:
        ids = await _seed_declarations(db)
        async with model_write_lock_exempt(db, "test: seed hierarchy structure"):
            other_table = ModelTable(
                model_id=ids.model_id, source_id=ids.source_id, table_type="dim_detail",
                physical_name="disconnected", alias="disconnected", display_name="Disconnected",
            )
            db.add(other_table)
            await db.flush()
            year = ModelColumn(model_table_id=ids.table_id, column_name="year_key", data_type="integer")
            month = ModelColumn(
                model_table_id=other_table.id if defect == "disconnected" else ids.table_id,
                column_name="month_key", data_type="integer",
            )
            db.add_all([year, month, HierarchyDefinition(model_id=ids.model_id, name="Original", type="explicit")])
            await db.commit()

    now = datetime.now(timezone.utc)
    hierarchy_id = uuid.uuid4()
    levels = [
        {
            "id": uuid.uuid4(), "hierarchy_id": hierarchy_id, "name": unit, "ordinal": ordinal,
            "time_unit": unit, "description": None, "key_attribute_id": key,
            "key_attribute_source": "physical_column", "created_at": now, "updated_at": now,
        }
        for ordinal, unit, key in (
            (0, "month" if defect == "time_order" else "year", year.id),
            (2 if defect == "ordinal_gap" else 1, "year" if defect == "time_order" else "month", month.id),
        )
    ]
    body = ModelImportRequest.model_validate({"replace_hierarchies": True, "hierarchies": [{
        "id": hierarchy_id, "model_id": ids.model_id, "name": "Calendar", "type": "explicit",
        "dimension_kind": "time", "description": None, "date_config": None, "segment_config": None,
        "created_at": now, "updated_at": now, "levels": levels,
    }]})

    with pytest.raises(HTTPException) as refused:
        await export.import_model_hierarchies(ids.project_id, ids.model_id, body, admin)
    assert refused.value.status_code == 422
    assert reason.lower() in str(refused.value.detail).lower()
    async with factory() as db:
        names = await db.scalars(select(HierarchyDefinition.name).where(HierarchyDefinition.model_id == ids.model_id))
        assert list(names) == ["Original"]


async def _live_measure_names(session, model_id) -> set[str]:
    rows = await session.execute(select(Measure.name).where(Measure.model_id == model_id))
    return {r[0] for r in rows}


@pytest.mark.asyncio
async def test_exported_history_imported_same_tenant_reverts_to_version_1(_migrated_db):
    """Bug-8388/Bug-13105: restore history under its actual tenant session authority."""
    factory, _schema = _migrated_db
    admin = _admin(factory.kw["info"]["tenant_id"])
    async with factory() as session:
        fixture = await _seed_declarations(session)
        await session.commit()

        members = [1e16, 10000000000000000, "001", 1.0, 1]
        expected = coerce_parameter_value("multi_value", members, "@codes")

        def check_members(filters):
            actual = filters["@codes"]
            assert list(map(type, actual)) == list(map(type, members))
            assert coerce_parameter_value("multi_value", actual, "@codes") == expected

        async with model_write_lock_exempt(session, "test: version history"):
            session.add(ModelParameter(model_id=fixture.model_id, name="@codes", param_type="multi_value"))
            (await session.get(Persona, fixture.persona_id)).default_filters = {"@codes": members}
            await session.commit()
            session.expire_all()

        # v1: the seeded shape.
        v1_snapshot = await snapshot_model(fixture.model_id, session)
        v1_measures = {m["name"] for m in v1_snapshot["measures"]}
        async with model_write_lock_exempt(session, "test: version history"):
            session.add(ModelVersion(
                id=uuid.uuid4(), model_id=fixture.model_id, version_number=1,
                snapshot_json=copy.deepcopy(v1_snapshot), created_by="b8388",
            ))
            # v2: one extra measure, saved as the newest version and live state.
            session.add(Measure(
                id=uuid.uuid4(), model_id=fixture.model_id, name="Extra",
                display_name="Extra", source_column_id=fixture.column_id,
            ))
            await session.flush()
            v2_snapshot = await snapshot_model(fixture.model_id, session)
            session.add(ModelVersion(
                id=uuid.uuid4(), model_id=fixture.model_id, version_number=2,
                snapshot_json=copy.deepcopy(v2_snapshot), created_by="b8388",
            ))
            await session.commit()
        assert "Extra" not in v1_measures
        assert "Extra" in {m["name"] for m in v2_snapshot["measures"]}

        bundle = await export_project(
            fixture.project_id, session, tenant_slug="b8388-source",
            sections={"connections", "conformed_dimensions", "cross_model_recipes"},
        )
        assert int(bundle["schema_version"]) >= 2
        sales = next(m for m in bundle["models"] if m["model"]["id"] == str(fixture.model_id))
        check_members(sales["personas"][0]["default_filters"])
        # The v2+ bundle carries each version's own snapshot.
        exported_versions = {v["version_number"]: v for v in sales["model_versions"]}
        check_members(exported_versions[1]["snapshot_json"]["personas"][0]["default_filters"])
        assert {m["name"] for m in exported_versions[1]["snapshot_json"]["measures"]} == v1_measures

        for model_snapshot in bundle["models"]:
            model_snapshot["model"]["slug"] = model_snapshot["model"]["slug"].replace("-", "_")
        bundle["project"]["slug"] = f"b8388_copy_{uuid.uuid4().hex[:10]}"
        imported = await import_project(bundle, session, mode="create", actor="b8388")
        await session.commit()

    target_project_id = uuid.UUID(imported["project_id"])
    assert target_project_id != fixture.project_id

    async with factory() as session:
        target_model = (await session.execute(select(Model).where(
            Model.project_id == target_project_id, Model.display_name == "Sales",
        ))).scalar_one()
        slug_before = target_model.slug
        restored_v1 = (await session.execute(select(ModelVersion).where(
            ModelVersion.model_id == target_model.id, ModelVersion.version_number == 1,
        ))).scalar_one()
        assert restored_v1.snapshot_unavailable is not True
        check_members(restored_v1.snapshot_json["personas"][0]["default_filters"])
        imported_persona = await session.scalar(select(Persona).where(
            Persona.model_id == target_model.id, Persona.slug == "analyst",
        ))
        check_members(imported_persona.default_filters)
        assert await _live_measure_names(session, target_model.id) == v1_measures | {"Extra"}
        target_model_id = target_model.id

    async def _tenant_db(_tenant):
        async with factory() as s:
            yield s

    import src.api.versions as versions

    async def _noop(*_a, **_k):
        return None

    # Side effects outside the database (query-router cache, webhooks, git,
    # predictive warm-up, audit fan-out) are isolated; the rehydrator, the
    # version append and every constraint run for real.
    with (
        patch("src.api.versions.get_tenant_db", _tenant_db),
        patch.object(versions, "audit", new=AsyncMock()),
        patch.object(versions, "_evict_query_router_cache", new=AsyncMock()),
        patch.object(versions, "emit_webhook", new=AsyncMock()),
        patch.object(versions, "trigger_predictive_cold_start", new=_noop),
        patch.object(versions.asyncio, "to_thread", new=AsyncMock()),
    ):
        result = await revert_to_version(
            target_project_id, target_model_id, restored_v1.id,
            RevertBody(confirm=str(restored_v1.id)),
            current_user=admin,
            system_db=None,
        )
    assert result["status"] == "ok"

    async with factory() as session:
        # (b) the reverted-to shape is version 1's.
        assert await _live_measure_names(session, target_model_id) == v1_measures
        # (c) the data source points at the imported project's own connection.
        sources = (await session.execute(
            select(DataSource).where(DataSource.model_id == target_model_id)
        )).scalars().all()
        assert sources
        target_conn_ids = set((await session.execute(
            select(ProjectConnection.id).where(
                ProjectConnection.project_id == target_project_id
            )
        )).scalars().all())
        for src in sources:
            assert src.project_connection_id in target_conn_ids
        # (d) the slug is unchanged by the revert.
        model = await session.get(Model, target_model_id)
        assert model.slug == slug_before
        # The source project's model is untouched (still has v2's Extra).
        assert "Extra" in await _live_measure_names(session, fixture.model_id)
        # Revert appended a new version instead of rewriting history.
        numbers = sorted((await session.execute(
            select(ModelVersion.version_number).where(
                ModelVersion.model_id == target_model_id
            )
        )).scalars().all())
        assert numbers == [1, 2, 3]


_RETIRED = ("display_column_id", "detail_of_relationship_id", "detail_of_dimension_id")
_SECTIONS = {"connections", "conformed_dimensions", "cross_model_recipes"}


def _rename(bundle: dict, tag: str) -> None:
    for model_snapshot in bundle["models"]:
        model_snapshot["model"]["slug"] = model_snapshot["model"]["slug"].replace("-", "_")
    bundle["project"]["slug"] = f"{tag}_{uuid.uuid4().hex[:10]}"


async def _dimension_names(session, project_id, display_name) -> set[str]:
    model = (await session.execute(select(Model).where(
        Model.project_id == project_id, Model.display_name == display_name,
    ))).scalar_one()
    return set((await session.execute(
        select(Dimension.name).where(Dimension.model_id == model.id)
    )).scalars().all())


async def test_export_with_removed_relationship_content_still_imports(_migrated_db):
    """An export written before attribute relationships and the flat display
    column were removed (migration 0254) still imports: the retired content is
    ignored with a warning, every dimension is kept, a re-export carries none of
    it, and that re-export imports again."""
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        await session.commit()

        bundle = await export_project(
            fixture.project_id, session, tenant_slug="b10631-source", sections=set(_SECTIONS),
        )
        sales = next(m for m in bundle["models"] if m["model"]["id"] == str(fixture.model_id))
        source_dimensions = {d["name"] for d in sales["dimensions"]}
        key = next(d for d in sales["dimensions"] if d["id"] == str(fixture.dimension_id))
        detail = next(
            d for d in sales["dimensions"] if d["id"] == str(fixture.alternate_dimension_id)
        )
        relationship_id = str(uuid.uuid4())
        key["display_column_id"] = str(fixture.column_id)
        detail["detail_of_relationship_id"] = relationship_id
        detail["detail_of_dimension_id"] = key["id"]
        sales["attribute_relationships"] = [{
            "id": relationship_id, "model_id": str(fixture.model_id),
            "dimension_id": key["id"], "key_column_id": str(fixture.column_id),
            "detail_column_id": str(fixture.column_id), "cardinality": "BIJECTION",
            "null_policy": "REJECT_NULL", "enabled": True, "declaration_hash": "h",
        }]

        _rename(bundle, "relcompat_old")
        imported = await import_project(bundle, session, mode="create", actor="b10631")
        await session.commit()

    retired_warnings = {
        "snapshot_restore.attribute_relationships_retired": {"count": 1},
        "snapshot_restore.dimension_fields_retired": {"fields": sorted(_RETIRED)},
    }
    warnings = {warning.code: warning.params for warning in imported["warnings"]}
    assert {code: warnings[code] for code in retired_warnings} == retired_warnings
    imported_project = uuid.UUID(imported["project_id"])

    async with factory() as session:
        assert await _dimension_names(session, imported_project, "Sales") == source_dimensions

        re_export = await export_project(
            imported_project, session, tenant_slug="b10631-copy", sections=set(_SECTIONS),
        )
        for model_snapshot in re_export["models"]:
            assert "attribute_relationships" not in model_snapshot
            for row in model_snapshot["dimensions"]:
                assert not set(_RETIRED) & set(row), row

        _rename(re_export, "relcompat_new")
        again = await import_project(re_export, session, mode="create", actor="b10631")
        assert retired_warnings.keys().isdisjoint(warning.code for warning in again["warnings"])
        await session.commit()

    async with factory() as session:
        assert await _dimension_names(
            session, uuid.UUID(again["project_id"]), "Sales",
        ) == source_dimensions


@pytest.mark.asyncio
async def test_typed_snapshot_fields_keep_list_order_and_variant_dependencies(_migrated_db):
    """Bug-12663: validate scalars, then preserve list order with SQL timestamps."""
    from shared.model_snapshot.rehydrator import _insert_dimensions, _insert_measures, SnapshotSchemaError

    factory, _schema = _migrated_db
    async with factory() as db:
        ids = await _seed_declarations(db)
        names = [str(uuid.uuid4()), "2024-01-01T00:00:00"]
        dim_rows = [dict(id=str(uuid.uuid4()), name=name, created_at="2024-01-01T00:00:00Z") for name in names]
        base_id, variant_id = str(uuid.uuid4()), str(uuid.uuid4())
        measure_rows = [
            dict(id=variant_id, name=names[0], measure_type="standard", variant_kind="ytd", variant_of_measure_id=base_id,
                 created_at="2024-01-01T00:00:00Z"),
            dict(id=base_id, name=names[1], measure_type="standard", source_column_id=str(ids.column_id),
                 default_agg="sum", created_at="2024-01-01T00:00:00Z"),
        ]
        async with model_write_lock_exempt(db, "test: typed snapshot ordering"):
            await _insert_dimensions(ids.model_id, {"dimensions": dim_rows}, db)
            await _insert_measures(ids.model_id, {"measures": measure_rows}, db)
            await db.flush()
        for cls, rows in [(Dimension, dim_rows), (Measure, measure_rows)]:
            result = (await db.execute(select(cls).where(cls.id.in_([uuid.UUID(row["id"]) for row in rows])))).scalars().all()
            ordered = sorted(result, key=lambda row: (row.created_at, row.id))
            assert [row.name for row in ordered] == names
            assert [row.id for row in ordered] == [uuid.UUID(row["id"]) for row in rows]
            assert ordered[0].created_at < ordered[1].created_at
        for insert_rows, key in [(_insert_dimensions, "dimensions"), (_insert_measures, "measures")]:
            bad = dict(dim_rows[0], created_at="yesterday")
            if key == "measures":
                bad["measure_type"] = "standard"
            with pytest.raises(SnapshotSchemaError, match=rf"{key}.created_at"):
                await insert_rows(ids.model_id, {key: [bad]}, db)
