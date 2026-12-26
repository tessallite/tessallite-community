"""Row-policy grants and typed members through the real query-router and PostgreSQL."""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from jose import jwt
from sqlalchemy import select, text

from shared.auth.jwt import decode_access_token
from shared.auth.middleware import CurrentUser, _build_user_from_payload
from shared.auth.service_principal import create_service_access_token
from shared.config.settings import get_settings
from shared.db.models import (
    AuditEvent, DataSource, LocalUser, Measure, Model, ModelColumn, ModelVersion, NamedSet, Persona, RowSecurityRule, UserAccessBinding,
)
from shared.model_snapshot.serialiser import snapshot_model
from shared.security.persona_resolver import resolve_effective_persona
from shared.security.predicate_compiler import Principal, RowSecurityCompileError

from test_bug_9837_subtotal_rls_owner_db import MODEL_SLUG, _isolated_schema, _seed, _serve

pytestmark = [
    pytest.mark.integration, pytest.mark.asyncio,
    pytest.mark.real_snapshot_resolver, pytest.mark.real_population_resolvers,
]

_QUERY = (
    f'SELECT "channel_name", SUM("transaction_count") AS "transaction_count" '
    f'FROM "{MODEL_SLUG}" GROUP BY "channel_name"'
)
_MEMBER = Principal("reader@example.test", roles=frozenset({"member"}))


