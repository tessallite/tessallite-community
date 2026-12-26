"""Measure rename and calculated-attribute name contracts on PostgreSQL."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import func, select
from sqlglot import exp, parse_one

from fastapi import HTTPException
from shared.auth import authority_fence
from shared.db.models import (
    FactGroup, FactGroupTableBinding, LocalUser, Measure, Model, ModelColumn, ModelVersion,
    NamedQuery, Persona, RowSecurityRule, SavedQuery, ScratchpadMeasure, UserDefinedAttribute,
)
from shared.db.session import calendar_storage_guard_db
from shared.model_snapshot import SnapshotSchemaError
from shared.model_snapshot.rehydrator import import_model_snapshot
from shared.model_snapshot.serialiser import snapshot_model
from shared.model_snapshot import consistent_read
from shared.recipes.schema import composite_program_name
from shared.workload_binding import WorkloadBindResponse
from shared.schemas.pydantic_models import SavedQueryCreate, SavedQueryUpdate
from src.api import named_queries, saved_queries, scratchpad_measures, tables, user_defined_attributes, versions
from src.api import _measure_rename_publication
from src.api._measure_rename_probe import probe_measure_rename
from src.api._model_lock import acquire_model_definition_lock
from src.api._saved_item_visibility import RequestedLibraryScope
from src.auth.middleware import CurrentUser
from tests.integration.lock_wait import wait_for_advisory_waiter
from tests.integration.test_publication_impact_witness_db import (
    _migrated_db, _migrated_schema_db, _seed_recorded_workload, _workload_router,
)
from tests.integration.test_table_classification_db import _patch_sessions, _seed
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]


@pytest.mark.parametrize("projection", ['SUM("AMOUNT")', "*"])
async def test_measure_rename_refuses_named_query_before_rewriting_private_scratchpad(
    client, monkeypatch, tenant_schema_pool, projection,
):
    """Bug-13712. A padded rename uses the same name for preview, storage and propagation."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, _, _, _, measure_id, *_ = await _seed(db)
            slug = (await db.get(Model, model)).slug
            original = 'SUM("AMOUNT") / COUNT(*)'
            scratchpad = ScratchpadMeasure(
                model_id=model, name="Private calculation", expression=original,
                data_type="numeric", created_by="analyst@example.test",
            )
            named = NamedQuery(
                model_id=model, name="DailyTotals",
                definition_sql=f'SELECT {projection} FROM "{slug}"',
            )
            db.add_all([scratchpad, named])
            await db.commit()
            scratchpad_id, named_id = scratchpad.id, named.id

        _patch_sessions(monkeypatch, factory)
        base = f"/api/v1/projects/{project}/models/{model}"
        path = f"{base}/measures/{measure_id}"
        proposed = {"new_name": "  Net amount  "}
        preview = await client.get(f"{path}/rename-impact", params=proposed)
        assert preview.status_code == 200, preview.text
        assert preview.json()["new_name"] == "Net amount"
        assert preview.json()["safe"] is False
        assert preview.json()["rewrites"] == []
        assert preview.json()["blockers"] == [{
            "consumer_type": "named_query", "consumer_id": str(named_id),
            "consumer_name": "DailyTotals", "field": "definition_sql",
        }]
        refused = await client.patch(path, json={"name": proposed["new_name"]})
        assert refused.status_code == 409, refused.text
        assert "DailyTotals" in refused.json()["detail"]
        async with factory() as db:
            assert (await db.get(Measure, measure_id)).name == "amount"
            assert (await db.get(ScratchpadMeasure, scratchpad_id)).expression == original
            assert (await db.get(NamedQuery, named_id)).definition_sql == named.definition_sql

            # Only a literal and COUNT(*) remain. Neither depends on the field.
            await acquire_model_definition_lock(db, model)
            (await db.get(NamedQuery, named_id)).definition_sql = (
                f"""SELECT COUNT(*) FROM "{slug}" WHERE 'AMOUNT' = 'AMOUNT'"""
            )
            await db.commit()

        renamed = await client.patch(path, json={"name": proposed["new_name"]})
        assert renamed.status_code == 200, renamed.text
        async with factory() as db:
            assert (await db.get(Measure, measure_id)).name == "Net amount"
            rewritten = (await db.get(ScratchpadMeasure, scratchpad_id)).expression
            assert [c.name for c in parse_one(rewritten, read="postgres").find_all(exp.Column)] == [
                "Net amount",
            ]


async def test_rename_preserves_calculation_validity_when_repeated_references_expand(
    client, monkeypatch, tenant_schema_pool,
):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, _, _, _, measure_id, *_ = await _seed(db)
            await acquire_model_definition_lock(db, model)
            (await db.get(Measure, measure_id)).name = "A"
            await db.commit()

        _patch_sessions(monkeypatch, factory)
        measures = f"/api/v1/projects/{project}/models/{model}/measures"
        path = f"{measures}/{measure_id}"
        original = " + ".join(['measure("A")'] * 40)
        created = await client.post(measures, json={
            "name": "Total", "measure_type": "calculated",
            "expression": original, "calc_agg_mode": "expression_as_written",
        })
        assert created.status_code == 201, created.text
        assert created.json()["is_invalid"] is False
        calculation_id = UUID(created.json()["id"])
        dependent = {
            "consumer_type": "measure", "consumer_id": str(calculation_id),
            "consumer_name": "Total", "field": "expression",
        }

        long_name = "B" * 220
        preview = await client.get(f"{path}/rename-impact", params={"new_name": long_name})
        assert preview.status_code == 200, preview.text
        assert preview.json()["safe"] is False
        assert preview.json()["blockers"] == [dependent]
        assert preview.json()["rewrites"] == []
        refused = await client.patch(path, json={"name": long_name})
        assert refused.status_code == 409, refused.text
        assert f"measure:{calculation_id}.expression" in refused.json()["detail"]

        async def assert_stored(name, expression):
            async with factory() as db:
                source = await db.get(Measure, measure_id)
                calculation = await db.get(Measure, calculation_id)
                assert source.name == name
                assert source.is_invalid is False
                assert calculation.expression == expression
                assert calculation.is_invalid is False
                assert calculation.invalid_reason is None

        await assert_stored("A", original)
        preview = await client.get(f"{path}/rename-impact", params={"new_name": "Net"})
        assert preview.status_code == 200, preview.text
        assert preview.json()["safe"] is True
        assert preview.json()["rewrites"] == [dependent]
        renamed = await client.patch(path, json={"name": "Net"})
        assert renamed.status_code == 200, renamed.text
        await assert_stored("Net", " + ".join(['measure("Net")'] * 40))


