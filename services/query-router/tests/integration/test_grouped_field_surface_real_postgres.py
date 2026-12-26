"""Governed field lists and their fact-group grouping on PostgreSQL."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import uuid

import pytest

from shared.db.models import Model, Persona
from src.api import routes
from _field_surface_fixture import seed_groups
from test_field_compatibility_persona_surface_real_postgres import (
    _ADMIN, _NORTH, _TENANT, _add_persona, _catalogue_client, _isolated_schema, _user,
    _seed,
)

import src.api.query_explain as qr_query_explain

pytestmark = [pytest.mark.integration, pytest.mark.asyncio,
              pytest.mark.real_snapshot_resolver, pytest.mark.real_population_resolvers]


@pytest.mark.parametrize("hidden_reason", ["manual", "join"])
async def test_conformed_alias_executes_only_with_approved_backing_field(hidden_reason):
    """Bug-11940: the alias cannot grant access its backing dimension lacks."""
    from shared.db.models import Dimension, FactGroupDimensionBinding, Measure, ModelColumn, data_tag_columns
    from shared.db.runtime import close_runtime_database
    from sqlalchemy import select, text
    from _fact_group_questions_fixture import execute, publish

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema)
        technical_id = uuid.uuid4()
        date_id = uuid.uuid4()
        async with factory() as db:
            column = await db.get(ModelColumn, ids.c_pay_region)
            column.is_hidden, column.hidden_reason = True, hidden_reason
            await db.execute(text(f'ALTER TABLE "{schema}".fact_payment ADD COLUMN order_date date'))
            date_key = ModelColumn(
                model_table_id=ids.payment, column_name="order_date", data_type="date",
                is_hidden=True, hidden_reason=hidden_reason,
            )
            db.add(date_key)
            await db.flush()
            db.add(Dimension(id=date_id, model_id=ids.model, source_column_id=date_key.id,
                             name="OrderDate", is_time_dim=True))
            await db.execute(data_tag_columns.insert().values(tag_id=ids.tag, model_column_id=ids.c_pay_region))
            bindings = (await db.execute(select(FactGroupDimensionBinding).where(
                FactGroupDimensionBinding.fact_group_id == ids.payment_group))).scalars().all()
            for binding in bindings:
                binding.dimension_id = ids.d_region_code
            db.add(Measure(
                model_id=ids.model, name="payment_region_count", source_column_id=ids.c_pay_region,
                data_type="bigint", measure_type="standard", default_agg="count",
            ))
            db.add(Persona(id=technical_id, model_id=ids.model, name="Technical", slug="technical",
                           is_builtin_technical=True, includes_hidden_columns=True))
            await db.commit()
        await publish(factory, ids)
        persona_id = await _add_persona(factory, ids, included_dimension_ids=[str(ids.d_region_code)])
        withheld_id = await _add_persona(factory, ids, included_dimension_ids=[str(date_id)])
        cls_id = await _add_persona(factory, ids, restricted_tag=True)
        try:
            async with factory() as db:
                deployed_version = str((await db.get(Model, ids.model)).deployed_version_id)
            request = {
                "model_id": str(ids.model),
                "expected_deployed_version_id": deployed_version,
                "include_join_key_fields": True,
                "require_verdicts": True,
                "statements": [
                    f'SELECT "{name}" FROM fieldcompatmodel LIMIT 0'
                    for name in ("region_code", "payment_region_count", "OrderDate")
                ],
            }
            async with _catalogue_client(factory) as client:
                response = await client.post("/api/v1/explain/batch", json=request)
            assert response.status_code == 200, response.text
            expected = [
                {"name": "region_code", "kind": "dimension", "id": str(ids.d_region_code), "data_type": "text"},
                {"name": "payment_region_count", "kind": "measure", "data_type": "text", "default_agg": "count"},
                {"name": "OrderDate", "kind": "dimension", "id": str(date_id),
                 "data_type": "date", "is_time_dim": True},
            ] if hidden_reason == "join" else [None, None, None]
            assert response.json() == {
                "verdicts": [field is not None for field in expected], "join_key_fields": expected,
            }

            if hidden_reason == "join":
                async with _catalogue_client(factory) as client:
                    for caller, field in ((persona_id, expected[0]), (withheld_id, None), (cls_id, None)):
                        response = await client.post("/api/v1/explain/batch", json={
                            **request, "persona_id": caller, "statements": request["statements"][:1],
                        })
                        assert response.status_code == 200, response.text
                        assert response.json() == {
                            "verdicts": [field is not None], "join_key_fields": [field],
                        }
                filtered = await execute(
                    factory, ids,
                    "SELECT SUM(amount) AS total FROM fieldcompatmodel WHERE region_code IN ('N', 'S')",
                    persona_id=persona_id, roles=_NORTH,
                )
                async with factory() as db:
                    north_total = await db.scalar(text(
                        f"""SELECT SUM(amount) FROM "{schema}".fact_payment WHERE region_code = 'N'"""
                    ))
                assert filtered.rows == [{"total": north_total}]

            for field in ("region_code", "shared_region"):
                sql = f'SELECT "{field}", SUM(amount) AS total FROM fieldcompatmodel GROUP BY "{field}"'
                if hidden_reason == "manual":
                    with pytest.raises(routes.HTTPException) as failure:
                        await execute(factory, ids, sql)
                    assert failure.value.status_code == 422
                else:
                    result = await execute(factory, ids, sql)
                    assert {row[field] for row in result.rows} == {"N", "S"}
                result = await execute(factory, ids, sql, persona_id=str(technical_id))
                async with factory() as db:
                    oracle = (await db.execute(text(
                        f'SELECT r.region_code, SUM(p.amount) FROM "{schema}".fact_payment p '
                        f'JOIN "{schema}".dim_region r ON p.region_code = r.region_code GROUP BY r.region_code'
                    ))).all()
                assert sorted((row[field], row["total"]) for row in result.rows) == sorted(tuple(row) for row in oracle)
        finally:
            await close_runtime_database()


async def test_sql_uses_published_fields_and_relation_namespace():
    """Bug-13638 / Bug-17700 and Bug-13636 / Bug-17701."""
    from unittest.mock import AsyncMock, patch

    from shared.catalog_naming import build_catalog_name, jdbc_adapter_relation_name
    from shared.db.models import Dimension, Project
    from shared.db.runtime import close_runtime_database
    from _fact_group_questions_fixture import execute, publish

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True, grouped=False)
        async with factory() as db:
            dimension = await db.get(Dimension, ids.d_merchant)
            dimension.name = "Merchant Name"
            model = await db.get(Model, ids.model)
            project = await db.get(Project, ids.project)
            slug, project_slug = model.slug, project.slug
            await db.commit()
        await publish(factory, ids)
        qualified = f'"{project_slug}".{slug}'
        catalogue = build_catalog_name(_TENANT, project_slug, slug)
        adapter = jdbc_adapter_relation_name(slug, "fact_payment")
        clauses = [
            ('SELECT {field} AS result FROM {table} ORDER BY 1', ["Alpha", "Beta"]),
            ("SELECT COUNT(*) AS result FROM {table} WHERE {field} = 'Alpha'", [1]),
            ("SELECT COUNT(*) AS result FROM {table} WHERE UPPER({field}) = 'ALPHA'", [1]),
            ("SELECT COUNT(*) AS result FROM {table} GROUP BY {field} ORDER BY 1", [1, 1]),
            ("SELECT COUNT({field}) AS result FROM {table}", [2]),
            ("SELECT COUNT(*) AS result FROM {table} HAVING COUNT({field}) > 0", [2]),
            ("SELECT amount AS result FROM {table} ORDER BY {field}", [10.5, 20.25]),
        ]
        try:
            for statement, values in clauses:
                with pytest.raises(routes.HTTPException) as failure:
                    await execute(factory, ids, statement.format(field="merchant", table=slug))
                assert failure.value.status_code == 422
                assert "Use the published field name 'Merchant Name'" in str(failure.value.detail)
                result = await execute(
                    factory, ids, statement.format(field='"Merchant Name"', table=slug),
                )
                assert result.rows == [{"result": value} for value in values]

            statements = [
                'SELECT "Merchant Name" FROM {table} ORDER BY 1',
                'SELECT a."Merchant Name" FROM (SELECT m.*, 1 AS flag FROM {table} m) a ORDER BY 1',
                f'WITH {slug} AS (SELECT "Merchant Name" FROM {{table}}) '
                f'SELECT "Merchant Name" FROM {slug} ORDER BY 1',
            ]
            references = (
                slug, qualified, f'"{_TENANT}".{qualified}', f'"{catalogue}".{qualified}',
                f'"{project_slug}".{adapter}',
            )
            for statement in statements:
                for table in references:
                    result = await execute(factory, ids, statement.format(table=table))
                    assert result.rows == [{"Merchant Name": "Alpha"}, {"Merchant Name": "Beta"}]

            shadowed = (
                f"WITH {slug} AS (SELECT 'local' AS label) "
                f'SELECT m."Merchant Name", {slug}.label FROM {qualified} m '
                f'CROSS JOIN {slug} ORDER BY 1'
            )
            result = await execute(factory, ids, shadowed)
            assert result.rows == [
                {"Merchant Name": "Alpha", "label": "local"},
                {"Merchant Name": "Beta", "label": "local"},
            ]

            executor = AsyncMock(side_effect=AssertionError("a refused query must not execute"))
            with patch("src.api.routed_execution.execute_routed_query", executor):
                for statement in statements:
                    for table in (f'other_project.{slug}', f'other_tenant.{qualified}'):
                        with pytest.raises(routes.HTTPException) as failure:
                            await execute(factory, ids, statement.format(table=table))
                        assert failure.value.status_code == 422
                        assert "does not match the namespace" in str(failure.value.detail)
            executor.assert_not_awaited()
        finally:
            await close_runtime_database()


async def test_model_ordinals_are_refused_but_query_output_aliases_execute():
    """Bug-11941: model-table aliases never expose its hidden first column."""
    from shared.db.models import ModelColumn
    from shared.db.runtime import close_runtime_database
    from _fact_group_questions_fixture import execute, publish

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True, grouped=False)
        async with factory() as db:
            column = await db.get(ModelColumn, ids.c_pay_region)
            column.is_hidden, column.hidden_reason = True, "manual"
            await db.commit()
        await publish(factory, ids)
        for name in ("x", "merchant"):
            for sql in (
                f'SELECT m.{name} FROM fieldcompatmodel AS m({name})',
                f'WITH q AS (SELECT m.{name} FROM fieldcompatmodel AS m({name})) SELECT {name} FROM q',
            ):
                with pytest.raises(routes.HTTPException) as failure:
                    await execute(factory, ids, sql)
                assert failure.value.status_code == 422
                assert "Column-alias lists on model tables" in str(failure.value.detail)
        try:
            for sql in (
                'WITH q(x) AS (SELECT merchant FROM fieldcompatmodel) SELECT x FROM q',
                'SELECT q.x FROM (SELECT merchant FROM fieldcompatmodel) AS q(x)',
                'WITH fieldcompatmodel AS (SELECT merchant FROM fieldcompatmodel) '
                'SELECT q.x FROM fieldcompatmodel AS q(x)',
                'SELECT m.merchant AS x FROM fieldcompatmodel m CROSS JOIN (VALUES (1)) AS v(n)',
            ):
                result = await execute(factory, ids, sql)
                assert {row["x"] for row in result.rows} == {"Alpha", "Beta"}
        finally:
            await close_runtime_database()


@pytest.mark.parametrize("sql", [
    "WITH q AS (SELECT merchant AS exposed FROM fieldcompatmodel) "
    "SELECT exposed AS merchant FROM q",
    "SELECT exposed AS merchant FROM "
    "(SELECT merchant AS exposed FROM fieldcompatmodel) q",
    "SELECT region_name FROM fieldcompatmodel ORDER BY merchant",
    "SELECT p.merchant AS exposed FROM fieldcompatmodel p",
])
async def test_execute_refuses_hidden_source_reads_despite_query_aliases(sql):
    """Bug-11708: execute cannot disclose a hidden input through a CTE rename."""
    from fastapi import HTTPException
    from shared.db.models import Dimension, ModelColumn
    from sqlalchemy import text
    from _fact_group_questions_fixture import execute, publish

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True, grouped=False)
        async with factory() as db:
            column = await db.get(ModelColumn, ids.c_pay_merchant)
            column.is_hidden = True
            column.hidden_reason = "manual"
            # Same spelling on another source table is a different identity.
            # It must not authorize the qualified payment-table read above.
            other_column = uuid.uuid4()
            await db.execute(text(f'ALTER TABLE "{schema}".dim_region ADD COLUMN merchant text'))
            db.add(ModelColumn(id=other_column, model_table_id=ids.region,
                column_name="merchant", data_type="text"))
            await db.flush()
            db.add(Dimension(model_id=ids.model, name="other_merchant", source_column_id=other_column))
            await db.commit()
        await publish(factory, ids)
        with pytest.raises(HTTPException) as failure:
            await execute(factory, ids, sql)
        assert failure.value.status_code == 422
        assert failure.value.detail["sqlstate"] == "42703"
        assert "merchant" not in failure.value.detail["message"]


async def test_execute_sorts_visible_values_by_an_alias_named_like_a_hidden_field():
    """Bug-11708: PostgreSQL ORDER BY uses this SELECT's output alias."""
    from shared.db.models import ModelColumn
    from shared.db.runtime import close_runtime_database
    from _fact_group_questions_fixture import execute, publish

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True, grouped=False)
        async with factory() as db:
            column = await db.get(ModelColumn, ids.c_pay_merchant)
            column.is_hidden = True
            column.hidden_reason = "manual"
            await db.commit()
        await publish(factory, ids)
        try:
            result = await execute(factory, ids,
                "SELECT region_name AS merchant FROM fieldcompatmodel ORDER BY merchant DESC")
            assert [row["merchant"] for row in result.rows] == ["South", "North"]
            result = await execute(factory, ids,
                "WITH q AS (SELECT region_name AS merchant FROM fieldcompatmodel) "
                "SELECT merchant FROM q ORDER BY merchant")
            assert [row["merchant"] for row in result.rows] == ["North", "South"]
        finally:
            await close_runtime_database()