@pytest.fixture
async def query_routes(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from shared.auth import middleware
    from shared.db import session
    from src.api import drill_routes, plugin, routes
    from src.semantic.snapshot_resolver import reset_request_pins

    tenant = "disclosure-test"
    viewer = "viewer@example.test"
    modeller = "modeller@example.test"
    administrator = "administrator@example.test"
    settings = get_settings()
    account_ids = {email: uuid.uuid4() for email in (viewer, modeller, administrator)}

    def token(subject, **claims):
        return jwt.encode({
            "sub": subject,
            "account_id": str(account_ids[subject]),
            "tenant_id": tenant,
            "role": "member",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
            **claims,
        }, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)

    async with _isolated_schema(tenant_id=tenant) as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            for email, role in [(viewer, "model_viewer"), (modeller, "modeler")]:
                db.add(LocalUser(id=account_ids[email], username=email, email=email, role="member", hashed_password="unused"))
                db.add(UserAccessBinding(user_identity=email, role=role, project_id=ids.project))
            db.add(LocalUser(id=account_ids[administrator], username=administrator, email=administrator,
                             role="tenant_admin", hashed_password="unused"))
            source = await db.get(DataSource, ids.source)
            source.config = {"schema": schema}
            await db.commit()

        async def tenant_db(tenant_id):
            assert tenant_id == tenant
            async with factory() as db:
                db.info["tenant_id"] = tenant_id
                reset_request_pins()
                yield db

        monkeypatch.setattr(session, "get_tenant_db", tenant_db)
        monkeypatch.setattr(middleware, "get_tenant_db", tenant_db)
        monkeypatch.setattr(plugin, "get_tenant_db", tenant_db)
        monkeypatch.setattr(drill_routes, "get_tenant_db", tenant_db)
        app = FastAPI()
        app.include_router(routes.router)
        app.include_router(plugin.router)
        app.include_router(drill_routes.router)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, factory, schema, ids, tenant, token, viewer, modeller, administrator


async def test_query_routes_disclose_physical_sql_to_modellers_and_builders(query_routes):
    from shared.middleware.internal_bypass import internal_request_headers

    client, factory, schema, ids, tenant, token, viewer, modeller, administrator = query_routes
    query = {"model_id": str(ids.model), "raw_query": _QUERY, "protocol": "jdbc"}
    plugin_query = {
        "model_id": str(ids.model), "project_id": str(ids.project),
        "dimensions": ["channel_name"], "measures": ["transaction_count"],
    }
    callers = {
        "viewer": token(viewer),
        "modeller": token(modeller),
        "embed": token(modeller, aud="embed", capabilities=["query"]),
    }
    builder = create_service_access_token(
        principal="named-query-refresh", tenant_id=tenant, role="tenant_admin",
    )
    for path, body, sql_field in [
        ("/execute", query, "routed_sql"),
        ("/explain", query, "rewritten_query"),
        ("/api/v1/plugin/execute", plugin_query, "rewritten_query"),
    ]:
        for caller, bearer in callers.items():
            response = await client.post(
                path, json=body, headers={"Authorization": f"Bearer {bearer}"},
            )
            assert response.status_code == 200, (caller, path, response.text)
            payload = response.json()
            if path == "/api/v1/plugin/execute" and caller == "viewer":
                assert payload["security_rules_applied"] == [str(ids.rls_rule)]
                assert payload["complete"] and not payload["has_more"]
                assert payload["result_meta"]["completeness"] == "complete"
                assert payload["query"]["persona_id"] is None
            diagnostic = payload.get("route", payload)
            assert diagnostic["route_type"] == "source"
            assert diagnostic["reason"]
            if caller == "modeller":
                assert "fact_payment" in diagnostic[sql_field]
                assert "'DIGITAL'" in diagnostic[sql_field]
            else:
                assert diagnostic[sql_field] is None
                for physical in (schema, "fact_payment", "channel_tier", "DIGITAL"):
                    assert physical not in response.text
            if path != "/explain" and caller != "embed":
                rows = payload.get("data", payload.get("rows"))
                assert {row["channel_name"]: Decimal(str(row["transaction_count"])) for row in rows} == {
                    "API": 63, "Web": 66, "Mobile": 69,
                }
            if path == "/execute":
                if caller == "modeller":
                    assert payload["executed_source_id"] == str(ids.source)
                    assert {"model_id": str(ids.model), "column_id": str(ids.c_fact_count)} in (
                        payload["bound_source_columns"]
                    )
                else:
                    assert payload["executed_source_id"] is None
                    assert payload["bound_source_columns"] is None

    async with factory() as db:
        rule = await db.get(RowSecurityRule, ids.rls_rule)
        rule.is_enabled = False
        await db.commit()
    for caller, bearer in callers.items():
        response = await client.post(
            f"/measures/{ids.measure}/drill-through",
            json={"detail_rows": True, "force_route": "source"},
            headers={"Authorization": f"Bearer {bearer}"},
        )
        assert response.status_code == 200, (caller, response.text)
        payload = response.json()
        assert payload["drill_mode"] == "leaf"
        assert payload["fact_table"] == (f"{schema}.fact_payment" if caller == "modeller" else None)
        assert payload["rows_returned"] == 15
    async with factory() as db:
        rule = await db.get(RowSecurityRule, ids.rls_rule)
        rule.is_enabled = True
        await db.commit()

    for client_kind in ("agent", "kpi", "maintenance"):
        body = {**query, "client_kind": client_kind, "force_route": "source"}
        headers = {"Authorization": f"Bearer {callers['viewer']}"}
        external = await client.post("/execute", json=body, headers=headers)
        internal = await client.post(
            "/execute", json=body, headers={**headers, **internal_request_headers()},
        )
        assert external.status_code == internal.status_code == 200, (external.text, internal.text)
        public, service = external.json(), internal.json()
        assert public["rows"] == service["rows"] and public["rows"]
        assert public["bound_source_columns"] is public["executed_source_id"] is None
        assert service["routed_sql"] is None
        assert {"model_id": str(ids.model), "column_id": str(ids.c_fact_count)} in (
            service["bound_source_columns"]
        )
        assert service["executed_source_id"] == (str(ids.source) if client_kind == "kpi" else None)
        assert "row_security_simulation" not in public
        assert "row_security_simulation" not in service

    probe = {**query, "client_kind": "maintenance", "force_route": "source"}
    simulated = {
        "Authorization": f"Bearer {token(administrator, role='tenant_admin')}",
        "X-Tessallite-Simulate-Principal": viewer,
        "X-Tessallite-Simulate-Roles": "member",
        "X-Tessallite-Simulate-Claims": "scope=restricted-test-value",
    }
    regular = await client.post(
        "/execute", json={**query, "force_route": "source"}, headers=simulated,
    )
    evidence = await client.post(
        "/execute", json=probe, headers={**simulated, **internal_request_headers()},
    )
    assert regular.status_code == evidence.status_code == 200, evidence.text
    assert "row_security_simulation" not in regular.json()
    bound_policy = evidence.json()["row_security_simulation"]
    assert evidence.json()["rows"] == regular.json()["rows"]
    assert "'DIGITAL'" in bound_policy["compiled_predicate"]
    assert [r["rule_id"] for r in bound_policy["applied_rules"]] == [str(ids.rls_rule)]

    async with factory() as db:
        actor_id = await db.scalar(select(LocalUser.id).where(LocalUser.email == administrator))
        events = (await db.scalars(select(AuditEvent).where(
            AuditEvent.action == "security.impersonation",
        ))).all()
        assert len(events) == 2
        for event in events:
            assert event.actor_id == actor_id
            assert event.target_id == ids.model
            assert event.detail["subject"] == viewer
            assert event.detail["operation"] == "execute"
            assert event.detail["claim_names"] == ["scope"]
            assert "restricted-test-value" not in str(event.detail)

    async with factory.begin() as db:
        version = await db.get(ModelVersion, ids.version)
        channel_id = next(row["id"] for row in version.snapshot_json["dimensions"]
                          if row["name"] == "channel_name")
        api = Persona(model_id=ids.model, name="API", slug="api", default_filters={channel_id: "API"})
        web = Persona(model_id=ids.model, name="Web", slug="web", default_filters={channel_id: "Web"})
        db.add_all([api, web])
    for persona, expected in ((api, "API"), (web, "Web"), (api, "API")):
        response = await client.post(
            "/execute", json={**query, "persona_id": str(persona.id)},
            headers={"Authorization": f"Bearer {token(administrator, role='tenant_admin')}"},
        )
        assert response.status_code == 200, response.text
        assert [row["channel_name"] for row in response.json()["rows"]] == [expected]

    built = await client.post(
        "/execute", json={**query, "force_route": "source"},
        headers={"Authorization": f"Bearer {builder}"},
    )
    assert built.status_code == 200, built.text
    assert built.json()["executed_source_id"] == str(ids.source)
    assert {"model_id": str(ids.model), "column_id": str(ids.c_fact_count)} in (
        built.json()["bound_source_columns"]
    )

    kpi_service = create_service_access_token(
        principal="kpi-snapshot-sweep", tenant_id=tenant, role="kpi_evaluator",
    )
    kpi = await client.post(
        "/execute", json={**query, "client_kind": "kpi", "force_route": "source"},
        headers={"Authorization": f"Bearer {kpi_service}", **internal_request_headers()},
    )
    assert kpi.status_code == 200, kpi.text
    assert kpi.json()["executed_source_id"] == str(ids.source)
    assert kpi.json()["routed_sql"] is None

    compiled = await client.post(
        "/explain", json={**query, "force_route": "source", "canonical_sql": True},
        headers={"Authorization": f"Bearer {builder}"},
    )
    assert compiled.status_code == 200, compiled.text
    assert "fact_payment" in compiled.json()["rewritten_query"]

    # The same viewer now has an assigned surface. The Excel request
    # supplies neither a persona nor a filter, so the returned rows
    # must reflect both the assignment and the deployed row policy.
    persona_id = uuid.uuid4()
    async with factory() as db:
        version = await db.get(ModelVersion, ids.version)
        channel_id = next(row["id"] for row in version.snapshot_json["dimensions"]
                          if row["name"] == "channel_name")
        db.add(Persona(
            id=persona_id, model_id=ids.model, name="Web reader", slug="web-reader",
            audience_roles=["member"], default_filters={channel_id: "Web"},
        ))
        await db.commit()
    scoped = await client.post(
        "/api/v1/plugin/execute", json=plugin_query,
        headers={"Authorization": f"Bearer {callers['viewer']}"},
    )
    assert scoped.status_code == 200, scoped.text
    answer = scoped.json()
    assert answer["query"]["persona_id"] == str(persona_id)
    assert answer["route"]["route_type"] == "source"
    assert answer["security_rules_applied"] == [str(ids.rls_rule)]
    assert answer["complete"] and not answer["has_more"]
    assert answer["result_meta"]["completeness"] == "complete"
    assert answer["data"] == [{"channel_name": "Web", "transaction_count": 66}]


async def test_plugin_preserves_numeric_precision_and_rejects_stale_list_membership(query_routes):
    client, factory, schema, ids, _, token, viewer, *_ = query_routes
    headers = {"Authorization": f"Bearer {token(viewer)}"}
    query = {
        "project_id": str(ids.project), "model_id": str(ids.model),
        "dimensions": ["channel_name"], "measures": ["transaction_count"],
    }
    endpoint = "/api/v1/plugin/execute"
    async with factory() as db:
        await db.execute(text(f'ALTER TABLE "{schema}".fact_payment ALTER COLUMN transaction_count TYPE numeric'))
        await db.execute(text(f'DELETE FROM "{schema}".fact_payment'))
        await db.execute(text(f"""
            INSERT INTO "{schema}".fact_payment VALUES
            ('CRD', 'API', 9007199254740993.125), ('CRD', 'WEB', 9007199254740994),
            ('CRD', 'MOBILE', 42.125), ('CUR', 'API', 100), ('CUR', 'WEB', 900)
        """))
        await db.execute(text(f"""
            UPDATE "{schema}".dim_channel SET channel_name =
              CASE channel_code WHEN 'API' THEN 'EU' WHEN 'WEB' THEN 'US' ELSE channel_name END
        """))
        (await db.get(ModelColumn, ids.c_fact_count)).data_type = "numeric"
        (await db.get(Measure, ids.measure)).data_type = "numeric"
        selected = NamedSet(model_id=ids.model, name="SelectedRegions", expression="", list_type="sql_fixed")
        db.add(selected)
        await db.commit()

    async def publish_and_preview(direction):
        async with factory() as db:
            model = await db.get(Model, ids.model)
            entry = await db.get(NamedSet, selected.id)
            probe = (
                f"SELECT channel_name FROM {MODEL_SLUG} WHERE account_type_name = 'Current' "
                f"GROUP BY channel_name ORDER BY SUM(transaction_count) {direction} LIMIT 1"
            )
            entry.builder_definition = {
                "type": "sql_query", "entity": "channel_name", "query": probe,
                "refresh_context": {"probe_sql": probe},
            }
            await db.flush()
            version = uuid.uuid4()
            snapshot = await snapshot_model(ids.model, db)
            db.add(ModelVersion(id=version, model_id=ids.model, version_number=model.deploy_epoch + 1,
                                snapshot_json=snapshot, summary="List deployment", created_by=viewer))
            await db.flush()
            model.deployed_version_id = version
            model.deploy_epoch += 1
            await db.commit()
        preview = await client.post("/execute", headers=headers, json={
            "model_id": str(ids.model), "protocol": "jdbc", "expected_deployed_version_id": str(version),
            "raw_query": snapshot["named_sets"][0]["builder_definition"]["query"],
        })
        assert preview.status_code == 200, preview.text
        return {
            **query, "expected_deployed_version_id": str(version),
            "filters": [
                {"dimension": "account_type_name", "operator": "eq", "values": ["Current"]},
                {"dimension": "channel_name", "operator": "in",
                 "values": [row["channel_name"] for row in preview.json()["rows"]]},
            ],
        }

    first = await publish_and_preview("ASC")
    current = await publish_and_preview("DESC")
    assert first["filters"][1]["values"] == ["EU"]
    assert current["filters"][1]["values"] == ["US"]
    stale = await client.post(endpoint, headers=headers, json=first)
    assert stale.status_code == 409, stale.text
    for request, region, amount in [(current, "US", 900), ({**current, "filters": first["filters"]}, "EU", 100)]:
        response = await client.post(endpoint, headers=headers, json=request)
        assert response.status_code == 200, response.text
        assert response.json()["data"] == [{"channel_name": region, "transaction_count": amount}]

    response = await client.post(endpoint, headers=headers, json={
        **query, "filters": [{"dimension": "account_type_name", "operator": "eq", "values": ["Credit"]}],
    })
    assert response.status_code == 200, response.text
    payload = response.json()
    assert {row["channel_name"]: row["transaction_count"] for row in payload["data"]} == {
        "EU": 9007199254740994, "US": 9007199254740994, "Mobile": 42.125,
    }
    assert payload["unsafe_whole_numbers"] == {
        str(next(i for i, row in enumerate(payload["data"]) if row["channel_name"] == "US")): ["transaction_count"],
    }


async def test_unmatched_reader_stays_denied_after_a_universal_restriction():
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            db.add(RowSecurityRule(
                model_id=ids.model, name="Universal channel restriction",
                dimension_path="channel_tier", rule_type="role_predicate",
                predicate_expression="not(dimension_equals('channel_tier', 'PHYSICAL'))",
                applies_to_roles=["*"], is_enabled=True,
            ))
            await db.commit()
        _, granted = await _serve(factory, ids, _QUERY, _MEMBER)
        _, denied = await _serve(
            factory, ids, _QUERY, Principal("outsider@example.test", roles=frozenset({"marketing"})),
        )
        assert {row["channel_name"] for row in granted} == {"API", "Web", "Mobile"}
        assert denied == []


async def test_stored_named_query_falls_back_for_policies_on_two_joined_dimensions(monkeypatch):
    """Bug-16995. Stored and live execution enforce the scoped policy."""
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import DataTarget, Dimension, FactGroup, FactGroupTableBinding, Model, NamedQuery
    from shared.named_query import refresh
    from src.api import routes
    from src.api.named_query_execution import _explain_named_query_definition
    from src.semantic.snapshot_resolver import reset_request_pins

    tenant = "bug9837-tenant"
    query_id = uuid.uuid4()
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            model = await db.get(Model, ids.model)
            target = DataTarget(
                model_id=ids.model, project_connection_id=ids.connection,
                target_type="postgresql", display_name="Named Query target", config={"schema": schema},
            )
            group = FactGroup(model_id=ids.model, name="Payments", slug="payments")
            group.table_bindings = [
                FactGroupTableBinding(model_table_id=table_id)
                for table_id in (ids.fact, ids.dim_account, ids.dim_channel)
            ]
            db.add_all([
                target, group,
                # Start the saved star projection at the fact-bearing field so
                # both security joins are to-one from the selected source grain.
                Dimension(
                    model_id=ids.model, name="payment_account_code", source_column_id=ids.c_fact_account,
                    created_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
                ),
                NamedQuery(
                    id=query_id, model_id=ids.model, name="payments", shape="projection", row_cap=20,
                    definition_sql=f'SELECT * FROM "{MODEL_SLUG}"',
                ),
            ])
            await db.flush()
            model.target_id = target.id
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)

        async def compile_refresh(model_id, definition_sql, _bearer_token):
            reset_request_pins()
            async with factory(info={"tenant_id": tenant}) as db:
                plan = await _explain_named_query_definition(str(model_id), db, None, definition_sql)
                assert plan is not None and plan.rewritten_query
                return plan.rewritten_query

        monkeypatch.setattr(refresh, "_validate_definition_via_router", AsyncMock(return_value=None))
        monkeypatch.setattr(refresh, "_get_rewritten_sql", compile_refresh)
        async with factory(info={"tenant_id": tenant}) as db:
            run = await refresh.refresh_named_query_artifact(query_id, db)
            assert run.status == "completed", run.error_message

        async def read_payments():
            reset_request_pins()
            async with factory(info={"tenant_id": tenant}) as db:
                return await routes._handle_execute(
                    routes.ExecuteRequest(model_id=str(ids.model), raw_query="SELECT * FROM @payments"),
                    db, user_identity="reader@example.test", principal=_MEMBER, tenant_id=tenant,
                )

        one_rule = await read_payments()
        assert "served materialised" in one_rule.reason
        assert len(one_rule.rows) == 9

        async with factory.begin() as db:
            await acquire_model_definition_lock(db, ids.model)
            db.add(RowSecurityRule(
                model_id=ids.model, name="Credit accounts", dimension_path="account_type_name",
                rule_type="role_predicate", predicate_expression="in('account_type_name', 'Credit')",
                applies_to_roles=["member"], is_enabled=True,
            ))

        two_rules = await read_payments()
        assert "served live" in two_rules.reason
        columns = ("payment_account_code", "account_type_name", "channel_name", "channel_tier", "transaction_count")
        assert {tuple(row[column] for column in columns) for row in two_rules.rows} == {
            ("CRD", "Credit", "API", "DIGITAL", 11),
            ("CRD", "Credit", "Web", "DIGITAL", 12),
            ("CRD", "Credit", "Mobile", "DIGITAL", 13),
        }
        assert len(two_rules.rows) == 3


