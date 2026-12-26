"""Special catalogue behavior still uses the actual PostgreSQL-backed owners."""
from __future__ import annotations

from copy import deepcopy
import uuid

import pytest

from shared.db.models import HierarchyDefinition, HierarchyLevel, Measure, Model, ModelVersion, Persona, UserDefinedAttribute
from shared.model_snapshot.serialiser import snapshot_model
from _field_surface_fixture import seed_groups
from test_field_compatibility_persona_surface_real_postgres import (
    _ADMIN, _DB_URL, _TENANT, _add_persona, _isolated_schema, _seed, _user,
)
from test_grouped_field_surface_real_postgres import compare, read_surface


pytestmark = [pytest.mark.integration, pytest.mark.asyncio,
              pytest.mark.real_snapshot_resolver, pytest.mark.real_population_resolvers]


async def test_malformed_field_or_binding_does_not_abort_other_governed_fields(monkeypatch, caplog, malformed="both"):
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, malformed=malformed)
        caplog.set_level("WARNING", logger="src.api.field_surface_groups")
        surface, _, _ = await compare(factory, ids, monkeypatch)
        assert {str(ids.m_amount), str(ids.m_refund), str(ids.m_target)} <= set(surface.measures)
        assert str(ids.d_region_name) in surface.dimensions
        if malformed in ("dimension", "both"):
            assert str(ids.orphan_dimension) not in surface.dimensions
            assert str(ids.orphan_dimension) not in surface.filter_dimensions
        if malformed in ("measure", "both"):
            assert str(ids.orphan_measure) not in surface.measures
        if malformed in ("binding", "both"):
            assert str(ids.calculated_dimension) in surface.dimensions
            assert str(ids.bad_conformed) not in {field.id for field in surface.grouping.conformed_dimensions}

        omissions = [record for record in caplog.records if record.msg.startswith("Field surface omitted")]
        assert len(omissions) == 3
        assert {record.args[2] for record in omissions} == {
            str(ids.orphan_dimension), str(ids.orphan_measure), str(ids.bad_binding)}
        caplog.clear()
        assert await read_surface(factory, ids, clear=False) == surface
        assert not [record for record in caplog.records if record.msg.startswith("Field surface omitted")]


@pytest.mark.parametrize("error_type", [
    "row_security_misconfigured",
    "rls_cross_source_mapping",
])
@pytest.mark.parametrize("family", ["scalar", "hierarchy"])
async def test_row_security_misconfiguration_propagates_from_a_batch(monkeypatch, family, error_type):
    import src.api.query_explain as qr_query_explain

    from src.api import routes
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, special=True)
        owner = routes._handle_explain
        rejected = 0
        async def misconfigured(body, *args, **kwargs):
            nonlocal rejected
            if family == "scalar" or '"Merchant.Merchant"' in body.raw_query:
                rejected += 1
                raise routes.HTTPException(status_code=422, detail={
                    "error_type": error_type,
                })
            return await owner(body, *args, **kwargs)
        monkeypatch.setattr(qr_query_explain, "_handle_explain", misconfigured)
        with pytest.raises(routes.HTTPException) as error:
            await read_surface(factory, ids, group=ids.payment_group)
        assert error.value.status_code == 422
        assert error.value.detail["error_type"] == error_type
        assert rejected == 1
        assert not routes._field_surface_cache and not routes._field_surface_locks


async def test_hidden_filter_invalid_attribute_time_variant_and_complete_hierarchies(monkeypatch):
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, special=True)
        secured = await _add_persona(factory, ids, restricted_tag=True)
        for persona in (None, secured):
            for group in (None, ids.payment_group, ids.refund_group):
                surface, _, after = await compare(factory, ids, monkeypatch, persona_id=persona, group=group)
                assert after[0] <= 7 * (1 if group else 3)
                assert str(ids.d_merchant) not in surface.dimensions
                if group != ids.refund_group:
                    assert str(ids.d_merchant) not in surface.filter_dimensions  # Bug-11708
                assert (str(ids.variant) in surface.measures) == (group != ids.refund_group)
                if persona:
                    assert str(ids.partial_hierarchy) not in surface.hierarchies
                if group != ids.refund_group:
                    assert str(ids.good_hierarchy) in surface.hierarchies
        async with factory() as db:
            attribute = await db.get(UserDefinedAttribute, ids.bad_attribute)
            attribute.validated = False
            await db.commit()
        # Source drift marks an attribute invalid after a valid deployment.
        # Its own fields disappear; healthy fields and
        # typed-NULL comparisons retain their actual governed projections.
        for persona in (None, secured):
            invalid, _, after = await compare(factory, ids, monkeypatch, persona_id=persona)
            assert {str(ids.m_amount), str(ids.variant)} <= set(invalid.measures)
            assert str(ids.bad_dimension) not in invalid.dimensions
            assert str(ids.bad_hierarchy) not in invalid.hierarchies
            assert str(ids.good_hierarchy) in invalid.hierarchies
            assert str(ids.d_merchant) not in invalid.filter_dimensions  # Bug-11708
            assert after[0] <= 7 * 3