@pytest.mark.parametrize("input_dialect", ["postgres", "bigquery", "snowflake", "redshift", "spark", "tsql"])
async def test_complex_star_keeps_the_bound_projection_in_every_input_dialect(input_dialect):
    """Bug-11857: a window must not expand the physical source's hidden star."""
    import sqlglot
    from sqlalchemy import delete, text
    from shared.db.models import Dimension, Measure, ModelColumn
    from shared.db.runtime import close_runtime_database
    from _fact_group_questions_fixture import execute, publish

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True, grouped=False)
        technical_id = uuid.uuid4()
        async with factory() as db:
            # One visible measure and one explicitly hidden dimension, over
            # source rows whose secret values are independently observable.
            await db.execute(delete(Measure).where(Measure.model_id == ids.model, Measure.id != ids.m_amount))
            await db.execute(delete(Dimension).where(Dimension.model_id == ids.model, Dimension.id != ids.d_merchant))
            column = await db.get(ModelColumn, ids.c_pay_merchant)
            column.is_hidden, column.hidden_reason = True, "manual"
            db.add(Persona(id=technical_id, model_id=ids.model, name="Technical", slug="technical",
                           is_builtin_technical=True, includes_hidden_columns=True))
            await db.commit()
            oracle = (await db.execute(text(
                f'SELECT amount, merchant FROM "{schema}".fact_payment ORDER BY amount'
            ))).all()
        await publish(factory, ids)
        sql = sqlglot.parse_one(
            'SELECT *, ROW_NUMBER() OVER (ORDER BY amount) AS rn FROM "fieldcompatmodel"',
            read="postgres").sql(dialect=input_dialect)
        try:
            ordinary = await execute(factory, ids, sql, dialect=input_dialect)
            assert ordinary.columns == ["amount", "rn"]
            assert sorted((r["amount"], r["rn"]) for r in ordinary.rows) == [
                (r[0], index) for index, r in enumerate(oracle, 1)]
            technical = await execute(factory, ids, sql, dialect=input_dialect, persona_id=str(technical_id))
            assert set(technical.columns) == {"amount", "merchant", "rn"}
            assert sorted((r["amount"], r["merchant"]) for r in technical.rows) == [tuple(r) for r in oracle]
        finally:
            await close_runtime_database()