async def test_equal_group_and_claim_labels_grant_independent_rows():
    """Bug-15599. Attribute source and claim name keep independent grants separate."""
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            group_rule = await db.get(RowSecurityRule, ids.rls_rule)
            group_rule.attribute_source = "idp_group"
            group_rule.applies_to_roles = ["Finance"]
            db.add(RowSecurityRule(
                model_id=ids.model, name="Finance group co-restriction",
                dimension_path="channel_name", rule_type="role_predicate",
                predicate_expression="not(dimension_equals('channel_name', 'Mobile'))",
                applies_to_roles=["Finance"], attribute_source="idp_group", is_enabled=True,
            ))
            for claim, channel in (("department", "Branch"), ("team", "ATM")):
                db.add(RowSecurityRule(
                    model_id=ids.model, name=f"Finance {claim}",
                    dimension_path="channel_name", rule_type="role_predicate",
                    predicate_expression=f"dimension_equals('channel_name', '{channel}')",
                    applies_to_roles=["Finance"], attribute_source="saml_claim",
                    attribute_claim_name=claim, is_enabled=True,
                ))
            await db.commit()

        for groups, claims, expected in (
            ({"Finance"}, {"department": "Finance", "team": ["Finance"]}, {"API", "Web", "Branch", "ATM"}),
            ({"Finance"}, {}, {"API", "Web"}),
            (set(), {"department": "Finance", "team": ["Finance"]}, {"Branch", "ATM"}),
            (set(), {"department": "Finance"}, {"Branch"}),
            (set(), {}, set()),
        ):
            principal = Principal(_MEMBER.user_identity, groups=frozenset(groups), claims=claims)
            _, rows = await _serve(factory, ids, _QUERY, principal)
            assert {row["channel_name"] for row in rows} == expected


