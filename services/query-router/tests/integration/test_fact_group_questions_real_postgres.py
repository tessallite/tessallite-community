"""Known answers for questions across fact groups."""
from decimal import Decimal
import os

import pytest
import pytest_asyncio
from shared.db.runtime import close_runtime_database
from shared.tests.artifact_binding_fixtures import record_aggregate_build_bindings

from _fact_group_questions_fixture import retire_question_workareas, add_gap, execute, publish, seed_questions
from test_field_compatibility_persona_surface_real_postgres import _add_persona, _isolated_schema


pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.real_snapshot_resolver]


@pytest.mark.parametrize("comparison,limit", [
    ("agree", None), ("agree", 2), ("disagree", 2), ("disagree", None),
    ("collapse", None), ("incomplete", 2), ("union_limit", 2),
    ("varying", None), ("fixed", None), ("agree_split", 6), ("collapse_split", None),
    ("long_keys", 3),
])
async def test_shared_native_text_members_preserve_source_comparison(monkeypatch, comparison, limit):
    """Shared typed keys keep the equality and order of their native columns."""
    import src.api.query_execution as qr_query_execution

    from types import SimpleNamespace
    from fastapi import HTTPException
    from sqlalchemy import select, text
    from shared.connector_qualify import quote_literal
    from shared.db.models import DataSource, FactGroupDimensionBinding, Model, ModelColumn, ModelTable, ProjectConnection
    from shared.security.predicate_compiler import Principal
    from src.api import routes
    from src.semantic.snapshot_resolver import reset_request_pins
    from _field_surface_fixture import seed_groups
    from test_field_compatibility_persona_surface_real_postgres import _TENANT, _user

    scenario = comparison
    if comparison.endswith("_split"):
        from dataclasses import replace
        from src.execution import member_comparison

        comparison = comparison.removesuffix("_split")
        monkeypatch.setattr(member_comparison, "_PREFERRED_BATCH_BYTES", 3_000)
        # The equivalent keys a/A come from different groups and cannot fit
        # in one initial run with an intervening key. A merge must detect them.
        transport = member_comparison.member_transport("postgresql")
        monkeypatch.setitem(member_comparison._TRANSPORTS, "postgresql", replace(
            transport, value_size=lambda key: 1_300 if key in {"A", "a"} else 500,
        ))
    if comparison == "long_keys":
        from src.execution import dispatcher, member_comparison

        monkeypatch.setattr(member_comparison, "_PREFERRED_BATCH_BYTES", 750_000)
        # Each population fits. A comparison can sort two keys together,
        # and its scalar evidence must fit within the same source result cap.
        monkeypatch.setattr(dispatcher, "effective_max_bytes", lambda: 800_040)

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema)
        sources = (("fact_payment", "merchant", ids.c_pay_merchant, ids.payment_group),
                   ("fact_refund", "region_code", ids.c_ref_region, ids.refund_group),
                   ("fact_target", "region_code", ids.c_target_region, ids.target_group))
        populations = ([None, "", "(blank)", "a", "z"], ["ä", "A"], ["b"])
        if comparison == "fixed":
            populations = ([None, "", "a"], ["a\t", "ä"], ["b"])
        if comparison == "long_keys":
            long_keys = [letter + ("'\\" * 199_999) + letter for letter in "fabcde"]
            populations = (long_keys[:2], long_keys[2:4], long_keys[4:])
        declaration = {"varying": "varchar(8)", "fixed": "character(8)"}.get(comparison, "text")
        all_keys = list(dict.fromkeys(key for keys in populations for key in keys))
        collation = f'"{schema}".native_text_{scenario}_{limit or "all"}'
        async with factory() as db:
            await db.execute(text(f'CREATE COLLATION {collation} '
                "(provider=icu, locale='und-u-ks-level2', deterministic="
                + ("false)" if comparison == "collapse" else "true)")))
            binding = (await db.execute(select(FactGroupDimensionBinding).where(
                FactGroupDimensionBinding.fact_group_id == ids.payment_group,
                FactGroupDimensionBinding.conformed_dimension_id == ids.shared_region))).scalar_one()
            binding.dimension_id = ids.d_merchant
            if comparison == "varying":
                original = await db.get(ProjectConnection, ids.connection)
                peer = ProjectConnection(project_id=ids.project, display_name="Peer source",
                                         connection_type=original.connection_type,
                                         encrypted_credentials=original.encrypted_credentials,
                                         config=original.config)
                db.add(peer)
                await db.flush()
                source = DataSource(model_id=ids.model, project_connection_id=peer.id,
                                    display_name="Peer source", source_type="postgresql", default_schema=schema)
                db.add(source)
                await db.flush()
                (await db.get(ModelTable, ids.target)).source_id = source.id
            for index, ((table, column, column_id, _), keys) in enumerate(zip(sources, populations)):
                await db.execute(text(f'TRUNCATE "{schema}"."{table}"'))
                native_collation = '"C"' if comparison == "fixed" or comparison == "disagree" and index == 0 else collation
                column_type = "text" if comparison == "varying" and index == 2 else declaration
                await db.execute(text(f'ALTER TABLE "{schema}"."{table}" '
                    f'ALTER COLUMN "{column}" DROP NOT NULL, '
                    f'ALTER COLUMN "{column}" TYPE {column_type} COLLATE {native_collation}'))
                column_meta = await db.get(ModelColumn, column_id)
                column_meta.is_nullable = True
                column_meta.data_type = column_type
                for key in keys:
                    statement = (f'INSERT INTO "{schema}"."{table}" VALUES (\'N\', :key, 1, 0)'
                                 if index == 0 else f'INSERT INTO "{schema}"."{table}" VALUES (:key, 1)')
                    await db.execute(text(statement), {"key": key})
            values_sql = ",".join("(NULL)" if key is None else f"({quote_literal('postgresql', key)})" for key in all_keys)
            comparison_collation = '"C"' if comparison == "fixed" else collation
            oracle = list((await db.execute(text(
                f'SELECT CAST(key AS {declaration}) COLLATE {comparison_collation} AS member '
                f'FROM (VALUES {values_sql}) keys(key) GROUP BY 1 ORDER BY member ASC NULLS LAST'
            ))).scalars())
            await db.commit()
        await publish(factory, ids)
        settings = routes._get_settings()
        cap = {"incomplete": 2, "union_limit": 5}.get(comparison, 10)
        monkeypatch.setattr('shared.config.settings.get_settings', lambda: SimpleNamespace(**{**vars(settings), 'MEMBER_DISCOVERY_LIMIT': cap}))

        reset_request_pins()
        routes._field_surface_cache.clear()
        user = _user("tenant_admin")
        async with factory() as db:
            db.info["tenant_id"] = _TENANT
            model = await db.get(Model, ids.model)
            call = routes._conformed_member_domain(
                routes.DiscoverMembersRequest(model_id=str(ids.model), dimension_name="shared_region", limit=limit),
                db, model=model, current_user=user, effective_user=user, persona=None,
                principal=Principal.from_current_user(user))
            if comparison in {"collapse", "incomplete", "union_limit"} or comparison == "disagree" and limit is None:
                with pytest.raises(HTTPException) as refused:
                    await call
                assert refused.value.status_code == (503 if comparison in {"incomplete", "union_limit"} else 422)
                if comparison == "union_limit":
                    assert "complete union" in refused.value.detail
                elif comparison != "incomplete":
                    assert comparison in refused.value.detail
                return
            result = await call
        assert [member["value"] for member in result.members] == oracle[:limit]
        assert len({member["member_ref"] for member in result.members}) == len(result.members)
        assert result.complete is True
        assert result.truncated is (limit is not None and len(oracle) > limit)
        assert result.executed_deployed_version_id
        assert result.executed_deploy_epoch is not None
        if comparison == "long_keys":
            from weakref import ref

            run = routes._handle_execute
            last_comparison = None
            comparison_count = 0

            async def track_comparison(request, *args, **kwargs):
                nonlocal last_comparison, comparison_count
                from src.execution.member_comparison import active_member_input

                member_input = active_member_input()
                comparing = member_input is not None and member_input.keys is not None
                if comparing and last_comparison is not None:
                    assert last_comparison() is None
                result = await run(request, *args, **kwargs)
                if comparing:
                    last_comparison = ref(result)
                    comparison_count += 1
                return result

            monkeypatch.setattr(qr_query_execution, "_handle_execute", track_comparison)
            browsed = await execute(
                factory, ids, 'SELECT DISTINCT shared_region FROM fieldcompatmodel ORDER BY shared_region LIMIT 3',
            )
            assert [row["shared_region"] for row in browsed.rows] == oracle[:limit]
            assert browsed.executed_deployed_version_id == result.executed_deployed_version_id
            assert browsed.executed_deploy_epoch == result.executed_deploy_epoch
            assert browsed.trace.steps
            assert browsed.receipt_id and len(browsed.part_receipt_ids) == comparison_count + len(sources)
            assert comparison_count > len(sources) and last_comparison() is None
        if comparison in {"agree", "varying", "fixed"} and limit is None:
            allowed = await _add_persona(factory, ids, included_dimension_ids=[
                str(ids.d_merchant), str(ids.d_refund_region), str(ids.d_target_region)])
            scoped = await execute(factory, ids,
                'SELECT DISTINCT shared_region FROM fieldcompatmodel ORDER BY shared_region',
                persona_id=allowed)
            assert [row["shared_region"] for row in scoped.rows] == oracle
        if comparison == "agree" and limit is None:
            # JDBC transports a persona relation as an alias of this model.
            for suffix, expected in (("", oracle), (" LIMIT 0", [])):
                aliased = await execute(factory, ids,
                    'SELECT DISTINCT shared_region AS "Region" '
                    'FROM fieldcompatmodel_allowed ORDER BY "Region"' + suffix,
                    persona_id=allowed,
                    relation_aliases={"fieldcompatmodel_allowed": "fieldcompatmodel"})
                assert [row["Region"] for row in aliased.rows] == expected
                assert aliased.executed_deployed_version_id == scoped.executed_deployed_version_id


@pytest.mark.parametrize("execution_context", [False, True])
async def test_member_discovery_reports_truncation_without_caching_the_probe(monkeypatch, execution_context):
    import src.api.query_cache as qr_query_cache

    from fastapi import HTTPException
    from sqlalchemy import text
    from _field_surface_fixture import seed_groups
    from src.api import discover_members as discovery
    from src.api import routes
    from src.api.query_contracts import DiscoverMembersRequest, ExecuteRequest
    from src.execution import dispatcher
    from src.semantic.snapshot_resolver import reset_request_pins
    from test_field_compatibility_persona_surface_real_postgres import _TENANT, _user

    from shared.config.resolver import clear_cache
    from shared.db.models import ModelSetting
    from shared.cache.result_cache import ResultCache

    cap = 2
    system_setting = dispatcher.system_snapshot_get
    monkeypatch.setattr(dispatcher, "system_snapshot_get",
                        lambda key: cap + 1 if key == "result.max_rows" else system_setting(key))
    cache = ResultCache(ttl_seconds=60)
    monkeypatch.setattr(qr_query_cache, "_cache", cache)
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True)
        async with factory() as db:
            db.add(ModelSetting(model_id=ids.model, key="result.max_rows", value_json=cap))
            await db.commit()
        user = _user("tenant_admin")
        reset_request_pins()
        request = DiscoverMembersRequest(
            model_id=str(ids.model), dimension_name="merchant", execution_context=execution_context,
        )
        async with factory() as db:
            db.info["tenant_id"] = _TENANT
            complete = await discovery._handle_discover_members(request, db, current_user=user)
            await db.execute(text(f'INSERT INTO "{schema}".fact_payment VALUES (\'N\', \'Gamma\', 1, 0)'))
            await db.commit()
            capped = await discovery._handle_discover_members(request, db, current_user=user)
            if execution_context:
                from shared.db.models import Model

                model = await db.get(Model, ids.model)
                ordinary = ExecuteRequest(
                    model_id=request.model_id,
                    raw_query=f'SELECT "merchant" FROM "{model.slug}" GROUP BY "merchant" ORDER BY "merchant" LIMIT 3',
                    protocol="jdbc",
                )

                async def execute_ordinary():
                    return await routes._handle_execute(
                        ordinary, db, user.email, current_user=user, tenant_id=user.tenant_id,
                    )

                with pytest.raises(HTTPException) as after_probe:
                    await execute_ordinary()
                assert after_probe.value.status_code == 413
                assert len(cache) == 0
                override = await db.get(ModelSetting, (ids.model, "result.max_rows"))
                override.value_json = 3
                await db.commit()
                clear_cache()
                assert [row["merchant"] for row in (await execute_ordinary()).rows] == ["Alpha", "Beta", "Gamma"]
                assert len(cache) == 1

                async def with_cap(sql, row_limit):
                    return await routes._handle_execute(
                        ordinary.model_copy(update={"raw_query": sql, "row_limit": row_limit}),
                        db, user.email, current_user=user, tenant_id=user.tenant_id,
                    )

                capped_response = await with_cap(ordinary.raw_query, 2)
                assert [row["merchant"] for row in capped_response.rows] == ["Alpha", "Beta"]
                assert capped_response.truncated is True
                explicit_limit = await with_cap(ordinary.raw_query.removesuffix("3") + "2", 2)
                assert explicit_limit.rows == capped_response.rows
                assert explicit_limit.truncated is False

                override.value_json = 2
                await db.commit()
                clear_cache()
                with pytest.raises(HTTPException) as after_cap_change:
                    await execute_ordinary()
                assert after_cap_change.value.status_code == 413
        assert [member["value"] for member in complete.members] == ["Alpha", "Beta"]
        assert complete.complete is True and complete.truncated is False
        assert capped.members == complete.members
        assert capped.complete is False and capped.truncated is True


@pytest.fixture
def real_source_dialects(monkeypatch):
    from src.rewrite import dialect_resolution

    monkeypatch.setattr("src.routing.router.resolve_target_dialect_for_bound",
                        dialect_resolution.resolve_target_dialect_for_bound)
    monkeypatch.setattr("src.rewrite.source_sql._resolve_target_dialect",
                        dialect_resolution.resolve_target_dialect)


