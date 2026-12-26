"""Bug-10504: a Fact Group Assistant option is applied all or nothing.

Owner decision 2026-09-30: applying an option either saves every change to the
draft or none, and a failure tells the user which step failed, why, and that
nothing was changed.

The real ``/fact-group-assistant/apply`` handler runs against a real tenant
schema; only ``get_tenant_db`` is pointed at it. State is always read back from
a fresh session, so a missing rollback or a stray commit is visible.

Test escape: the earlier guard was a frontend test of a partial-save message;
no server test proved atomicity because no server action existed.
Guard: this file. Tier: T2.
"""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text

from shared.db.models import (
    DataSource,
    FactGroup,
    FactGroupTableBinding,
    Join,
    Model,
    ModelAssistantDecision,
    ModelColumn,
    ModelTable,
    Project,
    ProjectConnection,
)
from shared.db.model_lock import model_advisory_lock_key
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [pytest.mark.integration]

_USER = MagicMock(tenant_id="t", email="modeler@x.com", user_id="u1", raw_token="x")
# The source catalogue discovery reports; a registered column missing here was
# dropped at the source before the next column sync.
_SOURCE_COLUMNS = {
    "orders": ("ship_date_key", "company_id"),
    "dim_date": ("date_key", "company_id", "other_key"),
}


@contextmanager
def _endpoint_db(factory):
    async def _tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    async def discover(path, payload, bearer):
        assert path == "discover-columns"
        assert bearer == _USER.raw_token
        async with factory() as db:
            table = await db.get(ModelTable, uuid.UUID(payload["model_table_id"]))
            assert await db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {
                "key": model_advisory_lock_key(table.model_id),
            })
        return [{"column_name": name, "data_type": "integer", "is_nullable": False}
                for name in _SOURCE_COLUMNS[table.physical_name]]

    with (
        patch("src.api.fact_group_assistant.get_tenant_db", _tenant_db),
        patch("src.api.fact_groups.get_tenant_db", _tenant_db),
        patch("src.api.joins.get_tenant_db", _tenant_db),
        patch("src.api.table_attributes.get_tenant_db", _tenant_db),
        patch("src.api.tables.get_tenant_db", _tenant_db),
        patch("src.api.connections._connection_introspect_via_router", discover),
    ):
        yield


async def _seed(factory) -> SimpleNamespace:
    ids = SimpleNamespace(
        project=uuid.uuid4(), model=uuid.uuid4(), connection=uuid.uuid4(),
        source=uuid.uuid4(), fact=uuid.uuid4(), dim=uuid.uuid4(),
        join=uuid.uuid4(), group=uuid.uuid4(), other_group=uuid.uuid4(),
    )
    async with factory() as db:
        db.add(Project(id=ids.project, slug=f"p-{ids.project.hex[:8]}", display_name="P"))
        await db.flush()
        db.add(ProjectConnection(
            id=ids.connection, project_id=ids.project, display_name="source",
            connection_type="postgresql", encrypted_credentials=b"test", config={"host": "s"},
        ))
        db.add(Model(id=ids.model, project_id=ids.project, slug=f"m-{ids.model.hex[:8]}",
                     display_name="M", seed=ids.model.hex[:16]))
        await db.flush()
        db.add(DataSource(
            id=ids.source, model_id=ids.model, project_connection_id=ids.connection,
            source_type="postgresql", display_name="source", default_schema="public", config={},
        ))
        await db.flush()
        db.add_all([
            ModelTable(id=ids.fact, model_id=ids.model, source_id=ids.source, table_type="fact",
                       physical_name="orders", alias="orders", display_name="Orders"),
            ModelTable(id=ids.dim, model_id=ids.model, source_id=ids.source, table_type="dim_detail",
                       physical_name="dim_date", alias="dim_date", display_name="Date"),
        ])
        await db.flush()
        fact_fk = ModelColumn(model_table_id=ids.fact, column_name="ship_date_key", data_type="INTEGER")
        dim_pk = ModelColumn(model_table_id=ids.dim, column_name="date_key", data_type="INTEGER",
                             is_primary_key=True, is_hidden=True, hidden_reason="join")
        db.add_all([fact_fk, dim_pk])
        await db.flush()
        db.add(Join(id=ids.join, model_id=ids.model, left_table_id=ids.fact, right_table_id=ids.dim,
                    left_column_id=fact_fk.id, right_column_id=dim_pk.id,
                    join_type="left", cardinality="many_to_one", population_participation_source="auto"))
        db.add_all([
            FactGroup(id=ids.group, model_id=ids.model, name="Sales", slug="sales"),
            FactGroup(id=ids.other_group, model_id=ids.model, name="Returns", slug="returns"),
        ])
        await db.flush()
        db.add(FactGroupTableBinding(fact_group_id=ids.group, model_table_id=ids.fact))
        await db.commit()
    return ids