async def test_row_coverage_distinguishes_authenticated_grants_from_subject_labels():
    admin = CurrentUser("admin", "tenant", "admin@example.test", role="tenant_admin")
    member = CurrentUser("member", "tenant", "member@example.test", role="member", roles=["tenant_admin"])
    legacy_member = CurrentUser("legacy", "tenant", "legacy@example.test", role="modeler")
    settings = get_settings()

    def embed(role=None):
        payload = {"sub": "portal@example.test", "tenant_id": "tenant", "aud": "embed"}
        if role is not None:
            payload["role"] = role
        token = jwt.encode(payload, settings.JWT_SECRET_KEY, settings.JWT_ALGORITHM)
        return _build_user_from_payload(decode_access_token(token))

    dashboards = [embed(role) for role in ("tenant_admin", "modeler", "system_admin")]
    bare_embed = embed()
    all_channels = {"API", "Web", "Mobile", "ATM", "Branch"}
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            business = Persona(
                model_id=ids.model, name="Business", slug="business",
                audience_roles=["tenant_admin", "modeler", "system_admin"], default_filters={},
            )
            db.add(business)
            await db.flush()
            for caller, expected in [
                (admin, None), (member, business), (legacy_member, business),
                *((dashboard, business) for dashboard in dashboards),
            ]:
                assert await resolve_effective_persona(
                    db, current_user=caller, model_id=ids.model, requested_persona_id=None,
                ) is expected

        for caller, expected in [
            (admin, all_channels),
            *((dashboard, all_channels) for dashboard in dashboards),
            (bare_embed, set()),
            (member, set()),
            (legacy_member, set()),
        ]:
            _, rows = await _serve(factory, ids, _QUERY, Principal.from_current_user(caller))
            assert {row["channel_name"] for row in rows} == expected

        async with factory() as db:
            rule = await db.get(RowSecurityRule, ids.rls_rule)
            rule.applies_to_roles = ["tenant_admin", "modeler", "system_admin"]
            await db.commit()
        for caller in (admin, *dashboards, member, legacy_member):
            _, rows = await _serve(factory, ids, _QUERY, Principal.from_current_user(caller))
            assert {row["channel_name"] for row in rows} == {"API", "Web", "Mobile"}

        async with factory() as db:
            rule = await db.get(RowSecurityRule, ids.rls_rule)
            rule.applies_to_roles = ["member"]
            db.add(RowSecurityRule(
                model_id=ids.model, name="Universal channel restriction",
                dimension_path="channel_tier", rule_type="role_predicate",
                predicate_expression="not(dimension_equals('channel_tier', 'PHYSICAL'))",
                applies_to_roles=["*"], is_enabled=True,
            ))
            await db.commit()
        for dashboard in dashboards:
            _, rows = await _serve(factory, ids, _QUERY, Principal.from_current_user(dashboard))
            assert {row["channel_name"] for row in rows} == {"API", "Web", "Mobile"}
        _, rows = await _serve(factory, ids, _QUERY, Principal.from_current_user(bare_embed))
        assert rows == []


