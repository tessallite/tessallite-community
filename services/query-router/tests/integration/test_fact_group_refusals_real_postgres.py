"""The fixed refusal for measures asked by dimensions they do not go with."""
import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete, text

from shared.db.models import FactGroupDimensionBinding, ModelColumn
from shared.db.runtime import close_runtime_database
from _fact_group_questions_fixture import retire_question_workareas, execute, seed_questions, publish, add_gap
from test_field_compatibility_persona_surface_real_postgres import _isolated_schema, _add_persona

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.real_snapshot_resolver]


@pytest_asyncio.fixture(autouse=True)
async def runtime_lifecycle():
    yield
    await retire_question_workareas()
    await close_runtime_database()


@pytest.mark.parametrize("composition", ["composite_measure", "separate_fact_groups"])
@pytest.mark.parametrize("use_in_filter", [False, True], ids=["grouping", "filter"])
async def test_composition_binds_shared_dimensions_before_planning(composition, use_in_filter):
    import uuid

    from shared.db.models import Persona
    from shared.security.predicate_compiler import Principal
    from src.api import routes
    from src.semantic.snapshot_resolver import reset_request_pins
    from test_field_compatibility_persona_surface_real_postgres import _TENANT, _user

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        included_measures = [ids.m_amount, ids.m_target]
        measures = "SUM(amount), SUM(target_amount)"
        if composition == "composite_measure":
            await add_gap(factory, ids)
            included_measures.append(ids.m_gap)
            measures = "SUM(gap)"
        persona_id = await _add_persona(
            factory, ids,
            included_measure_ids=[str(measure) for measure in included_measures],
            included_dimension_ids=[str(ids.d_region_name)],
        )
        user = _user("tenant_admin")
        principal = Principal.from_current_user(user)
        refusals = []
        for field in ("shared_region", "not_a_field"):
            if use_in_filter:
                sql = (f"SELECT region_name, {measures} FROM fieldcompatmodel "
                       f"WHERE {field} = 'N' GROUP BY region_name")
            else:
                sql = f"SELECT {field}, {measures} FROM fieldcompatmodel GROUP BY {field}"
            with pytest.raises(HTTPException) as execution:
                await execute(factory, ids, sql, persona_id=persona_id)
            async with factory() as db:
                reset_request_pins()
                db.info["tenant_id"] = _TENANT
                persona = await db.get(Persona, uuid.UUID(persona_id))
                request = routes.ExecuteRequest(
                    model_id=str(ids.model), raw_query=sql, protocol="jdbc",
                    persona_id=persona_id, force_route="source",
                )
                with pytest.raises(HTTPException) as explanation:
                    await routes._handle_explain(
                        request, db, principal=principal, current_user=user,
                        persona=persona, persona_id=persona_id,
                    )
                validation = await routes._handle_validate(
                    request, db, principal=principal, current_user=user,
                    persona=persona, persona_id=persona_id,
                )
            assert not validation.ok
            assert field not in str(validation.errors)
            refusals.append((execution.value.status_code, execution.value.detail,
                             explanation.value.status_code, explanation.value.detail,
                             validation.errors))
        assert refusals[0] == refusals[1]
        status, detail, explain_status, explain_detail, errors = refusals[0]
        assert status == explain_status == 403
        assert detail == explain_detail
        assert detail["error_code"] == "OBJECT_NOT_AVAILABLE"
        assert errors == [detail["message"]]


@pytest.mark.parametrize("measures, dimensions, text, pairs", [
    ("SUM(amount), SUM(refund_amount)", "merchant",
     "The measures refund_amount are not available by the dimensions merchant in model Field compatibility model.",
     [{"measure_name": "refund_amount", "dimension_name": "merchant"}]),
    ("SUM(amount), SUM(refund_amount), SUM(target_amount)", "merchant, refund_region, region_name",
     "The measures amount, refund_amount, target_amount are not available by the dimensions merchant, refund_region in model Field compatibility model.",
     [{"measure_name": "amount", "dimension_name": "refund_region"},
      {"measure_name": "refund_amount", "dimension_name": "merchant"},
      {"measure_name": "target_amount", "dimension_name": "merchant"},
      {"measure_name": "target_amount", "dimension_name": "refund_region"}]),
])
async def test_fixed_refusal_names_only_offending_pairs(measures, dimensions, text, pairs):
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, f'SELECT {dimensions}, {measures} FROM fieldcompatmodel GROUP BY {dimensions}')
        assert refused.value.status_code == 422
        assert refused.value.detail == {"message": text, "error_type": "measures_not_available_by_dimensions", "offending_pairs": pairs}


