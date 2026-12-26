"""A peer outage must not be misreported as invalid recorded demand."""
import json
import time
import uuid

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from shared.workload_binding import RecordedWorkload, WorkloadBindRequest, probe_recorded_workloads


@pytest.mark.parametrize("kind", ["user", "embed", "service"])
def test_recorded_caller_preserves_persona_identity_without_credentials(kind):
    from shared.auth.middleware import (
        CurrentEmbedUser, CurrentServiceUser, CurrentUser, enforce_kpi_model_scope,
    )
    from shared.workload_binding import WorkloadCaller

    if kind == "service":
        user = CurrentServiceUser(principal="kpi-snapshot-sweep", tenant_id="test", role="kpi_evaluator",
                                  scopes=["query-only-test-scope"], kpi_model_id=uuid.uuid4())
    elif kind == "embed":
        user = CurrentEmbedUser(user_id="subject-id", tenant_id="test", email="subject-email",
                                persona_id="locked-persona", rls_role="analyst", capabilities=["query"], token_id="embed-id", expires_at=int(time.time()) + 3600)
    else:
        user = CurrentUser(user_id="subject-id", tenant_id="test", email="subject-email",
                           role="viewer", roles=["analyst"], account_id=uuid.uuid4())
    user.raw_token = "excluded-test-bearer"
    recorded = WorkloadCaller.from_user(user)
    restored = WorkloadCaller.model_validate_json(recorded.model_dump_json()).as_user()
    assert type(restored) is type(user)
    assert (restored.user_id, restored.email, restored.tenant_id, restored.role, restored.roles,
            getattr(restored, "persona_id", None)) == (
        user.user_id, user.email, user.tenant_id, user.role, user.roles, getattr(user, "persona_id", None))
    assert restored.raw_token == ""
    assert restored.account_id == user.account_id
    if kind == "service":
        from shared.auth.service_principal import SCOPE_KPI_EVALUATE, SCOPE_KPI_QUERY_EXECUTE

        assert set(restored.service_scopes) == {SCOPE_KPI_EVALUATE, SCOPE_KPI_QUERY_EXECUTE}
        enforce_kpi_model_scope(restored, user.kpi_model_id)
        with pytest.raises(HTTPException) as refused:
            enforce_kpi_model_scope(restored, uuid.uuid4())
        assert refused.value.status_code == 403
    else:
        assert not getattr(restored, "service_scopes", [])
    if kind == "embed":
        assert restored.capabilities == ["query"]
        assert restored.token_id == "embed-id"
    else:
        assert not getattr(restored, "capabilities", [])
    assert "excluded-test-bearer" not in recorded.model_dump_json()
    assert not {"raw_token", "service_scopes", "capabilities"}.intersection(recorded.model_dump())


@pytest.mark.parametrize("change", ["removed", "query-revoked", "role-demoted"])
def test_recorded_service_authority_is_resolved_from_current_policy(change, monkeypatch):
    from shared.auth.middleware import CurrentServiceUser
    from shared.auth import service_principal as authority
    from shared.workload_binding import WorkloadCaller

    caller = WorkloadCaller.from_user(CurrentServiceUser(
        principal="pocket-refresh", tenant_id="test", role="tenant_admin",
        scopes=[authority.SCOPE_POCKET_REFRESH],
    ))
    if change == "removed":
        monkeypatch.delitem(authority._PRINCIPAL_POLICY, "pocket-refresh")
    else:
        monkeypatch.setitem(authority._PRINCIPAL_POLICY, "pocket-refresh", {
            "max_role": "kpi_evaluator" if change == "role-demoted" else "tenant_admin",
            "scopes": frozenset({authority.SCOPE_CACHE_EVICT}),
        })
    if change == "query-revoked":
        assert caller.as_user().service_scopes == [authority.SCOPE_CACHE_EVICT]
    else:
        with pytest.raises(ValueError, match="unsupported service"):
            caller.as_user()


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [False, True])
async def test_recorded_system_admin_rechecks_current_revocation(revoked, monkeypatch):
    from unittest.mock import AsyncMock
    from fastapi import HTTPException
    from shared.auth import middleware
    from shared.workload_binding import WorkloadCaller

    caller = WorkloadCaller.from_user(middleware.CurrentUser(
        user_id="admin@example.test", email="admin@example.test", tenant_id="__system__",
        role="system_admin",
    ))
    monkeypatch.setattr(middleware, "get_system_admin_token_version", AsyncMock(return_value=int(revoked)))
    if revoked:
        with pytest.raises(HTTPException) as error:
            await caller.resolve_user()
        assert error.value.status_code == 403
    else:
        assert (await caller.resolve_user()).role == "system_admin"