@pytest.mark.parametrize("connector,width,statement_limit,cap,result_bytes,request_bytes,mixed_fixed,batch_bytes", [
    # The first two cases need more keys than one comparison window holds.
    # The preferred window (8 MB in production), the key count and the
    # Redshift statement limit are scaled down 100 times together, so 300 keys
    # still need two BigQuery windows or three Redshift windows.
    ("bigquery", 400, 1_000_000, 300, None, None, False, 80_000),
    ("redshift", 600, 160_000, 300, None, None, False, 80_000),
    pytest.param("redshift", 5_000, 16_000_000, 3, None, None, True, None, id="redshift-mixed-width"),
    ("bigquery", 400_000, 1_000_000, 2, 600_000, None, False, None),
    ("bigquery", 4_200_000, 1_000_000, 2, 4_300_000, None, False, None),
    ("bigquery", 400_000, 1_000_000, 3, 600_000, 825_000, False, None),
])
async def test_shared_long_text_members_keep_global_prefix(
    monkeypatch, real_source_dialects, connector, width, statement_limit, cap, result_bytes, request_bytes,
    mixed_fixed, batch_bytes,
):
    from contextlib import closing
    from json import dumps, loads
    from types import SimpleNamespace

    import psycopg2
    from psycopg2.extras import RealDictCursor
    from fastapi import HTTPException
    from sqlalchemy import select, text
    from sqlglot import exp, parse_one
    from shared import source_executor, source_pool
    from shared.db.models import DataSource, FactGroupDimensionBinding, Model, ModelColumn, ProjectConnection
    from shared.security.credential_crypto import encrypt_json
    from shared.security.predicate_compiler import Principal
    from src.api import routes
    from src.execution import dispatcher
    from _field_surface_fixture import seed_groups
    from test_field_compatibility_persona_surface_real_postgres import _DB_URL, _TENANT, _user

    settings = routes._get_settings()
    monkeypatch.setattr("shared.config.settings.get_settings", lambda: SimpleNamespace(
        **{**vars(settings), "MEMBER_DISCOVERY_LIMIT": cap},
    ))
    if result_bytes is not None:
        monkeypatch.setattr(dispatcher, "effective_max_bytes", lambda: result_bytes)
    if request_bytes is not None:
        monkeypatch.setattr(source_executor, "BIGQUERY_REQUEST_MAX_BYTES", request_bytes)
    if batch_bytes is not None:
        from src.execution import member_comparison

        monkeypatch.setattr(member_comparison, "_PREFERRED_BATCH_BYTES", batch_bytes)
    requests = []

    class QueryJob:
        total_bytes_processed = 10

        def __init__(self, rows, columns):
            self.rows = rows
            self.schema = [SimpleNamespace(name=name) for name in columns]

        def done(self, **kwargs):
            return True

        def result(self, **kwargs):
            return self

        def __iter__(self):
            return iter(self.rows)

    class BigQueryClient:
        project = "test"
        location = "US"

        def query(self, sql, *, job_config, **kwargs):
            # Run the submitted SQL against the fixture source. Adapt the API
            # parameter and BigQuery's zero-based offset to PostgreSQL.
            tree = parse_one(sql, read="bigquery")
            for table in tree.find_all(exp.Table):
                table.set("catalog", None)
            parameters = job_config.query_parameters if job_config is not None else []
            args = None
            if parameters:
                parameter, = parameters
                requests.append(len(parameter.values))
                assert len(sql.encode()) <= statement_limit
                for access in list(tree.find_all(exp.Bracket)):
                    assert access.this.name == parameter.name
                    assert access.expressions[0].name == "slot"
                    access.replace(exp.column("value", table="keys"))
                for cast in list(tree.find_all(exp.Cast)):
                    if cast.to.this == exp.DType.BINARY:
                        value = cast.this
                        if isinstance(value, exp.Collate):
                            assert value.expression.to_py() == ""
                            value = value.this
                        cast.replace(exp.Anonymous(
                            this="CONVERT_TO", expressions=[value.copy(), exp.Literal.string("UTF8")],
                        ))
                unnest = tree.find(exp.Unnest)
                series, = unnest.expressions
                assert series.args["start"].to_py() == 0 and series.args["end"].to_py() == len(parameter.values) - 1
                input_relation = parse_one(
                    "SELECT value, ord - 1 AS slot FROM UNNEST(batch::text[]) WITH ORDINALITY AS input(value, ord)",
                    read="postgres",
                )
                input_relation.find(exp.Cast).set("this", exp.Var(this="%s"))
                unnest.replace(input_relation.subquery("keys"))
                args = (parameter.values,)
            with closing(psycopg2.connect(_DB_URL.replace("+asyncpg", ""))) as conn:
                with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                    cursor.execute(tree.sql(dialect="postgres"), args)
                    return QueryJob(cursor.fetchall(), [description.name for description in cursor.description])

        def close(self):
            pass

    acquire = source_pool.acquire_source_connection
    fetch = source_executor._fetch_pg_records_with_columns

    def acquire_postgres(*args, expected_connector, **kwargs):
        assert expected_connector == "redshift"
        return acquire(*args, expected_connector="postgresql", **kwargs)

    async def fetch_redshift(conn, sql, **kwargs):
        # Run the routed statement on PostgreSQL after adapting Redshift's
        # SUPER array transport. The remaining joins, grouping, ordering and
        # limits still run against the actual fixture tables.
        tree = parse_one(sql, read="redshift")
        if not any(column.name == "_member_key_slot" for column in tree.find_all(exp.Column)):
            return await fetch(conn, sql, **kwargs)
        assert len(sql.encode()) <= statement_limit
        keys = next(node for node in tree.find_all(exp.Subquery) if node.alias == "keys")
        rows = []
        for selection in keys.find_all(exp.Select):
            for item in selection.selects:
                if item.alias != "items":
                    continue
                if isinstance(item.this, exp.Array):
                    rows.extend([part.to_py() for part in pair.expressions] for pair in item.this.expressions)
                else:
                    rows.extend(loads(item.this.find(exp.Literal).this))
        requests.append(len(rows))
        inputs = parse_one(
            "SELECT entry->>0 AS value, CAST(entry->>1 AS int) AS slot "
            "FROM jsonb_array_elements(batch::jsonb) AS input(entry)",
            read="postgres",
        )
        next(column for column in inputs.find_all(exp.Column) if column.name == "batch").replace(
            exp.Literal.string(dumps(rows, ensure_ascii=False, separators=(",", ":"))),
        )
        keys.replace(inputs.subquery("keys"))
        for function in tree.find_all(exp.Anonymous):
            if function.name.upper() == "TO_VARBYTE":
                function.set("this", "CONVERT_TO")
        for cast in tree.find_all(exp.Cast):
            if mixed_fixed and cast.to.this == exp.DType.CHAR:
                # PostgreSQL accepts casts wider than Redshift's CHAR limit.
                assert cast.to.expressions[0].this.to_py() <= 4_096
            if cast.to.this == exp.DType.VARCHAR and any(
                param.this.name.upper() == "MAX" for param in cast.to.expressions
            ):
                cast.set("to", exp.DataType.build("text"))
        if mixed_fixed:
            # Redshift ignores trailing spaces for VARCHAR equality and order.
            # PostgreSQL needs explicit trimming to match that comparison.
            for key in (tree.args["group"].expressions[0], tree.args["order"].expressions[0].this):
                key.replace(exp.Trim(this=key.copy(), position="TRAILING"))
        return await fetch(conn, tree.sql(dialect="postgres"), **kwargs)

    if connector == "bigquery":
        monkeypatch.setattr(source_executor, "_build_bq_client", lambda conn: BigQueryClient())
    else:
        monkeypatch.setattr(source_pool, "acquire_source_connection", acquire_postgres)
        monkeypatch.setattr(source_executor, "_fetch_pg_records_with_columns", fetch_redshift)

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema)
        async with factory() as db:
            payment_binding = (await db.execute(select(FactGroupDimensionBinding).where(
                FactGroupDimensionBinding.fact_group_id == ids.payment_group,
                FactGroupDimensionBinding.conformed_dimension_id == ids.shared_region,
            ))).scalar_one()
            payment_binding.dimension_id = ids.d_merchant
            for index, (table, projection, column, column_id) in enumerate((
                ("fact_payment", "'N', key, 1, 0", "merchant", ids.c_pay_merchant),
                ("fact_refund", "key, 1", "region_code", ids.c_ref_region),
                ("fact_target", "key, 1", "region_code", ids.c_target_region),
            )):
                await db.execute(text(f'TRUNCATE "{schema}"."{table}"'))
                if mixed_fixed:
                    declaration = "char(10)" if index == 0 else "varchar(6000)"
                    await db.execute(text(f'ALTER TABLE "{schema}"."{table}" ALTER COLUMN "{column}" TYPE {declaration}'))
                    (await db.get(ModelColumn, column_id)).data_type = declaration
                await db.execute(text(
                    f'INSERT INTO "{schema}"."{table}" SELECT {projection} FROM '
                    "(SELECT LPAD(CAST(n AS text), :width, '0') AS key "
                    "FROM generate_series(CAST(:first AS integer), CAST(:last AS integer), 3) n) keys"
                ), {"width": 10 if mixed_fixed and index == 0 else 50_000 if request_bytes and index == 2 else width,
                    "first": index % cap, "last": cap - 1})
            source = await db.get(DataSource, ids.source)
            source.source_type = connector
            connection = await db.get(ProjectConnection, ids.connection)
            connection.connection_type = connector
            if connector == "bigquery":
                connection.encrypted_credentials = encrypt_json({"service_account_json": "test client", "project_id": "test"})
                connection.config = {"project_id": "test"}
            await db.commit()
        await publish(factory, ids)

        user = _user("tenant_admin")
        prefix_limit = 2 if mixed_fixed else 137
        for limit in ((1,) if result_bytes is not None else (None, prefix_limit)):
            requests.clear()
            async with factory() as db:
                db.info["tenant_id"] = _TENANT
                result = await routes._conformed_member_domain(
                    routes.DiscoverMembersRequest(model_id=str(ids.model), dimension_name="shared_region", limit=limit),
                    db, model=await db.get(Model, ids.model), current_user=user, effective_user=user,
                    persona=None, principal=Principal.from_current_user(user),
                )
            assert [member["value"] for member in result.members] == [
                f"{index:0{10 if mixed_fixed and index == 0 else width}}" for index in range(limit or cap)
            ]
            assert result.complete and result.truncated is (limit is not None)
            if request_bytes is not None:
                # Three inputs overflow the request limit together. The
                # governed retry can still discover the global first member.
                assert requests and max(requests) == 2
            elif result_bytes is not None:
                assert requests == [2, 2, 2]
            elif not mixed_fixed:
                assert requests and max(requests) < cap
        if mixed_fixed:
            async with factory() as db:
                await db.execute(text(f'UPDATE "{schema}".fact_refund SET region_code = :key'),
                                 {"key": "0" * 10 + " "})
                await db.commit()
                db.info["tenant_id"] = _TENANT
                with pytest.raises(HTTPException, match="equality would collapse") as refused:
                    await routes._conformed_member_domain(
                        routes.DiscoverMembersRequest(model_id=str(ids.model), dimension_name="shared_region"),
                        db, model=await db.get(Model, ids.model), current_user=user, effective_user=user,
                        persona=None, principal=Principal.from_current_user(user),
                    )
                assert refused.value.status_code == 422


@pytest.mark.skipif(not os.getenv("ACCEPTANCE_SPARK_HOST"), reason="requires the disposable Spark source")
async def test_shared_spark_char_members_reject_native_equality_collisions(real_source_dialects):
    from contextlib import closing

    from fastapi import HTTPException
    from pyhive import hive
    from sqlalchemy import select
    from shared.db.models import DataSource, FactGroupDimensionBinding, Model, ModelColumn, ProjectConnection
    from shared.security.credential_crypto import encrypt_json
    from shared.security.predicate_compiler import Principal
    from src.api import routes
    from _field_surface_fixture import seed_groups
    from test_field_compatibility_persona_surface_real_postgres import _TENANT, _user

    host = os.environ["ACCEPTANCE_SPARK_HOST"]
    port = int(os.getenv("ACCEPTANCE_SPARK_PORT", "10000"))
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema)
        with closing(hive.connect(host=host, port=port, auth="NOSASL")) as connection:
            with closing(connection.cursor()) as native:
                native.execute(f"CREATE DATABASE {schema}")
                try:
                    sources = (
                        ("fact_payment", "merchant", ids.c_pay_merchant, "char(1)", "'a'"),
                        ("fact_refund", "region_code", ids.c_ref_region, "char(2)", "'é'"),
                        ("fact_target", "region_code", ids.c_target_region, "varchar(8)", "'zz'"),
                    )
                    for table, column, _, declaration, value in sources:
                        native.execute(f"CREATE TABLE {schema}.{table} ({column} {declaration}) USING parquet")
                        native.execute(f"INSERT INTO {schema}.{table} VALUES ({value})")
                    native.execute(
                        f"SELECT merchant FROM {schema}.fact_payment UNION ALL "
                        f"SELECT region_code FROM {schema}.fact_refund UNION ALL "
                        f"SELECT region_code FROM {schema}.fact_target ORDER BY 1"
                    )
                    oracle = [row[0] for row in native.fetchall()]

                    async with factory() as db:
                        binding = (await db.execute(select(FactGroupDimensionBinding).where(
                            FactGroupDimensionBinding.fact_group_id == ids.payment_group,
                            FactGroupDimensionBinding.conformed_dimension_id == ids.shared_region,
                        ))).scalar_one()
                        binding.dimension_id = ids.d_merchant
                        (await db.get(DataSource, ids.source)).source_type = "hadoop_spark"
                        endpoint = await db.get(ProjectConnection, ids.connection)
                        endpoint.connection_type = "hadoop_spark"
                        endpoint.encrypted_credentials = encrypt_json({"host": host, "port": port})
                        for _, _, column_id, declaration, _ in sources:
                            (await db.get(ModelColumn, column_id)).data_type = declaration
                        await db.commit()
                    await publish(factory, ids)

                    user = _user("tenant_admin")

                    async def discover():
                        async with factory() as db:
                            db.info["tenant_id"] = _TENANT
                            return await routes._conformed_member_domain(
                                routes.DiscoverMembersRequest(model_id=str(ids.model), dimension_name="shared_region"),
                                db, model=await db.get(Model, ids.model), current_user=user, effective_user=user,
                                persona=None, principal=Principal.from_current_user(user),
                            )

                    result = await discover()
                    assert [member["value"] for member in result.members] == oracle
                    assert result.complete and not result.truncated

                    native.execute(f"INSERT OVERWRITE {schema}.fact_refund VALUES ('a ')")
                    native.execute(
                        f"SELECT COUNT(*) FROM {schema}.fact_payment p JOIN {schema}.fact_refund r "
                        "ON p.merchant = r.region_code"
                    )
                    assert native.fetchone() == (1,)
                    with pytest.raises(HTTPException, match="equality would collapse") as refused:
                        await discover()
                    assert refused.value.status_code == 422
                finally:
                    native.execute(f"DROP DATABASE {schema} CASCADE")


