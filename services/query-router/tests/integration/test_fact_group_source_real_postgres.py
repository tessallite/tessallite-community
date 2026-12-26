"""No-column questions use the selected deployed group's source and population."""
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete, select, text

from shared.db.models import (
    DataSource, Dimension, FactGroup, FactGroupTableBinding, Join, Measure, Model, ModelColumn,
    ModelTable, Project, ProjectConnection, RowSecurityRule,
    UserDefinedAttribute, UserDefinedAttributeColumnRef,
)
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.runtime import close_runtime_database
from _fact_group_questions_fixture import execute, publish
from _field_surface_fixture import seed_groups
from test_field_compatibility_persona_surface_real_postgres import (
    _isolated_schema, _real_encrypted_credentials,
)

pytestmark = [
    pytest.mark.integration, pytest.mark.asyncio,
    pytest.mark.real_snapshot_resolver, pytest.mark.real_population_resolvers,
]


@pytest_asyncio.fixture(autouse=True)
async def runtime_lifecycle():
    yield
    await close_runtime_database()


async def test_deployed_parallel_relationships_refuse_only_queries_that_need_them():
    """Bug-14077. Source and raw queries must not guess the intended relationship."""
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True)
        async with factory() as db:
            first = (await db.execute(select(Join).where(Join.model_id == ids.model))).scalar_one()
            first_id = first.id
            second_id = uuid4()
            db.add(Join(
                id=second_id, model_id=ids.model,
                left_table_id=ids.region, right_table_id=ids.payment,
                left_column_id=ids.c_reg_code, right_column_id=ids.c_pay_merchant,
                join_type="right", cardinality="one_to_many",
            ))
            await db.commit()
        await publish(factory, ids)

        for sql, route in (
            ("SELECT region_name, SUM(amount) FROM fieldcompatmodel GROUP BY region_name", "source"),
            ("SELECT SUM(amount) FROM fieldcompatmodel WHERE region_name = 'North'", None),
            ("SELECT region_name, merchant FROM fieldcompatmodel", "raw"),
        ):
            with pytest.raises(HTTPException) as refused:
                await execute(factory, ids, sql, force_route=route)
            assert refused.value.status_code == 422
            assert "Ambiguous join path" in refused.value.detail
            assert str(first_id) in refused.value.detail
            assert str(second_id) in refused.value.detail

        result = await execute(factory, ids, "SELECT SUM(amount) AS total FROM fieldcompatmodel")
        assert len(result.rows) == 1
        assert Decimal(str(result.rows[0]["total"])) == Decimal("30.75")


async def _seed(factory, schema):
    ids = SimpleNamespace(project=uuid4(), model=uuid4(), groups=[], connections=[])
    async with factory() as db:
        await acquire_model_definition_lock(db, ids.model)
        db.add(Project(id=ids.project, slug="two-sources", display_name="Two sources"))
        db.add(Model(
            id=ids.model, project_id=ids.project, slug="two_source_model",
            display_name="Two-source model", seed="two-sources",
        ))
        await db.flush()
        for name, count in (("sales", 3), ("returns", 5)):
            connection, source, table, column, group = (uuid4() for _ in range(5))
            ids.groups.append(group)
            ids.connections.append(connection)
            await db.execute(text(f'CREATE TABLE "{schema}"."{name}" (value integer NOT NULL)'))
            await db.execute(text(f'INSERT INTO "{schema}"."{name}" SELECT generate_series(1, :count)'),
                             {"count": count})
            db.add(ProjectConnection(
                id=connection, project_id=ids.project, display_name=name,
                connection_type="postgresql", encrypted_credentials=_real_encrypted_credentials(),
                config={"schema": schema},
            ))
            db.add(DataSource(
                id=source, model_id=ids.model, project_connection_id=connection,
                source_type="postgresql", display_name=name, default_schema=schema, config={},
            ))
            await db.flush()
            db.add(ModelTable(
                id=table, model_id=ids.model, source_id=source, table_type="fact",
                physical_name=f"{schema}.{name}", alias=name, display_name=name,
            ))
            db.add(FactGroup(id=group, model_id=ids.model, name=name, slug=name))
            await db.flush()
            db.add(ModelColumn(id=column, model_table_id=table, column_name="value", data_type="integer"))
            db.add(FactGroupTableBinding(fact_group_id=group, model_table_id=table))
            await db.flush()
            db.add(Measure(model_id=ids.model, name=f"{name}_value", source_column_id=column))
        await db.commit()
    await publish(factory, ids)
    return ids