async def test_a_measure_without_the_shared_field_is_empty_beside_one_that_has_it():
    """Bug-14047, Bug-14425: an unbound Budget is empty and actuals equal the source.

    Asked alone by that field, the measure is still refused: there is nothing to show it by.
    """
    from decimal import Decimal

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            await db.execute(delete(FactGroupDimensionBinding).where(FactGroupDimensionBinding.fact_group_id == ids.target_group))
            await db.commit()
            await db.execute(text("SET TRANSACTION READ ONLY"))
            source_actuals = (await db.execute(text(
                f'SELECT region_code AS shared_region, SUM(amount) AS amount FROM "{schema}".fact_payment '
                'GROUP BY region_code ORDER BY region_code'
            ))).mappings().all()
        await publish(factory, ids)
        answer = await execute(factory, ids, 'SELECT shared_region, SUM(amount) AS amount, SUM(target_amount) AS target_amount '
                                             'FROM fieldcompatmodel GROUP BY shared_region ORDER BY shared_region')
        assert source_actuals == [
            {"shared_region": "E", "amount": Decimal("30")},
            {"shared_region": "N", "amount": Decimal("10.50") + Decimal("9.50")},
            {"shared_region": "S", "amount": Decimal("20.25")},
        ]
        assert answer.rows == [{**row, "target_amount": None} for row in source_actuals]
        # A filter its group cannot apply leaves the measure empty, never unfiltered.
        filtered = await execute(factory, ids, "SELECT region_name, SUM(amount) AS amount, SUM(target_amount) AS target_amount "
                                               "FROM fieldcompatmodel WHERE shared_region = 'N' GROUP BY region_name")
        assert filtered.rows == [
            {"region_name": "North", "amount": Decimal("20"), "target_amount": None},
        ]
        # A filter-only field still applies when the measures are totals and
        # the unbound measure is the first output.
        totals = await execute(factory, ids, "SELECT SUM(target_amount) AS target_amount, SUM(amount) AS amount "
                                             "FROM fieldcompatmodel WHERE shared_region = 'N'")
        assert totals.rows == [{"target_amount": None, "amount": Decimal("20")}]
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, 'SELECT shared_region, SUM(target_amount) FROM fieldcompatmodel GROUP BY shared_region')
        assert refused.value.status_code == 422
        assert refused.value.detail["message"] == "The measures target_amount are not available by the dimensions shared_region in model Field compatibility model."


async def test_a_field_the_persona_does_not_hold_is_never_named_by_the_refusal():
    """It is answered exactly like a name the model does not have."""
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        persona = await _add_persona(factory, ids,
            included_measure_ids=[str(ids.m_amount), str(ids.m_target), str(ids.m_refund)],
            included_dimension_ids=[str(ids.d_region_name)])
        answers = {}
        for field in ("merchant", "not_a_field"):
            with pytest.raises(HTTPException) as refused:
                await execute(factory, ids, f'SELECT {field}, SUM(amount), SUM(refund_amount), SUM(target_amount) FROM fieldcompatmodel GROUP BY {field}', persona_id=persona)
            detail = refused.value.detail
            assert "measures_not_available_by_dimensions" not in str(detail)
            answers[field] = (refused.value.status_code, str(detail).replace(field, "<name>"))
        assert answers["merchant"] == answers["not_a_field"]


        await add_gap(factory, ids)
        persona = await _add_persona(
            factory, ids, included_measure_ids=[str(ids.m_amount)],
            included_dimension_ids=[str(ids.d_merchant)],
        )
        for query in (
            "SELECT merchant, SUM({field}) FROM fieldcompatmodel GROUP BY merchant",
            "SELECT merchant, SUM(amount), SUM({field}) FROM fieldcompatmodel GROUP BY merchant",
            "SELECT SUM(amount + 1), SUM({field}) FROM fieldcompatmodel",
        ):
            answers = []
            for field in ("gap", "target_amount", "not_a_measure"):
                with pytest.raises(HTTPException) as refused:
                    await execute(factory, ids, query.format(field=field), persona_id=persona)
                answers.append((refused.value.status_code, refused.value.detail))
            assert answers[0] == answers[1] == answers[2]
            assert answers[0][1]["error_code"] == "OBJECT_NOT_AVAILABLE"


async def test_explicitly_hidden_column_and_unknown_column_have_the_same_refusal():
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            column = await db.get(ModelColumn, ids.c_pay_merchant)
            column.is_hidden = True
            column.hidden_reason = "manual"
            await db.commit()
        await publish(factory, ids)
        restricted = await _add_persona(factory, ids, included_measure_ids=[str(ids.m_amount)])
        for persona in (None, restricted):
            errors = []
            for field in ("merchant", "not_a_field"):
                with pytest.raises(HTTPException) as refused:
                    await execute(factory, ids, f"SELECT {field} FROM fieldcompatmodel", persona_id=persona)
                errors.append((refused.value.status_code, refused.value.detail))
            assert errors[0] == errors[1]