@pytest.mark.parametrize("excluded", ["calculated", "hidden"])
async def test_named_query_star_does_not_depend_on_excluded_measures(
    client, monkeypatch, tenant_schema_pool, excluded,
):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model_id, _, _, columns, measure_id, *_ = await _seed(db)
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            measure = await db.get(Measure, measure_id)
            if excluded == "calculated":
                measure.measure_type = "calculated"
                measure.source_column_id = None
                measure.expression = 'measure("double_amount") * 2'
                measure.calc_agg_mode = "expression_as_written"
            else:
                (await db.get(ModelColumn, columns[0])).is_hidden = True
            db.add(NamedQuery(model_id=model_id, name="Detail", definition_sql=f'SELECT * FROM "{model.slug}"'))
            await db.commit()

        _patch_sessions(monkeypatch, factory)
        path = f"/api/v1/projects/{project}/models/{model_id}/measures/{measure_id}"
        impact = await client.get(f"{path}/rename-impact", params={"new_name": "Net total"})
        assert impact.status_code == 200, impact.text
        assert impact.json()["blockers"] == []
        renamed = await client.patch(path, json={"name": "Net total"})
        assert renamed.status_code == 200, renamed.text
        async with factory() as db:
            assert (await db.get(Measure, measure_id)).name == "Net total"


async def test_hierarchy_reuses_unique_attribute_and_refuses_ambiguous_names(
    client, monkeypatch, tenant_schema_pool,
):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, _, table, columns, *_ = await _seed(db)
            await acquire_model_definition_lock(db, model)
            year = UserDefinedAttribute(
                model_id=model, table_id=table, name="BUSINESS_DATE_YEAR",
                expression='CAST(EXTRACT(YEAR FROM ("business_date")) AS INTEGER)',
                output_data_type="numeric", validated=False,
            )
            db.add(year)
            await db.commit()
            year_id = year.id

        _patch_sessions(monkeypatch, factory)
        path = f"/api/v1/projects/{project}/models/{model}/hierarchies/generate-date"
        body = {
            "name": "Business date", "template": "y_m_d",
            "source_attribute_id": str(columns[2]),
            "source_attribute_source": "physical_column",
        }
        for output_data_type, validated in [("numeric", True), ("integer", False), ("integer", True)]:
            async with factory.begin() as db:
                await acquire_model_definition_lock(db, model)
                year = await db.get(UserDefinedAttribute, year_id)
                year.output_data_type = output_data_type
                year.validated = validated
            if output_data_type != "integer" or not validated:
                refused = await client.post(path, json=body)
                assert refused.status_code == 409, refused.text
                assert "conflicts with an existing table attribute" in refused.text
        result = await client.post(path, json=body)
        assert result.status_code == 201, result.text
        year_level = next(level for level in result.json()["hierarchy"]["levels"] if level["time_unit"] == "year")
        assert year_level["key_attribute"]["id"] == str(year_id)
        async with factory.begin() as db:
            assert (await db.get(UserDefinedAttribute, year_id)).is_generated is False
            await acquire_model_definition_lock(db, model)
            db.add(UserDefinedAttribute(
                model_id=model, table_id=table, name="Business_Date_Year",
                expression=year.expression, output_data_type="integer", validated=True,
            ))
        refused = await client.post(path, json={**body, "name": "Alternate date"})
        assert refused.status_code == 409, refused.text
        assert "conflicts with an existing table attribute" in refused.text


async def test_rename_impact_uses_library_visibility_for_shared_saved_queries(
    client, monkeypatch, tenant_schema_pool,
):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model_id, _, _, _, measure_id, *_ = await _seed(db)
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            version = ModelVersion(
                model_id=model_id, version_number=1, created_by="modeller",
                snapshot_json={"measures": [{"id": str(measure_id), "name": "amount"}]},
            )
            db.add(version)
            await db.flush()
            model.deployed_version_id = version.id
            admitted = "EVALUATE ROW(\"Ordinary\", [amount])"
            visible = SavedQuery(model_id=model_id, name="Visible definition", query_type="dax",
                                 query_text=admitted, created_by="colleague", is_shared=True)
            withheld = SavedQuery(model_id=model_id, name="Withheld definition", query_type="dax",
                                  query_text="EVALUATE ROW(\"Restricted\", [amount])",
                                  created_by="colleague", is_shared=True)
            db.add_all([visible, withheld])
            await db.commit()

        async def bind_dax(_model, _user, _scope, statements):
            return [statement if statement == admitted else None for statement in statements]

        _patch_sessions(monkeypatch, factory)
        monkeypatch.setattr(saved_queries, "get_tenant_db", tables.get_tenant_db)
        monkeypatch.setattr(saved_queries, "_bind_shared_dax", bind_dax)
        model_path = f"/api/v1/projects/{project}/models/{model_id}"
        library = await client.get(f"{model_path}/saved-queries")
        assert library.status_code == 200, library.text
        assert {item["id"] for item in library.json()} == {str(visible.id)}
        measure = f"{model_path}/measures/{measure_id}"
        impact = await client.get(f"{measure}/rename-impact", params={"new_name": "Net total"})
        assert impact.status_code == 200, impact.text
        assert impact.json()["safe"] is False
        assert {(item["consumer_id"], item["consumer_name"]) for item in impact.json()["blockers"]} == {
            (str(visible.id), visible.name), ("", None),
        }
        refused = await client.patch(measure, json={"name": "Net total"})
        assert refused.status_code == 409, refused.text
        assert withheld.name not in refused.text and str(withheld.id) not in refused.text


