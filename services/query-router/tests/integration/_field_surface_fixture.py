"""Three deployed groups with distinct conformed bindings and a shared measure."""
from __future__ import annotations

import uuid

from sqlalchemy import delete, text

from shared.db.models import (
    ConformedDimension, Dimension, FactGroup, FactGroupDimensionBinding, FactGroupTableBinding,
    HierarchyDefinition, HierarchyLevel, Measure, Model, ModelColumn, ModelTable,
    ModelVersion, UserDefinedAttribute,
)
from shared.model_snapshot.serialiser import snapshot_model
from test_field_compatibility_persona_surface_real_postgres import _seed


async def seed_groups(factory, schema, *, single=False, width=0, special=False, distinct=False,
                      refused_field=None, disconnected_dimensions=False, malformed=None, grouped=True, uncovered_dimension=False):
    if refused_field == "measure" and width < 1:
        raise ValueError("The refused calculated measure needs a wide scalar neighbour")
    ids = await _seed(factory, schema, two_facts=not single)
    async with factory() as db:
        if single and not grouped:
            pass  # one fact table and no declared fact group
        elif single:
            db.add(FactGroup(id=ids.payment_group, model_id=ids.model,
                             name="Payments", slug="payments"))
            await db.flush()
            db.add_all([FactGroupTableBinding(fact_group_id=ids.payment_group, model_table_id=table)
                        for table in (ids.payment, ids.region)])
        else:
            for key in ("target", "target_group", "c_target_region", "c_target_amount",
                        "d_target_region", "d_refund_region", "m_target", "m_shared"):
                setattr(ids, key, uuid.uuid4())
            await db.execute(text(f'CREATE TABLE "{schema}"."fact_target" '
                                  '(region_code text, target_amount numeric)'))
            db.add(ModelTable(id=ids.target, model_id=ids.model, source_id=ids.source,
                              table_type="fact", physical_name=f"{schema}.fact_target",
                              alias="fact_target", display_name="Targets"))
            db.add(FactGroup(id=ids.target_group, model_id=ids.model,
                             name="Targets", slug="targets"))
            await db.flush()
            db.add_all([
                ModelColumn(id=ids.c_target_region, model_table_id=ids.target,
                            column_name="region_code", data_type="text"),
                ModelColumn(id=ids.c_target_amount, model_table_id=ids.target,
                            column_name="target_amount", data_type="numeric"),
            ])
            await db.flush()
            db.add_all([
                Dimension(id=ids.d_target_region, model_id=ids.model, name="target_region",
                          source_column_id=ids.c_target_region),
                Dimension(id=ids.d_refund_region, model_id=ids.model, name="refund_region",
                          source_column_id=ids.c_ref_region),
                Measure(id=ids.m_target, model_id=ids.model, name="target_amount",
                        source_column_id=ids.c_target_amount, measure_type="standard",
                        data_type="numeric", default_agg="sum"),
                Measure(id=ids.m_shared, model_id=ids.model, name="region_count",
                        source_column_id=ids.c_reg_code, measure_type="standard",
                        data_type="integer", default_agg="count"),
                FactGroupTableBinding(fact_group_id=ids.target_group, model_table_id=ids.target),
            ])
            await db.flush()
            # Each group has its own field, not a spelling-based association.
            await db.execute(delete(FactGroupDimensionBinding).where(
                FactGroupDimensionBinding.fact_group_id == ids.refund_group))
            db.add_all([
                FactGroupDimensionBinding(model_id=ids.model, fact_group_id=group,
                                          dimension_id=dimension, conformed_dimension_id=ids.shared_region)
                for group, dimension in ((ids.refund_group, ids.d_refund_region),
                                         (ids.target_group, ids.d_target_region))
            ])
        if distinct or special:
            ids.m_distinct = uuid.uuid4()
            db.add(Measure(id=ids.m_distinct, model_id=ids.model,
                name="amount_count" if special else "merchant_count",
                source_column_id=ids.c_pay_amount if special else ids.c_pay_merchant, measure_type="standard",
                data_type="integer", default_agg="count_distinct"))
        ids.wide_dimensions = []
        for index in range(width):
            dimension_id = uuid.uuid4()
            ids.wide_dimensions.append(dimension_id)
            db.add(Dimension(id=dimension_id, model_id=ids.model, name=f"merchant_{index:03}",
                             source_column_id=ids.c_pay_merchant))
            db.add(Measure(model_id=ids.model, name=f"amount_{index:03}",
                           source_column_id=ids.c_pay_amount, measure_type="standard",
                           data_type="numeric", default_agg="sum",
                           semi_additive_behavior="last_non_empty" if refused_field == "measure" and index == 0 else None))
        if refused_field:
            ids.refused_field = uuid.uuid4()
            if refused_field == "dimension":
                # Declared physical lineage schedules it in Payments, but
                # its own expression is refused by the real source renderer.
                db.add(Dimension(id=ids.refused_field, model_id=ids.model, name="refused_dimension",
                                 calc_expression="(", calc_expression_tables=[str(ids.payment)]))
            else:
                # The scalar neighbour's explicit SUM still binds, but the
                # owner refuses a calculation over its balance semantics.
                db.add(Measure(id=ids.refused_field, model_id=ids.model, name="refused_measure",
                    expression='measure("amount_000")', measure_type="calculated",
                    data_type="numeric", default_agg="sum"))
        if disconnected_dimensions:
            ids.refused_field = uuid.uuid4()
            db.add(ModelTable(id=ids.campaign, model_id=ids.model, source_id=ids.source,
                table_type="fact",
                physical_name=f"{schema}.dim_campaign", alias="dim_campaign", display_name="Campaign"))
            await db.flush()
            db.add(ModelColumn(id=ids.c_camp_name, model_table_id=ids.campaign,
                               column_name="campaign_name", data_type="text"))
            db.add(FactGroupTableBinding(fact_group_id=ids.payment_group, model_table_id=ids.campaign))
            await db.flush()
            # Group membership is a scope, never a stored query anchor. Each
            # island binds alone; projecting both islands is refused.
            db.add(Dimension(id=ids.refused_field, model_id=ids.model, name="refused_dimension",
                             source_column_id=ids.c_camp_name))
        if uncovered_dimension:
            # Declared in the model but outside every fact group. Scheduling
            # must not retry this impossible pairing for every native measure.
            db.add(ModelTable(id=ids.campaign, model_id=ids.model, source_id=ids.source,
                table_type="dim_detail", physical_name=f"{schema}.dim_campaign",
                alias="dim_campaign", display_name="Campaign"))
            await db.flush()
            db.add(ModelColumn(id=ids.c_camp_name, model_table_id=ids.campaign,
                column_name="campaign_name", data_type="text"))
            await db.flush()
            db.add(Dimension(id=ids.d_campaign, model_id=ids.model, name="campaign",
                source_column_id=ids.c_camp_name))
        if malformed in ("dimension", "both"):
            ids.orphan_dimension = uuid.uuid4()
            db.add(Dimension(id=ids.orphan_dimension, model_id=ids.model, name="orphan_dimension",
                             source_column_id=None))
        if malformed in ("measure", "both"):
            ids.orphan_measure = uuid.uuid4()
            db.add(Measure(id=ids.orphan_measure, model_id=ids.model, name="orphan_measure",
                           source_column_id=None, measure_type="standard", data_type="numeric", default_agg="sum"))
        if malformed in ("binding", "both"):
            ids.calculated_dimension, ids.bad_conformed, ids.bad_binding = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            db.add(Dimension(id=ids.calculated_dimension, model_id=ids.model, name="calculated_region",
                             calc_expression="'constant'", calc_expression_tables=[str(ids.payment)]))
            db.add(ConformedDimension(id=ids.bad_conformed, project_id=ids.project,
                                     name="calculated_conformance", display_name="Calculated conformance"))
            await db.flush()
            db.add(FactGroupDimensionBinding(id=ids.bad_binding, model_id=ids.model,
                fact_group_id=ids.payment_group, dimension_id=ids.calculated_dimension,
                conformed_dimension_id=ids.bad_conformed))
        if special:
            ids.m_quantile = uuid.uuid4()
            db.add(Measure(id=ids.m_quantile, model_id=ids.model, name="amount_p50",
                source_column_id=ids.c_pay_amount, measure_type="standard",
                data_type="numeric", default_agg="p50"))
            for key in ("bad_attribute", "bad_dimension", "good_hierarchy", "partial_hierarchy",
                        "bad_hierarchy", "variant", "variant_neighbour"):
                setattr(ids, key, uuid.uuid4())
            hidden = await db.get(ModelColumn, ids.c_pay_merchant)
            hidden.is_hidden = True
            db.add(UserDefinedAttribute(id=ids.bad_attribute, model_id=ids.model,
                table_id=ids.payment, name="invalid_attribute", expression="'invalid'",
                output_data_type="text", validated=True))
            await db.flush()
            db.add(Dimension(id=ids.bad_dimension, model_id=ids.model, name="invalid_dimension",
                             user_defined_attribute_id=ids.bad_attribute))
            db.add(Measure(id=ids.variant, model_id=ids.model, name="amount_ytd",
                measure_type="standard", default_agg="sum", source_column_id=ids.c_pay_amount,
                data_type="numeric", variant_kind="ytd", variant_of_measure_id=ids.m_amount))
            db.add(Measure(id=ids.variant_neighbour, model_id=ids.model, name="fee_ytd",
                measure_type="standard", default_agg="sum", source_column_id=ids.c_pay_fee,
                data_type="numeric", variant_kind="ytd", variant_of_measure_id=ids.m_fee))
            if not single:
                ids.shared_variant = uuid.uuid4()
                db.add(Measure(id=ids.shared_variant, model_id=ids.model, name="region_count_ytd",
                    measure_type="standard", default_agg="count", source_column_id=ids.c_reg_code,
                    data_type="integer", variant_kind="ytd", variant_of_measure_id=ids.m_shared))
            for hierarchy, name in ((ids.good_hierarchy, "Merchant"),
                                    (ids.partial_hierarchy, "Region"), (ids.bad_hierarchy, "Invalid")):
                db.add(HierarchyDefinition(id=hierarchy, model_id=ids.model, name=name,
                                           type="explicit", dimension_kind="entity"))
            await db.flush()
            for hierarchy, ordinal, name, key, source in (
                (ids.good_hierarchy, 0, "Merchant", ids.c_pay_merchant, "physical_column"),
                (ids.partial_hierarchy, 0, "Name", ids.c_reg_name, "physical_column"),
                (ids.partial_hierarchy, 1, "Manager", ids.c_reg_manager, "physical_column"),
                (ids.bad_hierarchy, 0, "Broken", ids.bad_attribute, "user_defined_attribute"),
            ):
                db.add(HierarchyLevel(hierarchy_id=hierarchy, ordinal=ordinal, name=name,
                                      key_attribute_id=key, key_attribute_source=source))
        await db.commit()
    async with factory() as db:
        ids.version = uuid.uuid4()
        snapshot = await snapshot_model(ids.model, db)
        db.add(ModelVersion(id=ids.version, model_id=ids.model, version_number=2,
                            snapshot_json=snapshot, summary="group surface fixture", created_by="test"))
        await db.flush()
        model = await db.get(Model, ids.model)
        model.deployed_version_id = ids.version
        model.deploy_epoch += 1
        await db.commit()
    return ids
