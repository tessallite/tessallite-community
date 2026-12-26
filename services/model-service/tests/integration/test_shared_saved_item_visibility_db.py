"""Shared library reads against real persisted entries and persona policies."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event
from sqlglot import exp, parse_one

from shared.db.models import (
    DataSource,
    Dimension,
    Model,
    ModelColumn,
    ModelTable,
    ModelVersion,
    Persona,
    ProjectConnection,
    RowSecurityRule,
    SavedPivotView,
    SavedQuery,
    ScratchpadMeasure,
    UserAccessBinding,
)
from shared.security.model_connector import resolve_model_connector
from shared.security.predicate_compiler import Principal, compile_row_security
from shared.semantic.saved_item_sql import saved_sql_reads_only_model
from src.api import pivot_views, saved_queries
from src.auth import rbac
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]


async def test_foreign_pivot_writes_are_scoped_in_the_database(client, override_auth, monkeypatch, tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool, tables=(
        "user_access_bindings", "saved_pivot_views",
    )) as (factory, _schema):
        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = (await db.get(Model, model_id)).project_id
            foreign_model_id = await _seed_model(db)
            foreign_view = SavedPivotView(
                model_id=foreign_model_id, name="Foreign view", measure_id="", created_by=override_auth.email,
            )
            db.add_all([
                foreign_view,
                UserAccessBinding(
                    project_id=project_id, user_identity=override_auth.user_id, role="viewer", source="manual",
                ),
            ])
            await db.commit()

        loaded_views = []

        async def tenant_db(_tenant_id):
            async with factory() as db:
                @event.listens_for(db.sync_session, "loaded_as_persistent")
                def check_pivot_scope(_, row):
                    if isinstance(row, SavedPivotView):
                        loaded_views.append(row.id)

                yield db

        for routes in (rbac, pivot_views):
            monkeypatch.setattr(routes, "get_tenant_db", tenant_db)

        url = f"/api/v1/projects/{project_id}/models/{model_id}/pivot-views/{foreign_view.id}"
        assert (await client.patch(url, json={"name": "Changed"})).status_code == 404
        assert (await client.delete(url)).status_code == 404
        assert loaded_views == []


async def test_shared_definitions_follow_live_persona_scope(client, override_auth, monkeypatch, tenant_schema_pool):
    viewer = override_auth
    viewer.role = "regional"
    author = "colleague@example.test"
    allowed, withheld, measure, slicer = (str(uuid4()) for _ in range(4))
    library_locks = []

    async with _isolated_schema(pool=tenant_schema_pool, tables=(
        "model_versions", "personas", "persona_tag_restrictions", "persona_users", "user_access_bindings",
        "row_security_rules", "data_sources", "dimensions", "saved_queries", "saved_pivot_views",
        "scratchpad_measures",
    )) as (factory, _schema):
        async def tenant_db(_tenant_id):
            async with factory() as db:
                @event.listens_for(db.sync_session, "do_orm_execute")
                def observe_library_locks(state):
                    if (state.is_select and state.bind_mapper is not None
                            and state.bind_mapper.class_ in (SavedPivotView, SavedQuery)
                            and state.statement._for_update_arg is not None):
                        library_locks.append(state.bind_mapper.class_)

                yield db

        for routes in (rbac, pivot_views, saved_queries):
            monkeypatch.setattr(routes, "get_tenant_db", tenant_db)

        async with factory() as db:
            model_id = await _seed_model(db)
            model = await db.get(Model, model_id)
            project_id = model.project_id
            relation = f'"{model.slug}"'
            version = ModelVersion(model_id=model_id, version_number=1, snapshot_json={
                "dimensions": [{"id": slicer, "name": "segment"}],
            }, created_by=author)
            db.add(version)
            await db.flush()
            model.deployed_version_id = version.id
            version_id = str(version.id)
            connection = ProjectConnection(
                id=uuid4(), project_id=project_id, display_name="Source",
                connection_type="postgresql", encrypted_credentials=b"unused by explain",
            )
            db.add(connection)
            await db.flush()
            source = DataSource(
                id=uuid4(), model_id=model_id, project_connection_id=connection.id,
                display_name="Source", source_type="postgresql",
            )
            db.add(source)
            await db.flush()
            table = ModelTable(
                id=uuid4(), model_id=model_id, source_id=source.id, table_type="fact",
                physical_name="orders", alias="orders", display_name="Orders",
            )
            db.add(table)
            await db.flush()
            column = ModelColumn(id=uuid4(), model_table_id=table.id, column_name="customer", data_type="text")
            db.add(column)
            await db.flush()
            db.add(Dimension(id=UUID(allowed), model_id=model_id, name="customer", source_column_id=column.id))
            binding = UserAccessBinding(
                project_id=project_id, user_identity=viewer.user_id, role="viewer", source="manual",
            )
            db.add(binding)
            persona = Persona(
                model_id=model_id, name="Regional", slug="regional", audience_roles=[viewer.role],
                included_dimension_ids=[allowed],
            )
            broad = Persona(model_id=model_id, name="Broad", slug="broad", audience_roles=[viewer.role])
            restricted = Persona(model_id=model_id, name="Restricted", slug="restricted", audience_roles=["other"])
            db.add_all([persona, broad, restricted])
            safe_sql = (
                f"WITH Customers AS (SELECT customer FROM (SELECT customer FROM {relation}) AS base) "
                "SELECT customer FROM customers WHERE customer = 'Acme'"
            )
            authored_sql = "  -- Previously queried salary\r\n" + safe_sql.replace(
                "SELECT customer FROM customers", "\n  SELECT customer\n  FROM customers",
            ) + "\n"
            edited_sql = f"SELECT customer\nFROM {relation}\nWHERE customer = 'Globex'"
            hidden_sql = f"WITH staff AS (SELECT salary FROM {relation}) SELECT salary FROM staff"
            nonlocal_sql = [
                f"WITH accounts AS (SELECT customer FROM {relation}) SELECT customer FROM missing",
                "WITH accounts AS (SELECT customer FROM other_model) SELECT customer FROM accounts",
                f"WITH accounts AS (SELECT customer FROM {relation}) SELECT customer FROM other_schema.accounts",
                f"SELECT customer FROM {relation} WHERE EXISTS (SELECT 1 FROM other_model)",
            ]
            safe_query = SavedQuery(
                model_id=model_id, name="Customers", query_text=authored_sql, created_by=author, is_shared=True,
            )
            hidden_query = SavedQuery(
                model_id=model_id, name="Payroll", query_text=hidden_sql, created_by=author, is_shared=True,
                updated_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
            )
            own_query = SavedQuery(
                model_id=model_id, name="My draft", query_text=hidden_sql, created_by=viewer.email,
            )
            other_queries = [
                SavedQuery(model_id=model_id, name="Other", query_text=sql, created_by=author, is_shared=True)
                for sql in nonlocal_sql
            ]
            legacy_config = {
                "slicers": [{"dimensionId": allowed, "op": "eq", "values": ["Acme"]}],
                "personaId": str(uuid4()),
                "legacyExtra": {"sample": "Private customer"},
                "extraMeasureIds": ["__record_count__"],
                # Bug-19352: spaces around a known function do not hide the view.
                "measureAggOverrides": {measure: " AVG ", withheld: "SUM"},
                "configVersion": 2,
                "sort": {
                    "measure": {"measureId": withheld, "aggregation": "SUM", "occurrence": 0},
                    "target": {"kind": "grand"},
                    "direction": "desc",
                },
            }
            safe_view = SavedPivotView(
                model_id=model_id, name="Customer view", measure_id=measure, row_dim_ids=json.dumps([allowed]),
                config_json=json.dumps(legacy_config),
                created_by=author, is_shared=True,
            )
            hidden_view = SavedPivotView(
                model_id=model_id, name="Payroll view", measure_id="", row_dim_ids=json.dumps([allowed]),
                config_json=json.dumps({"measureSelections": [{"measureId": withheld}]}),
                created_by=author, is_shared=True,
            )
            incompatible_view = SavedPivotView(
                model_id=model_id, name="Incompatible layout", measure_id=measure,
                row_dim_ids=json.dumps([allowed]),
                config_json=json.dumps({"slicers": [{"dimensionId": slicer, "op": "is_not_null"}]}),
                created_by=author, is_shared=True,
            )
            empty_view = SavedPivotView(
                model_id=model_id, name="Empty layout", measure_id="", created_by=author, is_shared=True,
            )
            db.add_all([safe_query, hidden_query, own_query, *other_queries,
                        safe_view, hidden_view, incompatible_view, empty_view])
            await db.flush()
            safe_query_id, hidden_query_id, own_id = safe_query.id, hidden_query.id, own_query.id
            other_ids = [query.id for query in other_queries]
            safe_view_id, hidden_view_id = safe_view.id, hidden_view.id
            incompatible_id, binding_id = incompatible_view.id, binding.id
            empty_view_id = str(empty_view.id)
            expected_persona_id = str(persona.id)
            broad_id, restricted_id = str(broad.id), str(restricted.id)
            await db.commit()

        # The query router owns field binding. The library consumes the verdicts
        # of that service boundary while PostgreSQL and persona resolution are real.
        async def explain(*, statements, persona_id: str, bearer, **_context):
            assert bearer == viewer.raw_token
            return [
                saved_sql_reads_only_model(sql, relation.strip('"')) and
                (sql in (safe_sql, edited_sql) or (sql == hidden_sql and persona_id == broad_id))
                for sql in statements
            ]

        def columns_in(clause):
            return {col.name for col in clause.find_all(exp.Column)}

        async def explain_layout(*, statements, persona_id, bearer, expected_deployed_version_id, **_context):
            assert bearer == viewer.raw_token
            assert expected_deployed_version_id == version_id
            verdicts = []
            for statement in statements:
                query = parse_one(statement, read="postgres")
                projection = {name for field in query.expressions for name in columns_in(field)}
                filters = columns_in(query.args["where"]) if query.args.get("where") is not None else set()
                # The router's underlying compatibility verdict depends on the
                # combined measure, group and filter roles, not on the field list.
                verdicts.append(
                    (projection == {"customer", "amount"} and filters == {"customer"}
                     and isinstance(query.find(exp.Avg), exp.Avg)
                     and any(isinstance(count.this, exp.Star) for count in query.find_all(exp.Count)))
                    or (projection == {"customer", "salary"} and persona_id == broad_id)
                )
            return verdicts

        async def field_surface(_model_id, _caller, *, persona_id, **_context):
            broad_scope = persona_id == broad_id
            return {
                "model_id": str(model_id), "deployed_version_id": version_id,
                "persona_id": persona_id, "fact_group_id": None,
                "measures": [measure, withheld] if broad_scope else [measure],
                "measure_names": ["amount", "salary"] if broad_scope else ["amount"],
                "dimensions": [allowed], "dimension_names": ["customer"],
                "filter_dimensions": [allowed, slicer], "hierarchies": [],
                "columns": [], "user_defined_attributes": [], "targets": [],
            }

        monkeypatch.setattr(saved_queries, "probe_binds_batch", explain)
        monkeypatch.setattr(pivot_views, "probe_binds_batch", explain_layout)
        monkeypatch.setattr(pivot_views, "bound_field_surface", field_surface)

        base = f"/api/v1/projects/{project_id}/models/{model_id}"
        queries, pivots = f"{base}/saved-queries", f"{base}/pivot-views"
        narrow = {"persona_id": expected_persona_id}
        broad_scope = {"persona_id": broad_id}
        invalid = {"persona_id": restricted_id}
        assert {row["id"] for row in (await client.get(queries, params=broad_scope)).json()} == {
            str(safe_query_id), str(hidden_query_id), str(own_id),
        }
        assert {row["id"] for row in (await client.get(pivots, params=broad_scope)).json()} == {
            str(safe_view_id), str(hidden_view_id), empty_view_id,
        }
        for scope in ({}, invalid):
            assert [row["id"] for row in (await client.get(queries, params=scope)).json()] == [str(own_id)]
            assert (await client.get(pivots, params=scope)).json() == []

        definition = {"name": "Personal SQL", "query_text": safe_sql}
        for invalid_definition in (
            {"dialect": "bigquery"}, {"query_text": "SELECT 1; SELECT 2"},
            {"query_type": None}, {"query_text": None},
        ):
            assert (await client.post(queries, json={**definition, **invalid_definition})).status_code == 422
            assert (await client.patch(f"{queries}/{own_id}", json=invalid_definition)).status_code == 422
        personal = (await client.get(f"{queries}/{own_id}")).json()
        assert (await client.patch(f"{queries}/{own_id}", json={"name": None})).status_code == 422
        assert (await client.get(f"{queries}/{own_id}")).json()["name"] == personal["name"]
        assert personal["query_type"] == "sql" and personal["query_text"] == hidden_sql

        query_rows = await client.get(queries, params=narrow)
        assert query_rows.status_code == 200, query_rows.text
        assert {row["id"] for row in query_rows.json()} == {str(safe_query_id), str(own_id)}
        assert next(row["query_text"] for row in query_rows.json() if row["id"] == str(safe_query_id)) == safe_sql
        async with factory.begin() as db:
            db.add_all([
                SavedQuery(model_id=model_id, name="Outside the model", query_text=nonlocal_sql[0],
                           created_by=author, is_shared=True, updated_at=datetime(2099, 1, 1, tzinfo=timezone.utc))
                for _ in range(100)
            ])
        second_page = await client.get(queries, params={**narrow, "limit": 1, "offset": 1})
        assert [row["id"] for row in second_page.json()] == [query_rows.json()[1]["id"]]
        assert (await client.get(f"{queries}/{safe_query_id}", params=narrow)).json()["query_text"] == safe_sql
        assert (await client.get(f"{queries}/{hidden_query_id}", params=narrow)).status_code == 404
        for other_id in other_ids:
            assert (await client.get(f"{queries}/{other_id}", params=broad_scope)).status_code == 404

        view_rows = await client.get(pivots, params=narrow)
        assert view_rows.status_code == 200, view_rows.text
        assert {row["id"] for row in view_rows.json()} == {str(safe_view_id), empty_view_id}
        assert view_rows.json()[0]["config"] == {
            "slicers": [{"dimensionId": allowed, "op": "eq", "values": ["Acme"]}],
            "configVersion": 2,
            "extraMeasureIds": ["__record_count__"],
            "measureAggOverrides": {measure: "AVG"},
        }
        empty = next(row for row in view_rows.json() if row["id"] == empty_view_id)
        assert empty["measure_id"] == "" and empty["row_dim_ids"] == empty["col_dim_ids"] == []
        assert (await client.patch(f"{pivots}/{hidden_view_id}", params=narrow, json={"name": "Changed"})).status_code == 404
        for url in (f"{queries}/{safe_query_id}", f"{pivots}/{safe_view_id}", f"{pivots}/{empty_view_id}"):
            assert (await client.patch(url, params=narrow, json={"name": "Changed"})).status_code == 403
            assert (await client.delete(url, params=narrow)).status_code == 403
        assert library_locks == []

        async with factory() as db:
            assert (await db.get(SavedQuery, safe_query_id)).query_text == authored_sql
            assert json.loads((await db.get(SavedPivotView, safe_view_id)).config_json) == legacy_config
            (await db.get(UserAccessBinding, binding_id)).role = "modeler"
            await db.commit()

        assert (await client.delete(f"{pivots}/{incompatible_id}", params=broad_scope)).status_code == 404
        assert (await client.patch(f"{queries}/{hidden_query_id}", params=broad_scope, json={"name": "Payroll copy"})).status_code == 200
        assert (await client.patch(f"{pivots}/{hidden_view_id}", params=broad_scope, json={"name": "Payroll copy"})).status_code == 200
        assert (await client.delete(f"{queries}/{hidden_query_id}", params=narrow)).status_code == 404
        assert (await client.patch(
            f"{pivots}/{hidden_view_id}", params=broad_scope, json={"is_shared": False},
        )).status_code == 403
        before_edit = (await client.get(pivots, params=narrow)).json()
        assert before_edit[0]["can_edit"] is True
        renamed = await client.patch(f"{queries}/{safe_query_id}", params=narrow, json={"name": "Customer copy"})
        assert renamed.status_code == 200
        assert renamed.json()["query_text"] == safe_sql
        async with factory() as db:
            stored_query = await db.get(SavedQuery, safe_query_id)
            assert stored_query.name == "Customer copy"
            assert stored_query.query_text.encode("utf-8") == authored_sql.encode("utf-8")

        denied_edit = await client.patch(f"{queries}/{safe_query_id}", params=narrow, json={"query_text": hidden_sql})
        assert denied_edit.status_code == 404
        assert (await client.get(f"{queries}/{safe_query_id}", params=narrow)).json()["query_text"] == safe_sql
        edited = await client.patch(f"{queries}/{safe_query_id}", params=narrow, json={"query_text": edited_sql})
        assert edited.status_code == 200, edited.text
        assert edited.json()["query_text"] == edited_sql
        async with factory() as db:
            assert (await db.get(SavedQuery, safe_query_id)).query_text == edited_sql

        denied_edit = await client.patch(
            f"{pivots}/{safe_view_id}", params=narrow,
            json={"config": {"slicers": [{"dimensionId": slicer, "op": "is_not_null"}]}},
        )
        assert denied_edit.status_code == 404
        assert (await client.get(pivots, params=narrow)).json() == before_edit

        # Bug-15660: a personal scratchpad measure exists for its author only,
        # so a view that selects one stays private however it is published.
        async with factory.begin() as db:
            scratch = ScratchpadMeasure(
                model_id=model_id, name="mine", expression="SUM(amount)", created_by=viewer.email,
            )
            db.add(scratch)
            await db.flush()
            scratch_id = str(scratch.id)
        draft = {
            "name": "Mine", "measure_id": "", "row_dim_ids": [], "col_dim_ids": [],
            "config": {"measureSelections": [{"measureId": scratch_id, "agg": ""}]},
        }
        plain = {"measureSelections": [{"measureId": "__record_count__", "agg": "COUNT"}]}
        refused = await client.post(pivots, json={**draft, "is_shared": True})
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["error_code"] == "PERSONAL_MEASURE"
        created = await client.post(pivots, json=draft)
        assert created.status_code == 201, created.text
        own_view = f"{pivots}/{created.json()['id']}"
        assert (await client.patch(own_view, json={"is_shared": True})).status_code == 422
        async with factory() as db:
            assert (await db.get(SavedPivotView, UUID(created.json()["id"]))).is_shared is False
        shared = await client.patch(own_view, json={"is_shared": True, "config": plain})
        assert shared.status_code == 200 and shared.json()["is_shared"] is True, shared.text
        assert (await client.patch(own_view, json={"config": draft["config"]})).status_code == 422
        assert (await client.delete(own_view)).status_code == 204

        # A shared composite needs the foreign operand's selected persona and
        # group at each router boundary. Tests above use only native fields.
        foreign_model, permitting_persona, withholding_persona, foreign_group, wrong_group = (
            str(uuid4()) for _ in range(5)
        )
        composite_id = str(uuid4())
        composite_sql = f'SELECT SUM("composite") FROM {relation}'
        async with factory() as db:
            version = await db.get(ModelVersion, UUID(version_id))
            version.snapshot_json = {
                **version.snapshot_json, "measures": [{"id": measure, "default_agg": "max"}],
            }
            composite_query = SavedQuery(
                model_id=model_id, name="Composite query", query_text=composite_sql, created_by=author, is_shared=True,
            )
            composite_view = SavedPivotView(
                model_id=model_id, name="Composite pivot", measure_id=composite_id, created_by=author, is_shared=True,
            )
            sort = {
                "measure": {"measureId": measure, "aggregation": "max", "occurrence": 1},
                "target": {"kind": "grand"},
                "direction": "desc",
            }
            totals_config = {
                "measureSelections": [
                    {"measureId": measure}, {"measureId": measure, "agg": "COUNT_DISTINCT"},
                    {"measureId": measure, "agg": "MAX"},
                    {"measureId": "__record_count__"},
                ],
                "extraMeasureIds": [withheld],
                "measureAggOverrides": {withheld: "SUM", measure: "AVG"},
                "configVersion": 2,
                "sort": sort,
            }
            totals_view = SavedPivotView(
                model_id=model_id, name="Totals pivot", measure_id=withheld, created_by=author, is_shared=True,
                config_json=json.dumps(totals_config),
            )
            stale_sort_views = [
                SavedPivotView(
                    model_id=model_id, name="Totals pivot", measure_id=withheld, created_by=author, is_shared=True,
                    config_json=json.dumps({
                        **totals_config, "sort": {**sort, "measure": {**sort["measure"], **stale}},
                    }),
                )
                for stale in ({"aggregation": "SUM", "occurrence": 0}, {"occurrence": 2})
            ]
            db.add_all([composite_query, composite_view, totals_view, *stale_sort_views])
            await db.flush()
            composite_query_id, composite_view_id, totals_view_id = (
                str(item.id) for item in (composite_query, composite_view, totals_view)
            )
            stale_sort_ids = [str(view.id) for view in stale_sort_views]
            await db.commit()

        def operand_binds(model_personas, model_fact_groups):
            return model_personas.get(foreign_model) == permitting_persona and model_fact_groups.get(foreign_model) == foreign_group

        async def explain_scoped(*, statements, model_personas, model_fact_groups, **context):
            native = await explain(statements=statements, **context)
            return [
                operand_binds(model_personas, model_fact_groups) if sql == composite_sql else binds
                for sql, binds in zip(statements, native, strict=True)
            ]

        async def scoped_surface(*args, model_personas, model_fact_groups, **context):
            surface = await field_surface(*args, **context)
            if operand_binds(
                dict(choice.split(":") for choice in model_personas or []),
                dict(choice.split(":") for choice in model_fact_groups or []),
            ):
                surface["measures"].append(composite_id)
                surface["measure_names"].append("composite")
            return surface

        async def explain_scoped_layout(*, statements, model_personas, model_fact_groups, **context):
            native = await explain_layout(statements=statements, **context)
            verdicts = []
            for sql, binds in zip(statements, native, strict=True):
                projections = [field.unalias() for field in parse_one(sql, read="postgres").expressions]
                names = set().union(*(columns_in(field) for field in projections))
                if names == {"composite"}:
                    binds = operand_binds(model_personas, model_fact_groups)
                elif names == {"amount"}:
                    binds = (
                        any(isinstance(field, exp.Max) and columns_in(field) == {"amount"} for field in projections)
                        and any(isinstance(field, exp.Count) and isinstance(field.this, exp.Distinct)
                                and columns_in(field) == {"amount"} for field in projections)
                        and any(isinstance(field, exp.Count) and isinstance(field.this, exp.Star)
                                for field in projections)
                    )
                verdicts.append(binds)
            return verdicts

        monkeypatch.setattr(saved_queries, "probe_binds_batch", explain_scoped)
        monkeypatch.setattr(pivot_views, "probe_binds_batch", explain_scoped_layout)
        monkeypatch.setattr(pivot_views, "bound_field_surface", scoped_surface)
        for foreign_persona, group, allowed_scope in (
            (permitting_persona, foreign_group, True),
            (withholding_persona, foreign_group, False),
            (permitting_persona, wrong_group, False),
        ):
            selected = {
                **narrow, "model_persona": f"{foreign_model}:{foreign_persona}",
                "model_fact_group": f"{foreign_model}:{group}",
            }
            assert any(q["id"] == composite_query_id for q in (await client.get(queries, params=selected)).json()) is allowed_scope
            loaded = await client.get(f"{queries}/{composite_query_id}", params=selected)
            assert loaded.status_code == (200 if allowed_scope else 404)
            assert any(v["id"] == composite_view_id for v in (await client.get(pivots, params=selected)).json()) is allowed_scope
            edited = await client.patch(f"{pivots}/{composite_view_id}", params=selected, json={"name": "Composite"})
            assert edited.status_code == (200 if allowed_scope else 404)

        views_by_id = {view["id"]: view for view in (await client.get(pivots, params=narrow)).json()}
        totals = views_by_id[totals_view_id]
        assert totals["row_dim_ids"] == totals["col_dim_ids"] == []
        assert totals["measure_id"] == ""
        clean_totals = {"measureSelections": totals_config["measureSelections"], "configVersion": 2}
        assert totals["config"] == {**clean_totals, "sort": sort}
        for stale_id in stale_sort_ids:
            assert views_by_id[stale_id]["config"] == clean_totals

        dax = 'EVALUATE ROW("Customers", COUNTROWS(Customers))'
        hidden_dax = 'EVALUATE ROW("Payroll", [Salary])'
        async with factory.begin() as db:
            dax_query = SavedQuery(
                model_id=model_id, name="Customers DAX", query_text=dax, query_type="dax",
                created_by=author, is_shared=True,
            )
            hidden_dax_query = SavedQuery(
                model_id=model_id, name="Payroll DAX", query_text=hidden_dax, query_type="dax",
                created_by=author, is_shared=True,
            )
            db.add_all([dax_query, hidden_dax_query])
            await db.flush()
            dax_id, hidden_dax_id = str(dax_query.id), str(hidden_dax_query.id)

        async def dax_verdict(_model, _user, scope, statements):
            return [text if text == dax or scope.persona_id == broad_id else None for text in statements]

        monkeypatch.setattr(saved_queries, "_bind_shared_dax", dax_verdict)
        listed = {row["id"]: row for row in (await client.get(queries, params=narrow)).json()}
        assert listed[dax_id]["query_type"] == "dax" and listed[dax_id]["query_text"] == dax
        assert hidden_dax_id not in listed
        assert (await client.get(f"{queries}/{dax_id}", params=narrow)).json()["query_text"] == dax
        assert (await client.get(f"{queries}/{hidden_dax_id}", params=narrow)).status_code == 404
        assert (await client.get(f"{queries}/{hidden_dax_id}", params=broad_scope)).json()["query_text"] == hidden_dax

        async with factory() as db:
            stored = await db.get(SavedPivotView, UUID(totals_view_id))
            assert stored.measure_id == withheld
            assert json.loads(stored.config_json) == totals_config
            db.add(RowSecurityRule(
                model_id=model_id, name="Regional customers", dimension_path="customer",
                rule_type="role_predicate", predicate_expression="dimension_equals('customer', 'Globex')",
                applies_to_roles=[viewer.role],
            ))
            await db.commit()
            compiled = await compile_row_security(model_id, Principal.from_current_user(viewer), db)
            assert compiled is not None

        query_rows = await client.get(queries, params=narrow)
        assert [row["id"] for row in query_rows.json()] == [str(own_id)]
        assert (await client.get(pivots, params=narrow)).json() == []
        assert (await client.patch(f"{queries}/{safe_query_id}", params=narrow, json={"name": "Changed"})).status_code == 404
        assert (await client.delete(f"{pivots}/{safe_view_id}", params=narrow)).status_code == 404

        async with factory() as db:
            connection = ProjectConnection(
                project_id=project_id, display_name="Market source",
                connection_type="bigquery", encrypted_credentials=b"unused by explain",
            )
            db.add(connection)
            await db.flush()
            source = DataSource(
                model_id=model_id, project_connection_id=connection.id,
                display_name="Market source", source_type="bigquery",
            )
            db.add(source)
            await db.flush()
            table = ModelTable(
                model_id=model_id, source_id=source.id, table_type="fact",
                physical_name="markets", alias="markets", display_name="Markets",
            )
            db.add(table)
            await db.flush()
            column = ModelColumn(model_table_id=table.id, column_name="market", data_type="STRING")
            db.add(column)
            await db.flush()
            db.add_all([
                Dimension(model_id=model_id, name="market", source_column_id=column.id),
                RowSecurityRule(
                    model_id=model_id, name="Market customers", dimension_path="market",
                    rule_type="role_predicate", predicate_expression="dimension_equals('market', 'West')",
                    applies_to_roles=["market"],
                ),
            ])
            await db.commit()
            _, connector_note = await resolve_model_connector(db, model_id)
            assert connector_note is not None

        viewer.role = "tenant_admin"
        assert (await client.get(f"{queries}/{safe_query_id}", params=narrow)).status_code == 200
        assert any(v["id"] == str(safe_view_id) for v in (await client.get(pivots, params=narrow)).json())

        # Platform privileges do not exempt an administrator from a matching row policy.
        viewer.roles = ["regional"]
        assert (await client.get(f"{queries}/{safe_query_id}", params=narrow)).status_code == 404
        assert (await client.get(pivots, params=narrow)).json() == []
