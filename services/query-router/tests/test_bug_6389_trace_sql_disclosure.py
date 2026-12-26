"""Physical SQL disclosure and the route response boundary."""
from __future__ import annotations

from uuid import uuid4

import json
import types

import pytest
from fastapi import HTTPException

from src.api._sql_disclosure import may_disclose_physical_sql

_PHYSICAL_SQL = (
    'SELECT "region_code", SUM("amount") FROM "acme_aggregates"."agg_sales_v3" '
    "WHERE (NOT \"region_code\" = 'EMEA') GROUP BY \"region_code\""
)
_PROJECT = "11111111-1111-1111-1111-111111111111"
_MODEL = "22222222-2222-2222-2222-222222222222"


def _user(role: str, roles: list[str] | None = None, tenant_id: str = "t1"):
    """A human CurrentUser as the real token mint produces one: ``role`` is the
    JWT TENANT tier, and ``roles`` is the additive row-security role subject."""
    from shared.auth.middleware import CurrentUser

    return CurrentUser(
        user_id="u@x.com", tenant_id=tenant_id, email="u@x.com",
        role=role, roles=roles if roles is not None else [role],
    )


def _embed(rls_role: str | None):
    from shared.auth.middleware import CurrentEmbedUser

    return CurrentEmbedUser(
        user_id="anon@viewer", tenant_id="t1", email="anon@viewer",
        capabilities=["query"], rls_role=rls_role,
    )


class _Db:
    """Stands in for the tenant session. ``binding_role`` is what the project
    binding lookup would resolve to; None means 'no binding, denied'."""

    def __init__(self, binding_role: str | None):
        self.binding_role = binding_role
        self.calls = 0


async def _fake_binding_role(db, user_identity, *, project_id, model_id, current_user):
    """The shared owner supplies the persisted binding, not an RLS role."""
    db.calls += 1
    assert str(project_id) == _PROJECT
    assert str(model_id) == _MODEL
    return db.binding_role


@pytest.fixture(autouse=True)
def _patch_access(monkeypatch):
    import src.api._sql_disclosure as mod

    monkeypatch.setattr(mod, "effective_binding_role", _fake_binding_role)


async def _may(user, binding_role="viewer"):
    return await may_disclose_physical_sql(
        _Db(binding_role), user, project_id=_PROJECT, model_id=_MODEL,
    )


# ---------------------------------------------------------------------------
# The audience that MUST keep the trace (B1a — the gate previously denied them)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tenant_admin_may_see_physical_sql():
    """``current_user.role`` is the JWT tenant tier. A tenant admin can already
    read this exact content at /diagnostics/query-rewrites, so the trace gate
    must not lock them out — and the demo/dev admin is minted ``tenant_admin``
    (scripts/seed_acme_demo_project.py), so denying it killed the feature in
    the shipped default stack."""
    assert await _may(_user("tenant_admin"), binding_role=None) is True


@pytest.mark.asyncio
async def test_canonical_system_admin_may_see_physical_sql():
    """A canonical system admin is ``role="system_admin"`` AND
    ``tenant_id="__system__"`` (is_canonical_human_system_admin)."""
    assert await _may(
        _user("system_admin", tenant_id="__system__"), binding_role=None,
    ) is True


@pytest.mark.asyncio
async def test_system_admin_role_inside_a_tenant_is_not_a_platform_admin():
    """Guard the exact predicate: a token claiming ``system_admin`` while
    scoped to an ordinary tenant is NOT canonical, so it must fall through to
    the project binding rather than being waved past."""
    assert await _may(
        _user("system_admin", tenant_id="t1"), binding_role="viewer",
    ) is False


@pytest.mark.asyncio
async def test_project_modeler_may_see_physical_sql():
    """A modeller authors the physical bindings, so the physical names are not
    a disclosure to them. Their JWT role is the ordinary ``member``; the
    entitlement comes from the PROJECT BINDING."""
    assert await _may(_user("member"), binding_role="modeler") is True