@pytest.mark.skipif(
    not (os.getenv("ACCEPTANCE_SQLSERVER_HOST") and os.getenv("ACCEPTANCE_SQLSERVER_PASSWORD")),
    reason="requires the disposable SQL Server source",
)
@pytest.mark.parametrize("declaration", ["varchar(50)", "text", "ntext"])
async def test_shared_sqlserver_members_match_native_order(declaration, real_source_dialects):
    import aioodbc
    from sqlalchemy import select
    from shared.db.models import DataSource, FactGroupDimensionBinding, Model, ModelColumn, ProjectConnection
    from shared.security.credential_crypto import encrypt_json
    from shared.security.predicate_compiler import Principal
    from src.api import routes
    from _field_surface_fixture import seed_groups
    from test_field_compatibility_persona_surface_real_postgres import _TENANT, _user

    host = os.environ["ACCEPTANCE_SQLSERVER_HOST"]
    password = os.environ["ACCEPTANCE_SQLSERVER_PASSWORD"]
    driver = os.environ.get("ACCEPTANCE_SQLSERVER_DRIVER", "ODBC Driver 18 for SQL Server")
    dsn = f"DRIVER={{{driver}}};SERVER={host};DATABASE=master;UID=sa;PWD={password};TrustServerCertificate=yes"
    conn = await aioodbc.connect(dsn=dsn, autocommit=True)
    try:
        async with _isolated_schema() as (factory, schema), conn.cursor() as native:
            ids = await seed_groups(factory, schema)
            sources = [("fact_payment", "merchant", ids.c_pay_merchant, ["a-c", None]),
                       ("fact_refund", "region_code", ids.c_ref_region, ["ab", "ä"]),
                       ("fact_target", "region_code", ids.c_target_region, ["O'Reilly", "zz"])]
            if declaration in {"text", "ntext"}:
                sources[2][3].append("z" * 9001)
            if declaration == "ntext":
                sources[0][3].append("漢字")
            await native.execute(f"CREATE SCHEMA [{schema}]")
            try:
                for table, column, _, keys in sources:
                    await native.execute(
                        f"CREATE TABLE [{schema}].[{table}] "
                        f"([{column}] {declaration} COLLATE SQL_Latin1_General_CP1_CI_AS)"
                    )
                    await native.executemany(
                        f"INSERT INTO [{schema}].[{table}] VALUES (?)", [(key,) for key in keys],
                    )
                native_key = {
                    "text": "CAST(raw_key AS VARCHAR(MAX))",
                    "ntext": "CAST(raw_key AS NVARCHAR(MAX))",
                }.get(declaration, "raw_key")
                union = " UNION ALL ".join(f"SELECT [{column}] FROM [{schema}].[{table}]"
                                           for table, column, _, _ in sources)
                await native.execute(f"SELECT {native_key} FROM ({union}) domain(raw_key) "
                                     f"ORDER BY CASE WHEN {native_key} IS NULL THEN 1 ELSE 0 END, {native_key}")
                oracle = [row[0] for row in await native.fetchall()]
                if declaration.startswith("varchar"):
                    await native.execute(
                        f"SELECT CAST(raw_key AS NVARCHAR(MAX)) FROM ({union}) domain(raw_key) "
                        "ORDER BY CASE WHEN raw_key IS NULL THEN 1 ELSE 0 END, CAST(raw_key AS NVARCHAR(MAX))"
                    )
                    assert oracle[:2] != [row[0] for row in (await native.fetchall())[:2]]

                async with factory() as db:
                    payment_binding = (await db.execute(select(FactGroupDimensionBinding).where(
                        FactGroupDimensionBinding.fact_group_id == ids.payment_group,
                        FactGroupDimensionBinding.conformed_dimension_id == ids.shared_region,
                    ))).scalar_one()
                    payment_binding.dimension_id = ids.d_merchant
                    source = await db.get(DataSource, ids.source)
                    source.source_type = "sqlserver"
                    connection = await db.get(ProjectConnection, ids.connection)
                    connection.connection_type = "sqlserver"
                    connection.encrypted_credentials = encrypt_json({
                        "host": host, "database": "master", "user": "sa", "password": password, "driver": driver,
                    })
                    connection.config = {"trust_server_certificate": True}
                    for _, _, column_id, _ in sources:
                        column = await db.get(ModelColumn, column_id)
                        column.data_type = declaration
                        column.is_nullable = True
                    await db.commit()
                await publish(factory, ids)

                user = _user("tenant_admin")
                async with factory() as db:
                    db.info["tenant_id"] = _TENANT
                    for limit in (2, None):
                        result = await routes._conformed_member_domain(
                            routes.DiscoverMembersRequest(
                                model_id=str(ids.model), dimension_name="shared_region", limit=limit,
                            ),
                            db, model=await db.get(Model, ids.model), current_user=user,
                            effective_user=user, persona=None, principal=Principal.from_current_user(user),
                        )
                        assert [member["value"] for member in result.members] == oracle[:limit]
                        assert result.complete
                        assert result.truncated is (limit is not None)

                browsed = await execute(factory, ids,
                    'SELECT DISTINCT shared_region FROM fieldcompatmodel ORDER BY shared_region LIMIT 2')
                assert [row["shared_region"] for row in browsed.rows] == oracle[:2]
            finally:
                for table, _, _, _ in sources:
                    await native.execute(f"DROP TABLE IF EXISTS [{schema}].[{table}]")
                await native.execute(f"DROP SCHEMA [{schema}]")
    finally:
        await conn.close()


@pytest_asyncio.fixture(autouse=True)
async def runtime_lifecycle():
    yield
    await retire_question_workareas()
    await close_runtime_database()


@pytest.mark.parametrize("measures, expected", [
    ("SUM(amount) AS amount, SUM(refund_amount) AS refund_amount", [
        {"region_name": "East", "amount": Decimal("30"), "refund_amount": None},
        {"region_name": "North", "amount": Decimal("20"), "refund_amount": Decimal("3")},
        {"region_name": "South", "amount": Decimal("20.25"), "refund_amount": Decimal("4")},
        {"region_name": "West", "amount": None, "refund_amount": Decimal("5")},
    ]),
    ("SUM(amount) AS amount, SUM(refund_amount) AS refund_amount, SUM(target_amount) AS target_amount", [
        {"region_name": "East", "amount": Decimal("30"), "refund_amount": None, "target_amount": None},
        {"region_name": "North", "amount": Decimal("20"), "refund_amount": Decimal("3"), "target_amount": Decimal("25")},
        {"region_name": "South", "amount": Decimal("20.25"), "refund_amount": Decimal("4"), "target_amount": Decimal("0")},
        {"region_name": "West", "amount": None, "refund_amount": Decimal("5"), "target_amount": Decimal("10")},
    ]),
])
async def test_neutral_dimension_aligns_two_and_three_groups_without_declaration(measures, expected):
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        result = await execute(factory, ids, f'SELECT region_name, {measures} FROM fieldcompatmodel GROUP BY region_name ORDER BY region_name')
        assert result.rows == expected
        assert result.route_type == "composite"


async def test_five_measures_across_groups_are_answered_under_the_default_build_limit(monkeypatch):
    """Bug-13494: one part per measure, built one after another; a finished part no
    longer holds a build slot, so five parts fit the default limit of four builds."""
    from shared.config.settings import Settings, get_settings
    from shared.db.models import Measure

    monkeypatch.setattr(get_settings(), "RUNTIME_WORKAREA_MAX_CONCURRENT_BUILDS",
                        Settings.model_fields["RUNTIME_WORKAREA_MAX_CONCURRENT_BUILDS"].default)
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            db.add(Measure(model_id=ids.model, name="target_peak", source_column_id=ids.c_target_amount,
                           measure_type="standard", data_type="numeric", default_agg="max"))
            await db.commit()
        await publish(factory, ids)
        result = await execute(factory, ids, (
            'SELECT region_name, SUM(amount) AS amount, SUM(fee) AS fee, SUM(refund_amount) AS refund_amount, '
            'SUM(target_amount) AS target_amount, MAX(target_peak) AS target_peak '
            'FROM fieldcompatmodel GROUP BY region_name ORDER BY region_name'))
        assert result.route_type == "composite"
        assert result.rows == [
            {"region_name": "East", "amount": Decimal("30"), "fee": Decimal("3"),
             "refund_amount": None, "target_amount": None, "target_peak": None},
            {"region_name": "North", "amount": Decimal("20"), "fee": Decimal("1"),
             "refund_amount": Decimal("3"), "target_amount": Decimal("25"), "target_peak": Decimal("25")},
            {"region_name": "South", "amount": Decimal("20.25"), "fee": Decimal("2"),
             "refund_amount": Decimal("4"), "target_amount": Decimal("0"), "target_peak": Decimal("0")},
            {"region_name": "West", "amount": None, "fee": None,
             "refund_amount": Decimal("5"), "target_amount": Decimal("10"), "target_peak": Decimal("10")},
        ]


async def test_row_rule_on_a_dimension_every_group_carries_restricts_every_group():
    """A rule applies wherever its dimension binds: here, in all three groups."""
    from sqlalchemy import update
    from shared.db.models import RowSecurityRule
    sql = ('SELECT region_name, SUM(amount) AS amount, SUM(refund_amount) AS refund_amount, '
           'SUM(target_amount) AS target_amount FROM fieldcompatmodel GROUP BY region_name ORDER BY region_name')
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            # The fixture's own rule sits on a Payments-only field; replace it.
            await db.execute(update(RowSecurityRule).where(RowSecurityRule.model_id == ids.model)
                             .values(is_enabled=False))
            db.add(RowSecurityRule(model_id=ids.model, name="north by name", dimension_path="region_name",
                                   rule_type="role_predicate", predicate_expression="in('region_name', 'North')",
                                   applies_to_roles=["north"], is_enabled=True))
            await db.commit()
        await publish(factory, ids)
        restricted = await execute(factory, ids, sql, roles=("tenant_admin", "north"))
        assert restricted.rows == [{"region_name": "North", "amount": Decimal("20"),
                                    "refund_amount": Decimal("3"), "target_amount": Decimal("25")}]
        assert len((await execute(factory, ids, sql)).rows) == 4  # an unrestricted caller still sees every region


async def test_rule_owners_survive_colliding_physical_names_on_real_postgres():
    """Bug-12077: OR grants keep their own rows after physical remapping.

    Real model, live rules/personas, deployed snapshot, binding, routing and
    source execution. The 999 row satisfies neither of the original grants.
    """
    from fastapi import HTTPException
    from sqlalchemy import delete, select, text
    from shared.db.models import Dimension, Join, ModelColumn, RowSecurityRule
    from _field_surface_fixture import seed_groups

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True)
        async with factory() as db:
            await db.execute(delete(RowSecurityRule).where(RowSecurityRule.model_id == ids.model))
            # The join uses customer id, independently of either region value.
            join = (await db.execute(select(Join).where(Join.model_id == ids.model))).scalar_one()
            join.left_column_id, join.right_column_id = ids.c_pay_merchant, ids.c_reg_name
            (await db.get(ModelColumn, ids.c_reg_code)).is_primary_key = False
            (await db.get(ModelColumn, ids.c_reg_name)).is_primary_key = True
            (await db.get(Dimension, ids.d_region_code)).name = "order_region"
            customer = await db.get(Dimension, ids.d_region_name)
            customer.name, customer.source_column_id = "customer_region", ids.c_reg_code
            await db.execute(text(f'TRUNCATE "{schema}".fact_payment, "{schema}".dim_region'))
            await db.execute(text(f'ALTER TABLE "{schema}".dim_region DROP CONSTRAINT dim_region_pkey'))
            await db.execute(text(f'ALTER TABLE "{schema}".dim_region ADD PRIMARY KEY (region_name)'))
            await db.execute(text(f'INSERT INTO "{schema}".dim_region VALUES '
                                  "('A','one','x'), ('B','two','x'), ('B','denied','x')"))
            await db.execute(text(f'INSERT INTO "{schema}".fact_payment VALUES '
                                  "('A','one',10,0), ('B','two',20,0), ('A','denied',999,0)"))
            db.add_all([
                RowSecurityRule(model_id=ids.model, name=name, dimension_path=dimension,
                    rule_type="role_predicate", predicate_expression=f"in('{dimension}', '{value}')",
                    applies_to_roles=[role], is_enabled=True)
                for name, dimension, value, role in (
                    ("customer A", "customer_region", "A", "customer_a"),
                    ("order B", "order_region", "B", "order_b"),
                )
            ])
            await db.commit()
            oracle = (await db.execute(text(
                f'SELECT c.region_code, o.region_code, SUM(o.amount) FROM "{schema}".fact_payment o '
                f'JOIN "{schema}".dim_region c ON c.region_name=o.merchant '
                "WHERE c.region_code='A' OR o.region_code='B' "
                "GROUP BY c.region_code,o.region_code ORDER BY c.region_code,o.region_code"
            ))).all()
            assert oracle == [("A", "A", Decimal("10")), ("B", "B", Decimal("20"))]
        await publish(factory, ids)
        allowed = await _add_persona(factory, ids, restricted_tag=True,
            included_measure_ids=[str(ids.m_amount), str(ids.m_fee)],
            included_dimension_ids=[str(ids.d_region_code), str(ids.d_region_name)])
        denied = await _add_persona(factory, ids, included_measure_ids=[str(ids.m_amount)],
                                   included_dimension_ids=[str(ids.d_region_code)])
        grouped = ('SELECT customer_region,order_region,SUM(amount) AS total FROM fieldcompatmodel '
                   'GROUP BY customer_region,order_region ORDER BY customer_region,order_region')
        expected = [{"customer_region": customer, "order_region": order, "total": total}
                    for customer, order, total in oracle]
        for roles, rows in (
            (("viewer", "customer_a", "order_b"), expected),
            (("viewer", "customer_a"), expected[:1]),
            (("viewer", "order_b"), expected[1:]),
            (("viewer",), []),
        ):
            for force in ("source", None):
                result = await execute(factory, ids, grouped, roles=roles, persona_id=allowed,
                                       fact_group_id=ids.payment_group, force_route=force)
                assert result.rows == rows
                total = await execute(factory, ids, 'SELECT SUM(amount) AS total FROM fieldcompatmodel',
                    roles=roles, persona_id=allowed, fact_group_id=ids.payment_group, force_route=force)
                assert total.rows == [{"total": sum((row["total"] for row in rows), Decimal(0)) if rows else None}]
        roles = ("viewer", "customer_a", "order_b")
        detail = await execute(factory, ids, grouped.replace("AS total", "AS amount"),
            roles=roles, persona_id=allowed, fact_group_id=ids.payment_group, force_route="raw")
        assert detail.rows == [{"customer_region": row["customer_region"], "order_region": row["order_region"],
                                "amount": row["total"]} for row in expected]
        for sql, persona in ((grouped, denied), ('SELECT SUM(fee) FROM fieldcompatmodel', allowed)):
            with pytest.raises(HTTPException) as refused:
                await execute(factory, ids, sql, roles=roles, persona_id=persona,
                              fact_group_id=ids.payment_group)
            assert refused.value.status_code in (403, 422)
        # A materialized answer must keep both semantic fields even though
        # their source columns have the same spelling (Bug-12059/12077).
        import uuid
        from datetime import datetime, timezone
        from shared.db.models import AggregateColumn, AggregateDefinition, DataTarget, Model
        from src.semantic.binder import invalidate_aggregate_inventory

        target_id, aggregate_id = uuid.uuid4(), uuid.uuid4()
        async with factory() as db:
            model = await db.get(Model, ids.model)
            await db.execute(text(f'CREATE TABLE "{schema}".owned_security_aggregate AS '
                f'SELECT c.region_code AS customer_key, o.region_code AS order_key, SUM(o.amount) AS amount__sum '
                f'FROM "{schema}".fact_payment o JOIN "{schema}".dim_region c ON c.region_name=o.merchant '
                'GROUP BY c.region_code,o.region_code'))
            db.add(DataTarget(id=target_id, model_id=ids.model, project_connection_id=ids.connection,
                              target_type="postgresql", display_name="Owner fixture", config={"schema": schema}))
            await db.flush()
            db.add(AggregateDefinition(id=aggregate_id, model_id=ids.model, target_id=target_id,
                physical_table_name="owned_security_aggregate", target_schema=schema, status="fresh",
                grain=["customer_region", "order_region"], grain_physical_cols=["customer_key", "order_key"],
                built_for_version_id=model.deployed_version_id, built_for_epoch=model.deploy_epoch,
                last_refreshed_at=datetime.now(timezone.utc), is_stale=False, creation_reason="manual"))
            await db.flush()
            await record_aggregate_build_bindings(db, aggregate_id)
            db.add(AggregateColumn(aggregate_definition_id=aggregate_id, measure_id=ids.m_amount,
                physical_col_name="amount__sum", stat_type="sum", aggregation_function="sum"))
            await db.commit()
        from shared.db.models import Measure
        from src.api import routes

        async def assert_published_answer(force=None):
            routes._cache.clear()
            invalidate_aggregate_inventory(ids.model)
            result = await execute(factory, ids, grouped, roles=roles, persona_id=allowed,
                                   fact_group_id=ids.payment_group, force_route=force)
            assert result.rows == expected
            assert result.route_type == "aggregate"
            assert str(result.aggregate_id) == str(aggregate_id)
            assert result.executed_deployed_version_id == str(model.deployed_version_id)
            assert result.executed_deploy_epoch == model.deploy_epoch

        await assert_published_answer()
        await assert_published_answer("aggregate")
        async with factory() as db:
            await db.delete(await db.get(Measure, ids.m_amount))
            await db.commit()
        await assert_published_answer()
        async with factory() as db:
            replacement = Measure(model_id=ids.model, name="amount", source_column_id=ids.c_pay_fee,
                                  measure_type="standard", default_agg="sum", data_type="numeric")
            db.add(replacement)
            await db.commit()
            assert replacement.id != ids.m_amount
        await assert_published_answer()
        async with factory() as db:
            statistic = (await db.scalars(select(AggregateColumn).where(
                AggregateColumn.aggregate_definition_id == aggregate_id,
            ))).one()
            assert (statistic.measure_id, statistic.stat_type) == (ids.m_amount, "sum")
            assert (await db.get(AggregateDefinition, aggregate_id)).status == "fresh"


