"""Governed question execution over three real, independently seeded facts."""
from __future__ import annotations

import uuid

from sqlalchemy import delete, text
from fastapi import Response

from shared.db.models import FactGroupDimensionBinding, FactGroupTableBinding, Join, Model, ModelVersion, Persona, Measure, ProjectCrossModelRecipe
from shared.model_snapshot.serialiser import snapshot_model
from shared.security.predicate_compiler import Principal
from src.api import query_cache, routes
from src.semantic.snapshot_resolver import invalidate, reset_request_pins
from _field_surface_fixture import seed_groups
from test_field_compatibility_persona_surface_real_postgres import _TENANT, _user


async def publish(factory, ids):
    async with factory() as db:
        model = await db.get(Model, ids.model)
        version = ModelVersion(id=uuid.uuid4(), model_id=ids.model,
                               version_number=int(model.deploy_epoch) + 10,
                               snapshot_json=await snapshot_model(ids.model, db),
                               summary="question fixture", created_by="test")
        db.add(version)
        await db.flush()
        model.deployed_version_id = version.id
        model.deploy_epoch += 1
        await db.commit()
    invalidate(ids.model)
    reset_request_pins()
    query_cache._cache.clear()


async def seed_questions(factory, schema):
    ids = await seed_groups(factory, schema)
    async with factory() as db:
        db.add_all([
            FactGroupTableBinding(fact_group_id=ids.target_group, model_table_id=ids.region),
            Join(model_id=ids.model, left_table_id=ids.target, right_table_id=ids.region,
                 left_column_id=ids.c_target_region, right_column_id=ids.c_reg_code,
                 join_type="left", cardinality="many_to_one",
                 population_participation="preserve_base_rows", population_participation_source="manual"),
        ])
        await db.execute(delete(FactGroupDimensionBinding).where(
            FactGroupDimensionBinding.conformed_dimension_id == ids.shared_region))
        db.add_all([FactGroupDimensionBinding(model_id=ids.model, fact_group_id=group,
            dimension_id=dim, conformed_dimension_id=ids.shared_region)
            for group, dim in ((ids.payment_group, ids.d_region_code),
                               (ids.refund_group, ids.d_refund_region),
                               (ids.target_group, ids.d_target_region))])
        await db.execute(text(f'INSERT INTO "{schema}".dim_region VALUES '
                              "('E', 'East', 'Sami'), ('W', 'West', 'Nadia')"))
        await db.execute(text(f'INSERT INTO "{schema}".fact_payment VALUES '
                              "('N', 'Alpha', 9.50, 0), ('E', 'Gamma', 30, 3)"))
        await db.execute(text(f'INSERT INTO "{schema}".fact_refund VALUES '
                              "('S', 4), ('W', 5)"))
        await db.execute(text(f'INSERT INTO "{schema}".fact_target VALUES '
                              "('N', 25), ('S', 0), ('W', 10)"))
        await db.commit()
    await publish(factory, ids)
    return ids


async def execute(factory, ids, sql, *, persona_id=None, force_route="source", fact_group_id=None,
                  model_personas=None, roles=("tenant_admin",), dialect=None, include_hidden=False,
                  relation_aliases=None, tenant_id=_TENANT):
    user = _user(*roles)
    user.tenant_id = tenant_id
    reset_request_pins()
    async with factory() as db:
        db.info["tenant_id"] = tenant_id
        persona = await db.get(Persona, uuid.UUID(persona_id)) if persona_id else None
        # Keep the public query orchestration, binding, source execution,
        # receipt and runtime workarea real. Only HTTP transport is absent.
        result = await routes._handle_execute(
            routes.ExecuteRequest(model_id=str(ids.model), raw_query=sql,
                                  protocol="jdbc", client_kind="agent", force_route=force_route,
                                  dialect=dialect, relation_aliases=relation_aliases or {},
                                  include_hidden=include_hidden,
                                  persona_id=persona_id,
                                  **({"fact_group_id": str(fact_group_id)} if fact_group_id else {}),
                                  **({"model_personas": model_personas} if model_personas else {})),
            db, user_identity=user.email, principal=Principal.from_current_user(user),
            current_user=user, tenant_id=tenant_id, persona=persona, persona_id=persona_id,
        )
        assert not isinstance(result, Response)
        return result


async def add_gap(factory, ids):
    left, right = str(uuid.uuid4()), str(uuid.uuid4())
    program = {"kind": "composite_measure", "operands": [
        {"id": operand, "name": name, "model_id": str(ids.model), "fact_group_id": str(group),
         "measure_ids": [str(measure)], "dimension_bindings": []}
        for operand, name, group, measure in ((left, "actual", ids.payment_group, ids.m_amount),
                                             (right, "target", ids.target_group, ids.m_target))],
        "combine": {"op": "sub", "args": [
            {"ref": {"operand_id": left, "measure_id": str(ids.m_amount)}},
            {"ref": {"operand_id": right, "measure_id": str(ids.m_target)}}]},
        "output": {"shape": "measure", "alignment": [],
                   "columns": [{"name": "gap", "data_type": "numeric", "source": None}]}}
    async with factory() as db:
        recipe = ProjectCrossModelRecipe(id=uuid.uuid4(), project_id=ids.project,
            name="composite:gap", parameters=[], steps=[], semantic_program=program)
        db.add(recipe)
        await db.flush()
        ids.m_gap = uuid.uuid4()
        db.add(Measure(id=ids.m_gap, model_id=ids.model, name="gap", measure_type="composite",
            data_type="numeric", default_agg="sum", semantic_program_id=recipe.id))
        await db.commit()
    await publish(factory, ids)


async def retire_question_workareas():
    """Release the working tables these tests leave, as the composite tests do for theirs."""
    import test_phase3_composite_scalar_real_postgres as composite

    tenant = composite._TENANT
    composite._TENANT = _TENANT
    try:
        await composite._retire_generations()
    finally:
        composite._TENANT = tenant