async def test_composite_refusal_names_the_asked_measure_not_its_parts():
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        await add_gap(factory, ids)
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, 'SELECT merchant, SUM(gap) FROM fieldcompatmodel GROUP BY merchant')
        assert refused.value.status_code == 422
        assert refused.value.detail["message"] == "The measures gap are not available by the dimensions merchant in model Field compatibility model."
        assert "target_amount" not in str(refused.value.detail)


@pytest.mark.parametrize("question, sentence", [
    ("SELECT region_name, SUM(amount), SUM(refund_amount) FROM fieldcompatmodel "
     "WHERE merchant = 'a' OR refund_region = 'N' GROUP BY region_name",
     "A question across fact groups supports filters joined by AND, grouping by fields, ordering and one "
     "calculated column. It does not support OR between filters, DISTINCT, ranking or window functions, "
     "subtotals, an expression as a grouping field or SELECT *."),
    ("SELECT region_name, COUNT(DISTINCT merchant), SUM(refund_amount) FROM fieldcompatmodel GROUP BY region_name",
     'No fact group of model "Field compatibility model" holds every field of this question together. '
     "Ask with the model's measures and plain fields."),
])
async def test_other_refusals_across_groups_are_plain_sentences(question, sentence):
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, question)
        assert refused.value.status_code == 422
        detail = refused.value.detail
        assert (detail["message"] if isinstance(detail, dict) else detail) == sentence


async def test_an_unknown_grouping_field_is_refused_by_binding():
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, "SELECT nowhere, SUM(amount), SUM(refund_amount) "
                          "FROM fieldcompatmodel GROUP BY nowhere")
        assert refused.value.status_code == 422
        assert refused.value.detail == {
            "message": "Unknown column: 'nowhere' in model 'fieldcompatmodel'",
            "sqlstate": "42703",
        }


async def test_a_measure_is_refused_by_a_field_finer_than_the_level_its_group_is_held_at():
    """A monthly target has no value of its own by day; by month it is answered."""
    from decimal import Decimal
    from shared.db.models import Dimension

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            (await db.get(Dimension, ids.d_target_region)).time_grain = "month"  # on the Targets fact table
            (await db.get(Dimension, ids.d_region_name)).time_grain = "day"  # on the table every group reaches
            await db.commit()
        await publish(factory, ids)
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, 'SELECT region_name, SUM(target_amount) FROM fieldcompatmodel GROUP BY region_name')
        assert refused.value.status_code == 422
        assert refused.value.detail["message"] == (
            "The measures target_amount are not available by the dimensions region_name in model Field compatibility model.")
        held = await execute(factory, ids, 'SELECT target_region, SUM(target_amount) AS target_amount FROM fieldcompatmodel GROUP BY target_region ORDER BY target_region')
        assert held.rows == [{"target_region": "N", "target_amount": Decimal("25")},
                             {"target_region": "S", "target_amount": Decimal("0")},
                             {"target_region": "W", "target_amount": Decimal("10")}]
        # A group with no date field of its own is not restricted.
        other = await execute(factory, ids, 'SELECT region_name, SUM(refund_amount) AS refund_amount FROM fieldcompatmodel GROUP BY region_name ORDER BY region_name')
        assert other.rows == [{"region_name": "North", "refund_amount": Decimal("3")},
                              {"region_name": "South", "refund_amount": Decimal("4")},
                              {"region_name": "West", "refund_amount": Decimal("5")}]


async def test_a_hierarchy_level_finer_than_the_groups_level_is_refused_like_the_plain_field():
    import uuid

    from shared.db.models import Dimension, HierarchyDefinition, HierarchyLevel

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        hierarchy = uuid.uuid4()
        async with factory() as db:
            (await db.get(Dimension, ids.d_target_region)).time_grain = "month"
            db.add(HierarchyDefinition(id=hierarchy, model_id=ids.model, name="Calendar",
                                       type="explicit", dimension_kind="time"))
            await db.flush()
            db.add(HierarchyLevel(hierarchy_id=hierarchy, ordinal=0, name="Day", time_unit="day",
                                  key_attribute_id=ids.c_reg_name, key_attribute_source="physical_column"))
            await db.commit()
        await publish(factory, ids)
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, 'SELECT "Calendar.Day", SUM(target_amount) FROM fieldcompatmodel GROUP BY "Calendar.Day"')
        assert refused.value.status_code == 422
        # The same fixed refusal as for the plain field, naming the level as it was asked.
        assert refused.value.detail == {
            "message": "The measures target_amount are not available by the dimensions Calendar.Day "
                       "in model Field compatibility model.",
            "error_type": "measures_not_available_by_dimensions",
            "offending_pairs": [{"measure_name": "target_amount", "dimension_name": "Calendar.Day"}],
        }
        # The same level is answered for a group that is not held at a coarser level.
        other = await execute(factory, ids, 'SELECT "Calendar.Day", SUM(refund_amount) AS refund FROM fieldcompatmodel '
                                            'GROUP BY "Calendar.Day" ORDER BY "Calendar.Day"')
        assert [row["refund"] for row in other.rows] == [3, 4, 5]