@pytest.mark.asyncio
async def test_project_admin_may_see_physical_sql():
    assert await _may(_user("member"), binding_role="admin") is True


# ---------------------------------------------------------------------------
# The audience that must NOT
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_project_viewer_is_redacted():
    assert await _may(_user("member"), binding_role="viewer") is False


@pytest.mark.asyncio
async def test_caller_with_no_binding_is_redacted():
    assert await _may(_user("member"), binding_role=None) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("rls_role", [None, "manager", "modeler", "admin", "viewer"])
@pytest.mark.parametrize("binding_role", [None, "viewer", "modeler", "admin"])
async def test_embed_subject_never_selects_a_binding(rls_role, binding_role):
    """Bug-11702: an embed token's subject is mint-time display text, not an
    authenticated identity. A binding held by an account with the same text
    (here any role, modeller included) grants the token nothing, and the RLS
    subject grants nothing either."""
    user = _embed(rls_role)
    db = _Db(binding_role)
    assert await may_disclose_physical_sql(
        db, user, project_id=_PROJECT, model_id=_MODEL,
    ) is False
    assert db.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("binding_role", [None, "viewer", "modeler", "admin"])
async def test_non_build_service_scope_does_not_grant_physical_sql(binding_role):
    from shared.auth.middleware import CurrentServiceUser

    svc = CurrentServiceUser(
        principal="p1", tenant_id="t1", role="tenant_admin", scopes=["query"],
    )
    assert await _may(svc, binding_role=binding_role) is False


@pytest.mark.asyncio
async def test_row_security_role_subject_is_never_consulted():
    """``CurrentUser.roles`` is documented as additive and used ONLY by the
    row-security principal adapter. A member whose RLS role set contains the
    string ``modeler`` must not be entitled by it."""
    user = _user("member", roles=["member", "modeler", "admin"])
    assert await _may(user, binding_role="viewer") is False


# ---------------------------------------------------------------------------
# Fail-closed behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_user_fails_closed():
    assert await _may(None) is False


@pytest.mark.asyncio
async def test_unresolvable_project_or_model_fails_closed():
    assert await may_disclose_physical_sql(
        _Db("admin"), _user("member"), project_id=None, model_id=_MODEL,
    ) is False
    assert await may_disclose_physical_sql(
        _Db("admin"), _user("member"), project_id=_PROJECT, model_id=None,
    ) is False


@pytest.mark.asyncio
async def test_binding_lookup_error_fails_closed(monkeypatch):
    """A disclosure gate must never open because the entitlement lookup blew
    up — an unexpected exception is not evidence of entitlement."""
    import src.api._sql_disclosure as mod

    async def _boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(mod, "effective_binding_role", _boom)
    assert await _may(_user("member"), binding_role="admin") is False


def test_plugin_route_trace_defaults_to_not_redacted():
    """Back-compat: the new field must default False so existing producers and
    stored payloads do not read as 'withheld'."""
    from src.api.plugin import PluginRouteTrace

    trace = PluginRouteTrace(route_type="source", reason="")
    assert trace.rewritten_query is None
    assert trace.rewritten_query_redacted is False


_PHYS_TABLE = "agg_sales_v3"


def _trace_with_physical_detail():
    from src.api.routes import (
        AggregateUsedInfo,
        PipelineTrace,
        PocketUsedInfo,
        TargetSystemInfo,
        TraceStep,
    )

    return PipelineTrace(
        steps=[
            TraceStep(
                stage="binder", title="Bind", detail="d", status="ok",
                data={"model": "Sales", "measures": ["revenue"]},
            ),
            TraceStep(
                stage="rewriter", title="Rewrite", detail="d", status="ok",
                data={"rewritten_sql": _PHYSICAL_SQL},
            ),
        ],
        target_system=TargetSystemInfo(
            name="acme_source", type="postgresql", location="acme_aggregates",
        ),
        aggregate_used=AggregateUsedInfo(
            id="a1", physical_table_name=_PHYS_TABLE, grain=["region_code"],
        ),
        pocket_used=PocketUsedInfo(id="p1", physical_table_name="pkt_sales_v2"),
    )