@pytest.mark.parametrize("selected_index", [0, 1])
async def test_count_on_each_single_source_group_uses_its_connection_and_rows(monkeypatch, selected_index):
    from src.api import routes

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        chosen_connections = []
        real_execute = routes.execute_on_connection

        async def record_connection(*args, **kwargs):
            chosen_connections.append(args[1].id)
            return await real_execute(*args, **kwargs)

        monkeypatch.setattr('src.execution.dispatcher.execute_on_connection', record_connection)
        result = await execute(
            factory, ids, 'SELECT COUNT(*) AS rows FROM two_source_model',
            fact_group_id=ids.groups[selected_index],
        )
        assert result.rows == [{"rows": (3, 5)[selected_index]}]
        assert result.route_type == "source"
        assert chosen_connections == [ids.connections[selected_index]]


async def test_count_without_a_group_does_not_guess_between_distinct_populations():
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, 'SELECT COUNT(*) AS rows FROM two_source_model')
        assert refused.value.status_code == 422


async def _single_source_model_with_later_unused_registration(factory, schema, *, calc_mode, default_agg="sum"):
    """A deployed physical graph on A; source B is registered afterwards."""
    ids = await _seed(factory, schema)
    async with factory() as db:
        await acquire_model_definition_lock(db, ids.model)
        unused = (await db.execute(select(ModelTable).where(
            ModelTable.model_id == ids.model, ModelTable.alias == "returns",
        ))).scalar_one()
        unused_source = unused.source_id
        await db.execute(delete(FactGroupTableBinding).where(FactGroupTableBinding.fact_group_id.in_(ids.groups)))
        await db.execute(delete(FactGroup).where(FactGroup.id.in_(ids.groups)))
        await db.execute(delete(Measure).where(Measure.model_id == ids.model, Measure.name == "returns_value"))
        await db.execute(delete(ModelColumn).where(ModelColumn.model_table_id == unused.id))
        await db.delete(unused)
        await db.flush()
        await db.execute(delete(DataSource).where(DataSource.id == unused_source))
        sales = (await db.execute(select(ModelTable).where(
            ModelTable.model_id == ids.model, ModelTable.alias == "sales",
        ))).scalar_one()
        column = (await db.execute(select(ModelColumn).where(ModelColumn.model_table_id == sales.id))).scalar_one()
        uda = UserDefinedAttribute(model_id=ids.model, table_id=sales.id, name="twice_value",
                                   expression='"value" * 2', output_data_type="integer", validated=True)
        db.add(uda)
        await db.flush()
        db.add(UserDefinedAttributeColumnRef(attribute_id=uda.id, column_id=column.id))
        db.add(Measure(model_id=ids.model, name="cost", measure_type="standard", default_agg="sum",
                       user_defined_attribute_id=uda.id))
        db.add(Measure(model_id=ids.model, name="profit", measure_type="calculated", default_agg=default_agg,
                       calc_agg_mode=calc_mode, expression='measure("sales_value") * measure("cost")'))
        await db.commit()
    await publish(factory, ids)
    async with factory() as db:
        await acquire_model_definition_lock(db, ids.model)
        db.add(DataSource(model_id=ids.model, project_connection_id=ids.connections[1], source_type="postgresql",
                          display_name="unused registration after deploy", default_schema=schema, config={}))
        await db.commit()
    return ids


