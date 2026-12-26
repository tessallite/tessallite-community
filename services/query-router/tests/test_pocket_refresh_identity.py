"""Pocket refresh binds the live creator instead of the service identity."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.auth.middleware import CurrentServiceUser
from shared.auth.service_principal import SCOPE_POCKET_REFRESH
from shared.db.models import LocalUser
from src.api import pocket_refresh_identity, routes

import src.api.query_parameters as qr_query_parameters
import src.security.persona_gate as qr_persona_gate


@pytest.mark.asyncio
@pytest.mark.parametrize("active_source", ["idp_group", "saml_claim", "oidc_scope"])
async def test_idp_subject_rule_classification_uses_enabled_role_rules(active_source):
    """Bug-13277: only active role rules reading IdP attributes require a subject."""
    from shared.security.predicate_compiler import pocket_creator_requires_idp_subject

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    model_id, other_id = uuid4(), uuid4()
    async with engine.begin() as connection:
        await connection.execute(text(
            "CREATE TABLE row_security_rules (id CHAR(32), model_id CHAR(32), "
            "is_enabled BOOLEAN, rule_type TEXT, attribute_source TEXT)"
        ))
        for source, enabled, rule_type, rule_model in (
            ("jwt_role", True, "role_predicate", model_id),
            ("idp_group", False, "role_predicate", model_id),
            ("saml_claim", True, "user_mapping", model_id),
            ("oidc_scope", True, "role_predicate", other_id),
        ):
            await connection.execute(text(
                "INSERT INTO row_security_rules VALUES (:id, :model, :enabled, :kind, :source)"
            ), dict(id=uuid4().hex, model=rule_model.hex, enabled=enabled,
                    kind=rule_type, source=source))
    try:
        async with async_sessionmaker(engine)() as db:
            persona = SimpleNamespace(bypass_row_security=False)
            assert not await pocket_creator_requires_idp_subject(db, model_id, persona)
            await db.execute(text(
                "INSERT INTO row_security_rules VALUES (:id, :model, 1, 'role_predicate', :source)"
            ), dict(id=uuid4().hex, model=model_id.hex, source=active_source))
            assert await pocket_creator_requires_idp_subject(db, model_id, persona)
            assert not await pocket_creator_requires_idp_subject(
                db, model_id, SimpleNamespace(bypass_row_security=True))
    finally:
        await engine.dispose()


def _service(creator_id=None):
    return CurrentServiceUser(
        principal="pocket-refresh", tenant_id="tenant-1", role="tenant_admin",
        scopes=[SCOPE_POCKET_REFRESH], pocket_creator_context=True,
        pocket_creator_id=str(creator_id) if creator_id else None,
    )


def test_refresh_token_carries_signed_creator_context():
    import jwt

    from shared.auth.middleware import _build_user_from_payload
    from shared.config.settings import get_settings
    from shared.pocket.refresh import _mint_service_token

    creator_id = uuid4()
    token = _mint_service_token("tenant-1", creator_id)
    settings = get_settings()
    payload = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM], audience="service")
    subject = _build_user_from_payload(payload)
    assert subject.pocket_creator_context is True
    assert subject.pocket_creator_id == str(creator_id)
    technical = _build_user_from_payload(jwt.decode(
        _mint_service_token("tenant-1"), settings.JWT_SECRET_KEY,
        algorithms=[settings.JWT_ALGORITHM], audience="service",
    ))
    assert technical.pocket_creator_context is True
    assert technical.pocket_creator_id is None


@pytest.mark.asyncio
async def test_human_refresh_resolves_current_account_and_persona(monkeypatch):
    creator_id = uuid4()
    creator = SimpleNamespace(id=creator_id, email="creator@example.com", role="viewer", is_active=True)
    persona = SimpleNamespace(id=uuid4())
    db = SimpleNamespace(
        get=AsyncMock(return_value=creator),
        execute=AsyncMock(return_value=SimpleNamespace(first=lambda: None)),
    )
    resolver = AsyncMock(return_value=persona)
    monkeypatch.setattr(pocket_refresh_identity, "resolve_execution_persona", resolver)

    subject, selected = await pocket_refresh_identity.pocket_refresh_subject(db, _service(creator_id), str(uuid4()))

    assert selected is persona
    assert subject.email == creator.email
    assert subject.role == creator.role
    assert subject.roles == [creator.role]
    assert resolver.await_args.kwargs["requested_persona_id"] is None


@pytest.mark.asyncio
async def test_technical_refresh_resolves_technical_persona(monkeypatch):
    technical = SimpleNamespace(id=uuid4(), bypass_row_security=True)
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: technical)))
    resolver = AsyncMock(return_value=technical)
    monkeypatch.setattr(pocket_refresh_identity, "resolve_execution_persona", resolver)

    subject, selected = await pocket_refresh_identity.pocket_refresh_subject(db, _service(), str(uuid4()))

    assert selected is technical
    assert subject.service_principal == "pocket-refresh"
    assert resolver.await_args.kwargs["requested_persona_id"] == technical.id


@pytest.mark.asyncio
@pytest.mark.parametrize("account", [None, SimpleNamespace(is_active=False)])
async def test_missing_or_disabled_creator_is_refused(account):
    db = SimpleNamespace(get=AsyncMock(return_value=account))
    with pytest.raises(HTTPException, match="deleted or disabled"):
        await pocket_refresh_identity.pocket_refresh_subject(db, _service(uuid4()), str(uuid4()))


@pytest.mark.asyncio
async def test_unavailable_current_claim_context_fails_closed(monkeypatch):
    creator = SimpleNamespace(email="creator@example.com", role="viewer", is_active=True)
    db = SimpleNamespace(
        get=AsyncMock(return_value=creator),
        execute=AsyncMock(return_value=SimpleNamespace(first=lambda: (uuid4(),))),
    )
    monkeypatch.setattr(
        pocket_refresh_identity, "resolve_execution_persona",
        AsyncMock(return_value=SimpleNamespace(id=uuid4(), bypass_row_security=False)),
    )
    with pytest.raises(HTTPException, match="IdP groups or claims"):
        await pocket_refresh_identity.pocket_refresh_subject(db, _service(uuid4()), str(uuid4()))


@pytest.mark.asyncio
async def test_technical_refresh_with_idp_rules_fails_closed(monkeypatch):
    """Bug-13277: NULL created_by still needs a current subject if its own rules do."""
    technical = SimpleNamespace(id=uuid4(), bypass_row_security=False)
    db = SimpleNamespace(execute=AsyncMock(side_effect=[
        SimpleNamespace(scalar_one_or_none=lambda: technical),
        SimpleNamespace(first=lambda: (uuid4(),)),
    ]))
    monkeypatch.setattr(pocket_refresh_identity, "resolve_execution_persona", AsyncMock(return_value=technical))
    with pytest.raises(HTTPException, match="IdP groups or claims"):
        await pocket_refresh_identity.pocket_refresh_subject(db, _service(), str(uuid4()))


@pytest.mark.asyncio
async def test_technical_persona_human_creator_needs_no_idp_subject(monkeypatch):
    creator = SimpleNamespace(email="creator@example.com", role="modeller", is_active=True)
    persona = SimpleNamespace(id=uuid4(), bypass_row_security=True)
    db = SimpleNamespace(
        get=AsyncMock(return_value=creator),
        execute=AsyncMock(side_effect=AssertionError("row-policy query must be skipped")),
    )
    monkeypatch.setattr(
        pocket_refresh_identity, "resolve_execution_persona",
        AsyncMock(return_value=persona),
    )
    _subject, selected = await pocket_refresh_identity.pocket_refresh_subject(db, _service(uuid4()), str(uuid4()))
    assert selected is persona


def test_creator_column_refusal_is_typed_for_refresh_only():
    refusal = HTTPException(status_code=403, detail="Object unavailable")
    refusal.denied_object_name = "region"
    result = routes._pocket_creator_refusal_response(refusal, [], _service())
    assert result.error_type == "pocket_creator_access_revoked"
    assert result.errors == ["Pocket creator lost access to column region"]
    ordinary = routes._pocket_creator_refusal_response(refusal, [], None)
    assert ordinary.error_type != "pocket_creator_access_revoked"
    assert "region" not in " ".join(ordinary.errors)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["validate_query", "explain_query", "execute_query"])
async def test_router_entry_uses_creator_principal_and_persona(monkeypatch, entry):
    from src.api import execute_routes, planning_routes, query_execution, query_explain, query_validate

    db = SimpleNamespace()
    persona = SimpleNamespace(id=uuid4())
    creator = SimpleNamespace(email="creator@example.com", role="viewer", roles=["viewer"],
                              user_id="creator@example.com", groups=[], claims={})

    async def session(_tenant_id):
        yield db

    monkeypatch.setattr(routes._owner_db_session, "get_tenant_db", session)
    monkeypatch.setattr(routes._owner_auth_project_access, "load_authorized_model", AsyncMock())
    entry_routes = execute_routes if entry == "execute_query" else planning_routes
    monkeypatch.setattr(entry_routes, "pocket_refresh_subject", AsyncMock(return_value=(creator, persona)))
    monkeypatch.setattr(qr_persona_gate, "resolve_execution_persona", AsyncMock(side_effect=AssertionError("wrong identity")))
    handler_owner, handler_name, response = {
        "validate_query": (query_validate, "_handle_validate", routes.ValidateResponse(ok=True)),
        "explain_query": (query_explain, "_handle_explain", routes.ExplainResponse(
            route_type="source", aggregate_id=None, reason="", requested_measures=[],
            requested_dimensions=[], grain=[], query_fingerprint="",
        )),
        "execute_query": (query_execution, "_handle_execute", routes.ExecuteResponse(
            rows=[], columns=[], route_type="source", aggregate_id=None,
            execution_ms=1, bytes_processed=0, rows_returned=0,
        )),
    }[entry]
    handler = AsyncMock(return_value=response)
    monkeypatch.setattr(handler_owner, handler_name, handler)
    body = routes.ExecuteRequest(model_id=str(uuid4()), raw_query="SELECT * FROM model")

    headers = dict(
        x_simulate_principal=None, x_simulate_roles=None,
        x_simulate_groups=None, x_simulate_claims=None,
    ) if entry != "validate_query" else {}
    if entry == "execute_query":
        headers["request"] = Request({"type": "http", "headers": []})
    result = await getattr(routes, entry)(body, current_user=_service(), **headers)

    assert result == response
    kwargs = handler.await_args.kwargs
    assert kwargs["persona"] is persona
    assert kwargs["persona_id"] == str(persona.id)
    assert kwargs["principal"].user_identity == creator.email
    assert kwargs["principal"].roles == frozenset({"viewer"})


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["account_deleted", "persona_unassigned", "router_rate_limited"])
async def test_pocket_validation_distinguishes_identity_refusal_from_router_failure(monkeypatch, failure):
    creator = SimpleNamespace(email="creator@example.com", role="viewer", is_active=True)
    db = SimpleNamespace(get=AsyncMock(return_value=None if failure == "account_deleted" else creator))

    async def session(_tenant_id):
        yield db

    monkeypatch.setattr(routes._owner_db_session, "get_tenant_db", session)
    monkeypatch.setattr(routes._owner_auth_project_access, "load_authorized_model", AsyncMock())
    monkeypatch.setattr(
        pocket_refresh_identity, "resolve_execution_persona",
        AsyncMock(
            return_value=SimpleNamespace(id=uuid4(), bypass_row_security=True),
            side_effect=HTTPException(403, detail={"message": "A persona assignment is required"})
            if failure == "persona_unassigned" else None,
        ),
    )
    monkeypatch.setattr(qr_query_parameters, "_bind_query_parameters", AsyncMock(
        side_effect=HTTPException(status_code=429, detail="Rate limited"),
    ))
    body = routes.ExecuteRequest(model_id=str(uuid4()), raw_query="SELECT * FROM model")

    if failure == "router_rate_limited":
        with pytest.raises(HTTPException) as exc:
            await routes.validate_query(body, current_user=_service(uuid4()))
        assert exc.value.status_code == 503
    else:
        expected = {
            "account_deleted": "Pocket creator account was deleted or disabled",
            "persona_unassigned": "A persona assignment is required",
        }
        result = await routes.validate_query(body, current_user=_service(uuid4()))
        assert result.ok is False
        assert result.errors == [expected[failure]]
