"""Phase 5.1 P5-1E2 — simulate-as headers on query-router routes.

Guards the admin-gated simulate-principal helper used by ``/execute``,
``/explain``, and the drill-through endpoint. Non-admin callers that
try to impersonate get 403; admins that omit the headers act as
themselves.
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from shared.auth.middleware import CurrentUser
from src.api._simulate import resolve_principal


def _user(role: str | None) -> CurrentUser:
    return CurrentUser(
        user_id="admin@acme.com",
        tenant_id="__system__" if role == "system_admin" else "tenant-1",
        email="admin@acme.com",
        role=role,
    )


def test_no_headers_returns_caller_principal():
    caller = _user("tenant_admin")
    p = resolve_principal(caller, None, None)
    assert p.user_identity == "admin@acme.com"
    assert "tenant_admin" in p.roles


def test_admin_can_simulate():
    caller = _user("tenant_admin")
    p = resolve_principal(
        caller,
        "alice@acme.com",
        "region_manager_north,viewer",
    )
    assert p.user_identity == "alice@acme.com"
    assert p.roles == frozenset({"region_manager_north", "viewer"})


def test_system_admin_can_simulate():
    caller = _user("system_admin")
    p = resolve_principal(caller, "bob@acme.com", "viewer")
    assert p.user_identity == "bob@acme.com"
    assert p.roles == frozenset({"viewer"})


def test_non_admin_simulate_is_403():
    caller = _user("viewer")
    with pytest.raises(HTTPException) as exc:
        resolve_principal(caller, "alice@acme.com", "region_manager_north")
    assert exc.value.status_code == 403


def test_admin_role_absent_is_403():
    caller = _user(None)
    with pytest.raises(HTTPException) as exc:
        resolve_principal(caller, "alice@acme.com", None)
    assert exc.value.status_code == 403


def test_roles_header_without_identity_is_400():
    caller = _user("tenant_admin")
    with pytest.raises(HTTPException) as exc:
        resolve_principal(caller, None, "viewer,region_manager_north")
    assert exc.value.status_code == 400


# ---------------------------------------------------------------------------
# F-007-11 — simulate-as now carries groups + claims so an admin can
# exercise idp_group / saml_claim / oidc_scope rules through the gateway.
# ---------------------------------------------------------------------------


def test_admin_can_simulate_groups():
    caller = _user("tenant_admin")
    p = resolve_principal(
        caller, "alice@acme.com", None,
        simulate_groups="finance,leadership",
    )
    assert p.user_identity == "alice@acme.com"
    assert p.groups == frozenset({"finance", "leadership"})


def test_admin_can_simulate_claims():
    caller = _user("tenant_admin")
    p = resolve_principal(
        caller, "alice@acme.com", None,
        simulate_claims="department=finance;scope=openid reports:read",
    )
    assert p.claims == {
        "department": "finance",
        "scope": "openid reports:read",
    }


def test_groups_header_without_identity_is_400():
    # Fail closed: any simulate-* header without a principal is rejected so
    # a half-specified impersonation never silently runs as the caller.
    caller = _user("tenant_admin")
    with pytest.raises(HTTPException) as exc:
        resolve_principal(caller, None, None, simulate_groups="finance")
    assert exc.value.status_code == 400


def test_claims_header_without_identity_is_400():
    caller = _user("tenant_admin")
    with pytest.raises(HTTPException) as exc:
        resolve_principal(caller, None, None, simulate_claims="dept=finance")
    assert exc.value.status_code == 400


def test_non_admin_simulate_groups_is_403():
    # A non-admin supplying only a groups header must still be denied —
    # the admin gate covers every simulate-* header, not just roles.
    caller = _user("viewer")
    with pytest.raises(HTTPException) as exc:
        resolve_principal(
            caller, "alice@acme.com", None, simulate_groups="finance",
        )
    assert exc.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [
    {"X-Tessallite-Simulate-Principal": "other@example.test"},
    {"X-Tessallite-Simulate-Roles": "tenant_admin"},
    {"X-Tessallite-Simulate-Groups": "all-regions"},
    {"X-Tessallite-Simulate-Claims": "region=all"},
])
async def test_scoped_service_cannot_simulate_during_execute(headers):
    """F3: a real signed pocket-refresh credential cannot choose an RLS subject."""
    import uuid
    import httpx
    from fastapi import FastAPI
    from shared.auth.service_principal import SCOPE_POCKET_REFRESH, create_service_access_token
    from src.api.routes import router

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    token = create_service_access_token(principal="pocket-refresh", tenant_id="test",
                                       scopes=[SCOPE_POCKET_REFRESH])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/v1/execute", headers={
            "Authorization": f"Bearer {token}", **headers,
        }, json={"model_id": str(uuid.uuid4()), "raw_query": "SELECT SUM(revenue) FROM sales"})
    assert response.status_code == 403
    assert "admin" in response.json()["detail"]


def test_scoped_service_cannot_select_a_simulated_security_subject():
    """F3: administrator-shaped service roles are not human admin authority."""
    from shared.auth.middleware import CurrentServiceUser
    from shared.auth.service_principal import SCOPE_POCKET_REFRESH
    caller = CurrentServiceUser(principal="pocket-refresh", tenant_id="test", role="system_admin",
                                scopes=[SCOPE_POCKET_REFRESH])
    assert resolve_principal(caller, None, None).user_identity == "service:pocket-refresh"
    with pytest.raises(HTTPException) as error:
        resolve_principal(caller, "other@example.test", "all-rows", "all-regions", "region=all")
    assert error.value.status_code == 403