async def _state(factory, ids) -> dict:
    """Everything an alias-dimension option could touch, from a fresh session."""
    async with factory() as db:
        tables = (await db.execute(
            select(ModelTable.display_name).where(ModelTable.model_id == ids.model)
        )).scalars().all()
        joins = (await db.execute(
            select(Join.left_table_id, Join.right_table_id).where(Join.model_id == ids.model)
        )).all()
        bindings = (await db.execute(
            select(FactGroupTableBinding.model_table_id)
            .where(FactGroupTableBinding.fact_group_id == ids.group)
        )).scalars().all()
        groups = (await db.execute(
            select(FactGroup.name).where(FactGroup.model_id == ids.model)
        )).scalars().all()
        decisions = (await db.execute(
            select(func.count()).select_from(ModelAssistantDecision)
            .where(ModelAssistantDecision.model_id == ids.model)
        )).scalar_one()
        dim_key = (await db.execute(
            select(ModelColumn.is_hidden, ModelColumn.hidden_reason)
            .where(ModelColumn.model_table_id == ids.dim)
        )).one()
    return {
        "tables": sorted(tables),
        "joins": sorted((str(a), str(b)) for a, b in joins),
        "bindings": sorted(str(b) for b in bindings),
        "groups": sorted(groups),
        "decisions": decisions,
        "dim_key": tuple(dim_key),
    }


def _alias_dimension_operations(ids, *, group_id=None, fact_id=None) -> list[dict]:
    """The four writes the editor sends for 'alias the Date dimension per role'."""
    return [
        {"op": "create_table_alias", "ref": "@alias", "source_id": str(ids.source), "table": {
            "table_type": "dim_detail", "physical_name": "dim_date",
            "display_name": "Date (Ship)", "alias_of_table_id": str(ids.dim),
        }},
        {"op": "create_join", "copy_population_from_join_id": str(ids.join), "join": {
            "left_table_id": str(fact_id or ids.fact), "right_table_id": "@alias", "join_type": "left",
            "cardinality": "many_to_one",
            "left_column_name": "ship_date_key", "right_column_name": "date_key",
        }},
        {"op": "delete_join", "join_id": str(ids.join)},
        {"op": "update_fact_group", "group_id": str(group_id or ids.group),
         "table_bindings": [{"model_table_id": str(ids.fact)}, {"model_table_id": "@alias"}]},
    ]


def _body(operations: list[dict]):
    from shared.schemas.pydantic_models import AssistantApplyRequest

    return AssistantApplyRequest.model_validate({
        "decision": {"item_key": "k1", "item_kind": "role_playing_dimension",
                     "option_code": "alias_dimension_per_role", "option": {"code": "x"}},
        "operations": operations,
    })