async def read_surface(factory, ids, *, persona_id=None, group=None, roles=_ADMIN,
                       clear=True, user=None):
    if clear:
        routes._field_surface_cache.clear()
    async with factory() as db:
        db.info["tenant_id"] = _TENANT
        return (await routes.persona_field_surface(
            db, current_user=user or _user(*roles), model=await db.get(Model, ids.model),
            persona=await db.get(Persona, uuid.UUID(persona_id)) if persona_id else None,
            fact_group_id=str(group) if group else None,
        ))[0]


async def test_hidden_metadata_follows_the_deployed_bound_surface():
    """Bug-11745: effective source curation crosses the real owner boundary."""
    from shared.db.models import ModelColumn, ModelVersion
    from shared.model_snapshot.serialiser import snapshot_model
    from src.semantic.snapshot_resolver import invalidate

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True)
        technical = uuid.uuid4()
        async with factory() as db:
            db.add(Persona(id=technical, model_id=ids.model, name="Technical", slug="technical",
                           is_builtin_technical=True, includes_hidden_columns=True))
            for column_id in (ids.c_pay_amount, ids.c_pay_merchant):
                (await db.get(ModelColumn, column_id)).is_hidden = True
            await db.flush()
            (await db.get(ModelVersion, ids.version)).snapshot_json = await snapshot_model(ids.model, db)
            await db.commit()
        invalidate(ids.model)
        business = await read_surface(factory, ids)
        assert str(ids.m_amount) not in business.measures
        assert str(ids.m_amount) not in business.hidden_measures
        assert str(ids.d_merchant) not in business.hidden_dimensions
        surface = await read_surface(factory, ids, persona_id=str(technical))
        assert str(ids.m_amount) in surface.measures
        assert str(ids.m_amount) in surface.hidden_measures
        assert str(ids.d_merchant) in surface.dimensions
        assert str(ids.d_merchant) in surface.hidden_dimensions
        assert set(surface.hidden_measures) <= set(surface.measures)
        assert set(surface.hidden_dimensions) <= set(surface.dimensions)


async def compare(factory, ids, monkeypatch, **scope):
    """Read the governed field list and count the checks behind it."""
    owner = routes._handle_explain
    checks = 0

    async def counted(*args, **kwargs):
        nonlocal checks
        checks += 1
        return await owner(*args, **kwargs)

    with monkeypatch.context() as counting:
        counting.setattr(qr_query_explain, "_handle_explain", counted)
        surface = await read_surface(factory, ids, **scope)
    return surface, None, (checks,)