async def test_security_identity_is_preserved_through_real_source_and_aggregate_execution():
    """Bug-12059: bound policy identity, not source spelling, controls serving.

    Real deployed model, policy DB, persona binder, matcher, execution recheck
    and shared source executor. Both accelerated and source answers are checked
    against an independent SQL calculation over the disposable source fixture.
    """
    import uuid
    from datetime import datetime, timezone
    from fastapi import HTTPException
    from sqlalchemy import text, update
    from shared.db.models import AggregateColumn, AggregateDefinition, DataTarget, Dimension, Model, RowSecurityRule
    from src.semantic.binder import invalidate_aggregate_inventory
    from _field_surface_fixture import seed_groups

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True)
        async with factory() as db:
            (await db.get(Dimension, ids.d_region_code)).name = "customer_region"
            (await db.get(Dimension, ids.d_merchant)).name = "region_code"
            await db.execute(update(RowSecurityRule).where(RowSecurityRule.model_id == ids.model).values(
                dimension_path="customer_region", predicate_expression="in('customer_region', 'A')",
                applies_to_roles=["restricted"],
            ))
            await db.execute(text(f'TRUNCATE "{schema}".fact_payment'))
            await db.execute(text(f'INSERT INTO "{schema}".fact_payment VALUES '
                                  "('A','B',10,0), ('B','A',999,0)"))
            await db.commit()
        await publish(factory, ids)
        allowed = await _add_persona(factory, ids, included_measure_ids=[str(ids.m_amount)],
                                     included_dimension_ids=[str(ids.d_region_code)])
        denied = await _add_persona(factory, ids, included_measure_ids=[str(ids.m_amount)],
                                    included_dimension_ids=[str(ids.d_region_name)])
        target_id, aggregate_id = uuid.uuid4(), uuid.uuid4()
        async with factory() as db:
            expected = (await db.execute(text(
                f'SELECT SUM(amount) FROM "{schema}".fact_payment WHERE region_code = \'A\''
            ))).scalar_one()
            assert expected == Decimal("10")
            model = await db.get(Model, ids.model)
            db.add(DataTarget(id=target_id, model_id=ids.model, project_connection_id=ids.connection,
                              target_type="postgresql", display_name="Identity fixture", config={"schema": schema}))
            await db.flush()
            db.add(AggregateDefinition(
                id=aggregate_id, model_id=ids.model, target_id=target_id,
                physical_table_name="identity_aggregate", target_schema=schema, status="fresh",
                grain=["region_code"], grain_physical_cols=["region_code"],
                built_for_version_id=model.deployed_version_id, built_for_epoch=model.deploy_epoch,
                last_refreshed_at=datetime.now(timezone.utc), is_stale=False, creation_reason="manual",
            ))
            await db.flush()
            await record_aggregate_build_bindings(db, aggregate_id)
            db.add(AggregateColumn(aggregate_definition_id=aggregate_id, measure_id=ids.m_amount,
                                   physical_col_name="amount__sum", stat_type="sum", aggregation_function="sum"))
            await db.commit()

        sql = 'SELECT SUM(amount) AS total FROM fieldcompatmodel'
        for dimension, backing, stored, safe in (
            ("region_code", "merchant", "region_code", False),
            ("customer_region", "region_code", "customer_region", True),
            ("customer_region", "region_code", "stored_security_region", True),
        ):
            async with factory() as db:
                await db.execute(text(f'DROP TABLE IF EXISTS "{schema}".identity_aggregate'))
                await db.execute(text(f'CREATE TABLE "{schema}".identity_aggregate AS '
                    f'SELECT "{backing}" AS "{stored}", SUM(amount) AS amount__sum '
                    f'FROM "{schema}".fact_payment GROUP BY "{backing}"'))
                aggregate = await db.get(AggregateDefinition, aggregate_id)
                aggregate.grain, aggregate.grain_physical_cols = [dimension], [stored]
                await db.commit()
            invalidate_aggregate_inventory(ids.model)
            for roles in (("viewer", "restricted"), ("tenant_admin", "restricted")):
                for force in ("source", None, "aggregate"):
                    kwargs = dict(roles=roles, persona_id=allowed, fact_group_id=ids.payment_group, force_route=force)
                    if force == "aggregate" and not safe:
                        with pytest.raises(HTTPException) as refused:
                            await execute(factory, ids, sql, **kwargs)
                        assert refused.value.status_code == 422
                    else:
                        result = await execute(factory, ids, sql, **kwargs)
                        assert result.rows == [{"total": expected}]
                        assert result.route_type == ("aggregate" if safe and force != "source" else "source")
                # A denied query field is rejected by persona binding even if
                # the aggregate can safely apply the caller's row policy.
                with pytest.raises(HTTPException) as refused:
                    await execute(factory, ids, 'SELECT customer_region, SUM(amount) FROM fieldcompatmodel GROUP BY customer_region',
                                  roles=roles, persona_id=denied, fact_group_id=ids.payment_group, force_route=None)
                assert refused.value.status_code in (403, 422)
        # Keep the audience-coverage contract: unmatched viewers get no rows;
        # the established privileged coverage exemption still gets all rows.
        for roles, expected_total in ((("viewer",), None), (("tenant_admin",), Decimal("1009"))):
            result = await execute(factory, ids, sql, roles=roles, fact_group_id=ids.payment_group,
                                   persona_id=allowed, force_route=None)
            assert result.rows == [{"total": expected_total}]
        # Bug-12066: a second policy's stored output can be the first policy's
        # source spelling. Both predicates still bind to their own fields.
        async with factory() as db:
            db.add(RowSecurityRule(model_id=ids.model, name="other region", dimension_path="region_code",
                rule_type="role_predicate", predicate_expression="in('region_code', 'B')",
                applies_to_roles=["restricted"], is_enabled=True))
            await db.execute(text(f'DROP TABLE "{schema}".identity_aggregate'))
            await db.execute(text(f'CREATE TABLE "{schema}".identity_aggregate AS '
                f'SELECT region_code AS customer_region, merchant AS region_code, SUM(amount) AS amount__sum '
                f'FROM "{schema}".fact_payment GROUP BY region_code, merchant'))
            aggregate = await db.get(AggregateDefinition, aggregate_id)
            aggregate.grain = ["customer_region", "region_code"]
            aggregate.grain_physical_cols = ["customer_region", "region_code"]
            await db.commit()
        invalidate_aggregate_inventory(ids.model)
        for force in ("source", None, "aggregate"):
            result = await execute(factory, ids, sql, roles=("viewer", "restricted"),
                fact_group_id=ids.payment_group, force_route=force)
            assert result.rows == [{"total": expected}]
            assert result.route_type == ("source" if force == "source" else "aggregate")


async def test_having_input_takes_precedence_over_output_alias_on_both_routes():
    import uuid
    from datetime import datetime, timezone

    from fastapi import HTTPException
    from sqlalchemy import text

    from shared.db.models import AggregateColumn, AggregateDefinition, DataTarget, Measure, Model
    from src.semantic.binder import invalidate_aggregate_inventory
    from _field_surface_fixture import seed_groups

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True)
        async with factory() as db:
            (await db.get(Measure, ids.m_fee)).name = "total"
            await db.commit()
        await publish(factory, ids)
        restricted = await _add_persona(factory, ids, restricted_tag=True)
        target_id, aggregate_id = uuid.uuid4(), uuid.uuid4()
        async with factory() as db:
            model = await db.get(Model, ids.model)
            await db.execute(text(f'CREATE TABLE "{schema}".merchant_totals AS '
                                  f'SELECT merchant, SUM(amount) AS amount_sum, SUM(fee) AS fee_sum '
                                  f'FROM "{schema}".fact_payment GROUP BY merchant'))
            db.add(DataTarget(id=target_id, model_id=ids.model, project_connection_id=ids.connection,
                              target_type="postgresql", display_name="Merchant totals", config={"schema": schema}))
            await db.flush()
            db.add(AggregateDefinition(
                id=aggregate_id, model_id=ids.model, target_id=target_id,
                physical_table_name="merchant_totals", target_schema=schema, status="fresh",
                grain=["merchant"], grain_physical_cols=["merchant"],
                built_for_version_id=model.deployed_version_id, built_for_epoch=model.deploy_epoch,
                last_refreshed_at=datetime.now(timezone.utc), is_stale=False, creation_reason="manual",
            ))
            await db.flush()
            await record_aggregate_build_bindings(db, aggregate_id)
            db.add_all([
                AggregateColumn(aggregate_definition_id=aggregate_id, measure_id=measure,
                                physical_col_name=stored, stat_type="sum", aggregation_function="sum")
                for measure, stored in ((ids.m_amount, "amount_sum"), (ids.m_fee, "fee_sum"))
            ])
            await db.commit()
        invalidate_aggregate_inventory(ids.model)

        for force in ("source", "aggregate"):
            options = dict(force_route=force, fact_group_id=ids.payment_group)
            for label in ("total", '"total"'):
                sql = (f"SELECT merchant, SUM(amount) AS {label} FROM fieldcompatmodel "
                       f"GROUP BY Merchant HAVING {label} > 1")
                with pytest.raises(HTTPException) as refused:
                    await execute(factory, ids, sql, persona_id=restricted, **options)
                assert refused.value.status_code == 403
                assert refused.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"

                result = await execute(factory, ids, sql, **options)
                assert result.route_type == force
                assert result.rows == [{"merchant": "Beta", "total": Decimal("20.25")}]

            sql = ('SELECT Merchant, SUM(amount) AS "TOTAL" FROM fieldcompatmodel '
                   'GROUP BY merchant HAVING "TOTAL" > 1 ORDER BY merchant')
            for persona_id in (None, restricted):
                result = await execute(factory, ids, sql, persona_id=persona_id, **options)
                assert result.route_type == force
                assert result.rows == [
                    {"merchant": "Alpha", "TOTAL": Decimal("10.50")},
                    {"merchant": "Beta", "TOTAL": Decimal("20.25")},
                ]

        # The same fresh aggregate holds SUM(amount), but its grain has no raw amount key.
        result = await execute(
            factory, ids, 'SELECT amount, SUM(amount) AS total FROM fieldcompatmodel GROUP BY Amount',
            force_route=None, fact_group_id=ids.payment_group,
        )
        assert result.route_type == "source"
        assert sorted((row["amount"], row["total"]) for row in result.rows) == [
            (Decimal("10.50"), Decimal("10.50")),
            (Decimal("20.25"), Decimal("20.25")),
        ]


async def test_having_binds_aliases_and_qualifiers_on_a_model_with_hidden_fields():
    from fastapi import HTTPException
    from shared.db.models import ModelColumn
    from _field_surface_fixture import seed_groups

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True)
        async with factory() as db:
            (await db.get(ModelColumn, ids.c_pay_fee)).is_hidden = True
            await db.commit()
        await publish(factory, ids)

        base = "SELECT merchant, SUM(amount) AS total FROM fieldcompatmodel"
        group = "GROUP BY merchant"
        for relation, predicate in (("", "total > 15"), ('AS "S"', 'MAX("S".amount) > 15')):
            result = await execute(factory, ids, f"{base} {relation} {group} HAVING {predicate}")
            assert result.route_type == "source"
            assert result.rows == [{"merchant": "Beta", "total": Decimal("20.25")}]

        for relation, predicate in (("", "SUM(fee) > 0"), ("AS s", 'MAX("S".amount) > 15')):
            with pytest.raises(HTTPException) as refused:
                await execute(factory, ids, f"{base} {relation} {group} HAVING {predicate}")
            assert refused.value.status_code == 422
            assert refused.value.detail["sqlstate"] == "42703"


async def test_having_reads_a_dimension_from_an_otherwise_unused_join():
    from _field_surface_fixture import seed_groups

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True)
        result = await execute(
            factory, ids,
            "SELECT merchant, SUM(amount) AS total FROM fieldcompatmodel "
            "GROUP BY merchant HAVING MAX(region_name) = 'North'",
            fact_group_id=ids.payment_group,
        )
        assert result.route_type == "source"
        assert result.rows == [{"merchant": "Alpha", "total": Decimal("10.50")}]


async def test_a_question_across_groups_is_answered_when_its_receipt_cannot_be_written(monkeypatch):
    """Bug-11321: the receipt is an internal log; the working tables are what the answer needs."""
    import shared.db.runtime_workarea_publication as publication
    from src.api import routes

    sql = ('SELECT region_name, SUM(amount) AS amount, SUM(refund_amount) AS refund_amount '
           'FROM fieldcompatmodel GROUP BY region_name ORDER BY region_name')
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        expected = (await execute(factory, ids, sql)).rows

        async def refuse(**_kwargs):
            raise RuntimeError("receipt store refused")

        monkeypatch.setattr(publication, "stage_execution_receipt", refuse)
        unstored = await execute(factory, ids, sql)
        assert unstored.rows == expected and unstored.receipt_id is None
        # No receipt can even be built: still answered.
        def unbuildable(**_kwargs):
            raise ValueError("receipt evidence is inconsistent")

        monkeypatch.setattr('src.composition.composite_receipt.build_parent_composite_receipt_draft', unbuildable)
        unbuilt = await execute(factory, ids, sql)
        assert unbuilt.rows == expected and unbuilt.receipt_id is None
        # Nor the receipt of any one part, on a first run or on a repeat that
        # reuses the working tables: still answered.
        monkeypatch.setattr('src.receipts.build_execution_receipt_draft', unbuildable)
        for _run in ("first", "repeat"):
            parts_unbuilt = await execute(factory, ids, sql, force_route=None)
            assert parts_unbuilt.rows == expected and parts_unbuilt.receipt_id is None