@pytest.mark.parametrize(("unsafe", "undeploy", "hide"), [
    (False, False, False), (True, False, False), (False, True, False), (True, False, True),
])
async def test_publication_carries_late_consumer_writes_or_keeps_the_live_version(
    client, override_auth, monkeypatch, tenant_schema_pool, unsafe, undeploy, hide,
):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model_id, _, table, columns, measure_id, *_ = await _seed(db)
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            group = FactGroup(model_id=model_id, name="Amounts", slug="amounts")
            db.add(group)
            await db.flush()
            db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=table))
            account = LocalUser(
                email=override_auth.email, username=override_auth.email,
                role="tenant_admin", hashed_password="unused",
            )
            db.add(account)
            await db.flush()
            original = ModelVersion(
                model_id=model_id, version_number=1, created_by="modeller",
                snapshot_json=await snapshot_model(model_id, db),
            )
            db.add(original)
            await db.flush()
            model.deployed_version_id = original.id
            await db.commit()
        override_auth.account_id = account.id
        override_auth.role = account.role

        _patch_sessions(monkeypatch, factory)
        for module in (versions, named_queries, scratchpad_measures):
            monkeypatch.setattr(module, "get_tenant_db", tables.get_tenant_db)
        for module in (versions, named_queries):
            monkeypatch.setattr(module, "acquire_model_definition_lock", acquire_model_definition_lock)

        @asynccontextmanager
        async def snapshot_session(_tenant_id):
            async with factory() as db:
                await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                yield db

        binding_started = asyncio.Event()
        release_binding = asyncio.Event()
        racing_expression = 'SUM("amount") + 2'

        async def check_live_binding(*args, **_kwargs):
            async with factory() as db:
                assert (await db.get(Model, model_id)).deployed_version_id == original.id
            if racing_expression in args:
                binding_started.set()
                await release_binding.wait()

        async def validate_named_query(*args, **kwargs):
            await check_live_binding(*args, **kwargs)
            return {"ok": True, "requested_measures": ["amount"]}

        monkeypatch.setattr(consistent_read, "consistent_read_session", snapshot_session)
        monkeypatch.setattr(versions.authority_fence, "acquire_authority_fence", AsyncMock())
        monkeypatch.setattr(versions, "_validate_join_population_on_deploy", AsyncMock(return_value=[]))
        monkeypatch.setattr(versions, "git_target", AsyncMock(return_value=None))
        monkeypatch.setattr(versions, "_evict_query_router_cache", AsyncMock())
        monkeypatch.setattr(versions, "emit_webhook", AsyncMock())
        monkeypatch.setattr(versions, "trigger_predictive_cold_start", AsyncMock())
        monkeypatch.setattr(versions, "_kick_aggregate_rebuild", lambda *_args: None)
        monkeypatch.setattr(scratchpad_measures, "_validate_expression_against_model", check_live_binding)
        monkeypatch.setattr(named_queries, "_validate_via_router", validate_named_query)
        # The separate router integration below exercises the bind verdict.
        # This test holds client writes on either side of the publication lock.
        async def stable_bind(_tenant, body):
            return WorkloadBindResponse(
                verdicts=[True for _ in body.queries],
                binding_identities=["stable" for _ in body.queries],
            )

        monkeypatch.setattr(_measure_rename_publication, "probe_recorded_workloads", stable_bind)
        monkeypatch.setattr(
            _measure_rename_publication.WorkloadCaller, "resolve_user",
            AsyncMock(return_value=override_auth),
        )

        base = f"/api/v1/projects/{project}/models/{model_id}"
        expression = 'SUM("amount") / COUNT(*)'
        scratchpad = await client.post(f"{base}/scratchpad-measures", json={
            "name": "Before rename", "expression": expression,
        })
        assert scratchpad.status_code == 201, scratchpad.text
        renamed = await client.patch(f"{base}/measures/{measure_id}", json={"name": "Net total"})
        assert renamed.status_code == 200, renamed.text
        projection = "*" if unsafe else '"amount"'
        definition = f'SELECT {projection} FROM "{model.slug}"'
        query = await client.post(f"{base}/named-queries", json={"name": "Detail", "definition_sql": definition})
        assert query.status_code == 201, query.text
        if hide:
            async with factory() as db:
                await acquire_model_definition_lock(db, model_id)
                (await db.get(ModelColumn, columns[0])).is_hidden = True
                await db.commit()
        saved = await client.post(f"{base}/versions")
        assert saved.status_code == 200, saved.text
        # A write after Save still binds against the old version and must be
        # within the deployment transaction's dependency inventory.
        late = await client.patch(f"{base}/scratchpad-measures/{scratchpad.json()['id']}", json={
            "expression": f"{expression} + 1",
        })
        assert late.status_code == 200, late.text
        assert late.json()["expression"] == f"{expression} + 1"
        after_save = await client.post(f"{base}/named-queries", json={
            "name": "Totals", "definition_sql": f'SELECT SUM("amount") AS total FROM "{model.slug}"',
        })
        assert after_save.status_code == 201, after_save.text

        overlapping = None
        if not unsafe:
            overlapping = asyncio.create_task(client.patch(
                f"{base}/scratchpad-measures/{scratchpad.json()['id']}", json={"expression": racing_expression},
            ))
            started = asyncio.create_task(binding_started.wait())
            await asyncio.wait((started, overlapping), return_when=asyncio.FIRST_COMPLETED)
            if overlapping.done():
                started.cancel()
                early = await overlapping
                pytest.fail(f"Scratchpad update ended before binding: {early.status_code} {early.text}")
        try:
            if undeploy:
                withdrawn = await client.post(f"{base}/undeploy")
                assert withdrawn.status_code == 200, withdrawn.text
                async with factory() as db:
                    model_after_undeploy = await db.get(Model, model_id)
                    assert model_after_undeploy.deployed_version_id is None
                    assert model_after_undeploy.last_published_version_id == original.id
            deployed = await client.post(f"{base}/deploy")
        finally:
            release_binding.set()
            if overlapping is not None:
                raced = await overlapping
        if overlapping is not None:
            assert raced.status_code == 409, raced.text
            assert "published while validating" in raced.text
        assert deployed.status_code == (409 if unsafe else 200), deployed.text
        if unsafe:
            assert "Named Query 'Detail'" in deployed.json()["detail"]
        async with factory() as db:
            current = await db.get(Model, model_id)
            scratch = await db.get(ScratchpadMeasure, UUID(scratchpad.json()["id"]))
            named = await db.get(NamedQuery, UUID(query.json()["id"]))
            if unsafe:
                assert (current.deployed_version_id, scratch.expression, named.definition_sql) == (
                    original.id, late.json()["expression"], definition,
                )
            else:
                assert str(current.deployed_version_id) == saved.json()["id"]
                assert [col.name for col in parse_one(scratch.expression).find_all(exp.Column)] == ["Net total"]
                selected = await db.get(ModelVersion, current.deployed_version_id)
                published_definitions = selected.snapshot_json["named_queries"]
                assert [(row["id"], row["definition_sql"]) for row in published_definitions] == [
                    (str(named.id), named.definition_sql),
                ]
                projection = parse_one(named.definition_sql).expressions[0]
                assert (projection.this.name, projection.alias) == ("Net total", "amount")
                assert published_definitions[0]["output_columns"] == [{"name": "amount", "type": "number"}]
                late_query = await db.get(NamedQuery, UUID(after_save.json()["id"]))
                assert [col.name for col in parse_one(late_query.definition_sql).find_all(exp.Column)] == ["Net total"]