async def _apply(ids, operations):
    from src.api.fact_group_assistant import apply_fact_group_assistant_option

    return await apply_fact_group_assistant_option(ids.project, ids.model, _body(operations), _USER)


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_every_write_and_the_decision_are_saved_together(tenant_schema_pool):
    """Bug-14675: recreating the relationship also preserves automatic provenance."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        with _endpoint_db(factory):
            result = await _apply(ids, _alias_dimension_operations(ids))

        alias_id = str(result.created_tables["@alias"])
        state = await _state(factory, ids)
        assert state["tables"] == ["Date", "Date (Ship)", "Orders"]
        assert state["joins"] == [(str(ids.fact), alias_id)]  # rewired onto the alias
        assert state["bindings"] == sorted([str(ids.fact), alias_id])
        assert state["decisions"] == 1
        assert result.decision.decided_by == "modeler@x.com"
        assert result.decision.option_code == "alias_dimension_per_role"
        # The old join's dimension key is no longer joined, so it is unhidden.
        assert state["dim_key"] == (False, None)
        async with factory() as db:
            join = await db.scalar(select(Join).where(Join.model_id == ids.model))
            assert (join.population_participation, join.population_participation_source) == ("preserve_base_rows", "auto")


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_a_failed_last_write_rolls_back_every_earlier_write(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        before = await _state(factory, ids)
        missing_group = uuid.uuid4()
        with _endpoint_db(factory), pytest.raises(HTTPException) as caught:
            await _apply(ids, _alias_dimension_operations(ids, group_id=missing_group))

        assert caught.value.status_code == 404
        detail = caught.value.detail
        assert detail["code"] == "assistant_apply_step_failed"
        assert (detail["step"], detail["step_count"]) == (4, 5)
        assert detail["operation"] == "update_fact_group"
        assert detail["target"] == str(missing_group)
        assert detail["reason"] == "FactGroup not found"
        assert detail["changed"] is False
        assert "Nothing was changed." in detail["message"]
        # The alias, the new join and the join deletion were all rolled back.
        assert await _state(factory, ids) == before
        assert before["decisions"] == 0


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_a_failed_middle_write_names_the_objects_it_touched(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        before = await _state(factory, ids)
        foreign_table = uuid.uuid4()  # not a table of this model
        with _endpoint_db(factory), pytest.raises(HTTPException) as caught:
            await _apply(ids, _alias_dimension_operations(ids, fact_id=foreign_table))

        assert caught.value.status_code == 404
        detail = caught.value.detail
        assert (detail["step"], detail["operation"]) == (2, "create_join")
        # The alias created in step 1 is named, not its internal ref; the
        # foreign table is shown only by id (no name read outside the model).
        assert detail["target"] == f"{foreign_table} -> Date (Ship) (ship_date_key = date_key)"
        assert detail["reason"] == "Left table not found"
        assert await _state(factory, ids) == before


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_a_constraint_failure_after_a_delete_rolls_the_delete_back(tenant_schema_pool):
    """A database-level refusal (duplicate fact-group name) mid-option."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        before = await _state(factory, ids)
        operations = [
            {"op": "delete_join", "join_id": str(ids.join)},
            {"op": "create_fact_group", "name": "Returns",
             "table_bindings": [{"model_table_id": str(ids.dim)}]},
        ]
        with _endpoint_db(factory), pytest.raises(HTTPException) as caught:
            await _apply(ids, operations)

        assert caught.value.status_code == 409
        detail = caught.value.detail
        assert (detail["step"], detail["operation"], detail["target"]) == (2, "create_fact_group", "Returns")
        assert detail["reason"] == "A fact group with this name already exists in the model."
        assert await _state(factory, ids) == before


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_join_delete_refuses_a_stored_drill_path(tenant_schema_pool):
    """Bug-14666: neither direct deletion nor an assistant option leaves a dangling drill path."""
    from shared.db.models import DrillThroughSet, Measure
    from src.api.joins import delete_join

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        async with factory() as db:
            column_id = await db.scalar(select(ModelColumn.id).where(ModelColumn.model_table_id == ids.fact))
            measure = Measure(model_id=ids.model, name="Orders", source_column_id=column_id,
                              measure_type="standard", default_agg="sum", data_type="integer")
            db.add(measure)
            await db.flush()
            db.add(DrillThroughSet(measure_id=measure.id, source_join_path=[str(ids.join)]))
            await db.commit()

        before = await _state(factory, ids)
        with _endpoint_db(factory):
            with pytest.raises(HTTPException) as direct:
                await delete_join(ids.project, ids.model, ids.join, current_user=_USER)
            assert direct.value.status_code == 409
            assert direct.value.detail["code"] == "MODEL_DEPENDENCY_CONFLICT"
            with pytest.raises(HTTPException) as assistant:
                await _apply(ids, [{"op": "delete_join", "join_id": str(ids.join)}])
            assert assistant.value.status_code == 409
            assert assistant.value.detail["operation"] == "delete_join"
        assert await _state(factory, ids) == before


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_fact_membership_refuses_a_second_owner_and_accepts_an_atomic_move(tenant_schema_pool):
    """Bug-14522: the final model owns each fact occurrence in one group."""
    from shared.schemas.pydantic_models import FactGroupCreate, FactGroupUpdate
    from src.api.fact_groups import create_fact_group, update_fact_group

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        bindings = [{"model_table_id": str(ids.fact)}]
        before = await _state(factory, ids)
        with _endpoint_db(factory):
            for write in (
                lambda: create_fact_group(ids.project, ids.model, FactGroupCreate(name="Extra", table_bindings=bindings), _USER),
                lambda: update_fact_group(ids.project, ids.model, ids.other_group, FactGroupUpdate(table_bindings=bindings), _USER),
            ):
                with pytest.raises(HTTPException) as refused:
                    await write()
                assert refused.value.status_code == 409
                assert refused.value.detail["code"] == "FACT_TABLE_IN_MULTIPLE_GROUPS"
            assert await _state(factory, ids) == before
            with pytest.raises(HTTPException) as refused:
                await _apply(ids, [{"op": "update_fact_group", "group_id": str(ids.other_group), "table_bindings": bindings}])
            assert refused.value.status_code == 409
            assert await _state(factory, ids) == before
            await _apply(ids, [
                {"op": "update_fact_group", "group_id": str(ids.other_group), "table_bindings": bindings},
                {"op": "delete_fact_group", "group_id": str(ids.group)},
            ])
        async with factory() as db:
            owners = (await db.scalars(select(FactGroupTableBinding.fact_group_id).where(
                FactGroupTableBinding.model_table_id == ids.fact,
            ))).all()
            assert owners == [ids.other_group]


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("writer", ["update_table", "apply_classification"])
async def test_table_becoming_a_fact_keeps_one_fact_group_owner(tenant_schema_pool, writer):
    """Bug-14522: every table-type writer refuses a fact owned by two fact groups."""
    from shared.schemas.pydantic_models import ModelTableUpdate
    from src.api.tables import ApplyClassificationRequest, apply_classification, update_table

    async def make_fact():
        if writer == "update_table":
            await update_table(ids.project, ids.model, ids.source, ids.dim,
                               ModelTableUpdate(table_type="fact"), _USER)
        else:
            await apply_classification(ids.project, ids.model, ids.source, ids.dim,
                                       ApplyClassificationRequest(table_type="fact"), None, _USER)

    async def dim_state():
        async with factory() as db:
            table_type = (await db.get(ModelTable, ids.dim)).table_type
            owners = (await db.scalars(select(FactGroupTableBinding.fact_group_id).where(
                FactGroupTableBinding.model_table_id == ids.dim,
            ))).all()
        return table_type, sorted(owners)

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        async with factory() as db:
            db.add_all([
                FactGroupTableBinding(fact_group_id=ids.group, model_table_id=ids.dim),
                FactGroupTableBinding(fact_group_id=ids.other_group, model_table_id=ids.dim),
            ])
            await db.commit()
        before = await dim_state()
        with _endpoint_db(factory):
            with pytest.raises(HTTPException) as refused:
                await make_fact()
            assert refused.value.status_code == 409
            assert refused.value.detail["code"] == "FACT_TABLE_IN_MULTIPLE_GROUPS"
            assert await dim_state() == before
            async with factory() as db:
                await db.execute(FactGroupTableBinding.__table__.delete().where(
                    FactGroupTableBinding.model_table_id == ids.dim,
                    FactGroupTableBinding.fact_group_id == ids.other_group,
                ))
                await db.commit()
            await make_fact()
        assert await dim_state() == ("fact", [ids.group])


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_fact_group_changes_recheck_health_and_confirm_binding_removal(tenant_schema_pool):
    """Bug-13703 and Bug-14680: only draft health changes, and bindings require confirmation."""
    from sqlalchemy import delete
    from shared.db.models import (
        AggregateDefinition, ConformedDimension, DataTarget, Dimension, FactGroupDimensionBinding,
        ModelAlert, ModelVersion,
    )
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.schemas.pydantic_models import FactGroupCreate
    from shared.semantic.model_alerts import CATEGORY_INVALID_FACT_GROUP
    from shared.semantic.model_validator import revalidate_model
    from src.api.fact_groups import create_fact_group, delete_fact_group

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        async with factory() as db:
            await db.execute(delete(FactGroup).where(FactGroup.model_id == ids.model))
            await revalidate_model(ids.model, db)
            await db.commit()

        async def open_alert_count():
            async with factory() as db:
                return await db.scalar(select(func.count(ModelAlert.id)).where(
                    ModelAlert.model_id == ids.model, ModelAlert.category == CATEGORY_INVALID_FACT_GROUP,
                    ModelAlert.resolved_at.is_(None),
                ))

        assert await open_alert_count() == 1
        with _endpoint_db(factory):
            group = await create_fact_group(ids.project, ids.model, FactGroupCreate(name="Sales", table_bindings=[
                {"model_table_id": ids.fact}, {"model_table_id": ids.dim},
            ]), _USER)
        assert await open_alert_count() == 0
        async with factory() as db:
            dim_column_id = await db.scalar(select(ModelColumn.id).where(ModelColumn.model_table_id == ids.dim))
            dimension = Dimension(model_id=ids.model, name="Order Date", source_column_id=dim_column_id)
            identity = ConformedDimension(project_id=ids.project, owner_model_id=ids.model, name="Business Date")
            db.add_all([dimension, identity])
            await db.flush()
            binding = FactGroupDimensionBinding(model_id=ids.model, fact_group_id=group.id,
                                                dimension_id=dimension.id, conformed_dimension_id=identity.id)
            db.add(binding)
            await db.flush()
            binding_id = binding.id
            target = DataTarget(
                model_id=ids.model, project_connection_id=ids.connection, target_type="postgresql",
                display_name="Published summaries",
            )
            version = ModelVersion(
                model_id=ids.model, version_number=1, snapshot_json=await snapshot_model(ids.model, db),
                created_by=_USER.email,
            )
            db.add_all([target, version])
            await db.flush()
            model = await db.get(Model, ids.model)
            model.deployed_version_id = version.id
            model.deploy_epoch = 1
            aggregate = AggregateDefinition(
                model_id=ids.model, target_id=target.id, physical_table_name="sales_by_date",
                grain=[dimension.name], status="fresh", is_stale=False, fact_group_id=group.id,
                built_for_version_id=version.id, built_for_epoch=1,
            )
            # With another draft group still present, removing Sales takes Order Date
            # out of the draft fact population while the deployed version uses it.
            db.add_all([aggregate, FactGroup(model_id=ids.model, name="Draft", slug="draft")])
            await db.flush()
            aggregate_id = aggregate.id
            await db.commit()
        with _endpoint_db(factory):
            with pytest.raises(HTTPException) as refused:
                await delete_fact_group(ids.project, ids.model, group.id, current_user=_USER)
            assert refused.value.status_code == 409
            assert "Business Date" in refused.value.detail["message"]
            assert refused.value.detail["fact_group_binding_ids"] == [str(binding_id)]
            async with factory() as db:
                assert await db.get(FactGroupDimensionBinding, binding_id) is not None
            await delete_fact_group(ids.project, ids.model, group.id, [binding_id], _USER)
        assert await open_alert_count() == 1
        async with factory() as db:
            assert await db.get(FactGroupDimensionBinding, binding_id) is None
            published = await db.get(AggregateDefinition, aggregate_id)
            assert (published.status, published.invalid_reason) == ("fresh", None)


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_compound_join_round_trips_and_rejects_self_and_reverse_duplicate(tenant_schema_pool):
    """Complete predicates survive a save and list read, with direction-safe
    identity (Bug-14006, Bug-14178, Bug-14681, Bug-18023)."""
    from shared.db.models import UserDefinedAttribute
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.schemas.pydantic_models import JoinCreate, JoinUpdate
    from src.api.table_attributes import delete_table_attribute
    from src.api.joins import create_join, list_joins, update_join

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        async with factory() as db:
            old = await db.get(Join, ids.join)
            expression = UserDefinedAttribute(model_id=ids.model, table_id=ids.fact, name="next_key",
                                              expression="ship_date_key + 1", output_data_type="integer", validated=True)
            company_fact = ModelColumn(model_table_id=ids.fact, column_name="company_id", data_type="integer")
            company_dim = ModelColumn(model_table_id=ids.dim, column_name="company_id", data_type="integer")
            db.add_all([expression, company_fact, company_dim])
            await db.flush()
            pairs = [
                {"left": {"kind": "physical", "id": company_fact.id}, "right": {"kind": "physical", "id": company_dim.id}},
                {"left": {"kind": "user_defined", "id": expression.id}, "right": {"kind": "physical", "id": old.right_column_id}},
            ]
            await db.commit()
        with _endpoint_db(factory):
            saved = await update_join(ids.project, ids.model, ids.join, JoinUpdate(key_pairs=pairs), _USER)
            assert saved.key_pair_labels == ["company_id = company_id", "next_key = date_key"]
            assert saved.population_participation_source == "auto"
            for kind, attribute_id in (("physical", company_fact.id), ("user_defined", expression.id)):
                with pytest.raises(HTTPException) as blocked:
                    await delete_table_attribute(ids.project, ids.model, ids.fact, attribute_id, kind, _USER)
                assert blocked.value.status_code == 409
                assert "joins: Orders ↔ Date" in blocked.value.detail
            [listed] = await list_joins(ids.project, ids.model, _USER)
            assert listed.left_column_id is None and listed.right_column_id is None
            assert [pair.model_dump() for pair in listed.key_pairs] == pairs
            assert listed.key_pair_labels == saved.key_pair_labels
            reverse = [{"left": pair["right"], "right": pair["left"]} for pair in reversed(pairs)]
            with pytest.raises(HTTPException, match="already defined") as duplicate:
                await create_join(ids.project, ids.model, JoinCreate(
                    left_table_id=ids.dim, right_table_id=ids.fact, join_type="right", key_pairs=reverse,
                ), _USER)
            assert duplicate.value.status_code == 422
            with pytest.raises(HTTPException, match="different table occurrences") as self_join:
                await create_join(ids.project, ids.model, JoinCreate(
                    left_table_id=ids.fact, right_table_id=ids.fact, key_pairs=pairs,
                ), _USER)
            assert self_join.value.status_code == 422
        async with factory() as db:
            snapshot = await snapshot_model(ids.model, db)
        [stored] = snapshot["joins"]
        assert stored["key_pairs"] == [pair.model_dump(mode="json") for pair in saved.key_pairs]
        assert stored["left_column_id"] is None and stored["right_column_id"] is None


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("edit_existing", [False, True], ids=["create", "update"])
async def test_single_physical_key_pair_hides_the_dimension_key(tenant_schema_pool, edit_existing):
    """Bug-14006: choosing physical columns by ID preserves join-key visibility."""
    from shared.schemas.pydantic_models import JoinCreate, JoinUpdate
    from src.api.joins import create_join, update_join

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        async with factory() as db:
            original = await db.get(Join, ids.join)
            left_id, old_right_id = original.left_column_id, original.right_column_id
            dimension_key = ModelColumn(model_table_id=ids.dim, column_name="other_key", data_type="integer")
            db.add(dimension_key)
            await db.flush()
            right_id = dimension_key.id
            await db.commit()

        pairs = [{"left": {"kind": "physical", "id": left_id}, "right": {"kind": "physical", "id": right_id}}]
        with _endpoint_db(factory):
            if edit_existing:
                saved = await update_join(ids.project, ids.model, ids.join, JoinUpdate(key_pairs=pairs), _USER)
            else:
                saved = await create_join(ids.project, ids.model, JoinCreate(
                    left_table_id=ids.fact, right_table_id=ids.dim, join_type="left", key_pairs=pairs,
                ), _USER)
        assert (saved.left_column_id, saved.right_column_id) == (left_id, right_id)
        async with factory() as db:
            current_key = await db.get(ModelColumn, right_id)
            old_key = await db.get(ModelColumn, old_right_id)
            assert (current_key.is_hidden, current_key.hidden_reason) == (True, "join")
            assert old_key.is_hidden == (not edit_existing)