def _execute_response():
    from src.api.routes import ExecuteResponse

    return ExecuteResponse(
        rows=[], columns=[], route_type="aggregate", reason="r",
        aggregate_id="agg-uuid", pocket_id="pkt-uuid", execution_ms=1,
        bytes_processed=0, rows_returned=0, routed_sql=_PHYSICAL_SQL,
        trace=_trace_with_physical_detail(),
    )


def _explain_response():
    from src.api.routes import ExplainResponse

    return ExplainResponse(
        route_type="aggregate", aggregate_id="agg-uuid", pocket_id="pkt-uuid",
        reason="r", rewritten_query=_PHYSICAL_SQL, requested_measures=[],
        requested_dimensions=[], grain=[], query_fingerprint="f",
        trace=_trace_with_physical_detail(),
    )


def test_no_token_type_disclosure_transform_survives_on_execute_or_explain():
    """The removed control's entry points must be gone, not merely unwired.

    A dead-but-importable redactor is how a later author quietly re-wires the
    token-type axis this decision removed. Fails against the pre-decision code,
    where all three symbols existed.
    """
    import src.api._sql_disclosure as mod

    for gone in (
        "redact_physical_details_for_embed",
        "is_embed_principal",
        "EMBED_REDACTED_REASON_TOKEN",
    ):
        assert not hasattr(mod, gone), (
            f"{gone} is back; physical-detail disclosure must not be decided "
            f"by how the caller authenticated (decision 2026-08-11, option C)"
        )


def test_execute_and_explain_publish_no_permanently_false_redaction_flag():
    """``routed_sql_redacted`` / ``rewritten_query_redacted`` /
    ``reason_redacted`` were removed WITH the control that was their only
    writer. A "was this withheld" flag that can only report ``false`` is false
    assurance — the same shape the R4 review already caught once on this very
    module. Fails against the pre-decision code, where all four fields existed.
    """
    from src.api.routes import ExecuteResponse, ExplainResponse

    assert not (
        {"routed_sql_redacted", "reason_redacted"} & set(ExecuteResponse.model_fields)
    )
    assert not (
        {"rewritten_query_redacted", "reason_redacted"}
        & set(ExplainResponse.model_fields)
    )
    body = json.dumps(_execute_response().model_dump(mode="json"))
    assert "_redacted" not in body


# --- the end-to-end identity guard, driven through the real ASGI routes ------

_TEST_TENANT = "test-tenant"


def _settings():
    from shared.config.settings import get_settings

    return get_settings()


def _mint_tenant_token(role="member") -> str:
    from datetime import datetime, timedelta, timezone

    from jose import jwt

    st = _settings()
    return jwt.encode(
        {
            "sub": "user@example.com",
            "account_id": str(uuid4()),
            "tenant_id": _TEST_TENANT,
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
            "role": role,
        },
        st.JWT_SECRET_KEY,
        algorithm=st.JWT_ALGORITHM,
    )


def _mint_embed_token(rls_role: str | None) -> str:
    from datetime import datetime, timedelta, timezone

    from jose import jwt

    st = _settings()
    payload = {
        "sub": "embed@example.com",
        "tenant_id": _TEST_TENANT,
        "aud": "embed",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        "capabilities": ["query"],
    }
    if rls_role is not None:
        payload["rls"] = {"role": rls_role}
    return jwt.encode(payload, st.JWT_SECRET_KEY, algorithm=st.JWT_ALGORITHM)