# (one fact group only, chosen group, caller) -> measures, dimensions, mode, groups listed.
# The persona is allowed amount, merchant_count, merchant and region_name.
EXPECTED = {
    (False, 'none', 'all'): (
        ['amount', 'fee', 'merchant_count', 'net', 'refund_amount', 'region_count', 'target_amount'],
        ['merchant', 'refund_region', 'region_code', 'region_manager', 'region_name', 'target_region'],
        'multiple', ['Payments', 'Refunds', 'Targets']),
    (False, 'none', 'persona'): (
        ['amount', 'merchant_count'],
        ['merchant', 'region_name'],
        'single', ['Payments']),
    (False, 'payments', 'all'): (
        ['amount', 'fee', 'merchant_count', 'net', 'region_count'],
        ['merchant', 'region_code', 'region_manager', 'region_name'],
        'chosen', ['Payments']),
    (False, 'payments', 'persona'): (
        ['amount', 'merchant_count'],
        ['merchant', 'region_name'],
        'chosen', ['Payments']),
    (False, 'refunds', 'all'): (
        ['refund_amount', 'region_count'],
        ['refund_region', 'region_manager', 'region_name'],
        'chosen', ['Refunds']),
    (False, 'refunds', 'persona'): (
        [],
        ['region_name'],
        'chosen', []),
    (False, 'targets', 'all'): (
        ['target_amount'],
        ['target_region'],
        'chosen', ['Targets']),
    (False, 'targets', 'persona'): (
        [],
        [],
        'chosen', []),
    (True, 'none', 'all'): (
        ['amount', 'fee', 'merchant_count', 'net'],
        ['merchant', 'region_code', 'region_manager', 'region_name'],
        'single', ['Payments']),
    (True, 'none', 'persona'): (
        ['amount', 'merchant_count'],
        ['merchant', 'region_name'],
        'single', ['Payments']),
    (True, 'payments', 'all'): (
        ['amount', 'fee', 'merchant_count', 'net'],
        ['merchant', 'region_code', 'region_manager', 'region_name'],
        'chosen', ['Payments']),
    (True, 'payments', 'persona'): (
        ['amount', 'merchant_count'],
        ['merchant', 'region_name'],
        'chosen', ['Payments']),
}


@pytest.mark.parametrize("single", [False, True])
async def test_field_lists_by_persona_and_group(monkeypatch, single):
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=single, distinct=True)
        persona = await _add_persona(factory, ids,
            included_measure_ids=[str(ids.m_amount), str(ids.m_distinct)],
            included_dimension_ids=[str(ids.d_merchant), str(ids.d_region_name)])
        groups = {"none": None, "payments": ids.payment_group}
        if not single:
            groups |= {"refunds": ids.refund_group, "targets": ids.target_group}
        for label, choice in groups.items():
            for who, persona_id in (("all", None), ("persona", persona)):
                surface, _, _ = await compare(factory, ids, monkeypatch, persona_id=persona_id, group=choice)
                got = (sorted(surface.measure_names), sorted(surface.dimension_names), surface.grouping.mode,
                       sorted(group.name for group in surface.grouping.fact_groups))
                assert got == EXPECTED[(single, label, who)]


async def test_bug_11238_an_unlisted_distinct_count_does_not_take_its_dimension_away(monkeypatch):
    """merchant_count counts the merchant column and is outside the persona's
    measures; the listed dimension merchant stays, in the list and in a query."""
    from shared.db.runtime import close_runtime_database
    from _fact_group_questions_fixture import execute, publish
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True, distinct=True)
        persona = await _add_persona(factory, ids,
            included_measure_ids=[str(ids.m_amount)],
            included_dimension_ids=[str(ids.d_merchant), str(ids.d_region_name)])
        surface, _, _ = await compare(factory, ids, monkeypatch, persona_id=persona)
        assert sorted(surface.dimension_names) == ["merchant", "region_name"]
        assert sorted(surface.measure_names) == ["amount"]
        await publish(factory, ids)
        try:
            result = await execute(
                factory, ids, "SELECT merchant, SUM(amount) AS amount FROM fieldcompatmodel "
                "GROUP BY merchant ORDER BY merchant", persona_id=persona)
        finally:
            # An executed query opens the runtime database on this test's event
            # loop; leave none behind for the next test's loop.
            await close_runtime_database()
        assert [row["merchant"] for row in result.rows] == ["Alpha", "Beta"]


async def test_private_groups_and_conformed_mapping(monkeypatch):
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema)
        hidden_group = await _add_persona(factory, ids,
            included_measure_ids=[str(ids.m_amount), str(ids.m_target)], included_dimension_ids=[])
        hidden_binding = await _add_persona(factory, ids,
            included_dimension_ids=[str(ids.d_region_name), str(ids.d_target_region)],
            included_measure_ids=[str(ids.m_amount), str(ids.m_refund), str(ids.m_target)])
        surface, _, _ = await compare(factory, ids, monkeypatch, persona_id=hidden_group)
        grouping = surface.grouping.model_dump_json()
        assert "Refunds" not in grouping and str(ids.refund_group) not in grouping
        assert str(ids.shared_region) not in surface.dimensions
        surface, _, _ = await compare(factory, ids, monkeypatch, persona_id=hidden_binding)
        assert len(surface.grouping.fact_groups) == 3
        conformed = surface.grouping.conformed_dimensions[0]
        assert {binding.fact_group_id for binding in conformed.bindings} == {str(ids.payment_group), str(ids.target_group)}
        assert {(binding.fact_group_id, binding.dimension.id, binding.dimension.name) for binding in conformed.bindings} == {
            (str(ids.payment_group), str(ids.d_region_name), "region_name"),
            (str(ids.target_group), str(ids.d_target_region), "target_region"),
        }
        assert conformed.data_type == "TEXT"
        full, _, _ = await compare(factory, ids, monkeypatch)
        assert {group.id for group in full.grouping.fact_groups if str(ids.m_shared) in [m.id for m in group.measures]} == {
            str(ids.payment_group), str(ids.refund_group)}


async def test_same_persona_live_row_security_stays_governed(monkeypatch):
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema)
        persona = await _add_persona(factory, ids)
        from shared.security.predicate_compiler import Principal, compile_row_security, has_active_rules
        async with factory() as db:
            policy = await compile_row_security(ids.model, Principal.from_current_user(_user(*_NORTH)), db)
            assert has_active_rules(policy)
        admin, _, _ = await compare(factory, ids, monkeypatch, persona_id=persona)
        north, _, _ = await compare(factory, ids, monkeypatch, persona_id=persona, roles=_NORTH)
        # This fixture gives each fact its own region_code. Row security is
        # applied per fact group (Bug-11305), so the shared-region scalar is
        # answered for the restricted caller too, each group under the rules
        # that bind in it.
        assert str(ids.m_shared) in admin.measures and str(ids.m_shared) in north.measures