@pytest.mark.parametrize("data_type,member,other,invalid", [
    ("smallint", "-32768", "32767", "-32769"),
    ("date", "2024-02-29", "2024-03-01", "2024-02-30"),
    ("timestamp(3)", "2024-02-29 12:30:00.123", "2024-02-29 12:30:00.124", "2024-02-29 12:30:00.1234"),
    ("boolean", "true", "false", "perhaps"),
    ("uuid", "f913ff55-5871-43e0-b02a-bc69248f2331", "f913ff55-5871-43e0-b02a-bc69248f2332", "not-an-id"),
])
async def test_typed_policy_selects_only_its_member_and_refuses_invalid_values(data_type, member, other, invalid):
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            await db.execute(text(
                f'UPDATE "{schema}".dim_channel SET channel_tier = '
                "CASE WHEN channel_tier = 'DIGITAL' THEN :member ELSE :other END"
            ), {"member": member, "other": other})
            await db.execute(text(
                f'ALTER TABLE "{schema}".dim_channel ALTER COLUMN channel_tier '
                f'TYPE {data_type} USING CAST(channel_tier AS {data_type})'
            ))
            column = await db.get(ModelColumn, ids.c_chan_tier)
            column.data_type = data_type
            rule = await db.get(RowSecurityRule, ids.rls_rule)
            rule.predicate_expression = f"dimension_in('channel_tier', '{member}')"
            await db.flush()
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)
            await db.commit()
        _, rows = await _serve(factory, ids, _QUERY, _MEMBER)
        assert {row["channel_name"] for row in rows} == {"API", "Web", "Mobile"}
        assert sorted(int(row["transaction_count"]) for row in rows) == [63, 66, 69]
        async with factory() as db:
            rule = await db.get(RowSecurityRule, ids.rls_rule)
            rule.predicate_expression = f"dimension_in('channel_tier', '{member}', '{invalid}')"
            await db.commit()
        with pytest.raises(RowSecurityCompileError):
            await _serve(factory, ids, _QUERY, _MEMBER)