async def test_conformed_name_in_a_question_about_one_group():
    """The answer identifies the caller's selected population (Bug-17335)."""
    from fastapi import HTTPException

    sql = ('SELECT shared_region, SUM(refund_amount) AS refunds FROM fieldcompatmodel '
           'GROUP BY shared_region ORDER BY refunds DESC LIMIT 2')
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        allowed = await _add_persona(factory, ids, included_measure_ids=[str(ids.m_refund)],
                                     included_dimension_ids=[str(ids.d_refund_region)])
        result = await execute(factory, ids, sql, persona_id=allowed)
        assert result.rows == [{"shared_region": "W", "refunds": Decimal("5")},
                               {"shared_region": "S", "refunds": Decimal("4")}]
        assert result.executed_fact_group_id == str(ids.refund_group)
        # The same answer with no persona, and the group's own name still works.
        assert (await execute(factory, ids, sql)).rows == result.rows
        own = await execute(factory, ids, sql.replace("shared_region", "refund_region"))
        assert [row["refunds"] for row in own.rows] == [Decimal("5"), Decimal("4")]
        # A persona without the backing dimension gets the ordinary refusal,
        # which names neither the dimension nor the fact group.
        denied = await _add_persona(factory, ids, included_measure_ids=[str(ids.m_refund)],
                                    included_dimension_ids=[str(ids.d_region_name)])
        with pytest.raises(HTTPException) as refusal:
            await execute(factory, ids, sql, persona_id=denied)
        assert refusal.value.status_code in (403, 422)
        assert "refund_region" not in str(refusal.value.detail)
        assert "Refunds" not in str(refusal.value.detail)


@pytest.mark.parametrize("groups,cap,limit,refuses_incomplete", [
    ((["1"], ["1.0"], ["1.00"]), 1, None, False),
    ((["10"], ["2"], ["20"]), 1, 1, False),
    ((['null', '"x"', 'false', '[2]', '{"x":1}', '9007199254740993.25', None],
      ['"x"', 'true', '[2.0]', '{"x":1.0}'], []), 100, None, False),
    ((['"east"', '"1"', '1', 'null', None],
      ['"east"', '"null"', '"true"', 'true', '"a]b[c"'], []), 100, None, False),
    # More than the cap in a JSONB child is incomplete; refuse at its first
    # governed read rather than merging independent OFFSET pages.
    (([str(n) for n in range(2, 13)], ["1.0", "2.0", "20"], ["1.00", "30"]), 2, 2, True),
    ((["10", "2"], ["2.0", "3"], []), 2, 10, False),
])
@pytest.mark.parametrize("shared_name", ["shared_region", "merchant"])
async def test_shared_jsonb_member_prefix_uses_database_equality_and_order(monkeypatch, groups, cap, limit, refuses_incomplete, shared_name):
    """Bug-12112/Bug-12453: real JSONB -> governed discovery -> typed merge.

    Compare a whole/limited domain with independent PostgreSQL UNION semantics;
    preserve JSON null versus SQL NULL, exact numbers and compound JSON values.
    Related scalar/cap/NULL-spare regressions stay in the member pipeline matrix.
    """
    import src.api.routed_execution as qr_routed_execution

    import json
    import uuid
    from types import SimpleNamespace
    from sqlalchemy import select, text
    from shared.db.models import ConformedDimension, FactGroupDimensionBinding, Model, ModelColumn, Persona
    from shared.typed_member_ref import decode_jsonb_source_value
    from shared.security.predicate_compiler import Principal
    from src.api import routes
    from src.semantic.snapshot_resolver import reset_request_pins
    from _field_surface_fixture import seed_groups
    from test_field_compatibility_persona_surface_real_postgres import _TENANT, _user

    def oracle_semantic(values):
        # PostgreSQL's textual oracle uses SQL NULL for the SQL-null key and
        # the JSON token null for JSONB JSON-null.
        return [(value is None, None if value is None else
                 json.loads(value, parse_float=Decimal)) for value in values]

    def returned_semantic(members):
        # API values are already native. The member ref carries the JSON-null
        # discriminator because both null kinds have a public value of None.
        return [(member["value"] is None and not routes._member_ref_is_json_null(
                    member.get("member_ref")), member["value"])
                for member in members]

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema)
        sources = (("fact_payment", "merchant", ids.c_pay_merchant),
                   ("fact_refund", "region_code", ids.c_ref_region),
                   ("fact_target", "region_code", ids.c_target_region))
        async with factory() as db:
            (await db.get(ConformedDimension, ids.shared_region)).name = shared_name
            binding = (await db.execute(select(FactGroupDimensionBinding).where(
                FactGroupDimensionBinding.fact_group_id == ids.payment_group,
                FactGroupDimensionBinding.conformed_dimension_id == ids.shared_region))).scalar_one()
            binding.dimension_id = ids.d_merchant
            for (table, column, column_id), keys in zip(sources, groups):
                await db.execute(text(f'TRUNCATE "{schema}"."{table}"'))
                await db.execute(text(f'ALTER TABLE "{schema}"."{table}" '
                                      f'ALTER COLUMN "{column}" DROP NOT NULL, '
                                      f'ALTER COLUMN "{column}" TYPE jsonb USING "{column}"::jsonb'))
                (await db.get(ModelColumn, column_id)).data_type = "jsonb"
                for key in keys:
                    if table == "fact_payment":
                        statement = f'INSERT INTO "{schema}"."{table}" VALUES (\'N\', CAST(:key AS jsonb), 1, 0)'
                    else:
                        statement = f'INSERT INTO "{schema}"."{table}" VALUES (CAST(:key AS jsonb), 1)'
                    await db.execute(text(statement), {"key": key})
            await db.commit()
            # A same-name native binding is unambiguous inside its own group;
            # another group's different native field must remain ambiguous.
            oracle_sources = sources[:1] if shared_name == "merchant" else sources
            union = " UNION ALL ".join(f'SELECT "{column}" AS key FROM "{schema}"."{table}"'
                                       for table, column, _ in oracle_sources)
            oracle = list((await db.execute(text(
                f'SELECT CAST(key AS text) FROM (SELECT DISTINCT key FROM ({union}) source_keys) domain '
                'ORDER BY domain.key ASC NULLS LAST'))).scalars())
        await publish(factory, ids)
        allowed = await _add_persona(factory, ids,
            included_dimension_ids=[str(ids.d_merchant), str(ids.d_refund_region), str(ids.d_target_region)])
        denied = await _add_persona(factory, ids, included_dimension_ids=[str(ids.d_region_name)])
        # Only the existing discovery cap is configured; the runtime database,
        # source driver, binder, security and typed reduction remain real.
        settings = routes._get_settings()
        monkeypatch.setattr('shared.config.settings.get_settings', lambda: SimpleNamespace(**{**vars(settings), 'MEMBER_DISCOVERY_LIMIT': cap}))
        offsets = []
        import src.api.discover_members as discovery_owner
        original_discover = discovery_owner._handle_discover_members
        async def record_offset(*args, **kwargs):
            offsets.append(kwargs.get("offset", 0))
            return await original_discover(*args, **kwargs)
        monkeypatch.setattr(discovery_owner, "_handle_discover_members", record_offset)

        async def discover(persona_id=None, chosen=None):
            if shared_name == "merchant" and chosen is None:
                chosen = ids.payment_group
            reset_request_pins()
            routes._field_surface_cache.clear()
            user = _user("tenant_admin")
            async with factory() as db:
                db.info["tenant_id"] = _TENANT
                model = await db.get(Model, ids.model)
                persona = await db.get(Persona, uuid.UUID(persona_id)) if persona_id else None
                return await routes._conformed_member_domain(
                    routes.DiscoverMembersRequest(model_id=str(ids.model), dimension_name=shared_name,
                        limit=limit, persona_id=persona_id,
                        fact_group_id=str(chosen) if chosen else None,
                        session_vars={"app.fixture": "jsonb"}),
                    db, model=model, current_user=user, effective_user=user, persona=persona,
                    principal=Principal.from_current_user(user))

        expected = oracle[:min(limit or cap, cap)]
        if refuses_incomplete:
            from fastapi import HTTPException
            with pytest.raises(HTTPException) as refused:
                await discover()
            assert refused.value.status_code == 503
            assert offsets == [0]
            return
        for persona in (None, allowed):
            result = await discover(persona)
            assert returned_semantic(result.members) == oracle_semantic(expected)
            assert result.complete is (limit is not None and limit <= cap or len(oracle) <= cap)
            assert result.executed_deployed_version_id
            assert result.executed_deploy_epoch is not None
        # Execute's raw transport values yield exactly the same identities as
        # discovery, including when the shared name is a bound dimension name.
        # Use each real governed group; no mocked member adapter or source I/O.
        if limit is None and len(oracle) <= cap:
            refs = {member["member_ref"] for member in result.members}
            execute_refs = set()
            groups_to_execute = ((ids.payment_group,) if shared_name == "merchant" else
                                 (ids.payment_group, ids.refund_group, ids.target_group))
            for group_id in groups_to_execute:
                executed = await execute(factory, ids,
                    f'SELECT DISTINCT "{shared_name}" FROM fieldcompatmodel ORDER BY "{shared_name}"',
                    persona_id=allowed, fact_group_id=group_id)
                for row in executed.rows:
                    typed = decode_jsonb_source_value(next(iter(row.values())))
                    execute_refs.add(routes._wizard_member_ref(shared_name, typed, jsonb_member=True))
            assert execute_refs == refs
            if shared_name == "shared_region":
                # Bug-11764: raw Execute owns shared-field SQL browsing too;
                # no protocol-side eligibility or typed-value conversion.
                for projection in (f'DISTINCT "{shared_name}" AS "Key"',
                                   f'"{shared_name}" AS "Key"'):
                    grouped = "" if projection.startswith("DISTINCT") else f' GROUP BY "{shared_name}"'
                    sql = (f'SELECT {projection} FROM fieldcompatmodel{grouped} '
                           'ORDER BY "Key" ASC NULLS LAST')
                    browsed = await execute(factory, ids, sql, persona_id=allowed)
                    assert oracle_semantic([row["Key"] for row in browsed.rows]) == oracle_semantic(oracle)
                    assert browsed.column_types == {"Key": "jsonb"}
                    assert browsed.executed_deployed_version_id == result.executed_deployed_version_id
                    assert browsed.executed_deploy_epoch == result.executed_deploy_epoch
                    assert browsed.trace.steps
                    # The zero window still binds all its governed children,
                    # rather than enumerating their member values.
                    empty = await execute(factory, ids, sql + ' LIMIT 0', persona_id=allowed)
                    assert empty.rows == [] and empty.columns == ["Key"]
                    assert empty.executed_deployed_version_id == browsed.executed_deployed_version_id
                from fastapi import HTTPException
                original_execute = routes.execute_routed_query
                source_reads = []

                async def record_execute(*args, **kwargs):
                    source_reads.append(args[0])
                    return await original_execute(*args, **kwargs)

                monkeypatch.setattr(qr_routed_execution, "execute_routed_query", record_execute)
                for suffix in ("", " LIMIT 0"):
                    with pytest.raises(HTTPException) as denied_browse:
                        await execute(factory, ids, sql + suffix, persona_id=denied)
                    assert denied_browse.value.status_code in (403, 422)
                    with pytest.raises(HTTPException) as unknown_axis:
                        await execute(factory, ids, 'SELECT regoin, SUM(amount) AS paid '
                                      'FROM fieldcompatmodel GROUP BY regoin' + suffix)
                    assert unknown_axis.value.status_code == 422
                assert source_reads == [], "refused fields must not reach source execution"
        if shared_name == "merchant":
            assert await discover(denied) is None
            return
        chosen = await discover(allowed, ids.refund_group)
        async with factory() as db:
            own = list((await db.execute(text(f'SELECT CAST(key AS text) FROM ('
                f'SELECT DISTINCT region_code AS key FROM "{schema}".fact_refund) domain '
                'ORDER BY domain.key ASC NULLS LAST'))).scalars())
        assert returned_semantic(chosen.members) == oracle_semantic(own[:min(limit or cap, cap)])
        # An absent bound field must not be revived by the JSONB reducer.
        assert await discover(denied) is None
        if groups[0] == ["1"] and shared_name == "shared_region":
            # Bug-11755: a declared but hidden axis is refused at the same
            # ordinary bind as a typo, before source execution.
            async with factory() as db:
                (await db.get(ModelColumn, ids.c_pay_merchant)).is_hidden = True
                await db.commit()
            await publish(factory, ids)
            source_reads.clear()
            from fastapi import HTTPException
            for suffix in ("", " LIMIT 0"):
                with pytest.raises(HTTPException) as hidden_axis:
                    await execute(factory, ids, 'SELECT merchant, SUM(amount) AS paid '
                                  'FROM fieldcompatmodel GROUP BY merchant' + suffix,
                                  persona_id=allowed)
                assert hidden_axis.value.status_code in (403, 422)
            assert source_reads == []


async def test_shared_date_bounds_and_member_filter_follow_the_callers_groups():
    """Bug-11787: Excel's Timeline questions on a date several fact groups share."""
    from datetime import date
    from fastapi import HTTPException
    from sqlalchemy import select, text
    from shared.db.models import Dimension, FactGroupDimensionBinding, ModelColumn
    from _field_surface_fixture import seed_groups

    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema)
        async with factory() as db:
            binding = (await db.execute(select(FactGroupDimensionBinding).where(
                FactGroupDimensionBinding.fact_group_id == ids.payment_group,
                FactGroupDimensionBinding.conformed_dimension_id == ids.shared_region))).scalar_one()
            binding.dimension_id = ids.d_merchant
            for table, column, column_id, days in (
                    ("fact_payment", "merchant", ids.c_pay_merchant, ("2025-02-01", "2025-05-01")),
                    ("fact_refund", "region_code", ids.c_ref_region, ("2025-03-01", None)),
                    ("fact_target", "region_code", ids.c_target_region, ("2025-01-01", "2025-12-31"))):
                await db.execute(text(f'TRUNCATE "{schema}"."{table}"'))
                await db.execute(text(f'ALTER TABLE "{schema}"."{table}" ALTER COLUMN "{column}" DROP NOT NULL, '
                                      f'ALTER COLUMN "{column}" TYPE date USING "{column}"::date'))
                (await db.get(ModelColumn, column_id)).data_type = "date"
                for day in days:
                    await db.execute(text(
                        f"INSERT INTO \"{schema}\".\"{table}\" VALUES ('N', CAST(:day AS date), 1, 0)"
                        if table == "fact_payment" else
                        f'INSERT INTO "{schema}"."{table}" VALUES (CAST(:day AS date), 1)'),
                        {"day": date.fromisoformat(day) if day else None})
            for dimension in (ids.d_merchant, ids.d_refund_region, ids.d_target_region):
                (await db.get(Dimension, dimension)).is_time_dim = True
            await db.commit()
        await publish(factory, ids)
        no_targets = await _add_persona(factory, ids, included_dimension_ids=[
            str(ids.d_merchant), str(ids.d_refund_region)])
        no_date = await _add_persona(factory, ids, included_dimension_ids=[str(ids.d_region_name)])

        bounds = ('SELECT MIN("shared_region") AS "first_member", MAX("shared_region") AS "last_member" '
                  'FROM "fieldcompatmodel"')
        members = ('SELECT "shared_region" FROM "fieldcompatmodel" WHERE "shared_region" IN '
                   "('2025-01-01', '2025-03-01', '2025-12-31') GROUP BY \"shared_region\"")

        async def days(sql, persona_id=None):
            result = await execute(factory, ids, sql, persona_id=persona_id)
            assert {kind.casefold() for kind in result.column_types.values()} == {"date"}
            return [tuple(None if value is None else str(value)[:10] for value in row.values())
                    for row in result.rows]

        assert await days(bounds) == [("2025-01-01", "2025-12-31")]
        assert await days(members) == [("2025-01-01",), ("2025-03-01",), ("2025-12-31",)]
        # The dates only the refused fact group holds are not disclosed.
        assert await days(bounds, no_targets) == [("2025-02-01", "2025-05-01")]
        assert await days(members, no_targets) == [("2025-03-01",)]
        assert await days(bounds + " WHERE \"shared_region\" > '2025-02-01'", no_targets) == [
            ("2025-03-01", "2025-05-01")]
        assert await days(bounds + " WHERE \"shared_region\" > '2026-01-01'") == [(None, None)]
        for sql in (bounds, members):
            with pytest.raises(HTTPException) as refused:
                await execute(factory, ids, sql, persona_id=no_date)
            assert refused.value.status_code in (403, 422)


