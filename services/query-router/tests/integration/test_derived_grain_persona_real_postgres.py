"""Known-answer derived-grain serving through the governed execute endpoint."""
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, insert, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm.attributes import flag_modified

from shared.auth.middleware import CurrentUser, get_current_user
from shared.config import bootstrap, resolver
from shared.db import session
from shared.db.models import (
    AggregateColumn,
    AggregateDefinition,
    AggregateRefreshRun,
    DataTarget,
    Dimension,
    HierarchyDefinition,
    HierarchyLevel,
    Model,
    ModelColumn,
    ModelParameter,
    Persona,
    PersonaTagRestriction,
    QueryLog,
    RowSecurityRule,
    SystemSetting,
    UserAccessBinding,
    data_tag_columns,
)
from shared.semantic.build_manifest_planner import build_grain_key_manifest
from shared.semantic.grain_resolver import ResolvedAggregateLayout, ResolvedGrainCol
from shared.tests.artifact_binding_fixtures import record_aggregate_build_bindings

from _fact_group_questions_fixture import publish
from test_field_compatibility_persona_surface_real_postgres import (
    MODEL_SLUG,
    _TENANT,
    _add_persona,
    _isolated_schema,
    _seed,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.real_snapshot_resolver,
    pytest.mark.real_population_resolvers,
]

_KEY = "UPPER(merchant)"


async def _seed_aggregate(factory, schema, ids, dimension_id):
    grain = ResolvedGrainCol(
        logical_name="merchant_bucket", dimension_id=dimension_id,
        source_table_id=ids.payment, source_column_name=None,
        physical_col_name="merchant_group", source_expression=_KEY,
    )
    manifest = build_grain_key_manifest(
        layout=ResolvedAggregateLayout(grain_cols=[grain], measure_cols=[]),
        dimension_by_id={}, column_ids={(str(ids.payment), "merchant"): str(ids.c_pay_merchant)},
    )
    now = datetime.now(timezone.utc)
    async with factory() as db:
        await db.execute(text(
            f'CREATE TABLE "{schema}".merchant_totals AS '
            f'SELECT {_KEY} AS merchant_group, SUM(amount) AS amount__sum, COUNT(amount) AS amount__count '
            f'FROM "{schema}".fact_payment GROUP BY {_KEY}'
        ))
        model = await db.get(Model, ids.model)
        target = DataTarget(
            model_id=ids.model, project_connection_id=ids.connection,
            target_type="postgresql", display_name="Merchant totals",
            config={"schema": schema},
        )
        db.add(target)
        await db.flush()
        agg = AggregateDefinition(
            model_id=ids.model, target_id=target.id,
            physical_table_name="merchant_totals", target_schema=schema,
            grain=[grain.logical_name], grain_physical_cols=[grain.physical_col_name],
            grain_keys=[key.to_dict() for key in manifest],
            built_for_version_id=model.deployed_version_id, built_for_epoch=model.deploy_epoch,
            status="fresh", last_refreshed_at=now, creation_reason="manual",
        )
        db.add(agg)
        await db.flush()
        run = AggregateRefreshRun(
            aggregate_definition_id=agg.id, refresh_mode="full",
            status=AggregateRefreshRun.STATUS_COMPLETED, completed_at=now,
        )
        db.add(run)
        for stat in ("sum", "count"):
            db.add(AggregateColumn(
                aggregate_definition_id=agg.id, measure_id=ids.m_amount,
                physical_col_name=f"amount__{stat}", stat_type=stat, aggregation_function=stat,
            ))
        await db.flush()
        agg.active_refresh_run_id = run.id
        await record_aggregate_build_bindings(db, agg.id)
        await db.commit()
        return agg.id


async def test_ordinary_dimension_serves_despite_excluded_hierarchy_alias(monkeypatch):
    """Bug-18724: a hierarchy level sharing the folded name does not stop the
    ordinary dimension from being served from the aggregate."""
    await _check_merchant_serving(monkeypatch, collision=True)


async def test_derived_grain_serves_every_persona_and_applies_persona_security(monkeypatch):
    """Bug-18724: one model-wide aggregate serves every persona whose security it can
    honour; a persona filter it cannot apply, or a withheld input, does not
    reach it.

    Guards Bug-17882 through the persisted system setting and real execution.
    """
    await _check_merchant_serving(monkeypatch, collision=False)


async def test_distinct_inputs_and_projected_totals_match_source(monkeypatch):
    """Bug-19048 and Bug-19049. Compare input and output DISTINCT with PostgreSQL."""
    await _check_merchant_serving(monkeypatch, collision=False, equal_totals=True)