async def test_typed_policy_membership_agrees_on_source_and_stored_columns():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from shared.aggregate_type_mapping import map_column_type
    from shared.db.models import ProjectConnection
    from shared.security.predicate_compiler import compile_row_security
    from shared.source_executor import execute_source_sql
    from src.routing.cross_connection_parity import _integer_security_types_preserved
    from src.routing.router import _inject_security_where

    stored_columns = (
        ("order_id", "BIGINT", "1"),
        ("small_id", "INTEGER", "1"),
        ("amount", "NUMERIC(18,2)", "1.25"),
        ("score", "REAL", "0.1"),
    )
    stored_types = {
        column: map_column_type(source_type, "postgresql", "postgresql")
        for column, source_type, _ in stored_columns
    }
    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        table = f"{schema}.security_numeric"
        stored_table = f"{schema}.security_numeric_stored"
        async with factory() as db:
            connection = await db.get(ProjectConnection, ids.connection)
            await db.execute(text(f"""
                CREATE TABLE {table} (
                    id INTEGER PRIMARY KEY, order_id BIGINT, small_id INTEGER, amount NUMERIC(18,2),
                    exact_value NUMERIC, score REAL, price MONEY, region TEXT
                )
            """))
            await db.execute(text(f"""
                INSERT INTO {table} VALUES
                    (1, 1, 1, 1.25, 1.234, 0.1, 5000, 'O''Brien'),
                    (2, 2, 2, 1.23, 1.25, 0.2, 7500, 'West')
            """))
            stored_definitions = ", ".join(f"{column} {kind}" for column, kind in stored_types.items())
            stored_names = ", ".join(stored_types)
            await db.execute(text(f"CREATE TABLE {stored_table} (id INTEGER PRIMARY KEY, {stored_definitions})"))
            await db.execute(text(f"INSERT INTO {stored_table} SELECT id, {stored_names} FROM {table}"))
            await db.commit()

        async def scoped_rows(relation, column, data_type, expression, connector="postgresql"):
            rule = RowSecurityRule(
                id=uuid.uuid4(), name=column, rule_type="role_predicate",
                predicate_expression=expression, dimension_path=column, applies_to_roles=["*"],
            )
            rule_db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
                scalars=lambda: SimpleNamespace(all=lambda: [rule]),
            )))
            scope = {
                "group_id": "facts", "groups": {"facts": {relation}}, "dimensions": {
                    column: {"families": {relation}, "column_name": column,
                             "owners": ((column, relation),), "data_type": data_type},
                },
            }
            compiled = await compile_row_security(
                ids.model, _MEMBER, rule_db, connector=connector, model_scope=scope,
            )
            sql = _inject_security_where(f"SELECT id FROM {relation} ORDER BY id", compiled, "postgres")
            rows, _ = await execute_source_sql(connection, sql, tenant_slug="bug9837-tenant")
            return [row["id"] for row in rows]

        assert not _integer_security_types_preserved("BIGINT", "INTEGER", "postgresql", "postgresql")
        for column, data_type, authored in (
            *stored_columns, ("exact_value", "NUMERIC", "1.234"), ("price", "money", "5000"),
            ("region", "TEXT", "O''Brien"),
        ):
            for negated, expected in ((False, [1]), (True, [2])):
                expression = f"dimension_equals('{column}', '{authored}')"
                if negated:
                    expression = f"not({expression})"
                assert await scoped_rows(table, column, data_type, expression) == expected
                if column in stored_types:
                    stored_type = stored_types[column]
                    assert _integer_security_types_preserved(
                        data_type, stored_type, "postgresql", "postgresql",
                    ) == (column in {"order_id", "small_id"})
                    assert await scoped_rows(stored_table, column, stored_type, expression) == expected
                if column in {"amount", "region"}:
                    bigquery_type = "NUMERIC" if column == "amount" else "STRING"
                    assert await scoped_rows(table, column, bigquery_type, expression, "bigquery") == expected


async def test_unscoped_consumers_resolve_conflicting_column_names_by_dimension():
    import uuid
    from types import SimpleNamespace
    from shared.db.models import Dimension, Model
    from shared.security.predicate_compiler import compile_row_security
    from shared.source_executor import execute_source_sql
    from src.api.field_surface_key import field_surface_key
    from src.routing.router import _inject_security_where

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        fact_dimension_id = uuid.uuid4()
        async with factory() as db:
            await db.execute(text(f'ALTER TABLE "{schema}".fact_payment ADD channel_tier integer DEFAULT 1'))
            column_id = uuid.uuid4()
            db.add(ModelColumn(id=column_id, model_table_id=ids.fact,
                               column_name="channel_tier", data_type="integer"))
            await db.flush()
            db.add(Dimension(id=fact_dimension_id, model_id=ids.model, name="fact_channel_tier",
                             source_column_id=column_id))
            db.add(RowSecurityRule(
                model_id=ids.model, name="Fact tier grant", dimension_path="fact_channel_tier",
                rule_type="role_predicate", applies_to_roles=["member"], is_enabled=True,
                predicate_expression="dimension_equals('fact_channel_tier', '1')",
            ))
            await db.flush()
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)
            await db.commit()
            # Simulation uses this same unscoped compiler with the model connector.
            compiled = await compile_row_security(ids.model, _MEMBER, db, connector="postgresql")
            from shared.db.models import ProjectConnection
            connection = await db.get(ProjectConnection, ids.connection)
            governed = _inject_security_where(
                f'SELECT DISTINCT channel_name FROM "{schema}".fact_payment '
                f'JOIN "{schema}".dim_channel USING (channel_code)', compiled, dialect="postgres")
            rows, _ = await execute_source_sql(connection, governed, tenant_slug="bug9837-tenant")
            assert {row["channel_name"] for row in rows} == {"API", "Web", "Mobile"}
            model = await db.get(Model, ids.model)
            key, shape = await field_surface_key(
                db, current_user=SimpleNamespace(tenant_id=uuid.uuid4()), model=model,
                persona=None, principal=_MEMBER, include_hidden=False,
                fact_group_id=None, model_fact_groups=None,
            )
            assert key[1] == str(ids.model) and shape is not None
        _, served = await _serve(factory, ids, _QUERY, _MEMBER)
        assert {row["channel_name"] for row in served} == {"API", "Web", "Mobile"}
        async with factory() as db:
            dimension = await db.get(Dimension, fact_dimension_id)
            dimension.source_column_id = None
            await db.flush()
            with pytest.raises(RowSecurityCompileError, match="dimension has no source column"):
                await compile_row_security(ids.model, _MEMBER, db, connector="postgresql")


_JOINED = '"{s}".fact_payment f JOIN "{s}".dim_channel c ON f.channel_code = c.channel_code'