@pytest.mark.parametrize("outcome", ["carry", "unbound", "changed_during_probe", "policy_changed_during_probe"])
async def test_publication_uses_bound_measure_identity_for_late_saved_sql(
    _migrated_db, _workload_router, monkeypatch, outcome,
):
    factory, schema = _migrated_db
    tenant_id = schema.removesuffix("_meta")
    async with factory() as db:
        fixture = await _seed_recorded_workload(db)
        await acquire_model_definition_lock(db, fixture.model_id)
        (await db.get(Persona, fixture.persona_id)).included_measure_ids = []
        model = await db.get(Model, fixture.model_id)
        model.deployed_version_id = fixture.old_version
        account = LocalUser(
            username="publisher", email="publisher@example.test", hashed_password="unused",
            role="tenant_admin", is_active=True,
        )
        db.add(account)
        original = await db.get(ModelVersion, fixture.old_version)
        selected = await db.get(ModelVersion, fixture.new_version)
        unrelated = NamedQuery(
            model_id=model.id, name="ReviewTotals",
            definition_sql='SELECT SUM(margin) AS revenue, SUM(margin) * 2 AS "Net revenue" FROM sales',
            output_columns=[{"name": "revenue", "type": "number"}, {"name": "Net revenue", "type": "number"}],
        )
        db.add(unrelated)
        await db.flush()
        original.snapshot_json = {**original.snapshot_json, "named_queries": [
            {"id": str(unrelated.id), "name": unrelated.name, "definition_sql": unrelated.definition_sql,
             "output_columns": unrelated.output_columns},
        ]}
        selected.snapshot_json = {
            **original.snapshot_json,
            "measures": [
                {**measure, "name": "Net revenue"} if measure["name"] == "revenue" else measure
                for measure in original.snapshot_json["measures"]
            ],
        }
        await db.commit()
        user = CurrentUser(
            user_id=account.email, email=account.email, tenant_id=tenant_id, role=account.role,
            account_id=account.id, token_version=account.token_version,
        )
        project_id, model_id = model.project_id, model.id

    if outcome == "carry":
        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            scratch = ScratchpadMeasure(
                model_id=model_id, name="Per row", created_by=user.email,
                expression="SUM(revenue) / COUNT(*)",
            )
            named_sql = "SELECT revenue FROM sales"
            named = NamedQuery(model_id=model_id, name="Detail", definition_sql=named_sql)
            db.add_all([scratch, named])
            # The draft and the newly saved definition are distinct while the
            # publication is pending.
            await db.flush()
            selected = await db.get(ModelVersion, fixture.new_version)
            selected.snapshot_json = {**selected.snapshot_json, "named_queries": [
                *selected.snapshot_json["named_queries"],
                {"id": str(named.id), "name": named.name, "definition_sql": named_sql},
            ]}
            _measure_rename_publication.carry_named_queries_into_saved_version(
                original.snapshot_json, selected.snapshot_json, model.slug,
            )
            # JSON edits are assigned back so the immutable version is persisted.
            selected.snapshot_json = dict(selected.snapshot_json)
            renamed_measure = next(
                row for row in selected.snapshot_json["measures"] if row["name"] == "Net revenue"
            )
            db.add(Measure(
                id=UUID(renamed_measure["id"]), model_id=model_id, name=renamed_measure["name"],
                source_column_id=UUID(renamed_measure["source_column_id"]), data_type="numeric",
                default_agg="sum",
            ))
            await db.commit()
            scratch_id, named_id = scratch.id, named.id

    async def tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    monkeypatch.setattr(saved_queries, "get_tenant_db", tenant_db)
    monkeypatch.setattr(versions, "_validate_join_population_on_deploy", AsyncMock(return_value=[]))
    monkeypatch.setattr(versions, "_validate_fact_group_paths_on_deploy", AsyncMock(return_value=([], [])))
    monkeypatch.setattr(versions, "_evict_query_router_cache", AsyncMock())
    external_output = 'SELECT revenue FROM "@ReviewTotals"'
    direct = 'SELECT SUM("REVENUE") AS total FROM sales'
    if outcome == "carry":
        direct = 'SELECT SUM(s."REVENUE") AS total FROM sales AS s'
    elif outcome == "unbound":
        direct = 'SELECT SUM("REVENUE"), missing_field FROM sales'
    named = await saved_queries.create_saved_query(
        project_id, model_id, SavedQueryCreate(name="Named output", query_text=external_output), user,
    )
    saved = await saved_queries.create_saved_query(
        project_id, model_id, SavedQueryCreate(name="Direct model", query_text=direct), user,
    )
    if outcome == "changed_during_probe":
        probe = _measure_rename_publication.probe_recorded_workloads
        late = None

        async def save_another_query(tenant, body):
            nonlocal late
            if late is None:
                late = await saved_queries.create_saved_query(
                    project_id, model_id, SavedQueryCreate(name="Saved during bind", query_text=direct), user,
                )
            return await probe(tenant, body)

        monkeypatch.setattr(_measure_rename_publication, "probe_recorded_workloads", save_another_query)
    elif outcome == "policy_changed_during_probe":
        probe = _measure_rename_publication.probe_recorded_workloads

        async def set_persona_access(denied):
            async with factory() as db:
                await acquire_model_definition_lock(db, model_id)
                (await db.get(Persona, fixture.persona_id)).no_measure_access = denied
                await db.commit()

        async def probe_during_policy_edit(tenant, body):
            await set_persona_access(True)
            try:
                return await probe(tenant, body)
            finally:
                await set_persona_access(False)

        monkeypatch.setattr(_measure_rename_publication, "probe_recorded_workloads", probe_during_policy_edit)

    pending = []
    raced = []
    storage_writer = None
    if outcome == "carry":
        # Both requests read the old epoch before waiting for the active
        # publication. Neither can commit its old text after the pointer moves.
        waiting = asyncio.Queue()
        proceed = asyncio.Event()

        async def wait_then_lock(db, mid):
            waiting.put_nowait(None)
            await proceed.wait()
            await acquire_model_definition_lock(db, mid)

        monkeypatch.setattr(saved_queries, "acquire_model_definition_lock", wait_then_lock)
        pending = [
            asyncio.create_task(saved_queries.create_saved_query(
                project_id, model_id, SavedQueryCreate(name="Racing create", query_text=direct), user,
            )),
            asyncio.create_task(saved_queries.update_saved_query(
                project_id, model_id, saved.id, SavedQueryUpdate(query_text=direct),
                RequestedLibraryScope(None, None, None, None), user,
            )),
        ]
        publication_storage = asyncio.get_running_loop().create_future()
        writer_pid = asyncio.get_running_loop().create_future()
        lock_storage = authority_fence.lock_calendar_storage
        probe = _measure_rename_publication.probe_recorded_workloads

        async def capture_publication_storage(db, *, tenant_id, shared=False):
            await lock_storage(db, tenant_id=tenant_id, shared=shared)
            if shared:
                publication_storage.set_result(db)

        async def change_calendar_storage():
            async with calendar_storage_guard_db() as storage:
                writer_pid.set_result(await storage.scalar(select(func.pg_backend_pid())))
                await lock_storage(storage, tenant_id=tenant_id)
                async with factory() as db:
                    return await db.scalar(select(Model.deployed_version_id).where(Model.id == model_id))

        async def probe_with_storage_writer(tenant, body):
            nonlocal storage_writer
            if storage_writer is None:
                storage_writer = asyncio.create_task(change_calendar_storage())
                await wait_for_advisory_waiter(
                    publication_storage.result(), storage_writer, await asyncio.wait_for(writer_pid, 5),
                )
            return await probe(tenant, body)

        monkeypatch.setattr(authority_fence, "lock_calendar_storage", capture_publication_storage)
        monkeypatch.setattr(_measure_rename_publication, "probe_recorded_workloads", probe_with_storage_writer)
    try:
        if pending:
            await asyncio.wait_for(waiting.get(), 5)
            await asyncio.wait_for(waiting.get(), 5)
        async with authority_fence.publication_tenant_db(tenant_id, tenant_db) as db:
            async def publish():
                await authority_fence.acquire_authority_fence(
                    db, tenant_id=tenant_id, exclusive=False, project_id=project_id,
                )
                await acquire_model_definition_lock(db, model_id)
                model = await db.get(Model, model_id)
                selected = await db.get(ModelVersion, fixture.new_version)
                saved_renames = await _measure_rename_publication.prepare_measure_rename(
                    db, model, selected, selected.snapshot_json, user,
                )
                await probe_measure_rename(
                    db, model, selected, saved_renames, tenant_id=tenant_id,
                )
                await versions.stage_model_publication(
                    db, model, selected, project_id=project_id, model_id=model_id,
                    model_display_name=model.display_name, current_user=user, system_db=None,
                    checks=versions.ModelPublicationChecks(saved_renames),
                )
                await db.commit()

            if outcome == "carry":
                await publish()
                assert await asyncio.wait_for(storage_writer, 5) == fixture.new_version
            else:
                reason = {
                    "unbound": "with access",
                    "changed_during_probe": "Dependent definitions changed while checking",
                    "policy_changed_during_probe": "Access policies changed while checking",
                }[outcome]
                with pytest.raises(HTTPException, match=reason) as refused:
                    await publish()
                assert refused.value.status_code == 409
    finally:
        if storage_writer is not None and not storage_writer.done():
            storage_writer.cancel()
            await asyncio.gather(storage_writer, return_exceptions=True)
        if pending:
            proceed.set()
            raced = await asyncio.gather(*pending, return_exceptions=True)
    for refusal in raced:
        assert isinstance(refusal, HTTPException) and refusal.status_code == 409

    async with factory() as db:
        assert (await db.get(SavedQuery, named.id)).query_text == external_output
        stored = (await db.get(SavedQuery, saved.id)).query_text
        if outcome == "carry":
            assert [col.name for col in parse_one(stored).find_all(exp.Column)] == ["Net revenue"]
            scratch = await db.get(ScratchpadMeasure, scratch_id)
            named = await db.get(NamedQuery, named_id)
            assert [col.name for col in parse_one(scratch.expression).find_all(exp.Column)] == ["Net revenue"]
            assert [col.name for col in parse_one(named.definition_sql).find_all(exp.Column)] == ["Net revenue"]
        else:
            assert stored == direct
        assert (await db.get(Model, model_id)).deployed_version_id == (
            fixture.new_version if outcome == "carry" else fixture.old_version
        )