async def test_checks_follow_groups_not_fields_and_callers_agree(monkeypatch):
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, width=24, uncovered_dimension=True)
        surface, _, checks = await compare(factory, ids, monkeypatch)
        assert str(ids.d_campaign) not in surface.dimensions
        assert checks[0] == 9  # 27 measures and 28 dimensions in Payments; the old loop made 106
        routes._field_surface_cache.clear()
        callers = [_user(*_ADMIN) for _ in range(4)]
        for index, user in enumerate(callers):
            user.email = f"caller{index}@fieldcompat.test"
        answers = await asyncio.gather(*(read_surface(factory, ids, clear=False, user=user) for user in callers))
        assert all(answer == surface for answer in answers)
        assert not routes._field_surface_locks


@pytest.mark.parametrize("family", ["dimension", "measure"])
async def test_one_refused_field_keeps_healthy_neighbours(monkeypatch, family):
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, width=24, refused_field=family, distinct=True)
        surface, _, _ = await compare(factory, ids, monkeypatch)
        assert str(ids.refused_field) not in getattr(surface, f"{family}s")
        assert str(ids.m_distinct) in surface.measures
        assert str(ids.m_distinct) not in surface.dimensions
        async with factory() as db:
            shape = await routes.resolve_deployed_shape(await db.get(Model, ids.model), db)
            expected_order = [str(field.id) for field in shape.measures if str(field.id) in surface.measures]
        assert surface.measures == expected_order
        assert {str(ids.m_amount), str(ids.m_fee), str(ids.m_net)} <= set(surface.measures)
        assert {str(ids.d_merchant), str(ids.d_region_name)} <= set(surface.dimensions)
        payments = next(group for group in surface.grouping.fact_groups if group.id == str(ids.payment_group))
        assert len(payments.measures) >= 27
        assert len(payments.dimensions) == 28



async def test_bug11084_real_router_answer_drives_model_service_matrix(monkeypatch):
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema)
        for group in (None, ids.refund_group):
            surface = await read_surface(factory, ids, group=group)
            process = await asyncio.create_subprocess_exec(
                sys.executable, str(Path(__file__).with_name("_consume_group_surface.py")),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await process.communicate(json.dumps({
                "schema": schema, "project": str(ids.project), "surface": surface.model_dump(mode="json"),
            }).encode())
            assert process.returncode == 0, stderr.decode()
            matrix = json.loads(stdout)
            refund = matrix["measures"][str(ids.m_refund)]
            assert str(ids.d_merchant) not in refund["compatible_dimension_ids"]
            assert str(ids.d_region_name) in refund["compatible_dimension_ids"]
            if not group:
                shared = matrix["measures"][str(ids.m_shared)]
                assert str(ids.d_merchant) in shared["compatible_dimension_ids"]
                assert str(ids.d_refund_region) in shared["compatible_dimension_ids"]


async def test_model_without_fact_groups_uses_the_same_field_list(monkeypatch):
    """A hidden column takes the model off the star path; no fact group is declared."""
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True, special=True, grouped=False)
        surface, _, checks = await compare(factory, ids, monkeypatch)
        assert str(ids.m_quantile) in surface.measures  # a median measure is listed
        assert str(ids.d_merchant) not in surface.dimensions  # hidden: not shown
        assert str(ids.d_merchant) not in surface.filter_dimensions  # explicitly hidden: refused in a filter too (Bug-11708)
        assert str(ids.good_hierarchy) in surface.hierarchies
        assert surface.grouping is None


@pytest.mark.parametrize("grouped", [True, False])
async def test_median_measure_is_listed_in_its_fact_group(monkeypatch, grouped):
    """The same PostgreSQL owner advertises and executes a true median."""
    from sqlalchemy import text
    from shared.security.predicate_compiler import Principal
    from src.composition.semantic_program import _canonical_operand_sql

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, special=True, single=not grouped, grouped=grouped)
        async with factory() as db:
            await db.execute(text(f'DELETE FROM "{schema}"."fact_payment"'))
            await db.execute(text(f'INSERT INTO "{schema}"."fact_payment" VALUES '
                "('N','A',1,0),('N','B',3,0),('S','C',8,0)"))
            oracle = (await db.execute(text(f'SELECT PERCENTILE_CONT(0.5) WITHIN GROUP '
                f'(ORDER BY amount) FROM "{schema}"."fact_payment"'))).scalar_one()
            await db.commit()
        assert oracle == 3
        scopes = (None, ids.payment_group) if grouped else (None,)
        for group in scopes:
            surface, _, _ = await compare(factory, ids, monkeypatch, group=group)
            assert str(ids.m_quantile) in surface.measures
            assert str(ids.m_quantile) not in surface.dimensions
            if grouped:
                payments = next(group for group in surface.grouping.fact_groups if group.id == str(ids.payment_group))
                assert str(ids.m_quantile) in {field.id for field in payments.measures}
            async with factory() as db:
                db.info["tenant_id"] = _TENANT
                user = _user(*_ADMIN)
                result = await routes._handle_execute(routes.ExecuteRequest(
                    model_id=str(ids.model), protocol="jdbc", force_route="source",
                    fact_group_id=str(group) if group else None,
                    raw_query=_canonical_operand_sql(model_slug="fieldcompatmodel",
                        measure_name="amount_p50", aggregation="p50")), db,
                    user_identity=user.email, principal=Principal.from_current_user(user),
                    current_user=user, persona=None, tenant_id=_TENANT)
                assert len(result.rows) == 1
                assert result.rows[0]["__tessallite_operand_value"] == oracle
        persona = await _add_persona(factory, ids, included_measure_ids=[str(ids.m_amount)])
        assert str(ids.m_quantile) not in (await read_surface(factory, ids, persona_id=persona)).measures


