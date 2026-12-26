"""Persona decision 4 (owner, 2026-09-23): a Modeller sees everything.

A project Modeller defaults to the model's Technical persona (hidden columns
included) unless they deliberately select another persona. Their binding can
apply to the project or to the model itself.
Resolved by ``shared.security.persona_resolver.resolve_effective_persona`` on
real PostgreSQL, so the binding and persona queries are the ones production runs.
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI, HTTPException

import pytest

from tests.integration.test_versioning_consistency_db import (
    _DB_URL,
    _isolated_schema,
    _seed_model,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]

USER = "modeller@example.com"

_TABLES = (
    "personas", "persona_tag_restrictions", "persona_users", "data_tag_columns", "user_access_bindings",
    "measures", "dimensions",
    # 2.0: the Persona listing reads each Persona's project Audience link.
    "project_personas", "project_persona_model_scopes",
)


def _user(role: str = "member"):
    from shared.auth.middleware import CurrentUser

    return CurrentUser(user_id=USER, tenant_id="t", email=USER, role=role)


async def _seed(s, *, technical: bool = True):
    from shared.db.models import Model, Persona

    model_id = await _seed_model(s)
    project_id = (await s.get(Model, model_id)).project_id
    personas = {}
    if technical:
        personas["technical"] = Persona(
            model_id=model_id, name="Technical", slug="technical",
            description="all columns", included_measure_ids=[],
            included_dimension_ids=[], included_hierarchy_ids=[],
            audience_roles=["model_technical"], default_filters={},
            bypass_row_security=False, is_builtin_technical=True, includes_hidden_columns=True,
        )
    personas["analyst"] = Persona(
        model_id=model_id, name="Analyst", slug="analyst", description="",
        included_measure_ids=[], included_dimension_ids=[],
        included_hierarchy_ids=[], audience_roles=[], default_filters={},
        bypass_row_security=False, includes_hidden_columns=False,
    )
    for p in personas.values():
        s.add(p)
    await s.flush()
    return model_id, project_id, personas


def _bind(s, *, role, project_id, model_id=None):
    from shared.db.models import UserAccessBinding

    s.add(UserAccessBinding(
        user_identity=USER, role=role, project_id=project_id, model_id=model_id,
        source="manual",
    ))


async def _resolve(s, model_id, *, role="member", requested=None):
    from shared.security.persona_resolver import resolve_effective_persona

    return await resolve_effective_persona(
        s, current_user=_user(role), model_id=model_id,
        requested_persona_id=requested,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("binding_role", ["modeler", "admin"])
async def test_project_modeller_defaults_to_technical(tenant_schema_pool, binding_role):
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        async with factory() as s:
            model_id, project_id, personas = await _seed(s)
            _bind(s, role=binding_role, project_id=project_id)
            await s.flush()
            persona = await _resolve(s, model_id)
        assert persona is not None and persona.id == personas["technical"].id


@pytest.mark.asyncio
async def test_model_scoped_modeller_binding_defaults_to_technical(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        async with factory() as s:
            model_id, project_id, personas = await _seed(s)
            _bind(s, role="modeler", project_id=project_id, model_id=model_id)
            await s.flush()
            persona = await _resolve(s, model_id)
        assert persona.id == personas["technical"].id


@pytest.mark.asyncio
async def test_modeller_on_another_project_does_not_get_technical(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        async with factory() as s:
            model_id, _project_id, personas = await _seed(s)
            other_model = await _seed_model(s)
            from shared.db.models import Model
            other_project = (await s.get(Model, other_model)).project_id
            _bind(s, role="modeler", project_id=other_project)
            await s.flush()
            persona = await _resolve(s, model_id)
        # The ordinary rule applies: the empty-audience Analyst persona is the
        # caller's only assignment; the Technical view is not granted.
        assert persona is not None and persona.id == personas["analyst"].id


@pytest.mark.asyncio
async def test_viewer_binding_on_the_model_wins_over_project_modeller(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        async with factory() as s:
            model_id, project_id, personas = await _seed(s)
            _bind(s, role="modeler", project_id=project_id)
            _bind(s, role="viewer", project_id=project_id, model_id=model_id)
            await s.flush()
            persona = await _resolve(s, model_id)
        assert persona.id == personas["analyst"].id


@pytest.mark.asyncio
async def test_modeller_deliberate_pick_is_honoured(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        async with factory() as s:
            model_id, project_id, personas = await _seed(s)
            _bind(s, role="modeler", project_id=project_id)
            await s.flush()
            persona = await _resolve(s, model_id, requested=personas["analyst"].id)
        assert persona.id == personas["analyst"].id


@pytest.mark.asyncio
async def test_unbound_modeller_role_uses_the_business_persona(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        async with factory() as s:
            model_id, _project_id, personas = await _seed(s)
            persona = await _resolve(s, model_id, role="modeler")
        assert persona.id == personas["analyst"].id


@pytest.mark.asyncio
async def test_modeller_on_a_model_without_technical_persona_keeps_prior_rule(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        async with factory() as s:
            model_id, project_id, personas = await _seed(s, technical=False)
            _bind(s, role="modeler", project_id=project_id)
            await s.flush()
            persona = await _resolve(s, model_id)
        assert persona.id == personas["analyst"].id


@pytest.mark.asyncio
async def test_viewer_is_unchanged(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        async with factory() as s:
            model_id, project_id, personas = await _seed(s)
            _bind(s, role="viewer", project_id=project_id)
            await s.flush()
            persona = await _resolve(s, model_id)
        assert persona.id == personas["analyst"].id
        assert uuid.UUID(str(persona.id)) != personas["technical"].id


@pytest.mark.asyncio
@pytest.mark.parametrize("model_wide_viewer", [False, True])
async def test_audience_listing_reflects_modeller_binding_scope(tenant_schema_pool, model_wide_viewer):
    """The gateway describes the base relation from the listing's flag, so a
    project Modeller's listing carries the Technical persona (even though its
    audience is model_technical) and marks it as the default."""
    from unittest.mock import patch

    from shared.db.models import Persona
    from src.api.personas import list_personas

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        async with factory() as s:
            model_id, project_id, personas = await _seed(s)
            _bind(s, role="modeler", project_id=project_id)
            if model_wide_viewer:
                _bind(s, role="viewer", project_id=project_id, model_id=model_id)
            restricted = Persona(
                model_id=model_id, name="Finance", slug="finance",
                audience_roles=["finance"], default_filters={},
            )
            s.add(restricted)
            await s.flush()

            async def _db(_tenant):
                yield s

            with patch("src.api.personas.get_tenant_db", _db):
                listed = await list_personas(
                    project_id, model_id, for_audience=True, current_user=_user(),
                    admitted_role="viewer" if model_wide_viewer else "modeler",
                )
            if model_wide_viewer:
                assert {r.id for r in listed} == {personas["analyst"].id}
                with pytest.raises(HTTPException) as refused:
                    await _resolve(s, model_id, requested=restricted.id)
                assert refused.value.status_code == 403
            else:
                assert {r.id for r in listed} == {p.id for p in personas.values()} | {restricted.id}
                assert (await _resolve(s, model_id, requested=restricted.id)).id == restricted.id
            default = personas["analyst" if model_wide_viewer else "technical"]
            assert [r.id for r in listed if r.applies_by_default] == [default.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining_groups", [[], ["viewer", "consumer"]])
async def test_returning_sso_user_loses_the_technical_grant(
    monkeypatch, remaining_groups,
):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from shared.auth import browser_logout, middleware
    from shared.auth.backend import UserIdentity
    from shared.auth.jwt import decode_access_token
    from shared.auth.project_access import effective_binding_role
    from shared.db.models import BrowserSession, IdpGroupRoleMapping
    from src.api import auth, personas as persona_api, sso
    from src.auth import rbac

    tables = _TABLES + (
        "local_users", "idp_group_role_mappings", "project_settings", "tenant_settings",
        "row_security_rules", "audit_events", "browser_sessions",
    )
    async with (
        _isolated_schema(tables=tables) as (factory, _),
        _isolated_schema(tables=()) as (system_base, system_schema),
    ):
        system_engine = system_base.kw["bind"].execution_options(
            schema_translate_map={"tess_system": system_schema},
        )
        async with system_engine.begin() as conn:
            await conn.run_sync(BrowserSession.__table__.create, checkfirst=True)
        system_factory = async_sessionmaker(system_engine, expire_on_commit=False)

        async def system_db():
            async with system_factory() as db:
                yield db

        monkeypatch.setattr(browser_logout, "get_system_db", system_db)
        async with factory() as db:
            model_id, project_id, personas = await _seed(db)
            _bind(db, role="viewer", project_id=project_id, model_id=model_id)
            db.add_all([
                IdpGroupRoleMapping(idp_group_name="technical", role="model_technical"),
                IdpGroupRoleMapping(idp_group_name="viewer", role="viewer"),
                IdpGroupRoleMapping(idp_group_name="consumer", project_id=project_id, role="model_viewer"),
                IdpGroupRoleMapping(idp_group_name="viewer", project_id=project_id, role="viewer"),
            ])
            await db.commit()

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        @asynccontextmanager
        async def overlay(_tenant):
            yield

        identity = UserIdentity(
            email=USER, display_name="Modeller", source_backend="oidc", raw_claims={},
            groups=["technical", "viewer", "consumer"], groups_claim_present=True,
        )
        monkeypatch.setattr(sso, "consume_state", AsyncMock(return_value=("acme", "nonce", None, "verifier")))
        exchange = AsyncMock(return_value=identity)
        monkeypatch.setattr(sso, "exchange_code", exchange)
        monkeypatch.setattr(sso, "tenant_sso_overlay", overlay)
        # The fixture tenant is active; it has no row in the shared registry.
        monkeypatch.setattr("src.api.auth.require_active_tenant", AsyncMock())
        for module in (sso, middleware, persona_api, rbac, browser_logout):
            monkeypatch.setattr(module, "get_tenant_db", tenant_db)

        app = FastAPI()
        # The directory check main.py installs: this service owns it.
        app.state.require_directory_account = auth.require_directory_account
        app.include_router(sso.router)
        app.include_router(persona_api.router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test",
        ) as client:
            async def login():
                response = await client.get("/auth/oidc/callback?code=code&state=state")
                assert response.status_code == 302, response.text
                csrf = response.cookies[browser_logout.CSRF_COOKIE]
                return response.cookies[browser_logout.access_cookie(browser_logout.session_id(csrf))]

            async def available_personas(token):
                return await client.get(
                    f"/projects/{project_id}/models/{model_id}/personas?for_audience=true",
                    headers={"Authorization": f"Bearer {token}"},
                )

            old_token = await login()
            initial = await available_personas(old_token)
            assert initial.status_code == 200, initial.text
            assert [p["id"] for p in initial.json() if p["applies_by_default"]] == [
                str(personas["technical"].id),
            ]
            async with factory() as db:
                assert await effective_binding_role(db, USER, project_id=project_id) == "model_viewer"

            exchange.return_value = replace(identity, groups=[], groups_claim_present=False)
            assert decode_access_token(await login())["role"] == "model_technical"

            exchange.return_value = replace(identity, groups=remaining_groups)
            new_token = await login()
            assert decode_access_token(new_token)["role"] == "viewer"
            assert decode_access_token(new_token)["token_version"] > decode_access_token(old_token)["token_version"]
            assert (await available_personas(old_token)).status_code == 401
            current = await available_personas(new_token)
            assert current.status_code == 200, current.text
            assert [p["id"] for p in current.json()] == [str(personas["analyst"].id)]