@pytest.mark.parametrize("surface", ["saved query", "scratchpad measure", "Named Query"])
@pytest.mark.parametrize("hazard", ["restricted owner fallback", "new name captures physical column"])
async def test_publication_refuses_a_changed_measure_binding(
    _migrated_db, _workload_router, monkeypatch, surface, hazard,
):
    factory, schema = _migrated_db
    async with factory() as db:
        fixture = await _seed_recorded_workload(db)
        await acquire_model_definition_lock(db, fixture.model_id)
        model = await db.get(Model, fixture.model_id)
        model.deployed_version_id = fixture.old_version
        original = await db.get(ModelVersion, fixture.old_version)
        selected = await db.get(ModelVersion, fixture.new_version)
        margin = next(m for m in original.snapshot_json["measures"] if m["name"] == "margin")
        needs_restricted_scope = hazard == "restricted owner fallback"
        if needs_restricted_scope:
            # The restricted persona cannot use a source name to recover
            # revenue. The publisher can still bind the semantic measure.
            original.snapshot_json = {
                **original.snapshot_json,
                "columns": [
                    {**col, "column_name": "revenue"} if col["id"] == margin["source_column_id"] else col
                    for col in original.snapshot_json["columns"]
                ],
            }
            new_name, used_name = "Net revenue", "revenue"
        else:
            new_name, used_name = "profit", "profit"
        selected.snapshot_json = {
            **original.snapshot_json,
            "measures": [
                {**measure, "name": new_name} if measure["name"] == "revenue" else measure
                for measure in original.snapshot_json["measures"]
            ],
        }
        account = LocalUser(
            username="publisher", email="publisher@example.test", hashed_password="unused",
            role="tenant_admin", is_active=True,
        )
        db.add(account)
        owner = "recorded-analyst"
        if not needs_restricted_scope:
            # Isolate name capture from persona restrictions.
            owner = account.email
        expression = f"SUM({used_name})"
        if not needs_restricted_scope:
            # Keep both published measures in use independently of profit.
            expression += " + SUM(revenue) + SUM(margin)"
        statement = f"SELECT {expression} AS total FROM sales"
        if surface == "Named Query" and not needs_restricted_scope:
            statement = "SELECT profit AS captured, revenue AS existing, margin AS other FROM sales"
        if surface == "saved query":
            dependent = SavedQuery(model_id=model.id, name="Personal", query_text=statement, created_by=owner)
            field, definition = "query_text", statement
        elif surface == "scratchpad measure":
            dependent = ScratchpadMeasure(model_id=model.id, name="Personal", expression=expression, created_by=owner)
            field, definition = "expression", expression
        else:
            dependent = NamedQuery(model_id=model.id, name="Totals", definition_sql=statement)
            field, definition = "definition_sql", statement
            if needs_restricted_scope:
                db.add(dependent)
                await db.flush()
                named = {"id": str(dependent.id), "name": dependent.name, "definition_sql": statement}
                old = {**original.snapshot_json, "named_queries": [named]}
                new = {**selected.snapshot_json, "named_queries": [dict(named)]}
                _measure_rename_publication.carry_named_queries_into_saved_version(old, new, model.slug)
                original.snapshot_json, selected.snapshot_json = old, new
        await db.flush()
        await db.commit()
        user = CurrentUser(
            user_id=account.email, email=account.email, tenant_id=schema.removesuffix("_meta"),
            role=account.role, account_id=account.id, token_version=account.token_version,
        )

    if dependent.id is None:
        # Write after Save through the lock the production authoring routes take.
        async with factory() as db:
            await acquire_model_definition_lock(db, model.id)
            db.add(dependent)
            await db.commit()

    observed = []
    probe = _measure_rename_publication.probe_recorded_workloads

    async def record_binding(tenant, body):
        result = await probe(tenant, body)
        observed.append(result)
        return result

    monkeypatch.setattr(_measure_rename_publication, "probe_recorded_workloads", record_binding)

    async with factory() as db:
        await acquire_model_definition_lock(db, model.id)
        publishing_model = await db.get(Model, model.id)
        selected = await db.get(ModelVersion, fixture.new_version)
        rename_check = await _measure_rename_publication.prepare_measure_rename(
            db, publishing_model, selected, selected.snapshot_json, user,
        )
        with pytest.raises(HTTPException, match=surface) as refused:
            await probe_measure_rename(
                db, publishing_model, selected, rename_check, tenant_id=user.tenant_id,
            )
        assert refused.value.status_code == 409
        before, after = observed
        if needs_restricted_scope:
            assert any(before.binding_identities) and None in before.binding_identities
        else:
            # A source-only profit reference is invalid until the rename
            # publishes that name. Publication must refuse this capture.
            assert before.verdicts[0] is False
            assert before.binding_identities[0] is None
            assert after.verdicts[0] is True
            assert after.binding_identities[0] is not None

    async with factory() as db:
        assert (await db.get(Model, model.id)).deployed_version_id == fixture.old_version
        assert getattr(await db.get(type(dependent), dependent.id), field) == definition