async def test_overlapping_measure_proofs_use_each_fields_own_governed_scope(monkeypatch):
    """A companion can settle a group; it does not prove a standalone field."""
    from sqlalchemy import select, text
    from shared.db.models import (Dimension, FactGroup, FactGroupTableBinding, ModelVersion,
        ModelTable, ModelColumn, Join, HierarchyDefinition, HierarchyLevel)
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.security.predicate_compiler import Principal
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema)
        both = uuid.uuid4()
        async with factory() as db:
            db.add(FactGroup(id=both, model_id=ids.model, name="Both", slug="both"))
            await db.flush()
            aliases = {}
            for original in (ids.payment, ids.refund):
                source = await db.get(ModelTable, original)
                alias = uuid.uuid4()
                aliases[original] = alias
                db.add(ModelTable(id=alias, model_id=ids.model, source_id=ids.source,
                    alias_of_table_id=original, table_type="fact", physical_name=source.physical_name,
                    alias=f"alias_{source.alias}", display_name=f"Alias {source.display_name}"))
                await db.flush()
                for column in (await db.execute(select(ModelColumn).where(ModelColumn.model_table_id == original))).scalars():
                    copied = ModelColumn(id=uuid.uuid4(), model_table_id=alias,
                        alias_of_column_id=column.id,
                        column_name=column.column_name, data_type=column.data_type)
                    db.add(copied)
                    if column.column_name == "region_code":
                        join_column = copied.id
                await db.flush()
                db.add(Join(model_id=ids.model, left_table_id=alias, right_table_id=ids.region,
                    left_column_id=join_column, right_column_id=ids.c_reg_code,
                    join_type="INNER", cardinality="many_to_one",
                    population_participation="population_defining"))
            db.add_all([FactGroupTableBinding(fact_group_id=both, model_table_id=table)
                        for table in (*aliases.values(), ids.region)])
            # A channel per region that only the Payments group binds: the
            # one dimension that settles the group for the region count.
            channel, channel_key, channel_name, d_channel = (uuid.uuid4() for _ in range(4))
            await db.execute(text(f'CREATE TABLE "{schema}"."dim_channel" (region_code text, channel text)'))
            db.add(ModelTable(id=channel, model_id=ids.model, source_id=ids.source,
                table_type="dim_detail", physical_name=f"{schema}.dim_channel",
                alias="dim_channel", display_name="Channel"))
            await db.flush()
            db.add_all([
                ModelColumn(id=channel_key, model_table_id=channel, column_name="region_code",
                            data_type="text", is_primary_key=True),
                ModelColumn(id=channel_name, model_table_id=channel, column_name="channel", data_type="text"),
            ])
            await db.flush()
            db.add_all([
                Join(model_id=ids.model, left_table_id=ids.region, right_table_id=channel,
                     left_column_id=ids.c_reg_code, right_column_id=channel_key,
                     join_type="left", cardinality="one_to_one",
                     population_participation="preserve_base_rows"),
                Dimension(id=d_channel, model_id=ids.model, name="channel", source_column_id=channel_name),
                FactGroupTableBinding(fact_group_id=ids.payment_group, model_table_id=channel),
            ])
            hierarchy_ids = []
            for name, key in (("Payment", ids.c_pay_merchant), ("Refund", ids.c_ref_region)):
                identity = uuid.uuid4()
                hierarchy_ids.append(str(identity))
                db.add(HierarchyDefinition(id=identity, model_id=ids.model, name=name,
                    type="explicit", dimension_kind="entity"))
                await db.flush()
                db.add(HierarchyLevel(hierarchy_id=identity, ordinal=0, name="Member",
                    key_attribute_id=key, key_attribute_source="physical_column"))
            await db.commit()
            version = uuid.uuid4()
            snapshot = await snapshot_model(ids.model, db)
            db.add(ModelVersion(id=version, model_id=ids.model, version_number=3,
                snapshot_json=snapshot, summary="overlapping field scope", created_by="test"))
            await db.flush()
            model = await db.get(Model, ids.model)
            model.deployed_version_id = version
            model.deploy_epoch += 1
            await db.commit()
        async def explain(names, group=None, dimensions=False):
            async with factory() as db:
                db.info["tenant_id"] = _TENANT
                user = _user(*_ADMIN)
                return await routes._handle_explain(routes.ExecuteRequest(
                    model_id=str(ids.model), raw_query='SELECT '+', '.join(f'"{name}"' if dimensions else f'SUM("{name}")' for name in names)+' FROM "fieldcompatmodel"',
                    protocol="jdbc", force_route="source", fact_group_id=str(group) if group else None),
                    db, principal=Principal.from_current_user(user), current_user=user,
                    include_bound_field_surface=True, include_trace=False)
        whole = await read_surface(factory, ids)
        groups = {group.name: group for group in whole.grouping.fact_groups}
        # "Both" binds only aliases of the two fact tables, so it carries
        # neither fact's measure: each is answered alone by the group of its
        # own table (owner decision, Bug-11709).
        for measure, name, owner in ((ids.m_amount, "amount", "Payments"),
                                     (ids.m_refund, "refund_amount", "Refunds")):
            assert str(measure) in (await explain([name])).field_surface.measures
            assert str(measure) in whole.measures
            assert [group for group, surface in groups.items()
                    if str(measure) in {field.id for field in surface.measures}] == [owner]
            assert str(measure) not in groups[owner].contextual_measure_dimensions
        chosen = await read_surface(factory, ids, group=both)
        assert not {str(ids.m_amount), str(ids.m_refund)} & set(chosen.measures)
        # Bug-11709: a raw fact input of an expression has the same own-table
        # boundary, including when the group contains only an alias copy.
        from _fact_group_questions_fixture import execute
        from shared.db.runtime import close_runtime_database
        expression_sql = (
            "SELECT LENGTH(merchant) AS size, COUNT(*) AS n FROM fieldcompatmodel "
            "GROUP BY LENGTH(merchant) ORDER BY size"
        )
        try:
            with pytest.raises(routes.HTTPException) as error:
                await execute(factory, ids, expression_sql, fact_group_id=both)
            assert error.value.status_code == 422
            assert "chosen fact group does not hold every field" in str(error.value.detail)
            result = await execute(factory, ids, expression_sql, fact_group_id=ids.payment_group)
            # The selected Payments model contains the payment fact, not the
            # refund alias bound only by another group.
            async with factory() as db:
                oracle = (await db.execute(text(
                    f'SELECT LENGTH(p.merchant), COUNT(*) FROM "{schema}".fact_payment p '
                    'GROUP BY LENGTH(p.merchant) ORDER BY 1'
                ))).all()
            assert [(row["size"], row["n"]) for row in result.rows] == [tuple(row) for row in oracle]
            assert [tuple(row) for row in oracle] == [(4, 1), (5, 1)]
        finally:
            await close_runtime_database()
        # The region count is on the region table, which every one of these
        # groups binds by id, so alone it is ambiguous. Only "channel" settles
        # the group for it: it is listed by its id with exactly that pairing
        # in Payments (Bug-11630), and with an explicit empty pairing list in
        # the groups where no question without a group choice proves it,
        # never "every dimension" (Bug-11715).
        with pytest.raises(routes.HTTPException) as error:
            await explain(["region_count"])
        assert error.value.status_code == 422
        assert str(ids.m_shared) in whole.measures
        async with factory() as db:
            shape = await routes.resolve_deployed_shape(await db.get(Model, ids.model), db)
            names = {str(field.id): field.name for field in shape.dimensions}
        assert groups["Payments"].contextual_measure_dimensions[str(ids.m_shared)] == [str(d_channel)], {
            identity: names.get(identity, identity)
            for identity in groups["Payments"].contextual_measure_dimensions[str(ids.m_shared)]
        }
        for name in ("Both", "Refunds"):
            assert str(ids.m_shared) in {field.id for field in groups[name].measures}
            assert groups[name].contextual_measure_dimensions[str(ids.m_shared)] == []
        # Every advertised pairing is accepted by the router without a group choice.
        async with factory() as db:
            db.info["tenant_id"] = _TENANT
            user = _user(*_ADMIN)
            proved = await routes._handle_explain(routes.ExecuteRequest(
                model_id=str(ids.model), protocol="jdbc", force_route="source",
                raw_query='SELECT "channel", COUNT("region_count") FROM "fieldcompatmodel" GROUP BY "channel"'),
                db, principal=Principal.from_current_user(user), current_user=user,
                include_bound_field_surface=True, include_trace=False)
        assert str(ids.m_shared) in proved.field_surface.measures
        # Bug-11856: the selection, including every companion, settles the
        # group. Isolated-pair limits must not veto these complete questions.
        complete_queries = [
            'SELECT channel, merchant, COUNT(region_count) AS n FROM fieldcompatmodel GROUP BY channel, merchant',
            'SELECT merchant, SUM(amount) AS total, COUNT(region_count) AS n FROM fieldcompatmodel GROUP BY merchant',
        ]
        for sql in complete_queries + [
            # The matrix's shared probe builder uses bare semantic measures;
            # the binder applies their declared default aggregations.
            'SELECT channel, merchant, region_count AS _bind_probe_0 FROM fieldcompatmodel GROUP BY channel, merchant',
            'SELECT merchant, COUNT(region_count) AS n FROM fieldcompatmodel GROUP BY merchant',
        ]:
            async with factory() as db:
                db.info["tenant_id"] = _TENANT
                verdict = await routes._handle_validate(routes.ExecuteRequest(
                    model_id=str(ids.model), protocol="jdbc", raw_query=sql),
                    db, principal=Principal.from_current_user(user), current_user=user)
            assert verdict.ok == (sql in complete_queries or "_bind_probe_0" in sql), verdict.errors
        try:
            for sql in complete_queries:
                result = await execute(factory, ids, sql)
                async with factory() as db:
                    expected = (await db.execute(text(
                        f'SELECT p.merchant, COUNT(r.region_code) FROM "{schema}".fact_payment p '
                        f'JOIN "{schema}".dim_region r ON p.region_code = r.region_code GROUP BY p.merchant'
                    ))).all()
                assert sorted((r["merchant"], r["n"]) for r in result.rows) == sorted(tuple(r) for r in expected)
        finally:
            await close_runtime_database()
        for name in ("Payment.Member", "Refund.Member"):
            with pytest.raises(routes.HTTPException) as error:
                await explain([name], dimensions=True)
            assert error.value.status_code == 422
        paired_hierarchies = await explain(["Payment.Member", "Refund.Member"], dimensions=True)
        assert paired_hierarchies.requested_dimensions == ["Payment.Member", "Refund.Member"]
        assert not (set(hierarchy_ids) & set(whole.hierarchies))
        assert set(hierarchy_ids) <= set(chosen.hierarchies)