@pytest.mark.asyncio
async def test_administrator_authority_outage_aborts_workload_replay(monkeypatch):
    from unittest.mock import AsyncMock
    from fastapi import HTTPException
    from shared.auth import middleware
    from shared.workload_binding import WorkloadCaller

    caller = WorkloadCaller.from_user(middleware.CurrentUser(
        user_id="admin@example.test", email="admin@example.test", tenant_id="test", role="tenant_admin",
    ))
    monkeypatch.setattr(middleware, "_validate_regular_session", AsyncMock(
        side_effect=HTTPException(status_code=503, detail="authority unavailable"),
    ))
    with pytest.raises(HTTPException) as error:
        await caller.resolve_user()
    assert error.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"verdicts": []}, {"verdicts": ["false"]}, {"unexpected": True},
                                     {"verdicts": [True]}, {"verdicts": [True], "binding_identities": []}])
async def test_malformed_bind_verdicts_abort_instead_of_erasing_demand(payload, monkeypatch):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    monkeypatch.setattr("shared.workload_binding.httpx.AsyncClient", lambda **kw: real_client(transport=transport, **kw))
    body = WorkloadBindRequest(model_id=uuid.uuid4(), version_id=uuid.uuid4(), deploy_epoch=1,
                               snapshot={}, queries=[RecordedWorkload(query="SELECT 1")], include_binding_identities=True)
    with pytest.raises((ValueError, ValidationError)):
        await probe_recorded_workloads("test", body)


@pytest.mark.asyncio
async def test_wildcard_projection_probe_requires_router_acknowledgement(monkeypatch):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, json={"verdicts": [True], "binding_identities": ["id"]}),
    )
    monkeypatch.setattr("shared.workload_binding.httpx.AsyncClient", lambda **kw: real_client(transport=transport, **kw))
    body = WorkloadBindRequest(
        model_id=uuid.uuid4(), version_id=uuid.uuid4(), deploy_epoch=1, snapshot={},
        include_binding_identities=True,
        queries=[RecordedWorkload(query="SELECT * FROM sales", check_wildcard_projection=True)],
    )
    with pytest.raises(ValueError, match="wildcard projection verdict"):
        await probe_recorded_workloads("test", body)


@pytest.mark.asyncio
async def test_unavailable_bind_service_aborts_instead_of_erasing_demand(monkeypatch):
    real_client = httpx.AsyncClient

    def unavailable(request):
        raise httpx.ConnectError("unavailable", request=request)

    monkeypatch.setattr("shared.workload_binding.httpx.AsyncClient", lambda **kw: real_client(
        transport=httpx.MockTransport(unavailable), **kw,
    ))
    body = WorkloadBindRequest(model_id=uuid.uuid4(), version_id=uuid.uuid4(), deploy_epoch=1,
                               snapshot={}, queries=[RecordedWorkload(query="SELECT 1")])
    with pytest.raises(httpx.ConnectError):
        await probe_recorded_workloads("test", body)