@pytest.mark.parametrize("calc_mode", ["expression_as_written", "per_row_then_aggregate"])
@pytest.mark.parametrize("default_agg", ["sum", "p50"])
async def test_calculated_only_query_ignores_an_unused_later_source(monkeypatch, calc_mode, default_agg):
    """Bug-14081, Bug-14661: bare calculated totals return their defined value."""
    from src.api import routes

    async with _isolated_schema() as (factory, schema):
        ids = await _single_source_model_with_later_unused_registration(
            factory, schema, calc_mode=calc_mode, default_agg=default_agg,
        )
        chosen = []
        owner = routes.execute_on_connection

        async def observe(*args, **kwargs):
            chosen.append(args[1].id)
            return await owner(*args, **kwargs)

        monkeypatch.setattr('src.execution.dispatcher.execute_on_connection', observe)
        if calc_mode == "expression_as_written":
            formula = "SUM(value) * SUM(value * 2)"
        elif default_agg == "p50":
            formula = "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY value * (value * 2))"
        else:
            formula = "SUM(value * (value * 2))"
        async with factory() as db:
            expected = (await db.execute(text(f'SELECT {formula} FROM "{schema}".sales'))).scalar_one()
        result = await execute(
            factory, ids, "SELECT profit FROM two_source_model GROUP BY () HAVING profit > 1",
        )
        assert result.columns == ["profit"]
        assert result.rows == [{"profit": expected}]
        assert result.route_type == "source" and result.receipt_id
        assert chosen == [ids.connections[0]]


@pytest.mark.parametrize("field", ["sales_value", "value"])
async def test_complex_banding_keeps_its_bound_source_with_an_unused_registration(field):
    """Bug-11463: a SUM/JOIN-only model read still identifies its source."""
    async with _isolated_schema() as (factory, schema):
        ids = await _single_source_model_with_later_unused_registration(
            factory, schema, calc_mode="expression_as_written",
        )
        async with factory() as db:
            expected = [dict(row) for row in (await db.execute(text(
                f'SELECT t.band_name, COUNT(*) AS rows, SUM(f.value) AS total FROM "{schema}".sales f '
                "JOIN (VALUES ('low', 1, 2), ('high', 3, 10)) t(band_name, min_amt, max_amt) "
                "ON f.value BETWEEN t.min_amt AND t.max_amt GROUP BY t.band_name ORDER BY MIN(t.min_amt)"
            ))).mappings()]
        sql = (
            f'SELECT t.band_name, COUNT(*) AS rows, SUM(m.{field}) AS total FROM two_source_model m '
            "JOIN (VALUES ('low', 1, 2), ('high', 3, 10)) t(band_name, min_amt, max_amt) "
            f'ON m.{field} BETWEEN t.min_amt AND t.max_amt GROUP BY t.band_name ORDER BY MIN(t.min_amt)')
        if field == "value":
            # Owner decision #247: a source column name is refused in every
            # clause, naming the published field to use (Bug-13638).
            with pytest.raises(HTTPException) as refused:
                await execute(factory, ids, sql)
            assert refused.value.status_code == 422
            assert "Use the published field name 'sales_value'" in str(refused.value.detail)
            return
        result = await execute(factory, ids, sql)
        assert result.rows == expected
        assert result.route_type == "source" and result.receipt_id