@pytest.mark.parametrize("dialect", ["postgres", "bigquery", "snowflake", "redshift", "spark", "tsql"])
@pytest.mark.parametrize("scope", ["unrestricted", "persona", "rls", "hidden", "technical"])
async def test_model_star_uses_deployed_projection_after_physical_column_added(dialect, scope):
    """Bug-11984/11857/7970/11987: stars retain pinned fields and authored filters.

    Exercise the real binder, source renderer, executor and returned values;
    input dialects still execute on this fixture's PostgreSQL source.
    """
    from fastapi import HTTPException
    from sqlalchemy import select, text
    from shared.db.models import Join, Measure, ModelColumn
    from shared.db.runtime import close_runtime_database
    from _fact_group_questions_fixture import execute, publish

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            await db.delete(await db.get(Measure, ids.m_net))
            join = (await db.execute(select(Join).where(Join.model_id == ids.model))).scalar_one()
            join.join_type = "inner"
            join.population_participation = "population_defining"
            if scope in {"hidden", "technical"}:
                (await db.get(ModelColumn, ids.c_pay_merchant)).is_hidden = True
            await db.commit()
        await publish(factory, ids)
        # The new physical field is deliberately absent from the deployment.
        async with factory() as db:
            await db.execute(text(f'ALTER TABLE "{schema}".fact_payment ADD COLUMN confidential_note text'))
            await db.execute(text(f'UPDATE "{schema}".fact_payment SET confidential_note = \'first\''))
            await db.execute(text(f'INSERT INTO "{schema}".fact_payment VALUES '
                                  "('N', 'Alpha', 10.50, 1, 'second'), "
                                  "('X', 'Unmatched', 99, 0, 'outside population')"))
            await db.commit()
        persona = None
        if scope == "persona":
            persona = await _add_persona(factory, ids,
                included_measure_ids=[str(ids.m_amount)],
                included_dimension_ids=[str(ids.d_merchant), str(ids.d_region_code)],
                default_filters={str(ids.d_region_code): "N"})
        elif scope == "technical":
            persona = str(uuid.uuid4())
            async with factory() as db:
                db.add(Persona(id=uuid.UUID(persona), model_id=ids.model,
                               name="Technical", slug="technical", is_builtin_technical=True, includes_hidden_columns=True))
                await db.commit()
        expected_columns = ({"merchant", "region_code", "amount"} if scope == "persona" else
                            {"merchant", "region_code", "region_name", "region_manager", "amount", "fee"})
        if scope == "hidden":
            expected_columns.remove("merchant")
        # Independent source oracle over only the declared projected columns.
        oracle_columns = sorted(expected_columns)
        fields = ', '.join(('d' if name in {"region_name", "region_manager"} else 'f') +
                           f'."{name}"' for name in oracle_columns)
        where = " WHERE f.region_code = 'N'" if scope in {"rls", "persona"} else ""
        async with factory() as db:
            oracle = [dict(row) for row in (await db.execute(text(
                f'SELECT {fields} FROM "{schema}".fact_payment f '
                f'JOIN "{schema}".dim_region d USING (region_code){where} ORDER BY amount'
            ))).mappings()]
        try:
            # Advanced SQL (here a window function) is served like any other
            # statement: over the caller's model, the persona's default filter
            # included (Bug-13084).
            projections = ("*", "DISTINCT *", "*, ROW_NUMBER() OVER (ORDER BY amount) AS rn")
            for projection in projections:
                answer = await execute(factory, ids,
                    f'SELECT {projection} FROM fieldcompatmodel ORDER BY amount',
                    persona_id=persona, roles=_NORTH if scope == "rls" else _ADMIN, dialect=dialect,
                    include_hidden=scope == "technical")
                columns = expected_columns | ({"rn"} if "ROW_NUMBER" in projection else set())
                assert set(answer.columns) == columns
                expected = list({tuple(row[name] for name in oracle_columns): row for row in oracle}.values()) if projection.startswith("DISTINCT") else oracle
                if "ROW_NUMBER" in projection:
                    expected = [dict(row, rn=index) for index, row in enumerate(expected, 1)]
                assert answer.rows == expected
                assert answer.route_type == "source" and answer.receipt_id
            for predicate, accepts in (
                ("amount < 11 OR amount > 100", lambda value: value < 11 or value > 100),
                ("amount < 0 OR amount > 20", lambda value: value < 0 or value > 20),
            ):
                filtered = await execute(factory, ids,
                    f'SELECT DISTINCT * FROM fieldcompatmodel WHERE {predicate} ORDER BY amount',
                    persona_id=persona, roles=_NORTH if scope == "rls" else _ADMIN, dialect=dialect,
                    include_hidden=scope == "technical")
                distinct_rows = {tuple(row[name] for name in oracle_columns): row for row in oracle}.values()
                assert filtered.rows == [row for row in distinct_rows if accepts(row["amount"])]
            if scope == "persona":
                # A CTE over the persona's model reads only the rows its
                # default filter leaves; one that names a field outside its
                # allow lists fails at binding, as a plain SELECT would.
                # As one statement at the source, and on the automatic route
                # that answers it in governed parts.
                for route in ("source", None):
                    totals = await execute(factory, ids,
                        'WITH t AS (SELECT region_code, SUM(amount) AS total '
                        'FROM fieldcompatmodel GROUP BY region_code) SELECT * FROM t',
                        persona_id=persona, roles=_ADMIN, dialect=dialect,
                        force_route=route)
                    assert [(row["region_code"], row["total"]) for row in totals.rows] == [
                        ("N", sum(row["amount"] for row in oracle)),
                    ], route
                for outside in (
                    "WITH t AS (SELECT region_name FROM fieldcompatmodel) SELECT * FROM t",
                    "SELECT * FROM (SELECT *, fee FROM fieldcompatmodel) q",
                ):
                    with pytest.raises(HTTPException) as refused:
                        await execute(factory, ids, outside,
                            persona_id=persona, roles=_ADMIN, dialect=dialect)
                    assert refused.value.status_code == 403
        finally:
            await close_runtime_database()