@pytest.mark.asyncio
async def test_large_workload_is_split_and_verdicts_keep_request_order(monkeypatch):
    from shared.config.settings import get_settings
    from shared.security.predicate_compiler import Principal
    from shared.auth.middleware import CurrentEmbedUser
    from shared.workload_binding import WorkloadCaller

    principal = Principal(user_identity="recorded-user", roles=frozenset({"analyst"}),
                          groups=frozenset({"north"}), claims={"region": "E"})
    caller = WorkloadCaller.from_user(CurrentEmbedUser(
        user_id="original-user-id", tenant_id="test", email="recorded-user",
        persona_id="locked-persona", rls_role="analyst",
    ))

    monkeypatch.setattr(get_settings(), "WORKLOAD_BIND_BATCH_SIZE", 100)
    real_client = httpx.AsyncClient
    batches = []

    def bind(request):
        queries = json.loads(request.content)["queries"]
        assert all(q["principal"] == {"user_identity": "recorded-user", "roles": ["analyst"],
                                      "groups": ["north"], "claims": {"region": "E"},
                                      "unmatched_role_coverage_exempt": False} for q in queries)
        assert all(q["caller"] == caller.model_dump(mode="json") for q in queries)
        batches.append(len(queries))
        return httpx.Response(200, json={"verdicts": [q["query"].endswith("0") for q in queries],
                                         "binding_identities": [q["query"] for q in queries]})

    monkeypatch.setattr("shared.workload_binding.httpx.AsyncClient", lambda **kw: real_client(
        transport=httpx.MockTransport(bind), **kw,
    ))
    body = WorkloadBindRequest(model_id=uuid.uuid4(), version_id=uuid.uuid4(), deploy_epoch=1,
                               snapshot={}, include_binding_identities=True,
                               queries=[RecordedWorkload(query=f"SELECT {i}", principal=principal,
                                                                      caller=caller)
                                                     for i in range(253)])
    checked = await probe_recorded_workloads("test", body)
    assert checked.verdicts == [i % 10 == 0 for i in range(253)]
    assert checked.binding_identities == [f"SELECT {i}" for i in range(253)]
    assert batches == [100, 100, 53]


def test_recorded_workload_relation_aliases_round_trip_through_request():
    aliases = {"sales": "model_sales", "orders": "model_orders"}
    recorded = RecordedWorkload(
        query="SELECT s.id FROM sales s JOIN orders o ON o.id=s.order_id",
        relation_aliases=aliases,
    )
    request = WorkloadBindRequest(
        model_id=uuid.uuid4(), version_id=uuid.uuid4(), deploy_epoch=1, snapshot={},
        queries=[recorded],
    )
    restored = WorkloadBindRequest.model_validate(request.model_dump(mode="json"))
    assert restored.queries[0].relation_aliases == aliases


@pytest.mark.asyncio
async def test_fresh_system_admin_version_evidence_survives_rotation(monkeypatch):
    """F1: freshly authenticated version 7 is not mistaken for a legacy token."""
    from unittest.mock import AsyncMock
    from shared.auth import middleware
    from shared.workload_binding import WorkloadCaller
    user = middleware._build_user_from_payload({"sub": "admin", "tenant_id": "__system__",
                                                "role": "system_admin", "token_version": 7})
    user.raw_token = "never-persist-this-bearer"
    caller = WorkloadCaller.model_validate_json(WorkloadCaller.from_user(user).model_dump_json())
    monkeypatch.setattr(middleware, "get_system_admin_token_version", AsyncMock(return_value=7))
    assert (await caller.resolve_user()).role == "system_admin"
    assert "never-persist" not in caller.model_dump_json()


@pytest.mark.asyncio
async def test_embed_authority_outage_aborts_workload_replay(monkeypatch):
    """F5: an unavailable revocation owner is not an invalid-demand verdict."""
    from unittest.mock import AsyncMock
    from fastapi import HTTPException
    from shared.auth.middleware import CurrentEmbedUser
    from shared.workload_binding import WorkloadCaller
    caller = WorkloadCaller.from_user(CurrentEmbedUser(
        user_id="embed", email="embed", tenant_id="test", token_id=str(uuid.uuid4()),
        expires_at=int(time.time()) + 3600, capabilities=["query"],
    ))
    monkeypatch.setattr("shared.auth.middleware.require_active_tenant", AsyncMock())
    monkeypatch.setattr("shared.auth.embed_revocation.is_embed_token_revoked",
                        AsyncMock(side_effect=ConnectionError("authority unavailable")))
    with pytest.raises(HTTPException) as error:
        await caller.resolve_user()
    assert error.value.status_code == 503