async def test_attribute_writes_refuse_case_collisions_and_legacy_references_are_ambiguous(
    client, override_auth, monkeypatch, tenant_schema_pool,
):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, _, table, _, _, existing_id, _ = await _seed(db)
        _patch_sessions(monkeypatch, factory)
        monkeypatch.setattr(user_defined_attributes, "get_tenant_db", tables.get_tenant_db)
        monkeypatch.setattr(user_defined_attributes, "acquire_model_definition_lock",
                            acquire_model_definition_lock)
        path = f"/api/v1/projects/{project}/models/{model}/tables/{table}/user-defined-attributes"
        body = {"expression": "amount * 4", "output_data_type": "numeric"}

        # Concurrent requests must agree on one winner for a case-folded name.
        results = await asyncio.gather(*(
            client.post(path, json={"name": name, **body}) for name in ("Net", "net")
        ))
        assert sorted(result.status_code for result in results) == [201, 409]
        winner = next(result.json() for result in results if result.status_code == 201)
        for name in (winner["name"].swapcase(), "AMOUNT"):
            refused = await client.put(f"{path}/{existing_id}", json={"name": name})
            assert refused.status_code == 409, refused.text
        refused = await client.post(path, json={"name": "AMOUNT", **body})
        assert refused.status_code == 409, refused.text

        async with factory() as db:
            assert (await db.get(UserDefinedAttribute, existing_id)).name == "double_amount"
            attributes = (await db.scalars(
                select(UserDefinedAttribute).where(UserDefinedAttribute.table_id == table)
            )).all()
            assert {attribute.id for attribute in attributes} == {existing_id, UUID(winner["id"])}
            await acquire_model_definition_lock(db, model)
            db.add(UserDefinedAttribute(
                model_id=model, table_id=table, name="net" if winner["name"] == "Net" else "Net",
                expression="amount - 5", output_data_type="numeric", validated=True,
            ))
            (await db.get(UserDefinedAttribute, existing_id)).validated = False
            await db.commit()
        # An invalid attribute skips expression validation on a metadata edit;
        # its new name is still checked against the table namespace.
        refused = await client.put(f"{path}/{existing_id}", json={"name": "Amount"})
        assert refused.status_code == 409, refused.text
        async with factory() as db:
            await acquire_model_definition_lock(db, model)
            (await db.get(UserDefinedAttribute, existing_id)).validated = True
            await db.commit()

        refused = await client.post(path, json={**body, "name": "Tax", "expression": "NET * 0.2"})
        assert refused.status_code == 422, refused.text
        assert "Ambiguous user-defined attribute operand" in refused.json()["detail"]

        async with factory() as db:
            await acquire_model_definition_lock(db, model)
            group = FactGroup(model_id=model, name="Amounts", slug="amounts")
            db.add(group)
            await db.flush()
            db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=table))
            await db.flush()
            snapshot = await snapshot_model(model, db)
            version = ModelVersion(model_id=model, version_number=1, created_by="modeller", snapshot_json=snapshot)
            db.add(version)
            await db.commit()
        async with factory() as db:
            mapping = {row["project_connection_id"]: row["project_connection_id"] for row in snapshot["data_sources"]}
            with pytest.raises(SnapshotSchemaError, match="Net.*net|net.*Net"):
                await import_model_snapshot(
                    snapshot, db, project_id=project, target_slug="imported",
                    target_display_name="Imported", connection_mapping=mapping,
                )

        override_auth.role = "tenant_admin"
        monkeypatch.setattr(versions, "get_tenant_db", tables.get_tenant_db)
        monkeypatch.setattr(versions, "acquire_model_definition_lock", acquire_model_definition_lock)
        monkeypatch.setattr(versions.authority_fence, "acquire_authority_fence", AsyncMock())
        base = f"/api/v1/projects/{project}/models/{model}"
        for url, request, status in (
            (f"{base}/deploy", {"version_id": str(version.id)}, 409),
            (f"{base}/versions/{version.id}/revert", {"confirm": str(version.id)}, 400),
        ):
            refused = await client.post(url, json=request)
            assert refused.status_code == status, refused.text
            assert all(name in refused.json()["detail"] for name in ("Net", "net", "Rename"))
        async with factory() as db:
            assert (await db.get(Model, model)).deployed_version_id is None
            assert (await db.scalars(select(ModelVersion.id).where(ModelVersion.model_id == model))).all() == [
                version.id,
            ]