@pytest.mark.parametrize("sql,expected", [
    # A derived table renames the security column; only the granted tier survives.
    (f'SELECT t, SUM(n) AS total FROM (SELECT c.channel_tier AS t, f.transaction_count AS n '
     f'FROM {_JOINED}) q GROUP BY t', [{"t": "DIGITAL", "total": 198}]),
    # Filtering on the renamed column outside the derived table cannot reach other rows.
    ('SELECT t FROM (SELECT channel_tier AS t FROM "{s}".dim_channel) q '
     "WHERE t = 'PHYSICAL'", []),
    # HAVING on the security column cannot reach other rows.
    (f'SELECT c.channel_tier, SUM(f.transaction_count) AS total FROM {_JOINED} '
     "GROUP BY c.channel_tier HAVING c.channel_tier = 'PHYSICAL'", []),
    # The security column is used only in the join.
    (f"SELECT SUM(f.transaction_count) AS total FROM {_JOINED}", [{"total": 198}]),
    # Each read of a CTE sees only the granted rows.
    ('WITH ch AS (SELECT channel_code FROM "{s}".dim_channel) '
     "SELECT COUNT(*) AS total FROM ch a CROSS JOIN ch b", [{"total": 9}]),
    # A scalar subquery and every set-operation branch are constrained.
    ('SELECT (SELECT COUNT(*) FROM "{s}".dim_channel) AS total', [{"total": 3}]),
    ('SELECT COUNT(*) AS total FROM (SELECT channel_code FROM "{s}".dim_channel '
     'UNION ALL SELECT channel_code FROM "{s}".dim_channel) u', [{"total": 6}]),
    # An outer SELECT that does not scan the owning table cannot be constrained and is refused.
    ('SELECT SUM(f.transaction_count) AS total FROM "{s}".fact_payment f WHERE f.channel_code IN '
     '(SELECT channel_code FROM "{s}".dim_channel)', None),
])
async def test_policy_constrains_subquery_cte_and_having_shapes(sql, expected):
    """Bug-14048, Bug-14049. The compiled policy is injected into every SELECT that
    scans its owning table, and a shape it cannot constrain is refused."""
    from fastapi import HTTPException
    from shared.db.models import ProjectConnection
    from shared.security.predicate_compiler import compile_row_security
    from shared.source_executor import execute_source_sql
    from src.routing.router import _inject_security_where

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            compiled = await compile_row_security(ids.model, _MEMBER, db, connector="postgresql")
            connection = await db.get(ProjectConnection, ids.connection)
        physical = sql.replace("{s}", schema)
        if expected is None:
            with pytest.raises(HTTPException) as refused:
                _inject_security_where(physical, compiled, dialect="postgres")
            assert refused.value.detail["reason_code"] == "security_column_owner_not_scanned"
            return
        governed = _inject_security_where(physical, compiled, dialect="postgres")
        rows, _ = await execute_source_sql(connection, governed, tenant_slug="bug9837-tenant")
        assert [{key: int(value) if key == "total" else value for key, value in row.items()}
                for row in rows] == expected


async def test_field_surface_policy_key_tracks_mixed_source_rule_and_mapping_edits():
    import uuid
    from types import SimpleNamespace
    from shared.db.models import DataSource, Dimension, Model, ModelTable, ProjectConnection
    from src.api.field_surface_key import field_surface_key

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            source_id, connection_id, table_id, column_id = [uuid.uuid4() for _ in range(4)]
            primary_connection = await db.get(ProjectConnection, ids.connection)
            db.add(ProjectConnection(id=connection_id, project_id=ids.project,
                                     display_name="Secondary", connection_type="sqlserver", config={},
                                     encrypted_credentials=primary_connection.encrypted_credentials))
            await db.flush()
            db.add(DataSource(id=source_id, model_id=ids.model,
                              project_connection_id=connection_id, source_type="sqlserver",
                              display_name="Secondary", config={}))
            await db.flush()
            table = ModelTable(id=table_id, model_id=ids.model, source_id=source_id,
                               table_type="fact", physical_name="dbo.members", alias="members",
                               display_name="Members")
            db.add(table)
            await db.flush()
            db.add(ModelColumn(id=column_id, model_table_id=table_id, column_name="active", data_type="bit"))
            await db.flush()
            db.add(Dimension(model_id=ids.model, name="active", source_column_id=column_id))
            rule = RowSecurityRule(model_id=ids.model, name="Active members", dimension_path="active",
                                   rule_type="role_predicate", applies_to_roles=["secondary_member"],
                                   predicate_expression="dimension_equals('active', 'true')", is_enabled=True)
            db.add(rule)
            await db.flush()
            version = await db.get(ModelVersion, ids.version)
            version.snapshot_json = await snapshot_model(ids.model, db)
            await db.commit()
            model = await db.get(Model, ids.model)

            async def key(roles):
                result, _ = await field_surface_key(
                    db, current_user=SimpleNamespace(tenant_id="test-tenant"), model=model,
                    persona=None, principal=Principal("reader@example.test", roles=frozenset(roles)),
                    include_hidden=False, fact_group_id=None, model_fact_groups=None,
                )
                return result

            primary = await key(["member"])
            secondary = await key(["secondary_member"])
            both = await key(["member", "secondary_member"])
            assert len({primary, secondary, both}) == 3
            assert await key(["secondary_member"]) == secondary
            rule.predicate_expression = "dimension_equals('active', 'false')"
            await db.commit()
            edited = await key(["secondary_member"])
            assert edited != secondary
            rule.is_enabled = False
            await db.commit()
            disabled = await key(["secondary_member"])
            assert disabled != edited
            rule.is_enabled = True
            mapping = RowSecurityRule(model_id=ids.model, name="Mapped members", dimension_path="active",
                                      rule_type="user_mapping", mapping_table_id=table_id,
                                      mapping_user_column="email", mapping_value_column="active", is_enabled=True)
            db.add(mapping)
            await db.commit()
            mapped = await key(["secondary_member"])
            assert mapped != edited
            table.source_id = ids.source
            await db.commit()
            moved = await key(["secondary_member"])
            assert moved != mapped
            table.physical_name = "public.members"
            await db.commit()
            renamed = await key(["secondary_member"])
            assert renamed != moved
            await db.delete(rule)
            await db.commit()
            assert await key(["secondary_member"]) != renamed