async def test_the_fixed_refusal_is_given_when_personas_are_chosen_per_model():
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        await add_gap(factory, ids)  # the model holds a composite measure
        persona = await _add_persona(factory, ids,
            included_measure_ids=[str(ids.m_amount), str(ids.m_refund)],
            included_dimension_ids=[str(ids.d_merchant), str(ids.d_refund_region), str(ids.d_region_name)])
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, 'SELECT merchant, SUM(amount), SUM(refund_amount) FROM fieldcompatmodel GROUP BY merchant',
                          persona_id=persona, model_personas={str(ids.model): persona})
        assert refused.value.detail["message"] == (
            "The measures refund_amount are not available by the dimensions merchant in model Field compatibility model.")


async def test_a_calculated_field_shared_by_fact_groups_is_refused_in_words_not_with_a_server_error():
    import uuid

    from shared.db.models import Dimension

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            db.add(Dimension(id=uuid.uuid4(), model_id=ids.model, name="region_bucket",
                             calc_expression="UPPER(region_name)", calc_expression_tables=[str(ids.region)]))
            await db.commit()
        await publish(factory, ids)
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, 'SELECT region_bucket, SUM(amount), SUM(refund_amount) FROM fieldcompatmodel GROUP BY region_bucket')
        assert refused.value.status_code == 422
        assert refused.value.detail["message"] == (
            'The field "region_bucket" cannot be used across the asked fact groups in model '
            '"Field compatibility model". Use a field that every asked fact group holds.')


async def test_a_day_rolled_up_to_the_groups_own_level_is_answered_and_the_day_itself_is_refused():
    """Monthly targets by a calendar day are refused; by the month or the year of that day they are answered."""
    import uuid
    from decimal import Decimal

    from shared.db.models import Dimension, ModelColumn
    from sqlalchemy import text

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        column = uuid.uuid4()
        async with factory() as db:
            await db.execute(text(f'ALTER TABLE "{schema}".dim_region ADD COLUMN opened_on date'))
            for code, day in (("N", "2025-01-15"), ("S", "2025-01-20"), ("W", "2025-02-10"), ("E", "2025-03-01")):
                await db.execute(text(f'UPDATE "{schema}".dim_region SET opened_on = DATE \'{day}\' WHERE region_code = \'{code}\''))
            db.add(ModelColumn(id=column, model_table_id=ids.region, column_name="opened_on",
                               data_type="date", is_nullable=True, is_primary_key=False))
            await db.flush()
            db.add(Dimension(id=uuid.uuid4(), model_id=ids.model, name="opened_on",
                             source_column_id=column, time_grain="day"))
            (await db.get(Dimension, ids.d_target_region)).time_grain = "month"  # the level Targets are held at
            await db.commit()
        await publish(factory, ids)
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, 'SELECT opened_on, SUM(target_amount) FROM fieldcompatmodel GROUP BY opened_on')
        assert refused.value.status_code == 422
        assert refused.value.detail["message"] == (
            "The measures target_amount are not available by the dimensions opened_on in model Field compatibility model.")
        month = await execute(factory, ids, "SELECT DATE_TRUNC('month', opened_on) AS period, SUM(target_amount) AS target "
                                            "FROM fieldcompatmodel GROUP BY DATE_TRUNC('month', opened_on) ORDER BY 1")
        assert [(str(row["period"])[:7], row["target"]) for row in month.rows] == [
            ("2025-01", Decimal("25")), ("2025-02", Decimal("10"))]
        year = await execute(factory, ids, "SELECT DATE_TRUNC('year', opened_on) AS period, SUM(target_amount) AS target "
                                           "FROM fieldcompatmodel GROUP BY DATE_TRUNC('year', opened_on)")
        assert [(str(row["period"])[:4], row["target"]) for row in year.rows] == [("2025", Decimal("35"))]
        # Bug-11315: a day beside its month is still a breakdown by day, in either order and written bare.
        fixed = "The measures target_amount are not available by the dimensions opened_on in model Field compatibility model."
        day, month_of = "DATE_TRUNC('day', opened_on)", "DATE_TRUNC('month', opened_on)"
        for first, second in ((day, month_of), (month_of, day), ("opened_on", month_of), (month_of, "opened_on")):
            with pytest.raises(HTTPException) as mixed:
                await execute(factory, ids, f"SELECT {first} AS a, {second} AS b, SUM(target_amount) AS target "
                                            f"FROM fieldcompatmodel GROUP BY {first}, {second}")
            assert mixed.value.status_code == 422, (first, second)
            assert mixed.value.detail["message"] == fixed, (first, second)
