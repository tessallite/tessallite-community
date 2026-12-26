"""Query activity ownership and diagnostic disclosure through the real API."""
from __future__ import annotations

import csv
import io
import asyncio
from collections import Counter
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from shared.auth.middleware import CurrentUser, get_current_user
from shared.auth.identity import embed_user_identity
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    GatewayQueryReference, KPI, KPIUsage, Model, ModelVersion, NamedSet, NamedSetUsage, Persona, QueryLog,
    QueryMissLog, RouteLog, UserAccessBinding,
)
from shared.model_snapshot.serialiser import snapshot_model
from sqlalchemy import select
from src.api import downstream_assets, impact_scan, kpis, logs, named_sets
from src.auth import rbac
from .test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="TESSALLITE_VERSIONING_DB_URL required"),
]
_TABLES = ("query_logs", "query_miss_logs", "route_logs", "user_access_bindings",
           "tenant_settings", "audit_events", "gateway_query_references", "model_columns", "personas")


async def test_kpi_workbook_history_is_scoped_to_the_reporter(client, override_auth, monkeypatch, tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as db:
            model_id = await _seed_model(db)
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            kpi = KPI(
                model_id=model_id, name="Published indicator", expression="literal(1)", is_deployed=True,
                target_type="expression", target_expression="literal(5)",
                status_expression="IIF(KpiValue > KpiGoal, 1, -1)",
            )
            db.add(kpi)
            await db.flush()
            version = ModelVersion(
                model_id=model_id, version_number=1, created_by=override_auth.user_id,
                snapshot_json=await snapshot_model(model_id, db),
            )
            binding = UserAccessBinding(
                user_identity=override_auth.user_id, project_id=model.project_id, role="viewer",
            )
            db.add_all([version, binding])
            await db.flush()
            model.deployed_version_id = version.id
            db.add_all([
                KPIUsage(kpi_id=kpi.id, reported_by=identity, workbook_id=workbook, usage_type="formula",
                         actor_account_id=account_id)
                for identity, workbook, account_id in (
                    ("another@example.test", "private", uuid4()),
                    (override_auth.email, "legacy", None),
                )
            ])
            await db.commit()

        async def database(_tenant_id):
            async with factory() as db:
                yield db

        async def visible_literal(*, statements, **_kwargs):
            return [True for _ in statements]

        monkeypatch.setattr(rbac, "get_tenant_db", database)
        monkeypatch.setattr(kpis, "get_tenant_db", database)
        monkeypatch.setattr(kpis, "probe_binds_batch", visible_literal)
        path = f"/api/v1/projects/{model.project_id}/models/{model_id}/kpis/{kpi.id}/usage"
        override_auth.role = "member"
        original_account = override_auth.account_id = uuid4()
        reported = await client.post(path, json={"workbook_id": "mine", "usage_type": "formula"})
        assert reported.status_code == 201, reported.text
        for role in ("viewer", "modeler", "admin"):
            async with factory() as db:
                (await db.get(UserAccessBinding, binding.id)).role = role
                await db.commit()
            response = await client.get(path)
            assert response.status_code == 200, response.text
            assert [row["workbook_id"] for row in response.json()] == ["mine"]

            for catalogue_path in (path.removesuffix("/usage"), path.rsplit("/", 2)[0]):
                response = await client.get(catalogue_path)
                assert response.status_code == 200, response.text
                payload = response.json()
                item = payload[0] if isinstance(payload, list) else payload
                assert item["name"] == "Published indicator"
                assert item["native_metadata"]["status_kind"] == "unsupported"
                if role == "viewer":
                    assert item["expression"] is None
                    assert item["target_expression"] is None
                    assert item["status_expression"] is None
                    assert item["business_definition"] is None
                else:
                    assert item["expression"] == "literal(1)"
                    assert item["target_expression"] == "literal(5)"
                    assert item["status_expression"] == "IIF(KpiValue > KpiGoal, 1, -1)"

        override_auth.account_id = uuid4()
        replacement = await client.get(path)
        assert replacement.status_code == 200, replacement.text
        assert replacement.json() == []

        override_auth.account_id = original_account
        override_auth.role = "tenant_admin"
        response = await client.get(path)
        assert response.status_code == 200, response.text
        assert {row["workbook_id"] for row in response.json()} == {"mine", "private", "legacy"}

        # A viewer holding two personas reports and reads through the one selected.
        async with factory() as db:
            sales, payroll = (Persona(model_id=model_id, name=name, slug=name.lower()) for name in ("Sales", "Payroll"))
            db.add_all([sales, payroll])
            (await db.get(UserAccessBinding, binding.id)).role = "viewer"
            await db.commit()
        override_auth.role = "member"
        selected = {"persona_id": str(sales.id)}
        for refused in (
            await client.post(path, json={"workbook_id": "selected", "usage_type": "formula"}),
            await client.get(path),
            await client.get(path, params={"persona_id": str(uuid4())}),
        ):
            assert refused.status_code == 403, refused.text
        reported = await client.post(path, params=selected, json={"workbook_id": "selected", "usage_type": "formula"})
        assert reported.status_code == 201, reported.text
        response = await client.get(path, params=selected)
        assert response.status_code == 200, response.text
        assert [row["workbook_id"] for row in response.json()] == ["selected", "mine"]

        # A KPI that binds only inside the fact group the caller works in:
        # usage agrees with the catalogue detail under the same working scope.
        fact_group = str(uuid4())
        surface_version = [str(version.id)]

        async def router_surface(model, _user, *, persona_id, fact_group_id, **_kwargs):
            return {
                "model_id": model, "deployed_version_id": surface_version[0], "persona_id": persona_id,
                "fact_group_id": fact_group_id, "measures": [], "dimensions": [], "hierarchies": [],
                "columns": [], "user_defined_attributes": [], "targets": [],
            }

        async def binds_in_fact_group(*, statements, **scope):
            return [scope.get("fact_group_id") == fact_group for _ in statements]

        monkeypatch.setattr("src.api._field_surface.bound_field_surface", router_surface)
        monkeypatch.setattr(kpis, "probe_binds_batch", binds_in_fact_group)
        monkeypatch.setattr(kpis, "_KPI_VISIBILITY_CACHE", {})
        scoped = {**selected, "fact_group_id": fact_group}
        for unscoped in (
            await client.post(path, params=selected, json={"workbook_id": "unscoped", "usage_type": "formula"}),
            await client.get(path, params=selected),
            await client.get(path.removesuffix("/usage"), params=selected),
        ):
            assert unscoped.status_code == 404, unscoped.text
        assert (await client.get(path.removesuffix("/usage"), params=scoped)).status_code == 200
        reported = await client.post(path, params=scoped, json={"workbook_id": "scoped", "usage_type": "formula"})
        assert reported.status_code == 201, reported.text
        response = await client.get(path, params=scoped)
        assert response.status_code == 200, response.text
        assert [row["workbook_id"] for row in response.json()] == ["scoped", "selected", "mine"]

        # A scope the router bound against another deployment is refused, not
        # re-admitted against the model's current one.
        surface_version[0] = str(uuid4())
        for stale in (
            await client.post(path, params=scoped, json={"workbook_id": "stale", "usage_type": "formula"}),
            await client.get(path, params=scoped),
            await client.get(path.removesuffix("/usage"), params=scoped),
            await client.get(path.rsplit("/", 2)[0], params=scoped),
        ):
            assert stale.status_code == 409, stale.text
        async with factory() as db:
            stored = (await db.scalars(select(KPIUsage.workbook_id).where(KPIUsage.kpi_id == kpi.id))).all()
        assert Counter(stored) == Counter(["private", "legacy", "mine", "selected", "scoped"])


async def test_named_set_workbook_history_is_scoped_to_the_reporter(client, override_auth, monkeypatch, tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as db:
            model_id = await _seed_model(db)
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            regions, salaries = (
                NamedSet(
                    model_id=model_id, name=name, expression="", list_type="sql_fixed",
                    certification_status="shared",
                    # A refreshed list keeps the statement binding and execution run.
                    builder_definition={"type": "sql_query", "entity": entity, "query": query, "saved_query": query},
                )
                for name, entity, query in (
                    ("Regions", "region", "SELECT region FROM sales"),
                    ("Salaries", "employee", "SELECT salary FROM payroll"),
                )
            )
            binding = UserAccessBinding(
                user_identity=override_auth.user_id, project_id=model.project_id, role="viewer",
            )
            # Two open personas: the account holds both and must select one.
            sales, payroll = (Persona(model_id=model_id, name=name, slug=name.lower()) for name in ("Sales", "Payroll"))
            db.add_all([regions, salaries, binding, sales, payroll])
            await db.flush()
            version = ModelVersion(
                model_id=model_id, version_number=1, created_by=override_auth.user_id,
                snapshot_json=await snapshot_model(model_id, db),
            )
            db.add(version)
            await db.flush()
            model.deployed_version_id = version.id
            db.add_all([
                NamedSetUsage(named_set_id=named_set_id, reported_by=identity, workbook_id=workbook,
                              usage_type="formula", actor_account_id=account_id)
                for named_set_id, identity, workbook, account_id in (
                    (regions.id, "another@example.test", "private", uuid4()),
                    (regions.id, override_auth.email, "legacy", None),
                    (salaries.id, "another@example.test", "payroll-private", uuid4()),
                )
            ])
            await db.commit()

        async def database(_tenant_id):
            async with factory() as db:
                yield db

        async def only_payroll_sees_salary(*, sql, persona_id, **_scope):
            return "salary" not in sql or persona_id == str(payroll.id)

        monkeypatch.setattr(rbac, "get_tenant_db", database)
        monkeypatch.setattr(named_sets, "get_tenant_db", database)
        monkeypatch.setattr("src.api.named_set_visibility.probe_binds", only_payroll_sees_salary)
        models_path = f"/api/v1/projects/{model.project_id}/models/{model_id}/named-sets"
        path, withheld_path = (f"{models_path}/{ns.id}/usage" for ns in (regions, salaries))
        override_auth.role = "member"
        original_account = override_auth.account_id = uuid4()
        as_sales, as_payroll = ({"persona_id": str(persona.id)} for persona in (sales, payroll))
        for refused in (
            await client.post(path, json={"workbook_id": "mine", "usage_type": "formula"}),
            await client.get(path),
            await client.get(path, params={"persona_id": str(uuid4())}),
        ):
            assert refused.status_code == 403, refused.text
        reported = await client.post(path, params=as_sales, json={"workbook_id": "mine", "usage_type": "formula"})
        assert reported.status_code == 201, reported.text
        for role in ("viewer", "modeler", "admin"):
            async with factory() as db:
                (await db.get(UserAccessBinding, binding.id)).role = role
                await db.commit()
            response = await client.get(path, params=as_sales if role == "viewer" else {})
            assert response.status_code == 200, response.text
            assert [row["workbook_id"] for row in response.json()] == ["mine"]

            if role == "viewer":
                withheld = await client.post(
                    withheld_path, params=as_sales, json={"workbook_id": "mine", "usage_type": "formula"},
                )
                assert withheld.status_code == 404, withheld.text
                assert (await client.get(withheld_path, params=as_sales)).status_code == 404
                selected = await client.post(
                    withheld_path, params=as_payroll, json={"workbook_id": "payroll", "usage_type": "formula"},
                )
                assert selected.status_code == 201, selected.text
                response = await client.get(withheld_path, params=as_payroll)
                assert response.status_code == 200, response.text
                assert [row["workbook_id"] for row in response.json()] == ["payroll"]
                # The catalogue lists a set for exactly the personas usage admits.
                for params, names in ((as_sales, ["Regions"]), (as_payroll, ["Regions", "Salaries"])):
                    listed = await client.get(models_path, params=params)
                    assert listed.status_code == 200, listed.text
                    assert [row["name"] for row in listed.json()] == names

                # A working scope carries the router's persona and deployment;
                # usage refuses a scope bound to another deployment.
                surface_version = [str(version.id)]

                async def router_surface(model, _user, *, persona_id, fact_group_id, **_kwargs):
                    return {
                        "model_id": model, "deployed_version_id": surface_version[0], "persona_id": persona_id,
                        "fact_group_id": fact_group_id, "measures": [], "dimensions": [], "hierarchies": [],
                        "columns": [], "user_defined_attributes": [], "targets": [],
                    }

                monkeypatch.setattr("src.api._field_surface.bound_field_surface", router_surface)
                scoped = {**as_payroll, "fact_group_id": str(uuid4())}
                response = await client.get(withheld_path, params=scoped)
                assert response.status_code == 200, response.text
                assert [row["workbook_id"] for row in response.json()] == ["payroll"]
                surface_version[0] = str(uuid4())
                stale = await client.post(
                    withheld_path, params=scoped, json={"workbook_id": "stale", "usage_type": "formula"},
                )
                assert stale.status_code == 409, stale.text
                continue
            if role == "modeler":
                authored = await client.post(withheld_path, json={"workbook_id": "authoring", "usage_type": "formula"})
                assert authored.status_code == 201, authored.text
            response = await client.get(withheld_path)
            assert response.status_code == 200, response.text
            assert [row["workbook_id"] for row in response.json()] == ["authoring", "payroll"]

        override_auth.account_id = uuid4()
        replacement = await client.get(path)
        assert replacement.status_code == 200, replacement.text
        assert replacement.json() == []

        override_auth.account_id = original_account
        override_auth.role = "tenant_admin"
        response = await client.get(path)
        assert response.status_code == 200, response.text
        assert {row["workbook_id"] for row in response.json()} == {"mine", "private", "legacy"}


@pytest.fixture
async def activity_api(monkeypatch, tenant_schema_pool):
    async with _isolated_schema(tables=_TABLES, pool=tenant_schema_pool) as (factory, schema):
        user = CurrentUser(str(uuid4()), "activity-test", "Alice@Example.Test", "viewer", account_id=uuid4())
        async with factory() as db:
            model_id = await _seed_model(db)
            foreign_model_id = await _seed_model(db)
            project_id = (await db.get(Model, model_id)).project_id
            binding = UserAccessBinding(
                user_identity=user.user_id, project_id=project_id, role="viewer",
            )
            db.add(binding)

            def query(identity, *, account_id=None, **values):
                return QueryLog(
                    id=uuid4(), model_id=model_id, user_identity=identity,
                    actor_identity=identity, actor_account_id=account_id,
                    protocol="rest", raw_query="SELECT revenue FROM sales",
                    query_fingerprint=uuid4().hex, route_type="source",
                    rewritten_query="SELECT secret_salary FROM private.payroll WHERE region = 'private'",
                    security_rules_applied={"region": "private"},
                    aggregate_id=uuid4(), pocket_id=uuid4(),
                    execution_ms=42, rows_returned=7, **values,
                )

            own = query("alice@example.test", account_id=user.account_id)
            error = query("ALICE@example.test", account_id=user.account_id, status="error", error_type="source_error",
                          error_detail="private.payroll: secret_salary failed")
            other = query("bob@example.test")
            other.raw_query = "SELECT secret_salary FROM payroll"
            similar = query("malice@example.test")
            anonymous = query(None)
            probe = query("alice@example.test", account_id=user.account_id)
            probe.route_type = "introspect"
            foreign = query("alice@example.test", account_id=user.account_id)
            foreign.model_id = foreign_model_id
            orphan = query("alice@example.test", account_id=user.account_id)
            orphan.model_id = None
            db.add_all([own, error, other, similar, anonymous, probe, foreign, orphan])
            await db.flush()
            for row in (own, foreign, orphan):
                for stage in ("route", "parse", "bind"):
                    db.add(RouteLog(query_log_id=row.id, route_stage=stage, detail={
                        "sql": row.rewritten_query, "principal": {"identity": "private"},
                    }))
            miss = QueryMissLog(
                model_id=model_id, query_fingerprint="miss", miss_reason="no_aggregate",
                normalized_query=other.raw_query, occurrence_count=2,
            )
            db.add_all([miss, GatewayQueryReference(
                model_id=model_id, queried_table="private.payroll",
                query_user=user.email, query_text_hash="shared-query", hit_count=5,
            )])
            await db.commit()
            ids = SimpleNamespace(
                own=own.id, error=error.id, other=other.id, similar=similar.id,
                anonymous=anonymous.id, probe=probe.id, foreign=foreign.id,
                orphan=orphan.id, miss=miss.id, binding=binding.id,
            )

        async def database(_tenant_id):
            async with factory() as db:
                yield db

        for module in (logs, rbac, downstream_assets, impact_scan):
            monkeypatch.setattr(module, "get_tenant_db", database)
        app = FastAPI()
        for router in (logs.router, downstream_assets.query_ref_router, impact_scan.router):
            app.include_router(router, prefix="/api/v1")
        app.dependency_overrides[get_current_user] = lambda: user
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield SimpleNamespace(
                client=client, user=user, factory=factory, ids=ids,
                schema=schema, model_id=model_id,
                base=f"/api/v1/projects/{project_id}/logs", foreign_model_id=foreign_model_id,
                impact=f"/api/v1/projects/{project_id}/models/{model_id}/impact",
            )


@pytest.mark.parametrize("role", ["viewer", "modeler", "admin"])
async def test_query_activity_is_owned_and_redacted(activity_api, role):
    a = activity_api
    a.user.role = role
    async with a.factory() as db:
        binding = await db.get(UserAccessBinding, a.ids.binding)
        binding.role = role
        await db.commit()

    response = await a.client.get(a.base + "/queries")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 2
    assert {r["id"] for r in body["items"]} == {str(a.ids.own), str(a.ids.error)}
    for row in body["items"]:
        assert row["raw_query"] == "SELECT revenue FROM sales"
        assert row["route_type"] == "source"
        assert row["execution_ms"] == 42
        for field in ("rewritten_query", "security_rules_applied", "error_detail",
                      "aggregate_id", "pocket_id"):
            assert row[field] is None
    pages = [
        (await a.client.get(a.base + "/queries", params={"page_size": 1, "page": page})).json()
        for page in (1, 2)
    ]
    assert [page["total"] for page in pages] == [2, 2]
    assert {page["items"][0]["id"] for page in pages} == {str(a.ids.own), str(a.ids.error)}
    for params in ({"user_identity": "bob"}, {"user_identity": "%"},
                   {"model_id": str(a.foreign_model_id)}):
        filtered = await a.client.get(a.base + "/queries", params=params)
        assert filtered.status_code == 200, filtered.text
        assert filtered.json()["total"] == 0
        assert filtered.json()["items"] == []
    with_probes = await a.client.get(a.base + "/queries", params={"include_probes": True})
    assert with_probes.json()["total"] == 3
    assert {r["id"] for r in with_probes.json()["items"]} == {
        str(a.ids.own), str(a.ids.error), str(a.ids.probe),
    }
    for suffix in ("/queries/export", "/misses", f"/queries/{a.ids.own}/trace",
                   f"/queries/{a.ids.other}/trace"):
        denied = await a.client.get(a.base + suffix)
        assert denied.status_code == 403, denied.text
        assert "private.payroll" not in denied.text
    for method, suffix in (("GET", "/query-references"), ("POST", "/scan")):
        denied = await a.client.request(method, a.impact + suffix)
        assert denied.status_code == 403, denied.text
    usage = await a.client.get(a.impact + "/column-usage")
    if role == "viewer":
        assert usage.status_code == 403, usage.text
    else:
        assert usage.status_code == 200, usage.text
        assert usage.json()["logs_available"] == 2  # caller's successful query and probe

    async with a.factory() as db:
        stored = await db.get(QueryLog, a.ids.error)
        assert stored.security_rules_applied == {"region": "private"}
        assert "private.payroll" in stored.rewritten_query
        assert stored.error_detail == "private.payroll: secret_salary failed"


async def test_account_replacement_cannot_read_column_usage(activity_api):
    a = activity_api
    a.user.role = "modeler"
    async with a.factory() as db:
        binding = await db.get(UserAccessBinding, a.ids.binding)
        binding.role = "modeler"
        await db.commit()
    usage_path = a.impact + "/column-usage"
    own = await a.client.get(usage_path)
    assert own.status_code == 200, own.text
    assert own.json()["logs_available"] == 2

    a.user.account_id = uuid4()
    replacement = await a.client.get(usage_path)
    assert replacement.status_code == 200, replacement.text
    assert replacement.json()["logs_available"] == 0


async def test_unlabelled_wire_filter_matches_export(activity_api):
    a = activity_api
    a.user.role = "tenant_admin"
    async with a.factory.begin() as db:
        (await db.get(QueryLog, a.ids.own)).protocol = "jdbc"
        (await db.get(QueryLog, a.ids.error)).protocol = "xmla"
        labelled = await db.get(QueryLog, a.ids.other)
        labelled.protocol, labelled.client_kind = "jdbc", "looker_cloud"

    params = {"client_kind": "unlabelled"}
    response = await a.client.get(a.base + "/queries", params=params)
    assert response.status_code == 200, response.text
    assert {row["id"] for row in response.json()["items"]} == {str(a.ids.own), str(a.ids.error)}
    exported = await a.client.get(a.base + "/queries/export", params=params)
    assert exported.status_code == 200, exported.text
    rows = list(csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig"))))
    assert sorted(row["protocol"] for row in rows) == ["jdbc", "xmla"]


async def test_tenant_admin_can_read_project_diagnostics(activity_api, monkeypatch):
    a = activity_api
    a.user.role = "tenant_admin"
    response = await a.client.get(a.base + "/queries")
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 5
    rows = {row["id"]: row for row in response.json()["items"]}
    assert set(rows) == {str(getattr(a.ids, name)) for name in (
        "own", "error", "other", "similar", "anonymous",
    )}
    assert rows[str(a.ids.error)]["error_detail"] == "private.payroll: secret_salary failed"
    assert rows[str(a.ids.other)]["security_rules_applied"] == {"region": "private"}
    assert "private.payroll" in rows[str(a.ids.other)]["rewritten_query"]
    audit = await a.client.get(a.impact + "/query-references")
    assert audit.status_code == 200, audit.text
    reference, = audit.json()
    assert (reference["queried_table"], reference["hit_count"]) == ("private.payroll", 5)
    usage = await a.client.get(a.impact + "/column-usage")
    assert usage.status_code == 200, usage.text
    assert usage.json()["logs_available"] == 5
    monkeypatch.setattr(logs, "_MAX_EXPORT_ROWS", 1)
    capped = await a.client.get(a.base + "/queries/export")
    assert capped.headers["X-Tessallite-Export-Truncated"] == "true"
    header, newest, notice = list(csv.reader(io.StringIO(capped.text)))
    assert newest[header.index("user_identity")] == (response.json()["items"][0]["user_identity"] or "")
    assert "truncated" in notice[0]
    exported = await a.client.get(a.base + "/queries/export", params={"user_identity": "bob"})
    assert exported.headers["X-Tessallite-Export-Truncated"] == "false"
    assert exported.status_code == 200, exported.text
    exported_rows = list(csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig"))))
    assert [row["user_identity"] for row in exported_rows] == ["bob@example.test"]
    trace = await a.client.get(a.base + f"/queries/{a.ids.own}/trace")
    assert trace.status_code == 200, trace.text
    assert [stage["route_stage"] for stage in trace.json()] == ["parse", "bind", "route"]
    for stage in trace.json():
        assert "private.payroll" in stage["detail"]["sql"]
        assert "principal" not in stage["detail"]
    misses = await a.client.get(a.base + "/misses")
    assert misses.status_code == 200, misses.text
    assert [row["id"] for row in misses.json()] == [str(a.ids.miss)]


async def test_trace_requires_project_owned_model(activity_api):
    a = activity_api
    a.user.role = "tenant_admin"
    for log_id in (a.ids.foreign, a.ids.orphan, uuid4()):
        response = await a.client.get(a.base + f"/queries/{log_id}/trace")
        assert response.status_code == 404, response.text
        assert response.json() == {"detail": "Query log not found"}


async def test_query_activity_requires_project_access(activity_api):
    a = activity_api
    async with a.factory() as db:
        await db.delete(await db.get(UserAccessBinding, a.ids.binding))
        await db.commit()
    response = await a.client.get(a.base + "/queries")
    assert response.status_code == 403, response.text


async def test_simulated_activity_belongs_to_authenticated_actor(activity_api):
    a = activity_api
    # Services both use a top-level `src` package. A separate process keeps
    # their real API and logging imports isolated while sharing committed rows.
    producer = Path(__file__).with_name("query_activity_producer.py")
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(producer), a.schema, str(a.model_id), a.user.user_id, str(a.user.account_id),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    assert process.returncode == 0, output.decode()

    # A historical effective identity cannot prove who authored the query.
    async with a.factory() as db:
        db.add(QueryLog(
            model_id=a.model_id, user_identity=a.user.email, actor_identity=a.user.email,
            protocol="rest", raw_query="SELECT historical_private_sql",
            query_fingerprint="historical", route_type="source",
        ))
        await db.commit()

    history = (await a.client.get(a.base + "/queries")).json()
    assert history["total"] == 3
    assert {row["raw_query"] for row in history["items"]} == {
        "SELECT revenue FROM sales", "SELECT own_activity",
    }
    a.user.account_id = uuid4()
    replacement = await a.client.get(a.base + "/queries")
    assert replacement.status_code == 200, replacement.text
    assert replacement.json()["total"] == 0

    a.user.role = "tenant_admin"
    admin_history = (await a.client.get(a.base + "/queries")).json()
    simulated = [row for row in admin_history["items"] if row["raw_query"].startswith("SELECT simulated_")]
    assert {row["status"] for row in simulated} == {"success", "error"}
    assert len(simulated) == 2
    assert "SELECT historical_private_sql" in {row["raw_query"] for row in admin_history["items"]}
    for row in simulated:
        assert row["user_identity"] == "alice@example.test"
        assert row["actor_identity"] == "admin@example.test"
    # Pre-binding failures have no model, hence cannot appear in project history,
    # but must retain both identities at persistence too.
    async with a.factory() as db:
        preexec = (await db.scalars(select(QueryLog).where(
            QueryLog.raw_query == "SELECT refused_before_binding",
        ))).one()
        assert preexec.status == "error"
        assert preexec.user_identity == "alice@example.test"
        assert preexec.actor_identity == "admin@example.test"
        assert preexec.actor_account_id is not None
        assert preexec.actor_account_id != a.user.account_id


async def test_embed_activity_retains_display_label_and_isolated_actor_on_renewal(activity_api):
    a = activity_api
    producer = Path(__file__).with_name("query_activity_producer.py")
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(producer), a.schema, str(a.model_id), a.user.user_id, str(a.user.account_id), "embed",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    assert process.returncode == 0, output.decode()
    a.user.role = "tenant_admin"
    response = await a.client.get(a.base + "/queries", params={"user_identity": "alice@example.test"})
    assert response.status_code == 200, response.text
    identity = embed_user_identity("activity-test", "alice@example.test")
    embedded = [row for row in response.json()["items"] if row["actor_identity"] == identity]
    assert Counter((row["protocol"], row["status"]) for row in embedded) == {
        (protocol, status): 2
        for protocol in ("jdbc", "headless", "plugin")
        for status in ("success", "error")
    }
    assert {(row["user_identity"], row["actor_identity"], row["display_identity"]) for row in embedded} == {
        (identity, identity, "alice@example.test"),
    }
    async with a.factory() as db:
        preexec = (await db.scalars(select(QueryLog).where(
            QueryLog.model_id.is_(None), QueryLog.actor_identity == identity,
        ))).all()
        assert Counter((row.protocol, row.status) for row in preexec) == {
            (protocol, "error"): 2 for protocol in ("jdbc", "headless", "plugin")
        }
        assert {(row.user_identity, row.display_identity) for row in preexec} == {(identity, "alice@example.test")}
        later = (await db.scalars(select(QueryLog).where(
            QueryLog.raw_query == "SELECT later_activity",
        ))).one()
        assert (later.user_identity, later.actor_identity) == ("later@example.test", "later@example.test")
        assert later.display_identity is None
    exported = await a.client.get(a.base + "/queries/export", params={"user_identity": "alice@example.test"})
    assert exported.status_code == 200, exported.text
    exported_embeds = [row for row in csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig"))) if row["actor_identity"] == identity]
    assert Counter((row["protocol"], row["status"]) for row in exported_embeds) == Counter(
        (row["protocol"], row["status"]) for row in embedded
    )
    assert {row["display_identity"] for row in exported_embeds} == {"alice@example.test"}
    a.user.role = "viewer"
    response = await a.client.get(a.base + "/queries", params={"user_identity": "alice@example.test"})
    assert response.status_code == 200, response.text
    assert all(row["actor_identity"].lower() == "alice@example.test" for row in response.json()["items"])