@pytest.mark.parametrize("limit", [None, 5, 8, 20])
async def test_single_source_text_discovery_keeps_bounded_postgres_prefix(monkeypatch, limit):
    """Bug-12455: a bounded browse needs no complete high-cardinality domain."""
    from types import SimpleNamespace
    from sqlalchemy import text
    from shared.db.models import Model
    from shared.security.predicate_compiler import Principal
    from src.api import routes
    from src.semantic.snapshot_resolver import reset_request_pins
    from _field_surface_fixture import seed_groups
    from test_field_compatibility_persona_surface_real_postgres import _TENANT, _user

    cap = 8
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema)
        async with factory() as db:
            await db.execute(text(f'TRUNCATE "{schema}".fact_target'))
            await db.execute(text(f'INSERT INTO "{schema}".fact_target '
                "SELECT key, 1 FROM unnest(ARRAY['east', 'Z', 'á', 'a', '1'] || "
                "ARRAY(SELECT 'region-' || n FROM generate_series(1, 30) n)) keys(key)"))
            oracle = list((await db.execute(text(f'SELECT DISTINCT region_code '
                f'FROM "{schema}".fact_target ORDER BY region_code LIMIT :limit'),
                {"limit": min(cap, limit or cap)})).scalars())
            await db.commit()
        await publish(factory, ids)
        settings = routes._get_settings()
        monkeypatch.setattr('shared.config.settings.get_settings', lambda: SimpleNamespace(**{**vars(settings), 'MEMBER_DISCOVERY_LIMIT': cap}))
        child_requests = []
        import src.api.discover_members as discovery_owner
        owner = discovery_owner._handle_discover_members

        async def record_child(body, *args, **kwargs):
            child_requests.append((body.limit, kwargs.get("offset", 0)))
            return await owner(body, *args, **kwargs)

        monkeypatch.setattr(discovery_owner, "_handle_discover_members", record_child)
        reset_request_pins()
        routes._field_surface_cache.clear()
        user = _user("tenant_admin")
        async with factory() as db:
            db.info["tenant_id"] = _TENANT
            result = await routes._conformed_member_domain(
                routes.DiscoverMembersRequest(model_id=str(ids.model), dimension_name="shared_region",
                    fact_group_id=str(ids.target_group), limit=limit), db,
                model=await db.get(Model, ids.model), current_user=user, effective_user=user,
                persona=None, principal=Principal.from_current_user(user))
        assert [member["value"] for member in result.members] == oracle
        assert result.complete is (limit is not None and limit <= cap)
        assert result.truncated is True
        assert child_requests == [(min(cap, limit) + 1 if limit is not None else None, 0)]


async def test_neutral_dimension_through_a_dimension_alias():
    import uuid
    from sqlalchemy import select, text
    from shared.db.models import Dimension, FactGroupTableBinding, Join, Measure, ModelColumn, ModelTable

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            await db.execute(text(f'ALTER TABLE "{schema}".dim_region ADD COLUMN opened_on date'))
            await db.execute(text(f"""
                UPDATE "{schema}".dim_region SET opened_on = CASE region_name
                    WHEN 'West' THEN DATE '2025-02-01' ELSE DATE '2025-01-01' END
            """))
            opened = ModelColumn(id=uuid.uuid4(), model_table_id=ids.region,
                                 column_name="opened_on", data_type="date")
            db.add(opened)
            await db.flush()
            db.add_all([
                Dimension(model_id=ids.model, name="opened_on", source_column_id=opened.id, is_time_dim=True),
                Measure(model_id=ids.model, name="closing_target", source_column_id=ids.c_target_amount,
                        measure_type="standard", data_type="numeric", default_agg="sum", is_additive=False,
                        semi_additive_behavior="last_non_empty", date_dimension_column_id=opened.id),
            ])
            table = await db.get(ModelTable, ids.region)
            alias = ModelTable(id=uuid.uuid4(), model_id=ids.model, source_id=ids.source,
                physical_name=table.physical_name, alias="target_regions",
                display_name="Target regions", table_type=table.table_type, alias_of_table_id=ids.region)
            db.add(alias)
            await db.flush()
            columns = list((await db.execute(select(ModelColumn).where(ModelColumn.model_table_id == ids.region))).scalars())
            copied = {c.id: ModelColumn(id=uuid.uuid4(), model_table_id=alias.id,
                alias_of_column_id=c.id, column_name=c.column_name,
                data_type=c.data_type, is_primary_key=c.is_primary_key)
                for c in columns}
            db.add_all(copied.values())
            await db.flush()
            binding = (await db.execute(select(FactGroupTableBinding).where(
                FactGroupTableBinding.fact_group_id == ids.target_group,
                FactGroupTableBinding.model_table_id == ids.region))).scalar_one()
            binding.model_table_id = alias.id
            join = (await db.execute(select(Join).where(Join.left_table_id == ids.target))).scalar_one()
            join.right_table_id = alias.id
            join.right_column_id = copied[ids.c_reg_code].id
            role_join_id = join.id
            owner_date_id = copied[opened.id].id
            await db.commit()
        await publish(factory, ids)
        result = await execute(factory, ids, 'SELECT region_name, SUM(amount) AS amount, SUM(target_amount) AS target FROM fieldcompatmodel GROUP BY region_name ORDER BY region_name')
        assert result.rows == [
            {"region_name": "East", "amount": Decimal("30"), "target": None},
            {"region_name": "North", "amount": Decimal("20"), "target": Decimal("25")},
            {"region_name": "South", "amount": Decimal("20.25"), "target": Decimal("0")},
            {"region_name": "West", "amount": None, "target": Decimal("10")},
        ]
        # The empty grouping set keeps the measure's closing rule. Only West
        # is on the latest date, while an explicit SUM would return 35.
        closing = await execute(
            factory, ids, "SELECT closing_target FROM fieldcompatmodel GROUP BY ()",
            fact_group_id=ids.target_group,
        )
        assert closing.rows == [{"closing_target": Decimal("10")}]

        # Select both roles. North's target now joins West through the alias,
        # so the alias closes at 25 while the original region closes at 10.
        async with factory() as db:
            await db.execute(text(f'ALTER TABLE "{schema}".fact_target ADD COLUMN owner_code text'))
            await db.execute(text(f"""
                UPDATE "{schema}".fact_target SET owner_code = CASE region_code
                    WHEN 'N' THEN 'W' WHEN 'W' THEN 'N' ELSE region_code END
            """))
            owner = ModelColumn(id=uuid.uuid4(), model_table_id=ids.target,
                                column_name="owner_code", data_type="text")
            db.add(owner)
            await db.flush()
            role_join = await db.get(Join, role_join_id)
            role_join.left_column_id = owner.id
            db.add_all([
                FactGroupTableBinding(fact_group_id=ids.target_group, model_table_id=ids.region),
                Join(model_id=ids.model, left_table_id=ids.target, right_table_id=ids.region,
                     left_column_id=ids.c_target_region, right_column_id=ids.c_reg_code,
                     join_type="left", cardinality="many_to_one",
                     population_participation="preserve_base_rows", population_participation_source="manual"),
                Dimension(model_id=ids.model, name="owner_opened_on",
                          source_column_id=owner_date_id, is_time_dim=True),
            ])
            await db.commit()
        await publish(factory, ids)
        original = await execute(
            factory, ids, "SELECT closing_target FROM fieldcompatmodel GROUP BY ()",
            fact_group_id=ids.target_group,
        )
        assert original.rows == [{"closing_target": Decimal("10")}]

        async with factory() as db:
            measure = (await db.execute(select(Measure).where(
                Measure.model_id == ids.model, Measure.name == "closing_target"))).scalar_one()
            measure.date_dimension_column_id = owner_date_id
            await db.commit()
        await publish(factory, ids)
        qualified = await execute(
            factory, ids, "SELECT closing_target FROM fieldcompatmodel GROUP BY ()",
            fact_group_id=ids.target_group,
        )
        assert qualified.rows == [{"closing_target": Decimal("25")}]


@pytest.mark.parametrize("projection, grouping, expected", [
    ("SUM(amount) AS amount, SUM(target_amount) AS target", "", [{"amount": Decimal("20"), "target": Decimal("25")}]),
    ("region_manager, SUM(amount) AS amount, SUM(target_amount) AS target", " GROUP BY region_manager", [
        {"region_manager": "Nadia", "amount": Decimal("20"), "target": Decimal("25")},
    ]),
])
async def test_unshown_filter_is_applied_inside_each_group(projection, grouping, expected):
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        result = await execute(factory, ids, f"SELECT {projection} FROM fieldcompatmodel WHERE shared_region = 'N'{grouping}")
        assert result.rows == expected
        assert "shared_region" not in result.columns


async def test_unshown_list_filter_preserves_weighted_average_at_shown_grain():
    from sqlalchemy import text

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        # Both selected regions have the same shown manager and unequal row
        # counts. (10.5 + 9.5 + 20.25) / 3 = 13.416..., not (10 + 20.25) / 2.
        async with factory() as db:
            await db.execute(text(f'UPDATE "{schema}".dim_region SET region_manager = \'Nadia\' WHERE region_code = \'S\''))
            await db.commit()
        result = await execute(factory, ids, "SELECT region_manager, AVG(amount) AS average, SUM(target_amount) AS target FROM fieldcompatmodel WHERE shared_region IN ('N', 'S') GROUP BY region_manager")
        assert result.rows == [{"region_manager": "Nadia", "average": pytest.approx(Decimal("40.25") / 3), "target": Decimal("25")}]


async def test_a_persona_with_no_dimension_access_gets_totals_only():
    """An empty list is no restriction; the setting is what means "none"."""
    from fastapi import HTTPException

    total = "SELECT SUM(amount) AS amount FROM fieldcompatmodel"
    by_region = "SELECT region_name, SUM(amount) AS amount FROM fieldcompatmodel GROUP BY region_name"
    filtered = "SELECT SUM(amount) AS amount FROM fieldcompatmodel WHERE region_name = 'North'"
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        open_persona = await _add_persona(factory, ids)
        totals_only = await _add_persona(factory, ids, no_dimension_access=True)
        everything = await execute(factory, ids, total, persona_id=open_persona)
        assert (await execute(factory, ids, by_region, persona_id=open_persona)).rows
        answer = await execute(factory, ids, total, persona_id=totals_only)
        assert answer.rows == everything.rows and answer.rows[0]["amount"] is not None
        for sql in (by_region, filtered):
            with pytest.raises(HTTPException) as refused:
                await execute(factory, ids, sql, persona_id=totals_only)
            assert refused.value.status_code in (403, 422)
            assert "region_name" not in str(refused.value.detail)


async def test_a_persona_with_no_measure_access_sees_members_and_no_figure():
    from fastapi import HTTPException

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        members_only = await _add_persona(factory, ids, no_measure_access=True)
        members = await execute(factory, ids, "SELECT region_name FROM fieldcompatmodel GROUP BY region_name ORDER BY region_name",
                                persona_id=members_only)
        assert [row["region_name"] for row in members.rows] == ["East", "North", "South", "West"]
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, "SELECT SUM(amount) AS amount FROM fieldcompatmodel", persona_id=members_only)
        assert refused.value.status_code in (403, 422)


@pytest.mark.parametrize("order, keys", [
    ("target DESC", ["East", "North", "West", "South"]),             # by name; PostgreSQL: empty first when descending
    ("target DESC NULLS LAST", ["North", "West", "South", "East"]),  # the statement's own placement
    ("3 ASC", ["South", "West", "North", "East"]),                   # by position; empty last when ascending
    ("3 ASC NULLS FIRST", ["East", "South", "West", "North"]),
    ("target DESC, amount ASC NULLS FIRST", ["East", "North", "West", "South"]),  # each key keeps its own placement
])
async def test_order_by_name_and_by_position_places_empty_values_as_postgresql(order, keys):
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        sql = f'SELECT region_name, SUM(amount) AS amount, SUM(target_amount) AS target FROM fieldcompatmodel GROUP BY region_name ORDER BY {order}'
        result = await execute(factory, ids, sql)
        assert [r["region_name"] for r in result.rows] == keys
        assert {r["region_name"]: r["target"] for r in result.rows} == {
            "North": Decimal("25"), "South": Decimal("0"), "West": Decimal("10"), "East": None}
        first = await execute(factory, ids, sql + " LIMIT 1")
        assert [r["region_name"] for r in first.rows] == keys[:1]


@pytest.mark.parametrize("columns", [
    "amount, AVG(amount) AS average",
    "AVG(amount) AS average, amount",
    "SUM(amount) AS total, AVG(amount) AS average",
])
async def test_a_measure_asked_with_two_aggregations_is_refused_never_answered(columns):
    """One figure per measure is combined, so a second aggregation of the same
    measure (a bare name included) must not be answered with the other one."""
    from fastapi import HTTPException

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, f"SELECT region_name, {columns}, SUM(target_amount) AS target "
                                        "FROM fieldcompatmodel GROUP BY region_name ORDER BY region_name")
        assert refused.value.status_code == 422


@pytest.mark.parametrize("select, having, order, expected", [
    ("SUM(amount) AS amount, SUM(target_amount) AS target", "SUM(amount) > SUM(target_amount)", "amount DESC", [
        {"region_name": "South", "amount": Decimal("20.25"), "target": Decimal("0")},
    ]),
    ("SUM(refund_amount) AS refund", "SUM(target_amount) > 5", "refund DESC", [
        {"region_name": "West", "refund": Decimal("5")},
        {"region_name": "North", "refund": Decimal("3")},
    ]),
])
async def test_thresholds_use_the_combined_figures_including_unshown_measures(select, having, order, expected):
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        result = await execute(factory, ids, f'SELECT region_name, {select} FROM fieldcompatmodel GROUP BY region_name HAVING {having} ORDER BY {order}')
        assert result.rows == expected