@pytest.mark.parametrize("case", [
    "composite_excluded_from_wildcard",
    "visible_measure_changes_wildcard",
    "persona_excludes_renamed_measure_from_wildcard",
    "shared_wildcard_with_rls_blocks",
    "mixed_wildcard_blocks",
])
async def test_publication_verifies_wildcard_projections_per_persona(
    _migrated_db, _workload_router, monkeypatch, case,
):
    from uuid import uuid4

    factory, schema = _migrated_db
    tenant_id = schema.removesuffix("_meta")
    async with factory() as db:
        fixture = await _seed_recorded_workload(db)
        await acquire_model_definition_lock(db, fixture.model_id)
        model = await db.get(Model, fixture.model_id)
        model.deployed_version_id = fixture.old_version
        original = await db.get(ModelVersion, fixture.old_version)
        selected = await db.get(ModelVersion, fixture.new_version)
        account = LocalUser(
            username="publisher", email="publisher@example.test", hashed_password="unused",
            role="tenant_admin", is_active=True,
        )
        db.add(account)
        await db.flush()
        snapshot = original.snapshot_json
        revenue_measure = next(m for m in snapshot["measures"] if m["name"] == "revenue")
        margin_measure = next(m for m in snapshot["measures"] if m["name"] == "margin")
        scoped = await db.get(Persona, fixture.persona_id)
        other = await db.get(Persona, fixture.other_persona_id)
        if case in {"composite_excluded_from_wildcard", "shared_wildcard_with_rls_blocks", "mixed_wildcard_blocks"}:
            composite_id, program_id, group_id = (str(uuid4()) for _ in range(3))
            model_id_text = str(model.id)
            fact_group = {
                "id": group_id, "model_id": model_id_text, "name": "Sales facts", "slug": "sales_facts",
                "table_bindings": [{"id": str(uuid4()), "model_table_id": snapshot["tables"][0]["id"]}],
            }
            operands = [
                {
                    "id": str(uuid4()), "name": measure["name"], "model_id": model_id_text,
                    "fact_group_id": group_id, "measure_ids": [measure["id"]], "dimension_bindings": [],
                }
                for measure in (revenue_measure, margin_measure)
            ]
            program = {
                "kind": "composite_measure", "operands": operands,
                "combine": {"op": "sub", "args": [
                    {"ref": {"operand_id": operand["id"], "measure_id": operand["measure_ids"][0]}}
                    for operand in operands
                ]},
            }
            for version, name in ((original, "gap"), (selected, "Net gap")):
                composite_measure = {
                    "id": composite_id, "model_id": model_id_text, "name": name, "source_column_id": None,
                    "measure_type": "composite", "default_agg": "sum", "data_type": "numeric",
                    "is_additive": False, "is_hidden": False, "semantic_program_id": program_id,
                }
                version.snapshot_json = {
                    **snapshot,
                    "fact_groups": [fact_group],
                    "measures": [*snapshot["measures"], composite_measure],
                    "semantic_programs": [{
                        "id": program_id, "name": composite_program_name(model.slug, name), "home_measure_id": composite_id,
                        "semantic_program": {**program, "output": {
                            "shape": "measure", "alignment": [],
                            "columns": [{"name": name, "data_type": "numeric", "source": None}],
                        }},
                    }],
                }
            scoped.included_measure_ids = [margin_measure["id"]]
            other.included_measure_ids = []
            if case == "shared_wildcard_with_rls_blocks":
                db.add(RowSecurityRule(
                    model_id=model.id, name="Region filter", rule_type="role_predicate",
                    is_enabled=True, dimension_path="region", applies_to_roles=["viewer"],
                    predicate_expression="dimension_equals('region', 'E')",
                ))
        else:
            selected.snapshot_json = {
                **original.snapshot_json,
                "measures": [
                    {**measure, "name": "Net revenue"} if measure["id"] == revenue_measure["id"] else measure
                    for measure in original.snapshot_json["measures"]
                ],
            }
            if case == "persona_excludes_renamed_measure_from_wildcard":
                model.require_persona = True
                scoped.included_measure_ids = [margin_measure["id"]]
                scoped.audience_roles = ["viewer"]
                other.included_measure_ids = [revenue_measure["id"], margin_measure["id"]]
                other.audience_roles = ["tenant_admin"]
            else:
                scoped.included_measure_ids = []
                other.included_measure_ids = []
        await db.commit()
        user = CurrentUser(
            user_id=account.email, email=account.email, tenant_id=tenant_id, role=account.role,
            account_id=account.id, token_version=account.token_version,
        )
        project_id, model_id = model.project_id, model.id

    async def tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    monkeypatch.setattr(saved_queries, "get_tenant_db", tenant_db)
    monkeypatch.setattr(versions, "_validate_join_population_on_deploy", AsyncMock(return_value=[]))
    monkeypatch.setattr(versions, "_validate_fact_group_paths_on_deploy", AsyncMock(return_value=([], [])))
    monkeypatch.setattr(versions, "_evict_query_router_cache", AsyncMock())

    wildcard_sql = "SELECT *, region FROM sales" if case == "mixed_wildcard_blocks" else "SELECT * FROM sales"
    wildcard_owner = (
        "recorded-analyst" if case == "persona_excludes_renamed_measure_from_wildcard" else user.email
    )
    wildcard_shared = case in {"composite_excluded_from_wildcard", "shared_wildcard_with_rls_blocks"}
    async with factory() as db:
        await acquire_model_definition_lock(db, model_id)
        wildcard = SavedQuery(
            model_id=model_id, name="Wildcard listing", query_text=wildcard_sql,
            created_by=wildcard_owner, is_shared=wildcard_shared,
        )
        db.add(wildcard)
        if case == "composite_excluded_from_wildcard":
            db.add(SavedQuery(
                model_id=model_id, name="Qualified wildcard", query_text="SELECT s.* FROM sales AS s",
                created_by=user.email, is_shared=False,
            ))
        await db.commit()
        wildcard_id = wildcard.id

    # Save an explicit reference while the rename is pending to confirm
    # publication carries it when wildcards are unchanged and leaves it alone on block.
    late_explicit = None
    if case in {"visible_measure_changes_wildcard", "persona_excludes_renamed_measure_from_wildcard"}:
        late_explicit = await saved_queries.create_saved_query(
            project_id, model_id,
            SavedQueryCreate(name="Pending explicit", query_text='SELECT SUM("revenue") AS total FROM sales'),
            user,
        )

    expect_allow = case in {"composite_excluded_from_wildcard", "persona_excludes_renamed_measure_from_wildcard"}
    async with factory() as db:
        await acquire_model_definition_lock(db, model_id)
        publishing_model = await db.get(Model, model_id)
        selected_version = await db.get(ModelVersion, fixture.new_version)
        if case == "mixed_wildcard_blocks":
            with pytest.raises(HTTPException, match="saved query") as refused:
                await _measure_rename_publication.prepare_measure_rename(
                    db, publishing_model, selected_version, selected_version.snapshot_json, user,
                )
            assert refused.value.status_code == 409
        else:
            rename_check = await _measure_rename_publication.prepare_measure_rename(
                db, publishing_model, selected_version, selected_version.snapshot_json, user,
            )
            if expect_allow:
                await probe_measure_rename(
                    db, publishing_model, selected_version, rename_check, tenant_id=tenant_id,
                )
                await versions.stage_model_publication(
                    db, publishing_model, selected_version, project_id=project_id, model_id=model_id,
                    model_display_name=publishing_model.display_name, current_user=user, system_db=None,
                    checks=versions.ModelPublicationChecks(rename_check),
                )
                await db.commit()
            else:
                with pytest.raises(HTTPException, match="saved query") as refused:
                    await probe_measure_rename(
                        db, publishing_model, selected_version, rename_check, tenant_id=tenant_id,
                    )
                assert refused.value.status_code == 409

    async with factory() as db:
        current = await db.get(Model, model_id)
        assert current.deployed_version_id == (fixture.new_version if expect_allow else fixture.old_version)
        assert (await db.get(SavedQuery, wildcard_id)).query_text == wildcard_sql
        if late_explicit is not None:
            stored = (await db.get(SavedQuery, late_explicit.id)).query_text
            if expect_allow:
                assert [col.name for col in parse_one(stored).find_all(exp.Column)] == ["Net revenue"]
            else:
                assert stored == 'SELECT SUM("revenue") AS total FROM sales'