@pytest.mark.parametrize("reference, select_star", [
    ('"Region"', False), ('"REGION"', False), ('"Raw_Region"', False), ("RAW_REGION", False),
    ('COALESCE("Region", "REGION")', False), ('"REGION"', True),
])
async def test_mixed_case_expression_keeps_the_bound_field_through_source_execution(reference, select_star):
    """Bug-11935/11938/11939: bound spellings and star fields keep their source values."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.model)
            table = (await db.execute(
                select(ModelTable).where(
                    ModelTable.model_id == ids.model, ModelTable.alias == "sales",
                )
            )).scalar_one()
            await db.execute(text(f'ALTER TABLE "{schema}".sales ADD COLUMN "Raw_Region" text'))
            await db.execute(text(f'UPDATE "{schema}".sales SET "Raw_Region" = \'west\''))
            column = ModelColumn(model_table_id=table.id, column_name="Raw_Region", data_type="text")
            db.add(column)
            await db.flush()
            db.add(Dimension(model_id=ids.model, name="Region", source_column_id=column.id))
            if select_star:
                # A star spanning independent fact groups is correctly refused.
                # This query's declared fields must all belong to sales.
                await db.execute(delete(Measure).where(
                    Measure.model_id == ids.model, Measure.name == "returns_value",
                ))
            await db.commit()
            expected = [dict(row) for row in (await db.execute(
                text(f'SELECT UPPER("Raw_Region") AS label FROM "{schema}".sales')
            )).mappings()]
        await publish(factory, ids)
        sql = f'SELECT {"*, " if select_star else ""}UPPER({reference}) AS label FROM two_source_model'
        assert expected == [{"label": "WEST"}] * 3
        if "raw_region" in reference.casefold():
            # Owner decision #247: the source column name is refused in every
            # clause, naming the published field to use (Bug-13638).
            with pytest.raises(HTTPException) as refused:
                await execute(factory, ids, sql, fact_group_id=ids.groups[0])
            assert refused.value.status_code == 422
            assert "Use the published field name 'Region'" in str(refused.value.detail)
            return
        result = await execute(factory, ids, sql, fact_group_id=ids.groups[0])
        if select_star:
            assert sorted(result.rows, key=lambda row: row["sales_value"]) == [
                {"Region": "west", "sales_value": value, "label": "WEST"}
                for value in (1, 2, 3)
            ]
        else:
            assert result.rows == expected
        assert result.route_type == "source"

@pytest.mark.parametrize("calc_mode", ["expression_as_written", "per_row_then_aggregate"])
async def test_unshown_calculated_measure_having_and_sort_is_private_and_governed(monkeypatch, calc_mode):
    """INT-001: hidden calculated dependencies get their completed grouped value."""
    async with _isolated_schema() as (factory, schema):
        ids = await _single_source_model_with_later_unused_registration(
            factory, schema, calc_mode=calc_mode,
        )
        async with factory() as db:
            sales = (await db.execute(select(ModelTable).where(
                ModelTable.model_id == ids.model, ModelTable.alias == "sales",
            ))).scalar_one()
            group_id = uuid4()
            db.add(FactGroup(id=group_id, model_id=ids.model, name="Sales only", slug="sales_only"))
            await db.flush()
            db.add(FactGroupTableBinding(fact_group_id=group_id, model_table_id=sales.id))
            ids.groups = [group_id]
            await db.execute(text(f'ALTER TABLE "{schema}".sales ADD COLUMN category text'))
            await db.execute(text(f'UPDATE "{schema}".sales SET category = '
                              "CASE WHEN value <= 2 THEN 'Alpha' WHEN value = 3 THEN 'Beta' ELSE 'Gamma' END"))
            await db.execute(
                text(f'INSERT INTO "{schema}".sales (value, category) VALUES (4, :category)'),
                {"category": "Gamma"},
            )
            category_column = ModelColumn(
                model_table_id=sales.id, column_name="category", data_type="text",
            )
            db.add(category_column)
            await db.flush()
            db.add(Dimension(
                model_id=ids.model, name="category", source_column_id=category_column.id,
            ))
            rule_id = uuid4()
            db.add(RowSecurityRule(
                id=rule_id, model_id=ids.model, name="Alpha only", dimension_path="category",
                rule_type="role_predicate", predicate_expression="in('category','Alpha')",
                applies_to_roles=["tenant_admin"], is_enabled=True,
            ))
            await db.commit()
        await publish(factory, ids)
        # First prove grouped selection, Top-N and the explicit WHERE with the
        # tenant policy disabled; enable it separately for the persona check.
        async with factory() as db:
            rule = await db.get(RowSecurityRule, rule_id)
            rule.is_enabled = False
            await db.commit()
        from src.api import routes
        source_sql = []
        execute_source = routes.execute_on_connection

        async def capture_source_sql(sql, *args, **kwargs):
            source_sql.append(sql)
            return await execute_source(sql, *args, **kwargs)

        monkeypatch.setattr('src.execution.dispatcher.execute_on_connection', capture_source_sql)

        # The output inventory excludes profit, but HAVING/ORDER BY consume its
        # completed grouped value. The input WHERE must still determine revenue.
        request = (
            "SELECT category, sales_value AS revenue FROM two_source_model "
            "WHERE category IN ('Alpha', 'Beta') GROUP BY category "
            "HAVING profit > 11 ORDER BY profit DESC, category DESC LIMIT 2"
        )
        expected = (
            [{"category": "Beta", "revenue": 3}, {"category": "Alpha", "revenue": 3}]
            if calc_mode == "expression_as_written"
            else [{"category": "Beta", "revenue": 3}]
        )
        async with factory() as db:
            oracle = [dict(row) for row in (await db.execute(text(
                f'SELECT category, SUM(value) AS revenue FROM "{schema}".sales '
                "WHERE category IN ('Alpha', 'Beta') GROUP BY category "
                f"HAVING {('SUM(value) * SUM(value * 2)' if calc_mode == 'expression_as_written' else 'SUM(value * (value * 2))')} > 11 "
                f"ORDER BY {('SUM(value) * SUM(value * 2)' if calc_mode == 'expression_as_written' else 'SUM(value * (value * 2))')} DESC, category DESC LIMIT 2"
            ))).mappings()]
        assert oracle == expected
        accelerated = await execute(factory, ids, request, fact_group_id=ids.groups[0])
        assert accelerated.route_type == "source"
        assert accelerated.columns == ["category", "revenue"]
        assert accelerated.rows == expected, {"sql": source_sql, "oracle": oracle, "rows": accelerated.rows}
        assert all("profit" not in row for row in accelerated.rows)

        # Row policy remains effective while the calculated value stays private.
        async with factory() as db:
            rule = await db.get(RowSecurityRule, rule_id)
            rule.is_enabled = True
            await db.commit()
        restricted = await execute(
            factory, ids,
            "SELECT category, sales_value AS revenue FROM two_source_model "
            "GROUP BY category HAVING profit > 11 "
            "ORDER BY profit DESC, category DESC LIMIT 2",
            fact_group_id=ids.groups[0],
        )
        assert restricted.columns == ["category", "revenue"]
        assert restricted.rows == (
            [{"category": "Alpha", "revenue": 3}]
            if calc_mode == "expression_as_written" else []
        )
        assert restricted.security_rules_applied == [str(rule_id)]

async def test_legacy_aggregation_aliases_render_from_deployed_snapshot():
    """INT-003: persisted aliases and canonical tokens agree after deployment rehydration."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            sales = (await db.execute(select(ModelTable).where(
                ModelTable.model_id == ids.model, ModelTable.alias == "sales",
            ))).scalar_one()
            value_column = (await db.execute(select(ModelColumn).where(
                ModelColumn.model_table_id == sales.id, ModelColumn.column_name == "value",
            ))).scalar_one()
            await db.execute(text(f'ALTER TABLE "{schema}".sales ADD COLUMN category text'))
            await db.execute(
                text(f'UPDATE "{schema}".sales SET category = CASE WHEN value <= :cutoff '
                     'THEN :alpha ELSE :beta END'),
                {"cutoff": 2, "alpha": "Alpha", "beta": "Beta"},
            )
            category_column = ModelColumn(
                model_table_id=sales.id, column_name="category", data_type="text",
            )
            db.add(category_column)
            await db.flush()
            db.add(Dimension(
                model_id=ids.model, name="category", source_column_id=category_column.id,
            ))
            measures = [
                ("legacy_average", "average"),
                ("canonical_average", "avg"),
                ("legacy_median", "median"),
                ("canonical_p50", "p50"),
                ("canonical_p25", "p25"),
            ]
            db.add_all(Measure(
                model_id=ids.model, name=name, measure_type="standard",
                source_column_id=value_column.id, default_agg=aggregation,
            ) for name, aggregation in measures)
            await db.commit()
        # The source route must consume the persisted deployment snapshot, not
        # an in-memory ORM winner.
        await publish(factory, ids)
        names = [name for name, _aggregation in measures]
        response = await execute(
            factory, ids,
            f"SELECT category, {', '.join(names)} FROM two_source_model "
            "GROUP BY category ORDER BY category",
            fact_group_id=ids.groups[0],
        )
        assert response.route_type == "source"
        assert response.columns == ["category", *names]
        observed = [
            {"category": row["category"], **{
                name: Decimal(str(row[name])) for name in names
            }}
            for row in response.rows
        ]
        assert observed == [
            {"category": "Alpha", "legacy_average": Decimal("1.5"),
             "canonical_average": Decimal("1.5"), "legacy_median": Decimal("1.5"),
             "canonical_p50": Decimal("1.5"), "canonical_p25": Decimal("1.25")},
            {"category": "Beta", "legacy_average": Decimal("3"),
             "canonical_average": Decimal("3"), "legacy_median": Decimal("3"),
             "canonical_p50": Decimal("3"), "canonical_p25": Decimal("3")},
        ]


