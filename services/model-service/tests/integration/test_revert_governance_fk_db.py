"""Bug-6851 real-Postgres coverage for governance-revert FK boundaries.

The unit tests around ``rehydrate_into_live`` prove the governance decision and
the SQL statement shapes with a session double.  This tier proves the
database-owned behavior those tests cannot: governance couplings survive a
definition rebuild with the same IDs, and a snapshot omitting their targets is
refused without changing the live definition or governance.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    DataSource,
    DataTag,
    Dimension,
    KPI,
    Model,
    ModelAlert,
    ModelColumn,
    ModelTable,
    Persona,
    ProjectConnection,
    RowSecurityRule,
    data_tag_columns,
)
from shared.model_snapshot.rehydrator import (
    RehydrationMode,
    SnapshotSchemaError,
    _insert_kpis,
    rehydrate_into_live,
)

from tests.integration.test_versioning_consistency_db import (
    _DB_URL,
    _isolated_schema,
    _seed_model,
)

pytestmark = [pytest.mark.integration]


async def _seed_governance_graph(session, model_id: uuid.UUID) -> dict[str, uuid.UUID]:
    """Create one live table and dimension with preserved governance dependencies."""
    # ``_seed_model`` intentionally keeps the fixture small and does not expose
    # the project id. Resolve it through the same database boundary the
    # connection FK enforces.
    project_id = (
        await session.execute(select(Model.project_id).where(Model.id == model_id))
    ).scalar_one()

    connection_id = uuid.uuid4()
    source_id = uuid.uuid4()
    table_id = uuid.uuid4()
    column_id = uuid.uuid4()
    tag_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    dimension_id = uuid.uuid4()
    persona_id = uuid.uuid4()

    session.add(
        ProjectConnection(
            id=connection_id,
            project_id=project_id,
            display_name="source",
            connection_type="postgresql",
            encrypted_credentials=b"test",
        )
    )
    session.add(
        DataSource(
            id=source_id,
            model_id=model_id,
            project_connection_id=connection_id,
            source_type="postgresql",
            display_name="source",
        )
    )
    session.add(
        ModelTable(
            id=table_id,
            model_id=model_id,
            source_id=source_id,
            table_type="fact",
            physical_name="fact_orders",
            alias="orders",
            display_name="Orders",
        )
    )
    session.add(
        ModelColumn(
            id=column_id,
            model_table_id=table_id,
            column_name="region",
            data_type="text",
        )
    )
    # The ORM has no relationship edge from RowSecurityRule to ModelTable, so
    # explicitly flush the referenced definition rows before inserting the
    # RESTRICT FK and make the setup's ordering visible in the test.
    await session.flush()
    session.add(DataTag(id=tag_id, model_id=model_id, tag_name="sensitive"))
    session.add(Dimension(
        id=dimension_id, model_id=model_id, name="region", source_column_id=column_id,
    ))
    session.add(Persona(
        id=persona_id, model_id=model_id, name="Regional view", slug="regional_view",
        audience_roles=["viewer"], default_filters={str(dimension_id): "EMEA"},
    ))
    session.add(
        RowSecurityRule(
            id=rule_id,
            model_id=model_id,
            name="region_rule",
            dimension_path="orders.region",
            rule_type="user_mapping",
            mapping_table_id=table_id,
            mapping_user_column="user_id",
            mapping_value_column="region",
        )
    )
    await session.flush()
    await session.execute(
        data_tag_columns.insert().values(tag_id=tag_id, model_column_id=column_id)
    )
    await session.commit()
    return {
        "connection_id": connection_id,
        "source_id": source_id,
        "table_id": table_id,
        "column_id": column_id,
        "tag_id": tag_id,
        "rule_id": rule_id,
        "dimension_id": dimension_id,
        "persona_id": persona_id,
    }


def _snapshot(model_id: uuid.UUID, ids: dict[str, uuid.UUID], *, removed: str | None) -> dict:
    """Build the revert target independently of current metadata."""
    snapshot = {
        "schema_version": 5,
        "model": {"id": str(model_id)},
        "data_sources": [],
        "tables": [],
        "columns": [],
        "hierarchies": [],
    }
    if removed != "table":
        snapshot["data_sources"] = [
            {
                "id": str(ids["source_id"]),
                "project_connection_id": str(ids["connection_id"]),
                "source_type": "postgresql",
                "display_name": "source",
            }
        ]
        snapshot["tables"] = [
            {
                "id": str(ids["table_id"]),
                "source_id": str(ids["source_id"]),
                "table_type": "fact",
                "physical_name": "fact_orders_v1",
                "alias": "orders",
                "display_name": "Orders v1",
            }
        ]
        snapshot["columns"] = [
            {
                "id": str(ids["column_id"]),
                "model_table_id": str(ids["table_id"]),
                "column_name": "region",
                "data_type": "text",
            }
        ]
        # Bug-10546: a snapshot with a fact table must name its one FactGroup
        # owner (Bug-8614 fact-population contract, checked by the rehydrator).
        snapshot["fact_groups"] = [
            {
                "id": str(uuid.uuid5(ids["table_id"], "fact-group")),
                "model_id": str(model_id),
                "name": "Orders",
                "slug": "orders",
                "table_bindings": [
                    {
                        "id": str(uuid.uuid5(ids["table_id"], "fact-group-binding")),
                        "model_table_id": str(ids["table_id"]),
                    }
                ],
            }
        ]
    if removed is None:
        snapshot["dimensions"] = [{
            "id": str(ids["dimension_id"]), "name": "region",
            "source_column_id": str(ids["column_id"]),
        }]
    return snapshot


@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.asyncio
@pytest.mark.parametrize("change", [None, "table", "dimension", "replacement dimension", "row-rule path"])
async def test_revert_preserves_governance_or_refuses_incompatible_dependencies(
    tenant_schema_pool,
    change: str | None,
) -> None:
    """Bug-14091: refuse a row mapping whose target would leave the model."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as setup:
            model_id = await _seed_model(setup)
            await acquire_model_definition_lock(setup, model_id)
            ids = await _seed_governance_graph(setup, model_id)

        removed = None if change in {"replacement dimension", "row-rule path"} else change
        snapshot = _snapshot(model_id, ids, removed=removed)
        if change == "row-rule path":
            snapshot["dimensions"][0]["name"] = "published_region"
        if change == "replacement dimension":
            replacement_id = uuid.uuid4()
            other_column_id = uuid.uuid4()
            snapshot["columns"].append({
                "id": str(other_column_id), "model_table_id": str(ids["table_id"]),
                "column_name": "billing_region", "data_type": "text",
            })
            snapshot["dimensions"] = [{
                "id": str(replacement_id), "name": "region", "source_column_id": str(other_column_id),
            }]

        async with factory() as session:
            await acquire_model_definition_lock(session, model_id)

            async def restore():
                await rehydrate_into_live(
                    model_id,
                    snapshot,
                    session,
                    mode=RehydrationMode.RESTORE,
                    preserve_aggregates=True,
                    preserve_pockets=True,
                    restore_governance=False,
                    restore_shared_calculations=False,
                    actor="test",
                )

            if change is None:
                await restore()
                await session.commit()
            else:
                with pytest.raises(
                    SnapshotSchemaError,
                    match="cannot resolve dimension_path" if change == "row-rule path" else "Revert would detach preserved governance",
                ) as refused:
                    await restore()
                if change == "row-rule path":
                    assert "orders.region" in str(refused.value)
                    assert "region_rule" in str(refused.value)
                elif change == "dimension":
                    assert f"default_filters: dimension '{ids['dimension_id']}' absent" in str(refused.value)
                elif change == "replacement dimension":
                    assert f"default_filters: dimension '{ids['dimension_id']}' absent" in str(refused.value)
                    dimension = await session.get(Dimension, ids["dimension_id"])
                    assert dimension.source_column_id == ids["column_id"]
                    assert await session.get(Dimension, replacement_id) is None
                    assert await session.get(ModelColumn, other_column_id) is None
                else:
                    assert ".mapping_table_id: target" in str(refused.value)
                    assert ".model_column_id: target" in str(refused.value)
                table = await session.get(ModelTable, ids["table_id"])
                assert table.physical_name == "fact_orders"
                await session.rollback()

        async with factory() as verify:
            rule = (
                await verify.execute(
                    select(RowSecurityRule).where(RowSecurityRule.id == ids["rule_id"])
                )
            ).scalar_one()
            links = (
                await verify.execute(
                    select(data_tag_columns.c.model_column_id).where(
                        data_tag_columns.c.tag_id == ids["tag_id"]
                    )
                )
            ).scalars().all()
            alerts = (
                await verify.execute(
                    select(ModelAlert).where(
                        ModelAlert.model_id == model_id,
                        ModelAlert.category == "governance_revert",
                    )
                )
            ).scalars().all()
            table = await verify.get(ModelTable, ids["table_id"])
            column = await verify.get(ModelColumn, ids["column_id"])
            dimension = await verify.get(Dimension, ids["dimension_id"])
            persona = await verify.get(Persona, ids["persona_id"])
            assert rule.mapping_table_id == ids["table_id"]
            assert links == [ids["column_id"]]
            assert alerts == []
            assert table.physical_name == ("fact_orders_v1" if change is None else "fact_orders")
            assert column.model_table_id == ids["table_id"]
            assert dimension.source_column_id == ids["column_id"]
            assert persona.default_filters == {str(ids["dimension_id"]): "EMEA"}