async def test_foreign_composite_is_rechecked_after_cached_native_surface(monkeypatch, caplog):
    import test_phase3_composite_scalar_real_postgres as composite
    from src.api import routes

    # Reuse the production declaration fixture without executing or creating
    # a runtime workarea. Only catalogue/source metadata is needed for explain.
    monkeypatch.setattr(composite, "_CATALOG_URL", _DB_URL)
    async with _isolated_schema() as (factory, schema):
        ids = await composite._seed(factory, schema, operator="sum", operand_count=3)
        home = await composite._add_foreign_home_measure(factory, ids)
        foreign = uuid.uuid4()
        async with factory() as db:
            db.add(Persona(id=foreign, model_id=ids.third_model, name="Foreign", slug="foreign",
                           included_measure_ids=[str(uuid.uuid4())]))
            await db.commit()
        caplog.set_level("INFO", logger="src.api.routes")
        async with factory() as db:
            from shared.db.models import Model
            from test_field_compatibility_persona_surface_real_postgres import _ADMIN, _TENANT, _user
            db.info["tenant_id"] = _TENANT
            model = await db.get(Model, ids.root_model)
            routes._field_surface_cache.clear()
            async def discover():
                return (await routes.persona_field_surface(db, current_user=_user(*_ADMIN),
                    model=model, persona=None, model_persona=[f"{ids.third_model}:{foreign}"]))[0]
            denied = await discover()
            assert str(home) not in denied.measures
            native_cache = list(routes._field_surface_cache.values())
            persona = await db.get(Persona, foreign)
            persona.included_measure_ids = [str(ids.third_measure)]
            await db.commit()
            allowed = await discover()
            assert str(home) in allowed.measures
            assert list(routes._field_surface_cache.values()) == native_cache
        builds = [record for record in caplog.records if record.msg.startswith("Field surface build")]
        assert len(builds) == 2
        assert 0 < builds[-1].args[1] <= 3  # home projection and its two foreign operands


@pytest.mark.parametrize("mismatch", ["data_type", "time_grain"])
async def test_conformed_binding_mismatch_warns_without_hiding_ordinary_fields(monkeypatch, caplog, mismatch):
    """The grouping omits an inconsistent mapping, never healthy field proofs."""
    from src.api import routes
    from src.api.field_surface_groups import grouping_from_bound_groups
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema)
        surface = await read_surface(factory, ids)
        surfaces = {group.id: routes.FieldSurface(
            measures=[field.id for field in group.measures],
            measure_names=[field.name for field in group.measures],
            dimensions=[field.id for field in group.dimensions],
            dimension_names=[field.name for field in group.dimensions], hierarchies=[])
            for group in surface.grouping.fact_groups}
        async with factory() as db:
            shape = await routes.resolve_deployed_shape(await db.get(Model, ids.model), db)
            shape = deepcopy(shape)
        if mismatch == "data_type":
            shape.columns_by_id[str(ids.c_ref_region)]["data_type"] = "integer"
        else:
            shape.dimensions_by_id[str(ids.d_refund_region)].time_grain = "month"
        caplog.set_level("WARNING", logger="src.api.field_surface_groups")
        result = grouping_from_bound_groups(shape, surfaces, model_id=str(ids.model), chosen=False)
        assert str(ids.shared_region) not in {field.id for field in result.conformed_dimensions}
        assert result.fact_groups == surface.grouping.fact_groups
        warnings = [record for record in caplog.records if record.msg.startswith("Field surface omitted")]
        assert len(warnings) == 1
        assert warnings[0].args[:3] == ("conformed dimension", str(ids.model), str(ids.shared_region))


async def test_unjoined_complete_hierarchies_are_proved_separately(monkeypatch):
    """A refused combined projection cannot hide two usable whole hierarchies."""
    from shared.db.models import ModelTable, ModelColumn
    from shared.security.predicate_compiler import Principal
    from src.api import routes
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True, special=True, grouped=False)
        campaign_hierarchy = uuid.uuid4()
        async with factory() as db:
            db.add(ModelTable(id=ids.campaign, model_id=ids.model, source_id=ids.source,
                table_type="dim_detail", physical_name=f"{schema}.dim_campaign",
                alias="dim_campaign", display_name="Campaign"))
            await db.flush()
            db.add(ModelColumn(id=ids.c_camp_name, model_table_id=ids.campaign,
                column_name="campaign_name", data_type="text"))
            db.add(HierarchyDefinition(id=campaign_hierarchy, model_id=ids.model,
                name="Campaign", type="explicit", dimension_kind="entity"))
            await db.flush()
            db.add(HierarchyLevel(hierarchy_id=campaign_hierarchy, ordinal=0, name="Name",
                key_attribute_id=ids.c_camp_name, key_attribute_source="physical_column"))
            await db.commit()
            version = uuid.uuid4()
            db.add(ModelVersion(id=version, model_id=ids.model, version_number=3,
                snapshot_json=await snapshot_model(ids.model, db), summary="unjoined hierarchy", created_by="test"))
            await db.flush()
            model = await db.get(Model, ids.model)
            model.deployed_version_id = version
            model.deploy_epoch += 1
            await db.commit()
        async def explain(names):
            async with factory() as db:
                db.info["tenant_id"] = _TENANT
                user = _user(*_ADMIN)
                return await routes._handle_explain(routes.ExecuteRequest(model_id=str(ids.model),
                    raw_query='SELECT '+', '.join(f'"{name}"' for name in names)+' FROM "fieldcompatmodel"',
                    protocol="jdbc", force_route="source"), db,
                    principal=Principal.from_current_user(user), current_user=user,
                    include_bound_field_surface=True, include_trace=False)
        with pytest.raises(routes.HTTPException) as error:
            await explain(["Merchant.Merchant", "Campaign.Name"])
        assert error.value.status_code in (403, 422)
        for name in ("Merchant.Merchant", "Campaign.Name"):
            assert (await explain([name])).requested_dimensions == [name]
        surface = await read_surface(factory, ids)
        assert {str(ids.good_hierarchy), str(campaign_hierarchy)} <= set(surface.hierarchies)