async def test_execute_json_keeps_large_dimension_keys_exact():
    """Bug-14460: different integer members stay different through JSON."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            sales = (await db.execute(select(ModelTable).where(
                ModelTable.model_id == ids.model, ModelTable.alias == "sales",
            ))).scalar_one()
            await db.execute(text(f'ALTER TABLE "{schema}".sales ADD COLUMN account_id bigint'))
            await db.execute(text(
                f'UPDATE "{schema}".sales SET account_id = CASE value '
                'WHEN 1 THEN -9007199254740993 WHEN 2 THEN 9007199254740993 ELSE value END'
            ))
            column = ModelColumn(model_table_id=sales.id, column_name="account_id", data_type="bigint")
            db.add(column)
            await db.flush()
            db.add(Dimension(model_id=ids.model, name="account", source_column_id=column.id))
            await db.commit()
        await publish(factory, ids)

        for projection, output in [('account AS "Member"', "Member"), ("*", "account")]:
            result = await execute(
                factory, ids, f"SELECT {projection} FROM two_source_model ORDER BY account",
                fact_group_id=ids.groups[0],
            )
            assert [row[output] for row in result.rows] == [-9007199254740993, 3, 9007199254740993]
            wire = result.model_dump(mode="json")
            assert [row[output] for row in wire["rows"]] == ["-9007199254740993", 3, "9007199254740993"]


@pytest.mark.parametrize("selected_index, name, count", [(0, "sales", 3), (1, "returns", 5)])
async def test_selected_group_star_binds_only_that_groups_fields_and_rows(selected_index, name, count):
    """Bug-13031: an explicit group scopes star before binding, without joining facts."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        result = await execute(factory, ids,
            f'SELECT * FROM two_source_model ORDER BY {name}_value',
            fact_group_id=ids.groups[selected_index])
        assert result.columns == [f"{name}_value"]
        assert result.rows == [{f"{name}_value": value} for value in range(1, count + 1)]
        assert result.route_type == "source"
        # Pocket authoring uses Validate, which must prepare the same namespace
        # as Execute rather than selecting the group after a full star bind.
        from src.api import routes
        from shared.security.predicate_compiler import Principal
        from test_field_compatibility_persona_surface_real_postgres import _user
        user = _user("tenant_admin")
        async with factory() as db:
            validated = await routes._handle_validate(routes.ExecuteRequest(
                model_id=str(ids.model), raw_query="SELECT * FROM two_source_model",
                protocol="jdbc", fact_group_id=str(ids.groups[selected_index])), db,
                principal=Principal.from_current_user(user), current_user=user)
        assert validated.ok, validated.errors
        assert validated.requested_measures == [f"{name}_value"]


@pytest.mark.parametrize("sql", [
    "SELECT returns_value FROM two_source_model",
    "SELECT sales_value FROM two_source_model WHERE returns_value > 0 OR sales_value > 0",
    "SELECT sales_value + returns_value AS mixed FROM two_source_model",
])
async def test_selected_group_cannot_bind_another_groups_field(sql):
    """Bug-13031: explicit, raw-predicate and expression reads share the scoped namespace."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, sql, fact_group_id=ids.groups[0])
        assert refused.value.status_code in {403, 422}