async def test_percentage_is_100_times_ratio_with_empty_zero_and_missing_divisors():
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        result = await execute(factory, ids, 'SELECT region_name, 100 * SUM(amount) / SUM(target_amount) AS percentage FROM fieldcompatmodel GROUP BY region_name ORDER BY percentage DESC NULLS LAST, region_name LIMIT 3')
        assert result.rows == [
            {"region_name": "North", "percentage": Decimal("80")},
            {"region_name": "East", "percentage": None},
            {"region_name": "South", "percentage": None},
        ]


async def test_calculation_and_threshold_are_applied_to_warm_and_source_answers():
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        await execute(factory, ids, 'SELECT region_name, SUM(amount) AS amount, SUM(target_amount) AS target FROM fieldcompatmodel GROUP BY region_name', force_route=None)
        sql = 'SELECT region_name, SUM(amount) - SUM(target_amount) AS gap FROM fieldcompatmodel GROUP BY region_name HAVING gap > 0 ORDER BY 2 DESC LIMIT 1'
        warm = await execute(factory, ids, sql, force_route=None)
        repeated = await execute(factory, ids, sql, force_route=None)
        source = await execute(factory, ids, sql)
        assert warm.rows == repeated.rows == source.rows == [{"region_name": "South", "gap": Decimal("20.25")}]
        from shared.db.runtime import read_execution_receipt
        from test_field_compatibility_persona_surface_real_postgres import _TENANT
        receipt = await read_execution_receipt(repeated.receipt_id, tenant_id=_TENANT)
        assert receipt is not None
        assert len(receipt.payload["children"]) == 2
        assert receipt.payload["observation"]["columns"] == ["region_name", "gap"]
        # The internal log record keeps every figure the calculation read.
        assert sorted(receipt.payload["request"]["measure_names"]) == ["amount", "target_amount"]


async def test_order_cannot_replace_the_selected_aggregation():
    from fastapi import HTTPException

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        with pytest.raises(HTTPException) as rejected:
            await execute(factory, ids, 'SELECT region_name, AVG(amount) AS average, SUM(target_amount) AS target FROM fieldcompatmodel GROUP BY region_name ORDER BY SUM(amount) DESC')
        assert rejected.value.status_code == 422
        assert rejected.value.detail == {
            "error_type": "composed_query_unsupported",
            "message": 'The measure "amount" uses different aggregations in this question. Ask for each aggregation separately.',
        }


async def test_single_group_percentage_with_zero_divisor_is_empty_not_a_schema_error():
    from sqlalchemy import text

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            await db.execute(text(f'UPDATE "{schema}".fact_payment SET fee = 0 WHERE region_code = \'N\''))
            await db.commit()
        result = await execute(factory, ids, 'SELECT region_name, 100 * SUM(amount) / SUM(fee) AS percentage FROM fieldcompatmodel GROUP BY region_name ORDER BY region_name')
        assert result.rows == [
            {"region_name": "East", "percentage": Decimal("1000")},
            {"region_name": "North", "percentage": None},
            {"region_name": "South", "percentage": Decimal("1012.5")},
        ]


async def test_a_ratio_of_two_counts_is_not_cut_to_a_whole_number():
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        one_group = await execute(factory, ids, 'SELECT region_name, COUNT(amount) AS payments, COUNT(amount) / 2 AS half FROM fieldcompatmodel GROUP BY region_name ORDER BY region_name')
        assert [(row["region_name"], row["payments"], row["half"]) for row in one_group.rows] == [
            ("East", 1, Decimal("0.5")), ("North", 2, Decimal("1")), ("South", 1, Decimal("0.5"))]


async def test_total_without_conformed_declarations_needs_no_key():
    from sqlalchemy import delete
    from shared.db.models import ConformedDimension, FactGroupDimensionBinding

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            await db.execute(delete(FactGroupDimensionBinding).where(FactGroupDimensionBinding.model_id == ids.model))
            await db.execute(delete(ConformedDimension).where(ConformedDimension.project_id == ids.project))
            await db.commit()
        await publish(factory, ids)
        result = await execute(factory, ids, 'SELECT SUM(amount) AS actual, SUM(target_amount) AS target FROM fieldcompatmodel')
        assert result.rows == [{"actual": Decimal("70.25"), "target": Decimal("35")}]


async def test_modeller_composite_threshold_and_calculation_use_combined_values():
    """Bug-13636 / Bug-17701. The composed answer checks the caller's relation."""
    from fastapi import HTTPException
    from shared.db.models import Project

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        await add_gap(factory, ids)
        async with factory() as db:
            project = await db.get(Project, ids.project)
            project_slug = project.slug
        statement = (
            'SELECT region_name, SUM(gap) AS gap, SUM(refund_amount) AS refund FROM {table} '
            'GROUP BY region_name HAVING SUM(gap) > 0 ORDER BY SUM(gap) DESC LIMIT 1'
        )
        for table in ('fieldcompatmodel', f'"{project_slug}".fieldcompatmodel'):
            result = await execute(factory, ids, statement.format(table=table))
            assert result.rows == [{"region_name": "South", "gap": Decimal("20.25"), "refund": Decimal("4")}]
        with pytest.raises(HTTPException) as failure:
            await execute(factory, ids, statement.format(table="other_project.fieldcompatmodel"))
        assert failure.value.status_code == 422
        assert "does not match the namespace" in str(failure.value.detail)
        ratio = await execute(factory, ids, 'SELECT region_name, 100 * SUM(gap) / SUM(target_amount) AS percentage FROM fieldcompatmodel GROUP BY region_name ORDER BY region_name')
        assert ratio.rows == [
            {"region_name": "East", "percentage": None},
            {"region_name": "North", "percentage": Decimal("-20")},
            {"region_name": "South", "percentage": None},
            {"region_name": "West", "percentage": None},
        ]


@pytest.mark.parametrize("statistic", ["COUNT", "AVG", "SUM"])
async def test_a_threshold_on_another_statistic_of_a_composites_own_measure_tests_that_statistic(statistic):
    """Bug-11314: the composite reads the sum of amount; a count or an average
    of amount asked beside it is its own figure, not that sum."""
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        await add_gap(factory, ids)
        alone = await execute(factory, ids, f'SELECT region_name, {statistic}(amount) AS figure FROM fieldcompatmodel GROUP BY region_name')
        figures = {row["region_name"]: row["figure"] for row in alone.rows if row["figure"] is not None}
        limit = sorted(figures.values())[0]  # the smallest figure: its region must be left out
        kept = sorted(name for name, figure in figures.items() if figure > limit)
        assert kept and len(kept) < len(figures)
        answer = await execute(factory, ids, 'SELECT region_name, SUM(gap) AS gap FROM fieldcompatmodel '
                                             f'GROUP BY region_name HAVING {statistic}(amount) > {limit} ORDER BY region_name')
        assert [row["region_name"] for row in answer.rows] == kept


async def test_a_column_named_like_another_field_is_refused_so_an_order_cannot_rank_the_wrong_figure():
    from fastapi import HTTPException

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, 'SELECT region_name, SUM(amount) AS target_amount, SUM(target_amount) AS amount '
                                        'FROM fieldcompatmodel GROUP BY region_name ORDER BY amount DESC LIMIT 1')
        assert refused.value.status_code == 422
        assert refused.value.detail["message"] == (
            'The column name "target_amount" is the name of another field of the model. Use a different name.')


@pytest.mark.parametrize("input_reference", ["amount", "fieldcompatmodel.amount"])
async def test_select_input_measure_does_not_inherit_an_earlier_output_alias(input_reference):
    """Bug-11971: SELECT inputs keep AVG despite an earlier SUM labelled amount."""
    from fastapi import HTTPException
    from shared.db.models import Measure

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            (await db.get(Measure, ids.m_amount)).default_agg = "avg"
            await db.commit()
        await publish(factory, ids)
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, f'SELECT region_name, SUM(amount) AS amount, {input_reference} AS bare, '
                                       'SUM(refund_amount) AS refund FROM fieldcompatmodel GROUP BY region_name')
        assert refused.value.status_code == 422
        assert refused.value.detail["message"] == (
            'The measure "amount" uses different aggregations in this question. Ask for each aggregation separately.')


async def test_a_figure_asked_without_an_aggregation_keeps_the_one_its_measure_is_defined_with():
    """North holds two payments of 10.50 and 9.50: 10 on average, 20 in total."""
    from fastapi import HTTPException
    from shared.db.models import Measure

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            (await db.get(Measure, ids.m_amount)).default_agg = "avg"
            await db.commit()
        await publish(factory, ids)
        result = await execute(factory, ids, 'SELECT region_name, SUM(refund_amount) AS refund FROM fieldcompatmodel '
                                             'GROUP BY region_name HAVING amount > 15 ORDER BY region_name')
        assert result.rows == [{"region_name": "East", "refund": None},
                               {"region_name": "South", "refund": Decimal("4")}]
        # Named bare as a shown column or inside a calculation, it is the same 10.
        shown_bare = await execute(factory, ids, 'SELECT region_name, amount, SUM(refund_amount) AS refund '
                                                 'FROM fieldcompatmodel GROUP BY region_name ORDER BY region_name')
        assert shown_bare.rows == [{"region_name": "East", "amount": Decimal("30"), "refund": None},
                                   {"region_name": "North", "amount": Decimal("10"), "refund": Decimal("3")},
                                   {"region_name": "South", "amount": Decimal("20.25"), "refund": Decimal("4")},
                                   {"region_name": "West", "amount": None, "refund": Decimal("5")}]
        calculated = await execute(factory, ids, 'SELECT region_name, amount - SUM(target_amount) AS gap '
                                                 'FROM fieldcompatmodel GROUP BY region_name ORDER BY region_name')
        assert calculated.rows == [{"region_name": "East", "gap": None},
                                   {"region_name": "North", "gap": Decimal("-15")},
                                   {"region_name": "South", "gap": Decimal("20.25")},
                                   {"region_name": "West", "gap": None}]
        # Beside another aggregation of the same measure the bare name is refused, in a
        # shown column, a threshold, a calculation or an order and whichever comes first:
        # it is never answered with the other figure (North's 20 in place of its 10).
        for sql in ('SELECT region_name, amount, SUM(refund_amount) AS refund FROM fieldcompatmodel '
                    'GROUP BY region_name HAVING SUM(amount) > 15',
                    'SELECT region_name, SUM(amount) AS total, SUM(refund_amount) AS refund FROM fieldcompatmodel '
                    'GROUP BY region_name HAVING amount > 15',
                    'SELECT region_name, amount - SUM(target_amount) AS gap, SUM(amount) AS total FROM fieldcompatmodel '
                    'GROUP BY region_name',
                    'SELECT region_name, SUM(amount) AS total, SUM(refund_amount) AS refund FROM fieldcompatmodel '
                    'GROUP BY region_name ORDER BY amount DESC'):
            with pytest.raises(HTTPException) as refused:
                await execute(factory, ids, sql)
            assert refused.value.status_code == 422
            assert refused.value.detail["message"] == (
                'The measure "amount" uses different aggregations in this question. Ask for each aggregation separately.')
        # The same aggregation written out is no conflict, nor is the name of a shown column.
        same = await execute(factory, ids, 'SELECT region_name, AVG(amount) AS average, SUM(refund_amount) AS refund '
                                           'FROM fieldcompatmodel GROUP BY region_name HAVING amount > 15 ORDER BY region_name')
        assert same.rows == [{"region_name": "East", "average": Decimal("30"), "refund": None},
                             {"region_name": "South", "average": Decimal("20.25"), "refund": Decimal("4")}]
        shown = await execute(factory, ids, 'SELECT region_name, SUM(amount) AS amount, SUM(refund_amount) AS refund '
                                            'FROM fieldcompatmodel GROUP BY region_name HAVING amount > 15 ORDER BY amount DESC')
        assert shown.rows == [{"region_name": "East", "amount": Decimal("30"), "refund": None},
                              {"region_name": "South", "amount": Decimal("20.25"), "refund": Decimal("4")},
                              {"region_name": "North", "amount": Decimal("20"), "refund": Decimal("3")}]


async def test_a_division_in_a_threshold_is_the_same_division_as_in_the_shown_column():
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        result = await execute(factory, ids, 'SELECT region_name, COUNT(amount) / 2 AS half FROM fieldcompatmodel '
                                             'GROUP BY region_name HAVING COUNT(amount) / 2 > 0.4 ORDER BY region_name')
        assert [(row["region_name"], row["half"]) for row in result.rows] == [
            ("East", Decimal("0.5")), ("North", Decimal("1")), ("South", Decimal("0.5"))]


async def test_a_chosen_group_settles_a_shared_dimension_name_for_a_measure_several_groups_hold():
    from fastapi import HTTPException

    shared = 'SELECT shared_region, COUNT(region_count) AS regions FROM fieldcompatmodel GROUP BY shared_region ORDER BY shared_region'
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        own = await execute(factory, ids, shared.replace("shared_region", "region_code"), fact_group_id=ids.payment_group)
        named = await execute(factory, ids, shared, fact_group_id=ids.payment_group)
        assert [tuple(row.values()) for row in named.rows] == [tuple(row.values()) for row in own.rows]
        assert named.rows
        # With no group chosen the question is not settled and stays refused.
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, shared)
        assert refused.value.status_code == 422


async def test_a_percentage_written_with_its_own_zero_guard_is_the_same_percentage():
    """The conversational agent writes a division as x * 1.0 / NULLIF(y, 0)."""
    plain = 'SELECT region_name, 100 * SUM(amount) / SUM(target_amount) AS percentage FROM fieldcompatmodel GROUP BY region_name ORDER BY region_name'
    guarded = plain.replace("100 * SUM(amount) / SUM(target_amount)", "(100 * SUM(amount) * 1.0 / NULLIF(SUM(target_amount), 0))")
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        expected = (await execute(factory, ids, plain)).rows
        assert (await execute(factory, ids, guarded)).rows == expected
        assert [row["percentage"] for row in expected if row["region_name"] == "North"] == [Decimal("80")]


async def test_a_figure_only_tested_keeps_the_type_of_the_aggregation_it_is_tested_with():
    """North's three payments average 9.93; a count-defined measure must not turn that into 10."""
    from shared.db.models import Measure
    from sqlalchemy import text

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            (await db.get(Measure, ids.m_amount)).default_agg = "count"
            await db.execute(text(f'INSERT INTO "{schema}".fact_payment VALUES (\'N\', \'Alpha\', 9.80, 0)'))
            await db.commit()
        await publish(factory, ids)
        tail = 'FROM fieldcompatmodel GROUP BY region_name HAVING AVG(amount) < 9.95 ORDER BY region_name'
        hidden = await execute(factory, ids, f'SELECT region_name, SUM(target_amount) AS target {tail}')
        shown = await execute(factory, ids, f'SELECT region_name, SUM(target_amount) AS target, AVG(amount) AS average {tail}')
        assert hidden.rows == [{"region_name": "North", "target": Decimal("25")}]
        assert [(row["region_name"], row["target"]) for row in shown.rows] == [("North", Decimal("25"))]
        # A count is still a whole number.
        counted = await execute(factory, ids, 'SELECT region_name, SUM(target_amount) AS target, COUNT(amount) AS payments '
                                              'FROM fieldcompatmodel GROUP BY region_name HAVING COUNT(amount) > 2')
        assert [(row["region_name"], row["payments"], type(row["payments"])) for row in counted.rows] == [("North", 3, int)]