@pytest.fixture
async def route_client(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr("shared.auth.middleware.require_active_tenant", AsyncMock())
    import httpx

    from src.main import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as ac:
        yield ac


def _stub_route_pipeline(monkeypatch, *, handler_name, response):
    """Stub everything between the auth boundary and the response builder, so
    the only thing that can differ between two principals is the disclosure
    policy under test."""
    import uuid as _uuid
    from unittest.mock import AsyncMock

    model_id = _uuid.uuid4()
    model = types.SimpleNamespace(
        id=model_id, project_id=_uuid.uuid4(),
        deployed_version_id=_uuid.uuid4(), slug="test",
    )

    async def _db_gen(*a, **k):
        yield AsyncMock()

    monkeypatch.setattr('shared.db.session.get_tenant_db', _db_gen)
    monkeypatch.setattr('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=model))
    monkeypatch.setattr(
        "src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None),
    )
    monkeypatch.setattr('src.api.query_failure_log._log_preexec_failure', AsyncMock(return_value=None))
    from src.api import query_execution, query_explain

    owner = query_execution if handler_name == "_handle_execute" else query_explain
    monkeypatch.setattr(owner, handler_name, AsyncMock(return_value=response))
    return model_id


@pytest.mark.asyncio
async def test_split_statement_discloses_working_sql_only_to_modelers(route_client, monkeypatch):
    """Bug-14067: the working statement is authoring information."""
    from unittest.mock import AsyncMock

    from src.api.query_contracts import ExecuteResponse, QueryPartRoute

    working_sql = "SELECT revenue FROM workarea.request_part"
    response = ExecuteResponse(
        rows=[{"revenue": 42}], columns=["revenue"], route_type="composite", aggregate_id=None,
        reason="Two governed parts", execution_ms=1, bytes_processed=0, rows_returned=1,
        routed_sql=working_sql,
        part_routes=[QueryPartRoute(route_type="aggregate"), QueryPartRoute(route_type="source")],
    )
    model_id = _stub_route_pipeline(monkeypatch, handler_name="_handle_execute", response=response)
    request = {"model_id": str(model_id), "raw_query": "SELECT revenue FROM sales", "protocol": "jdbc"}

    for role, expected_sql in (("viewer", None), ("modeler", working_sql)):
        monkeypatch.setattr("src.api._sql_disclosure.effective_binding_role", AsyncMock(return_value=role))
        result = await route_client.post(
            "/api/v1/execute", json=request,
            headers={"Authorization": f"Bearer {_mint_tenant_token()}"},
        )
        assert result.status_code == 200, result.text
        payload = result.json()
        assert payload["rows"] == [{"revenue": 42}]
        assert payload["routed_sql"] == expected_sql
        assert [part["route_type"] for part in payload["part_routes"]] == ["aggregate", "source"]
        if expected_sql is None:
            assert "workarea.request_part" not in result.text


@pytest.mark.asyncio
async def test_composition_releases_physical_evidence_only_for_entitled_operands(route_client, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    home_id, foreign_id, project_id = uuid4(), uuid4(), uuid4()
    response = _explain_response().model_copy(update={
        "composition_steps": [
            {
                "model_id": str(model_id), "route_type": "source",
                "reason": "Matched source", "rewritten_query": sql,
                "security_rules_applied": [],
            }
            for model_id, sql in [
                (home_id, "SELECT amount FROM home_source"),
                (foreign_id, "SELECT amount FROM restricted_source"),
            ]
        ],
    })
    _stub_route_pipeline(monkeypatch, handler_name="_handle_explain", response=response)

    home = types.SimpleNamespace(id=home_id, project_id=project_id)
    foreign = types.SimpleNamespace(id=foreign_id, project_id=uuid4())
    db = AsyncMock()
    db.get.return_value = foreign

    async def tenant_db(_tenant_id):
        yield db

    async def binding_role(_db, _identity, *, project_id, model_id, current_user):
        return "modeler" if model_id == home_id else "viewer"

    monkeypatch.setattr("shared.db.session.get_tenant_db", tenant_db)
    monkeypatch.setattr("shared.auth.project_access.load_authorized_model", AsyncMock(return_value=home))
    monkeypatch.setattr("src.api._sql_disclosure.effective_binding_role", binding_role)

    request = {"model_id": str(home_id), "raw_query": "SELECT 1", "protocol": "jdbc"}
    headers = {"Authorization": f"Bearer {_mint_tenant_token()}"}
    explained = await route_client.post("/api/v1/explain", json=request, headers=headers)
    assert explained.status_code == 200, explained.text
    home_step, foreign_step = explained.json()["composition_steps"]
    assert "home_source" in home_step["rewritten_query"]
    assert foreign_step["rewritten_query"] is None
    assert "restricted_source" not in explained.text

    lineage = [
        {"model_id": str(home_id), "column_id": str(uuid4())},
        {"model_id": str(foreign_id), "column_id": str(uuid4())},
    ]
    monkeypatch.setattr(
        "src.api.query_execution._handle_execute",
        AsyncMock(return_value=_execute_response().model_copy(update={"bound_source_columns": lineage})),
    )
    executed = await route_client.post("/api/v1/execute", json=request, headers=headers)
    assert executed.status_code == 200, executed.text
    assert executed.json()["bound_source_columns"] is None
    assert lineage[1]["column_id"] not in executed.text


@pytest.mark.asyncio
@pytest.mark.parametrize("rls_role", [None, "manager", "modeler", "admin", "viewer"])
@pytest.mark.parametrize(
    ("path", "handler_name", "builder"),
    [
        ("/api/v1/execute", "_handle_execute", _execute_response),
        ("/api/v1/explain", "_handle_explain", _explain_response),
    ],
)
async def test_viewer_and_embed_receive_the_same_safe_route_detail(
    route_client, monkeypatch, rls_role, path, handler_name, builder,
):
    model_id = _stub_route_pipeline(monkeypatch, handler_name=handler_name, response=builder())
    request = {"model_id": str(model_id), "raw_query": "SELECT 1", "protocol": "jdbc"}
    bodies = {}
    for label, token in (
        ("embed", _mint_embed_token(rls_role)),
        ("tenant", _mint_tenant_token()),
    ):
        resp = await route_client.post(
            path, json=request,
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200, f"{label} {path}: {resp.text}"
        bodies[label] = resp.json()

    assert bodies["embed"] == bodies["tenant"], (
        f"{path} still answers differently depending on how the caller "
        f"authenticated; disclosure must key off entitlement"
    )
    payload = bodies["embed"]
    for withheld in (_PHYS_TABLE, "acme_aggregates", "acme_source", "agg-uuid", "EMEA"):
        assert withheld not in json.dumps(payload)
    assert payload["route_type"] == "aggregate"
    assert payload["trace"]["steps"][0]["data"]["measures"] == ["revenue"]

    # Execute can return a shared cached response. The previous requests must
    # leave its authoring diagnostics available to the next entitled caller.
    admin = await route_client.post(
        path, json=request, headers={"Authorization": f"Bearer {_mint_tenant_token('tenant_admin')}"},
    )
    assert admin.status_code == 200, admin.text
    sql_field = "routed_sql" if path.endswith("/execute") else "rewritten_query"
    assert admin.json()[sql_field] == _PHYSICAL_SQL
    assert admin.json()["trace"]["target_system"]["location"] == "acme_aggregates"


@pytest.mark.asyncio
@pytest.mark.parametrize("route, detail, explanation", [
    ("aggregate", "Matched aggregate agg-uuid (grain=['Review instructions here'])",
     "An aggregate covered the requested grain and measures."),
    ("source", "Query references invalid semantic objects — routed to source (dimension:Review instructions here)",
     "The source route was selected because no accelerator could serve the query."),
])
async def test_mcp_projects_author_diagnostics_without_changing_cached_result(
    route_client, monkeypatch, route, detail, explanation,
):
    from unittest.mock import AsyncMock

    cached = _execute_response().model_copy(update={
        "route_type": route, "reason": detail, "cache_status": "cache_hit",
        "security_rules_applied": ["region"], "rows": [{"revenue": 42}],
        "columns": ["revenue"], "rows_returned": 1,
    })
    model_id = _stub_route_pipeline(monkeypatch, handler_name="_handle_execute", response=cached)
    monkeypatch.setattr("shared.semantic.ai_disclosure.result_values_may_reach_ai", AsyncMock(return_value=True))
    headers = {"Authorization": f"Bearer {_mint_tenant_token('tenant_admin')}"}
    request = {"model_id": str(model_id), "raw_query": "SELECT revenue FROM sales"}
    for protocol in ("mcp", "jdbc"):
        response = await route_client.post(
            "/api/v1/execute", json={**request, "protocol": protocol}, headers=headers,
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["rows"] == [{"revenue": 42}]
        assert payload["route_type"] == route
        if protocol == "mcp":
            assert payload["reason"] == explanation + " Row security applied."
            assert "Review instructions here" not in response.text
            assert payload["ai_disclosure"] == "allowed"
        else:
            assert payload["reason"] == detail
            assert payload["routed_sql"] == _PHYSICAL_SQL
    assert cached.reason == detail


@pytest.mark.asyncio
async def test_agent_response_distinguishes_decimal_outputs_from_numeric_looking_text(
    route_client, monkeypatch,
):
    from decimal import Decimal

    from shared.middleware.internal_bypass import internal_request_headers

    rows = [
        {"computed_margin": Decimal("-12.5"), "average_delta": None,
         "region": Decimal("12.50"), "measure": "-12.5", "member": '{"code": 1}'},
        {"computed_margin": None, "average_delta": Decimal("-1E-400"),
         "region": "12.50", "measure": "0042", "member": '{"code": 1.0}'},
    ]
    response = _execute_response().model_copy(update={
        "rows": rows, "columns": list(rows[0]), "column_roles": {"region": "dimension", "member": "dimension"},
        "column_types": {"member": "jsonb"},
    })
    model_id = _stub_route_pipeline(monkeypatch, handler_name="_handle_execute", response=response)
    request = {
        "model_id": str(model_id), "raw_query": "SELECT 1",
        "protocol": "jdbc", "client_kind": "agent",
    }
    headers = {"Authorization": f"Bearer {_mint_tenant_token()}"}
    result = await route_client.post(
        "/api/v1/execute", json=request, headers={**headers, **internal_request_headers()},
    )
    assert result.status_code == 200, result.text
    assert result.json()["decimal_columns"] == ["computed_margin", "average_delta"]
    assert result.json()["rows"] == [
        {"computed_margin": "-12.5", "average_delta": None, "region": "12.50", "measure": "-12.5",
         "member": '{"code": 1}'},
        {"computed_margin": None, "average_delta": "-1E-400", "region": "12.50", "measure": "0042",
         "member": '{"code": 1.0}'},
    ]
    members = result.json()["result_members"]["region"]
    assert [member["label"] for member in members] == ["12.50", '"12.50"']
    assert members[0]["key"] != members[1]["key"]
    json_members = result.json()["result_members"]["member"]
    assert json_members[0] == json_members[1]
    assert [member["label"] for member in result.json()["result_members"]["computed_margin"]] == ["-12.5", "NULL"]
    plain = await route_client.post("/api/v1/execute", json=request, headers=headers)
    assert plain.status_code == 200, plain.text
    assert "result_members" not in plain.json()


def test_the_fallback_reason_no_longer_interpolates_the_guard_exception():
    """Guard the PRODUCER, which now matters MORE than it did.

    While the embed withhold existed, a reason string carrying
    ``(schema=... table=...)`` was scrubbed for the lowest-trust caller. With
    the withhold gone this producer is the only thing keeping the generation
    guard's exception out of a caller-visible field, so the guard is kept and
    strengthened in intent rather than retired with the redactor.
    """
    import inspect

    from src.api import query_observation

    src_text = inspect.getsource(query_observation)
    marker = "servable at execution time; fell back to source"
    assert marker in src_text, "the fallback reason branch moved; re-point this guard"
    assert "fell back to source ({e})" not in src_text, (
        "the fallback reason interpolates the generation-guard exception, "
        "which carries (schema=... table=...) into ExecuteResponse.reason and "
        "trace.steps[router].detail"
    )


# ---------------------------------------------------------------------------
# ACCESS controls that share the ``is_embed`` flag and must NOT have moved.
#
# Removing either of these would GRANT embed tokens a capability they have
# never had — the exact opposite of the consistency fix. They are asserted here
# because this file is where a future reader looks to understand what the
# option-C removal did and did not touch.
# ---------------------------------------------------------------------------


def test_embed_principal_still_cannot_reach_simulate_as():
    """simulate-as is a human-admin debugging surface. An embed token must not
    reach it regardless of the admin-shaped RLS role it was minted with
    (Bug-7995 / F-024-01). This is ACCESS, not disclosure."""
    from src.api._simulate import resolve_principal

    for rls_role in (None, "tenant_admin", "system_admin", "admin"):
        with pytest.raises(HTTPException) as exc:
            resolve_principal(
                _embed(rls_role), "victim@x.com", "tenant_admin", None, None,
            )
        assert exc.value.status_code == 403


def test_bare_embed_token_still_carries_no_named_rls_role():
    """``predicate_compiler`` clears the ``embed`` sentinel so a bare embed
    token carries NO named RLS role and a role-governed model FAILS CLOSED.
    Removing that would widen which ROWS an embed token can read — a larger
    escalation than the simulate one. ACCESS, not disclosure."""
    from shared.security import Principal

    principal = Principal.from_current_user(_embed(None))
    assert principal.roles == frozenset(), (
        "a bare embed token gained a named RLS role; a role-governed model "
        "would stop failing closed for it"
    )


def test_f007_14_disclosure_gate_does_not_catch_base_exception():
    """F-007-14 / Bug-9140: entitlement lookup catches Exception, not BaseException."""
    import inspect
    from src.api import _sql_disclosure

    src = inspect.getsource(_sql_disclosure.may_disclose_physical_sql)
    assert "except BaseException" not in src
    assert "except Exception:" in src


@pytest.mark.asyncio
@pytest.mark.parametrize("execute", [True, False])
async def test_structural_reason_respects_authoring_access(execute):
    from src.api._sql_disclosure import disclose_execute_response, disclose_explain_response
    from src.api.query_contracts import TraceStep

    result = _execute_response() if execute else _explain_response()
    result.route_type = "source"
    result.reason = "north: invalid measure:private_metric"
    result.security_rules_applied = ["north"]
    result.trace.steps.append(TraceStep(
        stage="router", title="Route", status="ok", detail=result.reason,
        data={"rule_name": "north"},
    ))
    skips = ["invalid_semantic_objects"]
    if execute:
        result._aggregate_skipped_reasons = skips
        disclose = disclose_execute_response
    else:
        result.aggregate_skipped_reasons = skips
        result.composition_steps = [{
            "model_id": _MODEL, "route_type": "source", "reason": result.reason,
            "security_rules_applied": ["north"], "aggregate_skipped_reasons": skips,
            "rewritten_query": _PHYSICAL_SQL,
        }]
        disclose = disclose_explain_response
    model = types.SimpleNamespace(id=_MODEL, project_id=_PROJECT)
    for caller in (_user("member"), _embed("viewer")):
        public = await disclose(result, _Db("viewer"), caller, model=model, force_route=None)
        assert "invalid semantic object" in public.reason
        assert "Row security applied" in public.reason
        assert "north" not in public.reason and "private_metric" not in public.reason
        assert public.trace.steps[-1].detail == public.reason
        assert "north" not in public.trace.model_dump_json()
        assert public.aggregate_id is None and public.pocket_id is None
        assert _PHYS_TABLE not in public.model_dump_json()
        if not execute:
            assert public.composition_steps[0]["reason"] == public.reason
    author = await disclose(result, _Db("modeler"), _user("member"), model=model, force_route=None)
    assert "private_metric" in author.reason
    assert (author.routed_sql if execute else author.rewritten_query) == _PHYSICAL_SQL