@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_deploy_refuses_a_version_where_a_stored_row_rule_path_does_not_resolve(
    tenant_schema_pool, enabled: bool,
) -> None:
    """Bug-14091, Bug-17943 and Bug-17992: deployment checks every stored rule's path
    against the selected definition, enabled or not; a disabled rule's
    predicate is still not compiled."""
    from fastapi import HTTPException

    from shared.db.models import ModelVersion
    from shared.model_snapshot.import_contracts import validate_live_row_security
    from src.api import versions

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as setup:
            model_id = await _seed_model(setup)
            await acquire_model_definition_lock(setup, model_id)
            ids = await _seed_governance_graph(setup, model_id)
            await acquire_model_definition_lock(setup, model_id)
            rule = await setup.get(RowSecurityRule, ids["rule_id"])
            rule.is_enabled = enabled
            # Never part of enforcement, so its predicate is never compiled.
            setup.add(RowSecurityRule(
                model_id=model_id, name="retired_rule", dimension_path="orders.region",
                rule_type="role_predicate", predicate_expression="not a predicate",
                applies_to_roles=["viewer"], is_enabled=False,
            ))
            compatible = _snapshot(model_id, ids, removed=None)
            incompatible = _snapshot(model_id, ids, removed=None)
            incompatible["dimensions"][0]["name"] = "published_region"
            current = ModelVersion(
                model_id=model_id, version_number=2, snapshot_json=compatible, created_by="fixture",
            )
            older = ModelVersion(
                model_id=model_id, version_number=1, snapshot_json=incompatible, created_by="fixture",
            )
            setup.add_all([current, older])
            await setup.flush()
            model = await setup.get(Model, model_id)
            model.deployed_version_id = current.id
            await setup.commit()

        async with factory() as session:
            await acquire_model_definition_lock(session, model_id)
            model = await session.get(Model, model_id)
            selected = await session.get(ModelVersion, older.id)
            with pytest.raises(HTTPException) as refused:
                await versions.stage_model_publication(
                    session, model, selected, project_id=model.project_id, model_id=model_id,
                    model_display_name=model.display_name, current_user=None, system_db=None,
                    checks=versions.ModelPublicationChecks(None),
                )
            assert refused.value.status_code == 409
            assert "region_rule" in refused.value.detail
            assert "orders.region" in refused.value.detail
            await session.rollback()

        async with factory() as verify:
            await acquire_model_definition_lock(verify, model_id)
            model = await verify.get(Model, model_id)
            rule = await verify.get(RowSecurityRule, ids["rule_id"])
            assert model.deployed_version_id == current.id
            assert (rule.dimension_path, rule.is_enabled) == ("orders.region", enabled)
            assert rule.mapping_table_id == ids["table_id"]
            await validate_live_row_security(
                compatible, verify, model_id=model_id, project_id=model.project_id,
                enabled_predicates_only=True,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("restore_governance", [False, True])
async def test_kpi_definition_restore_preserves_live_schedule_and_retention(
    tenant_schema_pool, restore_governance: bool,
) -> None:
    """Bug-13143: a definition-only revert keeps live operational governance.

    The import control restores the file's values, so retaining the live
    schedule cannot silently turn ordinary import into a governance-preserving
    operation. The guard checks persisted values through a fresh session.
    """
    from shared.db.model_lock import acquire_model_definition_lock

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        kpi_id = uuid.uuid4()
        async with factory() as setup:
            model_id = await _seed_model(setup)
            await acquire_model_definition_lock(setup, model_id)
            setup.add(KPI(
                id=kpi_id, model_id=model_id, name="current_definition",
                certification_status="certified", owner_user_id="current_owner",
                is_deployed=True, snapshot_frequency="0 12 * * *",
                snapshot_retention=180,
            ))
            await setup.commit()

        async with factory() as restore:
            await acquire_model_definition_lock(restore, model_id)
            await _insert_kpis(model_id, {"kpis": [{
                "id": str(kpi_id), "name": "saved_definition",
                "certification_status": "draft", "owner_user_id": "saved_owner",
                "is_deployed": False, "snapshot_frequency": "0 0 * * *",
                "snapshot_retention": 30,
            }]}, restore, restore_governance=restore_governance)
            await restore.commit()

        async with factory() as verify:
            kpi = await verify.get(KPI, kpi_id)
            assert kpi.name == "saved_definition"
            assert kpi.certification_status == ("draft" if restore_governance else "certified")
            assert kpi.owner_user_id == ("saved_owner" if restore_governance else "current_owner")
            assert kpi.is_deployed is (not restore_governance)
            assert kpi.snapshot_frequency == ("0 0 * * *" if restore_governance else "0 12 * * *")
            assert kpi.snapshot_retention == (30 if restore_governance else 180)