async def test_a_division_in_an_order_is_the_same_division_as_in_a_shown_column():
    """Ordering by a ratio that is not shown: not cut to whole numbers, empty for a zero divisor."""
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        select = 'SELECT region_name, SUM(fee) AS fees FROM fieldcompatmodel GROUP BY region_name'
        # Two payments in North, one elsewhere: 0.5 ranks above 0.25.
        halves = await execute(factory, ids, f'{select} ORDER BY COUNT(amount) / 4 DESC, region_name')
        assert [row["region_name"] for row in halves.rows] == ["North", "East", "South"]
        # One payment gives a zero divisor: an empty value, ranked last, and the query is answered.
        ratios = await execute(factory, ids, f'{select} ORDER BY COUNT(amount) / (COUNT(amount) - 1) DESC NULLS LAST, region_name')
        assert [row["region_name"] for row in ratios.rows] == ["North", "East", "South"]


async def test_a_placement_written_on_one_sort_key_does_not_change_another_key():
    """Refunds: West 5, South 4, North 3, East none. An unplaced descending key
    puts empty values first, as PostgreSQL does."""
    sql = ('SELECT region_name, SUM(amount) AS amount, SUM(refund_amount) AS refund_amount '
           'FROM fieldcompatmodel GROUP BY region_name ORDER BY refund_amount DESC{}')
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        for tail in ("", ", amount DESC NULLS LAST"):
            result = await execute(factory, ids, sql.format(tail))
            assert [row["region_name"] for row in result.rows] == ["East", "West", "South", "North"]
        last = await execute(factory, ids, sql.format(" NULLS LAST, amount DESC"))
        assert [row["region_name"] for row in last.rows] == ["West", "South", "North", "East"]


async def test_a_calculation_across_groups_may_use_functions_of_one_rows_value():
    """North: paid 20, target 25. South: paid 20.25, target 0. East has no target, West no payment."""
    from fastapi import HTTPException

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)

        async def column(expression):
            result = await execute(factory, ids, f'SELECT region_name, {expression} AS figure FROM fieldcompatmodel '
                                                 'GROUP BY region_name ORDER BY region_name')
            return {row["region_name"]: row["figure"] for row in result.rows}

        assert await column('ROUND(100 * SUM(amount) / SUM(target_amount), 1)') == {
            "East": None, "North": Decimal("80.0"), "South": None, "West": None}
        assert await column('ROUND(SUM(amount) / SUM(target_amount) / 3, 2)') == {
            "East": None, "North": Decimal("0.27"), "South": None, "West": None}
        assert await column('ABS(SUM(amount) - SUM(target_amount))') == {
            "East": None, "North": Decimal("5"), "South": Decimal("20.25"), "West": None}
        assert await column('COALESCE(SUM(amount), 0) - COALESCE(SUM(target_amount), 0)') == {
            "East": Decimal("30"), "North": Decimal("-5"), "South": Decimal("20.25"), "West": Decimal("-10")}
        assert (await column('CEIL(SUM(amount) / SUM(target_amount))'))["North"] == 1
        assert (await column('FLOOR(SUM(amount) / SUM(target_amount))'))["North"] == 0
        # A threshold may use them too.
        kept = await execute(factory, ids, 'SELECT region_name, SUM(amount) AS paid, SUM(target_amount) AS target FROM fieldcompatmodel '
                                           'GROUP BY region_name HAVING ROUND(100 * SUM(amount) / SUM(target_amount)) = 80')
        assert [row["region_name"] for row in kept.rows] == ["North"]
        # A window, a further aggregation and every string, date or logical function are still refused.
        for refused_expression in ('RANK() OVER (ORDER BY SUM(amount) - SUM(target_amount))',
                                   'SUM(SUM(amount) + SUM(target_amount))',
                                   'SQRT(SUM(amount) + SUM(target_amount))',
                                   "CONCAT(SUM(amount), '/', SUM(target_amount))",
                                   'UPPER(region_name) || SUM(amount) || SUM(target_amount)',
                                   "CASE WHEN SUM(amount) > SUM(target_amount) THEN 1 ELSE 0 END",
                                   'SUM(amount) > SUM(target_amount)',
                                   "EXTRACT(YEAR FROM NOW()) * SUM(amount) / SUM(target_amount)",
                                   "COALESCE(SUM(amount), 'none') || SUM(target_amount)"):
            with pytest.raises(HTTPException) as refused:
                await column(refused_expression)
            assert refused.value.status_code == 422


async def test_a_shared_dimension_in_parentheses_is_that_key_and_a_calculation_over_it_is_refused():
    """Parentheses only group: (key) is the key the rows are lined up by, under its own
    name and leaving the one calculated column free; (key + 1) is a calculation over it.
    A group's own field asked by its qualified name is the same key in parentheses."""
    import uuid
    from fastapi import HTTPException
    from sqlalchemy import text
    from shared.db.models import Dimension, ModelColumn
    from test_field_compatibility_persona_surface_real_postgres import MODEL_SLUG, _TENANT

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            await db.execute(text(f'ALTER TABLE "{schema}".dim_region ADD COLUMN region_number integer'))
            await db.execute(text(f'UPDATE "{schema}".dim_region SET region_number = '
                                  "CASE region_code WHEN 'N' THEN 1 WHEN 'S' THEN 2 WHEN 'E' THEN 3 ELSE 4 END"))
            column = ModelColumn(id=uuid.uuid4(), model_table_id=ids.region, column_name="region_number", data_type="integer")
            db.add(column)
            await db.flush()
            db.add(Dimension(id=uuid.uuid4(), model_id=ids.model, name="region_number", source_column_id=column.id))
            await db.commit()
        await publish(factory, ids)
        figures = 'SUM(amount) AS amount, SUM(target_amount) AS target FROM fieldcompatmodel GROUP BY region_number ORDER BY 1'
        for key in ('region_number + 1', '(region_number + 1)', '(region_number * SUM(amount))'):
            with pytest.raises(HTTPException) as refused:
                await execute(factory, ids, f'SELECT {key} AS k, {figures}')
            assert refused.value.status_code == 422, key
            assert refused.value.detail["message"] == ('parent dimensions must be plain columns, optionally aliased; '
                                                       'a calculated column may use measures only'), key
        kept = await execute(factory, ids, f'SELECT (region_number), {figures}')
        assert kept.rows == [{"region_number": 1, "amount": Decimal("20"), "target": Decimal("25")},
                             {"region_number": 2, "amount": Decimal("20.25"), "target": Decimal("0")},
                             {"region_number": 3, "amount": Decimal("30"), "target": None},
                             {"region_number": 4, "amount": None, "target": Decimal("10")}]
        # A text key in parentheses beside a calculation over measures, ordered by the same expression.
        named = await execute(factory, ids, 'SELECT (region_name), SUM(amount) - SUM(target_amount) AS gap '
                                            'FROM fieldcompatmodel GROUP BY region_name ORDER BY (region_name) DESC')
        assert named.rows == [{"region_name": "West", "gap": None},
                              {"region_name": "South", "gap": Decimal("20.25")},
                              {"region_name": "North", "gap": Decimal("-5")},
                              {"region_name": "East", "gap": None}]
        # The refunds region, qualified by the model's catalogue, keys every group by the shared region.
        refund_region = f'"{_TENANT}__field-compat-project__{MODEL_SLUG}".refund_region'
        grouped = (f'SUM(amount) AS amount, SUM(refund_amount) AS refund FROM fieldcompatmodel '
                   f'GROUP BY {refund_region} ORDER BY ')
        plain = await execute(factory, ids, f'SELECT {refund_region}, {grouped}1')
        assert plain.rows == [{"refund_region": "E", "amount": Decimal("30"), "refund": None},
                              {"refund_region": "N", "amount": Decimal("20"), "refund": Decimal("3")},
                              {"refund_region": "S", "amount": Decimal("20.25"), "refund": Decimal("4")},
                              {"refund_region": "W", "amount": None, "refund": Decimal("5")}]
        # In parentheses, labelled or not, and ordered by the same written expression.
        for wrapped, order in ((f'({refund_region})', '1'),
                               (f'({refund_region}) AS refund_region', f'({refund_region})')):
            same = await execute(factory, ids, f'SELECT {wrapped}, {grouped}{order}')
            assert (same.columns, same.rows) == (plain.columns, plain.rows), wrapped


async def test_a_division_in_a_row_filter_is_the_same_division_as_in_a_shown_column():
    """Fees of 1, 0, 2 and 3 held as whole numbers: 1 / 2 is a half, and a zero divisor is no error."""
    from sqlalchemy import text

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            await db.execute(text(f'ALTER TABLE "{schema}".fact_payment ALTER COLUMN fee TYPE integer'))
            await db.commit()
        select = 'SELECT region_name, COUNT(amount) AS payments FROM fieldcompatmodel'
        halves = await execute(factory, ids, f'{select} WHERE fee / 2 > 0.4 GROUP BY region_name ORDER BY region_name')
        assert halves.rows == [{"region_name": "East", "payments": 1}, {"region_name": "North", "payments": 1},
                               {"region_name": "South", "payments": 1}]
        # North's second payment has no fee: its ratio is empty, so the row is left out and the query is answered.
        ratios = await execute(factory, ids, f'{select} WHERE amount / fee > 5 GROUP BY region_name ORDER BY region_name')
        assert ratios.rows == halves.rows


async def test_a_name_that_means_two_different_fields_is_refused_in_one_group_as_across_groups():
    """The shared name stands for the payments region; a payments field of another column takes the same name."""
    from fastapi import HTTPException
    from shared.db.models import Dimension

    one_group = 'SELECT shared_region, SUM(amount) AS paid FROM fieldcompatmodel GROUP BY shared_region ORDER BY shared_region'
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            (await db.get(Dimension, ids.d_merchant)).name = "shared_region"
            await db.commit()
        await publish(factory, ids)
        with pytest.raises(HTTPException) as refused:
            await execute(factory, ids, one_group)
        assert refused.value.status_code == 422
        assert 'The name "shared_region" identifies different fields.' in str(refused.value.detail)
        with pytest.raises(HTTPException) as across:
            await execute(factory, ids, one_group.replace("SUM(amount) AS paid", "SUM(amount) AS paid, SUM(refund_amount) AS refund"))
        assert across.value.status_code == 422
        # Inside an aggregate the name is the same name (Bug-11316): neither field is counted by a guess.
        with pytest.raises(HTTPException) as counted:
            await execute(factory, ids, 'SELECT COUNT(DISTINCT shared_region) AS regions, SUM(amount) AS paid FROM fieldcompatmodel')
        assert counted.value.status_code == 422
        assert 'The name "shared_region" identifies different fields.' in str(counted.value.detail)
        # The same name on the same field is no conflict: it is that field.
        async with factory() as db:
            (await db.get(Dimension, ids.d_merchant)).name = "merchant"
            (await db.get(Dimension, ids.d_region_code)).name = "shared_region"
            await db.commit()
        await publish(factory, ids)
        same = await execute(factory, ids, one_group)
        assert same.rows == [{"shared_region": "E", "paid": Decimal("30")}, {"shared_region": "N", "paid": Decimal("20")},
                             {"shared_region": "S", "paid": Decimal("20.25")}]
        counted = await execute(factory, ids, 'SELECT COUNT(DISTINCT shared_region) AS regions, SUM(amount) AS paid FROM fieldcompatmodel')
        assert counted.rows == [{"regions": 3, "paid": Decimal("70.25")}]


_M = "fieldcompatmodel"
_HALVES = [("East", Decimal("1.5")), ("North", Decimal("0.5")), ("South", Decimal("1"))]


@pytest.mark.parametrize("sql, expected", [
    # Inside an aggregate, on a threshold by the column's name, in a CTE, in a subquery.
    (f"SELECT region_name, SUM(fee / 2) AS h FROM {_M} GROUP BY region_name ORDER BY region_name", _HALVES),
    (f"SELECT region_name, SUM(fee) / 2 AS h FROM {_M} GROUP BY region_name HAVING h > 0.4 ORDER BY region_name", _HALVES),
    (f"WITH t AS (SELECT region_name, SUM(fee) AS f FROM {_M} GROUP BY region_name) "
     "SELECT region_name, f / 2 AS h FROM t ORDER BY region_name", _HALVES),
    (f"SELECT region_name, f / 2 AS h FROM (SELECT region_name, SUM(fee) AS f FROM {_M} GROUP BY region_name) t "
     "ORDER BY region_name", _HALVES),
    # A row expression, and the same expression as a grouping.
    (f"SELECT merchant, fee / 2 AS h FROM {_M} ORDER BY merchant, h",
     [("Alpha", Decimal("0")), ("Alpha", Decimal("0.5")), ("Beta", Decimal("1")), ("Gamma", Decimal("1.5"))]),
    (f"SELECT fee / 2 AS h, COUNT(amount) AS c FROM {_M} GROUP BY fee / 2 ORDER BY 1",
     [(Decimal("0"), 1), (Decimal("0.5"), 1), (Decimal("1"), 1), (Decimal("1.5"), 1)]),
    # A zero divisor in a CTE gives an empty value, not a failed query: North's fees total 1.
    (f"WITH t AS (SELECT region_name, SUM(fee) AS f, SUM(amount) AS a FROM {_M} GROUP BY region_name) "
     "SELECT region_name, a / (f - 1) AS h FROM t ORDER BY region_name",
     [("East", Decimal("15")), ("North", None), ("South", Decimal("20.25"))]),
])
async def test_a_division_is_numeric_wherever_it_is_written_in_a_statement(sql, expected):
    """Fees of 1, 0, 2 and 3 held as whole numbers; half of each must not be cut to a whole number."""
    from sqlalchemy import text

    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        async with factory() as db:
            await db.execute(text(f'ALTER TABLE "{schema}".fact_payment ALTER COLUMN fee TYPE integer'))
            await db.commit()
        result = await execute(factory, ids, sql)
        assert [tuple(row.values()) for row in result.rows] == expected


async def test_scoped_pocket_star_uses_persona_and_cls_namespace():
    """Bug-13031: group context never restores fields removed by persona or CLS."""
    from fastapi import HTTPException
    from sqlalchemy import text
    async with _isolated_schema() as (factory, schema):
        ids = await seed_questions(factory, schema)
        persona = await _add_persona(factory, ids, restricted_tag=True,
            included_measure_ids=[str(ids.m_amount), str(ids.m_fee), str(ids.m_refund)],
            included_dimension_ids=[str(ids.d_region_name), str(ids.d_region_manager)])
        async with factory() as db:
            expected = [dict(row) for row in (await db.execute(text(
                f'SELECT r.region_name, p.amount FROM "{schema}".fact_payment p '
                f'LEFT JOIN "{schema}".dim_region r ON p.region_code=r.region_code ORDER BY p.amount'
            ))).mappings()]
        result = await execute(factory, ids, 'SELECT * FROM fieldcompatmodel ORDER BY amount',
            fact_group_id=ids.payment_group, persona_id=persona)
        assert set(result.columns) == {"region_name", "amount"}
        assert result.rows == expected
        for field in ("fee", "region_manager", "refund_amount"):
            with pytest.raises(HTTPException) as refused:
                await execute(factory, ids, f'SELECT {field} FROM fieldcompatmodel',
                    fact_group_id=ids.payment_group, persona_id=persona)
            assert refused.value.status_code == 403
            assert field not in str(refused.value.detail)