@pytest.mark.parametrize("family,threshold,text_input,expected", [
    ("standard", "1.5", False, True),
    ("calculated", "1.5", False, False),
    ("composite", "1.5", False, False),
    ("semi_additive", "1.5", False, False),
    ("standard", "1e9", False, False),
    ("standard", "text", False, False),
    ("standard", "Z", True, True),
    ("standard", "1e9", True, True),
    ("standard", "1.5", True, True),
])
async def test_structured_filter_preflight_matches_plugin_execution(
    monkeypatch, family, threshold, text_input, expected,
):
    """Bug-12428/12429: execution owns measure-family and literal admission."""
    from fastapi import HTTPException, Response
    from shared.db.models import Measure
    from src.api import plugin
    from _fact_group_questions_fixture import publish
    from shared.db.runtime import close_runtime_database

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema)
        async with factory() as db:
            measure = await db.get(Measure, ids.m_amount)
            if text_input:
                measure.source_column_id = ids.c_pay_merchant
                measure.data_type, measure.default_agg = "text", "min"
            if family in {"calculated", "composite"}:
                measure.measure_type = family
                measure.expression = 'measure("fee") + 1'
            elif family == "semi_additive":
                measure.semi_additive_behavior = "last_non_empty"
            await db.commit()
        await publish(factory, ids)
        user = _user(*_ADMIN)

        async def tenant_db(_tenant):
            async with factory() as db:
                db.info["tenant_id"] = _TENANT
                yield db

        async def authorized(db, *_args, **_kwargs):
            return await db.get(Model, ids.model)

        from unittest.mock import AsyncMock
        # routes calls the owners by module; plugin binds the names at import.
        monkeypatch.setattr("shared.db.session.get_tenant_db", tenant_db)
        monkeypatch.setattr("shared.auth.project_access.load_authorized_model", authorized)
        monkeypatch.setattr(plugin, "get_tenant_db", tenant_db)
        monkeypatch.setattr(plugin, "load_authorized_model", authorized)
        monkeypatch.setattr(plugin, "check_rate_limit", AsyncMock(return_value=100))
        predicate = dict(measure_id=str(ids.m_amount), operator="gt", values=[threshold],
                         effective_aggregation="min" if text_input else "sum")
        try:
            verdict = await routes.explain_batch(routes.BatchExplainRequest(
                model_id=str(ids.model), statements=[
                    'SELECT merchant, amount FROM fieldcompatmodel GROUP BY merchant'],
                measure_filters=[predicate], require_verdicts=True,
            ), user)
            try:
                answer = await plugin.plugin_execute(plugin.PluginExecuteRequest(
                    project_id=str(ids.project), model_id=str(ids.model),
                    measures=["amount"], dimensions=["merchant"],
                    measure_filters=[predicate],
                ), Response(), user)
            except HTTPException as error:
                assert error.status_code == 422, error.detail
                executed = False
            else:
                assert answer.receipt_id
                executed = True
            assert verdict.verdicts == [executed] == [expected]
        finally:
            await close_runtime_database()