@pytest.mark.parametrize("connector,data_type,member,other", [
    ("sqlserver", "nvarchar(10)", "漢字", "??"),
    ("sqlserver", "nchar(10)", "漢字", "??"),
    ("sqlserver", "nvarchar(max)", "漢" * 4500, "??"),
    ("sqlserver", "datetime2(7)", "2024-02-29T12:30:15.1234567", "2024-02-29T12:30:15.1234568"),
    ("sqlserver", "datetime", "2024-02-29T12:30:15", "2024-02-29T12:30:16"),
    ("sqlserver", "bit", "true", "false"),
    ("snowflake", "timestamp_ntz(9)", "2024-02-29T12:30:15.123456789", "2024-02-29T12:30:15.123456788"),
    ("snowflake", "nvarchar(1)", "😀", "😁"),
    ("snowflake", "nchar(1)", "😀", "😁"),
    ("redshift", "nvarchar(4)", "😀", "😁"),
    ("redshift", "nchar(2)", "OK", "NO"),
])
async def test_native_policy_selects_exact_members_and_their_complement(connector, data_type, member, other):
    import json
    import os
    import uuid
    from pathlib import Path
    from types import SimpleNamespace
    from sqlglot import exp
    from shared.connector_qualify import CONNECTOR_TO_SQLGLOT, quote_identifier
    from shared.security.credential_crypto import encrypt_json
    from shared.security.predicate_compiler import compile_row_security
    from shared.source_executor import execute_source_ddl, execute_source_sql
    from test_row_security_compiler import _fake_db_with_rules, _make_rule_row_predicate

    credentials_variable = f"ROW_SECURITY_{connector.upper()}_CREDENTIALS_FILE"
    credentials_file = os.environ.get(credentials_variable)
    if not credentials_file:
        pytest.skip(f"{credentials_variable} is required for native source row outcomes")
    connection = SimpleNamespace(
        connection_type=connector, encrypted_credentials=encrypt_json(json.loads(Path(credentials_file).read_text())),
        config={}, project_id=uuid.uuid4(),
    )
    table = "policy_members_" + uuid.uuid4().hex
    quoted_table = quote_identifier(connector, table)
    id_column = quote_identifier(connector, "id")
    member_column = quote_identifier(connector, "member")
    dialect = CONNECTOR_TO_SQLGLOT[connector]
    target = exp.DataType.build(data_type, dialect=dialect)
    national = target.this in {exp.DType.NVARCHAR, exp.DType.NCHAR}
    values = []
    for value in (member, other):
        literal = exp.Literal.string(value)
        if connector != "redshift":
            literal = exp.Cast(
                this=exp.National(this=value) if national else literal, to=target.copy(),
            )
        values.append(literal.sql(dialect=dialect))
    await execute_source_ddl(connection,
        f"CREATE TABLE {quoted_table} ({id_column} int, {member_column} {data_type})")
    scope = {"group_id": "members", "groups": {"members": {"members"}}, "dimensions": {
        "member": {"families": {"members"}, "column_name": "member",
                   "owners": (("member", table),), "data_type": data_type},
    }}
    try:
        await execute_source_ddl(connection,
            f"INSERT INTO {quoted_table} VALUES (1, {values[0]}), (2, {values[1]}), (3, NULL)")
        for negate, expected in [(False, [1]), (True, [2])]:
            expression = f"dimension_equals('member', '{member}')"
            rule = _make_rule_row_predicate("Member grant", "member",
                f"not({expression})" if negate else expression, ["member"])
            compiled = await compile_row_security(uuid.uuid4(), _MEMBER, _fake_db_with_rules([rule]),
                                                  connector=connector, model_scope=scope)
            rows, _ = await execute_source_sql(connection,
                f"SELECT {id_column} FROM {quoted_table} WHERE {compiled.sql_expression} ORDER BY {id_column}")
            assert [row["id"] for row in rows] == expected
    finally:
        await execute_source_ddl(connection, f"DROP TABLE {quoted_table}")


@pytest.mark.parametrize("connector,data_type,member", [
    ("sqlserver", "nvarchar(10)", "漢字"), ("sqlserver", "nchar(10)", "漢字"),
    ("sqlserver", "nvarchar(max)", "漢" * 4500),
    ("snowflake", "nvarchar(1)", "😀"), ("snowflake", "nchar(1)", "😀"),
    ("redshift", "nvarchar(4)", "😀"), ("redshift", "nchar(2)", "OK"),
])
async def test_national_text_policy_retains_unicode_and_filters_complements(connector, data_type, member):
    import uuid
    import sqlglot
    from sqlglot import exp
    from shared.connector_qualify import CONNECTOR_TO_SQLGLOT
    from shared.db.models import ProjectConnection
    from shared.security.predicate_compiler import compile_row_security
    from shared.source_executor import execute_source_sql
    from src.routing.router import _inject_security_where
    from test_row_security_compiler import _fake_db_with_rules, _make_rule_row_predicate

    async with _isolated_schema() as (factory, schema):
        ids = await _seed(factory, schema)
        async with factory() as db:
            await db.execute(text(f'CREATE TABLE "{schema}".members (id INTEGER, member TEXT)'))
            await db.execute(text(f'INSERT INTO "{schema}".members VALUES (1, :value), (2, :other), (3, NULL)'),
                             {"value": member, "other": "??"})
            await db.commit()
            connection = await db.get(ProjectConnection, ids.connection)
            scope = {"group_id": "members", "groups": {"members": {"members"}}, "dimensions": {
                "member": {"families": {"members"}, "column_name": "member",
                           "owners": (("member", f"{schema}.members"),), "data_type": data_type},
            }}
            for negate, expected in [(False, [1]), (True, [2])]:
                expression = f"dimension_equals('member', '{member}')"
                rule = _make_rule_row_predicate("Member grant", "member",
                    f"not({expression})" if negate else expression, ["member"])
                compiled = await compile_row_security(uuid.uuid4(), _MEMBER, _fake_db_with_rules([rule]),
                                                      connector=connector, model_scope=scope)
                predicate = sqlglot.parse_one(compiled.sql_expression, read=CONNECTOR_TO_SQLGLOT[connector])
                literal = predicate.find(exp.National) or predicate.find(exp.Literal)
                assert literal is not None and literal.this == member
                governed = _inject_security_where(
                    f'SELECT id FROM "{schema}".members ORDER BY id', compiled, dialect="postgres")
                rows, _ = await execute_source_sql(connection, governed, tenant_slug="bug9837-tenant")
                assert [row["id"] for row in rows] == expected