async def _check_merchant_serving(monkeypatch, *, collision, equal_totals=False):
    from src.api import routes

    async with _isolated_schema(
        system_settings={"query.derived_expression_serving_enabled": True},
    ) as (factory, schema):
        settings_factory = session.SystemSessionLocal
        serving_key = "query.derived_expression_serving_enabled"
        monkeypatch.setattr(bootstrap, "_SNAPSHOT", {})
        monkeypatch.setattr(bootstrap, "_EXPLICIT", {})
        monkeypatch.setattr(bootstrap, "_LOADED", False)
        monkeypatch.setattr(resolver, "_cache", resolver._ScopeCache())
        monkeypatch.setattr(resolver, "time", SimpleNamespace(monotonic=lambda: 100.0))

        ids = await _seed(factory, schema)
        users = {
            audience: CurrentUser(
                user_id=f"{audience}@fieldcompat.test", email=f"{audience}@fieldcompat.test",
                tenant_id=_TENANT, role="viewer", roles=["viewer", audience],
            )
            for audience in ("sales", "support")
        }
        sales_id = UUID(await _add_persona(
            factory, ids, audience_roles=["sales"],
            included_dimension_ids=[str(ids.d_merchant)] if collision else [],
            included_measure_ids=[str(ids.m_amount)] if collision else [],
        ))
        support_id = UUID(await _add_persona(factory, ids, audience_roles=["support"]))
        dimension_id = uuid4()
        account_id, account_column, version_column = uuid4(), uuid4(), uuid4()
        async with factory() as db:
            await db.execute(delete(RowSecurityRule).where(RowSecurityRule.model_id == ids.model))
            if equal_totals:
                await db.execute(text(f'DELETE FROM "{schema}".fact_payment'))
                await db.execute(text(
                    f'INSERT INTO "{schema}".fact_payment VALUES '
                    "('N', 'Alpha', 10, 1), ('N', 'Alpha', 10, 2), "
                    "('N', 'Alpha', 20, 3), ('S', 'Beta', 40, 4)"
                ))
            else:
                await db.execute(text(
                    f'INSERT INTO "{schema}".fact_payment VALUES (\'N\', \'beta\', 9.50, 0)'
                ))
            await db.execute(text(
                f'ALTER TABLE "{schema}".fact_payment ADD COLUMN account_id BIGINT'
            ))
            await db.execute(text(
                f'UPDATE "{schema}".fact_payment SET account_id = '
                "CASE WHEN region_code = 'S' THEN 9007199254740993 ELSE 9007199254740992 END"
            ))
            # Text members that differ only as the decimal and integer spelling.
            await db.execute(text(
                f'ALTER TABLE "{schema}".fact_payment ADD COLUMN version_code TEXT'
            ))
            await db.execute(text(
                f'UPDATE "{schema}".fact_payment SET version_code = '
                "CASE WHEN region_code = 'S' THEN '1.0' ELSE '1' END"
            ))
            db.add_all([
                ModelColumn(
                    id=account_column, model_table_id=ids.payment, column_name="account_id",
                    data_type="bigint", is_nullable=False, is_primary_key=False,
                ),
                ModelColumn(
                    id=version_column, model_table_id=ids.payment, column_name="version_code",
                    data_type="text", is_nullable=False, is_primary_key=False,
                ),
            ])
            await db.flush()
            db.add_all([
                Dimension(
                    id=account_id, model_id=ids.model, name="account_id",
                    source_column_id=account_column,
                ),
                Dimension(
                    model_id=ids.model, name="version_code", source_column_id=version_column,
                ),
                ModelParameter(model_id=ids.model, name="@version_codes", param_type="multi_value"),
            ])
            await db.execute(insert(data_tag_columns).values(
                tag_id=ids.tag, model_column_id=ids.c_pay_merchant,
            ))
            if collision:
                # The ordinary merchant field wins over the bare hierarchy alias.
                hierarchy_id = uuid4()
                db.add(HierarchyDefinition(
                    id=hierarchy_id, model_id=ids.model, name="Geography", type="explicit",
                ))
                await db.flush()
                db.add(HierarchyLevel(
                    hierarchy_id=hierarchy_id, ordinal=0, name="merchant",
                    key_attribute_id=ids.c_pay_region, key_attribute_source="physical_column",
                ))
            db.add(Dimension(
                id=dimension_id, model_id=ids.model, name="merchant_bucket",
                calc_expression=_KEY, calc_expression_tables=[str(ids.payment)],
            ))
            db.add_all([
                UserAccessBinding(user_identity=user.email, project_id=ids.project,
                                  model_id=ids.model, role="modeler" if audience == "sales" else "viewer")
                for audience, user in users.items()
            ])
            await db.commit()
        await publish(factory, ids)
        aggregate_id = await _seed_aggregate(factory, schema, ids, dimension_id)

        async def tenant_db(tenant_id):
            assert tenant_id == _TENANT
            async with factory() as db:
                db.info["tenant_id"] = tenant_id
                yield db

        actor = users["sales"]
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[get_current_user] = lambda: actor
        monkeypatch.setattr(routes._owner_db_session, "get_tenant_db", tenant_db)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            async def execute(audience, *, force_route=None, raw_query=None):
                nonlocal actor
                actor = users[audience]
                return await client.post("/execute", json={
                    "model_id": str(ids.model), "protocol": "jdbc",
                    "persona_id": str(sales_id) if audience == "sales" else None,
                    "raw_query": raw_query or (
                        f'SELECT {_KEY} AS merchant_group, SUM(amount) AS total '
                        f'FROM "{MODEL_SLUG}" GROUP BY {_KEY}'
                    ),
                    # The model by its slug, or a source table named in the query.
                    "relation_aliases": (
                        {"fact_payment": str(ids.model)} if raw_query and "fact_payment" in raw_query else {}
                    ),
                    "force_route": force_route,
                })

            async def answer(audience, *, force_route=None, raw_query=None):
                response = await execute(audience, force_route=force_route, raw_query=raw_query)
                assert response.status_code == 200, response.text
                return response.json()

            def rows(result):
                return sorted((row["merchant_group"], Decimal(str(row["total"])))
                              for row in result["rows"])

            if equal_totals:
                for function, expected in (("SUM", 30), ("AVG", 15)):
                    statement = (
                        f"SELECT {_KEY} AS merchant_group, {function}(DISTINCT p.amount) AS total "
                        f"FROM fact_payment AS p GROUP BY {_KEY}"
                    )
                    source = await answer("sales", raw_query=statement, force_route="source")
                    result = await answer("sales", raw_query=statement)
                    assert result["route_type"] == source["route_type"] == "source"
                    assert rows(result) == rows(source) == [("ALPHA", expected), ("BETA", 40)]

                for modifier, page, totals in (
                    ("", "", [40, 40]), ("DISTINCT ", "", [40]), ("DISTINCT ", " OFFSET 1", []),
                ):
                    statement = f"SELECT {modifier}SUM(amount) AS total FROM fact_payment GROUP BY {_KEY}{page}"
                    source = await answer("sales", raw_query=statement, force_route="source")
                    result = await answer("sales", raw_query=statement)
                    assert source["route_type"] == "source"
                    assert result["route_type"] == "aggregate", result
                    for response in (result, source):
                        assert [Decimal(str(row["total"])) for row in response["rows"]] == totals
                return

            sales_source = await answer("sales", force_route="source")
            assert sales_source["route_type"] == "source", sales_source
            sales = await answer("sales")
            assert rows(sales) == rows(sales_source) == [
                ("ALPHA", Decimal("10.50")), ("BETA", Decimal("29.75")),
            ]

            if collision:
                # The persona is narrowed. A calculation over a renamed CTE or
                # derived-table output still binds and returns the source rows.
                inner = "SELECT merchant AS merchant_name, amount FROM fact_payment"
                outer = ("SELECT UPPER(q.merchant_name) AS merchant_group, SUM(q.amount) AS total "
                         "FROM {} GROUP BY UPPER(q.merchant_name)")
                for statement in (f"WITH q AS ({inner}) " + outer.format("q"),
                                  outer.format(f"({inner}) AS q")):
                    local = await answer("sales", raw_query=statement)
                    assert local["route_type"] == "source", local
                    assert rows(local) == rows(sales_source)
                return

            async with settings_factory.begin() as db:
                (await db.get(SystemSetting, serving_key)).value_json = False
            async with settings_factory() as db:
                await bootstrap.refresh_system_snapshot(live_only=True, session=db)
            disabled = await answer("sales")
            assert disabled["route_type"] == "source", disabled
            assert rows(disabled) == rows(sales_source)
            async with settings_factory.begin() as db:
                (await db.get(SystemSetting, serving_key)).value_json = True
            async with settings_factory() as db:
                await bootstrap.refresh_system_snapshot(live_only=True, session=db)

            # An aggregate is a model object: another persona's query uses the
            # same artifact and gets the same rows. A viewer is not shown the
            # physical artifact (_sql_disclosure), so the query log names it.
            unfiltered = await answer("support")
            assert unfiltered["aggregate_id"] is None
            async with factory() as db:
                served = (await db.execute(
                    select(QueryLog.aggregate_id)
                    .where(QueryLog.model_id == ids.model,
                           QueryLog.user_identity == users["support"].user_id)
                    .order_by(QueryLog.created_at.desc()).limit(1)
                )).scalar_one()
            assert rows(unfiltered) == rows(sales_source)

            # A persona filter the artifact cannot apply sends the query to source.
            async with factory() as db:
                region_id = (await db.execute(select(Dimension.id).where(
                    Dimension.model_id == ids.model, Dimension.name == "region_code",
                ))).scalar_one()
                (await db.get(Persona, support_id)).default_filters = {str(region_id): "S"}
                await db.commit()

            support_source = await answer("support", force_route="source")
            support = await answer("support")
            assert support["route_type"] == "source", support
            assert rows(support) == rows(support_source) == [("BETA", Decimal("20.25"))]

            filters = {str(account_id): 9007199254740993}
            async with factory.begin() as db:
                (await db.get(Persona, support_id)).default_filters = filters
            async with factory() as db:
                stored = (await db.get(Persona, support_id)).default_filters
                assert stored == filters
                assert isinstance(stored[str(account_id)], int)
            selected = await execute(
                "support", raw_query=f'SELECT account_id FROM "{MODEL_SLUG}" GROUP BY account_id',
            )
            assert selected.status_code == 200, selected.text
            # Beyond 2^53 a whole-number member travels as text, so it keeps its identity.
            assert selected.json()["rows"] == [{"account_id": "9007199254740993"}]

            # The override member keeps its authored spelling through storage
            # and parameter binding, so [1.0] selects the text member 1.0.
            version_query = (
                f'SELECT version_code FROM "{MODEL_SLUG}" '
                "WHERE version_code IN (@version_codes) GROUP BY version_code"
            )
            async with factory.begin() as db:
                await db.execute(text(
                    f'INSERT INTO "{schema}".fact_payment (region_code, merchant, amount, fee, version_code) VALUES '
                    "('N', 'Alpha', 0, 0, '1e+16'), ('S', 'Beta', 0, 0, '10000000000000000')"
                ))
            for member, expected in (
                (1.0, "1.0"), (1, "1"), (1e16, "1e+16"), (10000000000000000, "10000000000000000"),
            ):
                async with factory.begin() as db:
                    persona = await db.get(Persona, support_id)
                    persona.default_filters = {"@version_codes": [member]}
                    # 1 == 1.0 in Python, so mark the respelled value as changed.
                    flag_modified(persona, "default_filters")
                async with factory() as db:
                    stored = (await db.get(Persona, support_id)).default_filters["@version_codes"]
                    assert type(stored[0]) is type(member)
                versions = await execute("support", raw_query=version_query)
                assert versions.status_code == 200, versions.text
                assert versions.json()["rows"] == [{"version_code": expected}]

            missing_id = str(uuid4())
            async with factory() as db:
                (await db.get(Persona, support_id)).default_filters = {missing_id: "S"}
                await db.commit()
            refused = await execute("support")
            assert refused.status_code == 403, refused.text
            assert refused.json()["detail"]["error_code"] == "PERSONA_DEFAULT_FILTER_INVALID"
            assert missing_id not in refused.text

            # Leave the artifact available and withhold its input.
            async with factory() as db:
                (await db.get(Persona, support_id)).default_filters = {}
                db.add(PersonaTagRestriction(persona_id=support_id, data_tag_id=ids.tag))
                await db.commit()

            withheld = await execute("support")
            assert withheld.status_code == 403, withheld.text
            assert withheld.json()["detail"]["error_code"] == "OBJECT_NOT_AVAILABLE"

            # Verify amounts and access even when a valid report missed acceleration.
            routes_by_persona = {
                "sales": sales["route_type"],
                "support": unfiltered["route_type"],
            }
            assert routes_by_persona == {"sales": "aggregate", "support": "aggregate"}, (
                f"Sales {sales['route_type']} ({sales['reason']}), "
                f"Support {unfiltered['route_type']} ({unfiltered['reason']})"
            )
            assert sales["aggregate_id"] == str(aggregate_id)
            assert served == aggregate_id
