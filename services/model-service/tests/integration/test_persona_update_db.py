"""Persona PATCH guards evaluate the same permissions that are committed."""
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from starlette.requests import Request

from shared.db.model_lock import acquire_model_definition_lock
from shared.auth.middleware import CurrentUser, get_current_user
from shared.db.models import (
    AuditEvent, Dimension, HierarchyDefinition, Measure, Model, Persona, UserAccessBinding,
)
from shared.model_snapshot.rehydrator import _insert_personas
from shared.model_snapshot.serialiser import snapshot_model
from shared.schemas.pydantic_models import PersonaUpdate
from src.api import dimensions, hierarchies, measures, personas
from src.api.personas import _resolve_object, update_persona
from src.auth import rbac

from .test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no DB URL configured"),
]

_KINDS = ("measure", "dimension", "hierarchy")
_USER = SimpleNamespace(tenant_id="isolated", email="modeller@example.test")


def _field(kind, model_id, name):
    if kind == "measure":
        return Measure(id=uuid4(), model_id=model_id, name=name, measure_type="calculated", expression="1")
    if kind == "dimension":
        return Dimension(id=uuid4(), model_id=model_id, name=name, calc_expression="1")
    return HierarchyDefinition(id=uuid4(), model_id=model_id, name=name, type="explicit")


async def _seed(db, kind):
    model_id = await _seed_model(db)
    model = await db.get(Model, model_id)
    await acquire_model_definition_lock(db, model_id)
    item = _field(kind, model_id, "Included")
    db.add(item)
    persona = Persona(
        id=uuid4(), model_id=model_id, name="Analyst", slug="analyst",
        **{f"included_{kind}_ids": [str(item.id)]}, audience_roles=["analyst"],
    )
    db.add(persona)
    await db.commit()
    return model, persona


@pytest.mark.parametrize("kind, api", [
    ("measure", measures), ("dimension", dimensions), ("hierarchy", hierarchies),
])
async def test_deleting_last_allowed_field_keeps_remaining_fields_unavailable(
    tenant_schema_pool, monkeypatch, kind, api,
):
    """Confirmed deletion preserves denial of access.

    Covers Bug-19216, Bug-19220, Bug-19242, Bug-19266 and Bug-19296.
    """
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            model, persona = await _seed(db, kind)
            included_field = f"included_{kind}_ids"
            target = UUID(getattr(persona, included_field)[0])
            other = _field(kind, model.id, "Excluded")
            await acquire_model_definition_lock(db, model.id)
            db.add(other)
            await db.commit()

            async def tenant_db(_tenant_id):
                async with factory() as session:
                    yield session

            monkeypatch.setattr(api, "get_tenant_db", tenant_db)
            monkeypatch.setattr(api, "acquire_model_definition_lock", acquire_model_definition_lock)
            delete = getattr(api, f"delete_{kind}")
            args = (model.project_id, model.id, target)
            persona_id, other_id = persona.id, other.id
            kwargs = {"current_user": _USER}
            if kind != "hierarchy":
                for headers in ([], [(b"x-impact-acknowledged", b"true")]):
                    request = Request({"type": "http", "headers": headers})
                    with pytest.raises(HTTPException) as warning:
                        await delete(*args, request=request, **kwargs)
                    assert warning.value.status_code == 409
                    assert warning.value.detail["code"] == "IMPACT_ACKNOWLEDGEMENT_REQUIRED"
                impact = warning.value.detail["impact"]
                assert impact["target"]["object_id"] == str(target)
                analysis_id = impact["analysis_id"]
                kwargs["request"] = Request({
                    "type": "http", "headers": [(b"x-impact-acknowledged", analysis_id.encode("ascii"))],
                })
            await delete(*args, **kwargs)

            async with factory() as check:
                stored = await check.get(Persona, persona_id)
                assert await check.get(type(other), target) is None
                assert await check.get(type(other), other_id) is not None
                assert getattr(stored, included_field) == []
                assert getattr(stored, f"no_{kind}_access") is True
                assert (await _resolve_object(check, stored, kind, other_id))[0] is False


async def _patch(db, model, persona, fields):
    async def tenant_db(_tenant_id):
        yield db

    with (
        patch("src.api.personas.get_tenant_db", tenant_db),
        patch("src.api.personas.acquire_model_definition_lock", acquire_model_definition_lock),
    ):
        return await update_persona(
            model.project_id, model.id, persona.id, PersonaUpdate(**fields), current_user=_USER,
        )


async def test_persona_access_policy_is_explicit_and_survives_persona_deletion(
    tenant_schema_pool, monkeypatch,
):
    """Exercise persona policy and explicit restoration of Technical access (Bug-18068)."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        modeller = CurrentUser("modeller@example.test", "isolated", "modeller@example.test", role="member")
        viewer = CurrentUser("viewer@example.test", "isolated", "viewer@example.test", role="member")
        tenant_admin = CurrentUser("admin@example.test", "isolated", "admin@example.test", role="tenant_admin")
        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = (await db.get(Model, model_id)).project_id
            await acquire_model_definition_lock(db, model_id)
            technical = await personas.seed_technical_persona(db, model_id)
            technical.includes_hidden_columns = False
            technical_id = technical.id
            db.add_all([
                UserAccessBinding(user_identity=user.user_id, project_id=project_id,
                                  model_id=model_id, role=role, source="manual")
                for user, role in ((modeller, "modeler"), (viewer, "viewer"))
            ])
            await db.commit()

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        monkeypatch.setattr(personas, "get_tenant_db", tenant_db)
        monkeypatch.setattr(personas, "acquire_model_definition_lock", acquire_model_definition_lock)
        monkeypatch.setattr(rbac, "get_tenant_db", tenant_db)
        app = FastAPI()
        app.include_router(personas.router)
        user = viewer
        app.dependency_overrides[get_current_user] = lambda: user
        root = f"/projects/{project_id}/models/{model_id}/personas"
        policy = root + "/access-policy"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            technical_path = f"{root}/{technical_id}"
            enable_hidden = {"includes_hidden_columns": True}
            assert (await client.put(policy, json={"require_persona": True})).status_code == 403
            assert (await client.patch(technical_path, json=enable_hidden)).status_code == 403
            user = modeller
            assert (await client.get(policy)).json() == {"require_persona": False, "can_edit": True}
            renamed = await client.patch(technical_path, json={"description": "Built in"})
            assert renamed.status_code == 200, renamed.text
            assert (await client.get(policy)).json() == {"require_persona": False, "can_edit": True}

            created = await client.post(root, json={"slug": "analyst", "name": "Analyst",
                                                    "audience_roles": ["analyst"]})
            assert created.status_code == 201, created.text
            analyst_id = created.json()["id"]
            persona = f"{root}/{analyst_id}"
            listed = await client.get(root)
            assert listed.status_code == 200, listed.text
            before = {item["id"]: item for item in listed.json()}
            assert before[str(technical_id)]["includes_hidden_columns"] is False
            assert before[str(technical_id)]["can_enable_hidden_columns"] is True
            assert before[analyst_id]["can_enable_hidden_columns"] is False
            assert (await client.patch(persona, json=enable_hidden)).status_code == 422
            restored = await client.patch(technical_path, json=enable_hidden)
            assert restored.status_code == 200, restored.text
            listed = await client.get(root)
            assert listed.status_code == 200, listed.text
            after = {item["id"]: item for item in listed.json()}
            assert after[str(technical_id)]["includes_hidden_columns"] is True
            assert after[str(technical_id)]["can_enable_hidden_columns"] is False
            assert after[analyst_id]["includes_hidden_columns"] is False
            assert (await client.get(policy)).json() == {"require_persona": True, "can_edit": True}
            user = viewer
            assert (await client.put(policy, json={"require_persona": False})).status_code == 403
            user = tenant_admin
            assert (await client.put(policy, json={"require_persona": False})).status_code == 403
            audience = await client.get(root, params={"for_audience": "true"})
            assert audience.status_code == 200, audience.text
            assert audience.json() == []
            assert (await client.get(policy)).json() == {"require_persona": True, "can_edit": False}
            user = modeller
            assert (await client.put(policy, json={"require_persona": False})).status_code == 200
            assert (await client.get(policy)).json() == {"require_persona": False, "can_edit": True}
            assert (await client.patch(persona, json={"description": "Business view"})).status_code == 200
            assert (await client.delete(persona)).status_code == 204
            assert (await client.get(policy)).json() == {"require_persona": True, "can_edit": True}

            assert (await client.put(policy, json={"require_persona": False})).status_code == 200
            async with factory.begin() as db:
                await acquire_model_definition_lock(db, model_id)
                await _insert_personas(model_id, {"personas": [
                    {"slug": "finance", "name": "Finance", "audience_roles": ["finance"]},
                ]}, db)
            assert (await client.get(policy)).json() == {"require_persona": True, "can_edit": True}

        async with factory() as db:
            restored_event = (await db.scalars(select(AuditEvent).where(
                AuditEvent.target_id == technical_id,
                AuditEvent.action == "security.persona_update",
            ))).one()
            assert restored_event.actor_email == modeller.email
            assert restored_event.detail["changed_fields"] == ["includes_hidden_columns"]
            assert restored_event.detail["widens_access"] is True
            snapshot = await snapshot_model(model_id, db)
            assert "require_persona" not in snapshot["model"]
            clears = (await db.scalars(select(AuditEvent).where(
                AuditEvent.target_id == model_id, AuditEvent.action == "security.persona_access_policy_update",
            ))).all()
            assert len(clears) == 2
            assert all(event.actor_email == modeller.email and event.detail == {
                "before": True, "require_persona": False,
            } for event in clears)


@pytest.mark.parametrize("kind", _KINDS)
async def test_null_final_include_and_empty_audience_commit_together(tenant_schema_pool, kind):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            model, persona = await _seed(db, kind)
            field = f"included_{kind}_ids"
            response = await _patch(db, model, persona, {field: None, "audience_roles": []})
            assert getattr(response, field) == [] and response.audience_roles == []
            async with factory() as check:
                stored = await check.get(Persona, persona.id)
                assert getattr(stored, field) == [] and stored.audience_roles == []
                event = (await check.scalars(select(AuditEvent).where(
                    AuditEvent.target_id == persona.id, AuditEvent.action == "security.persona_update",
                ))).one()
                assert set(event.detail["changed_fields"]) == {field, "audience_roles"}


@pytest.mark.parametrize("kind", _KINDS)
async def test_omitted_include_stays_restricted_and_prevents_empty_audience(tenant_schema_pool, kind):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            model, persona = await _seed(db, kind)
            field = f"included_{kind}_ids"
            before = list(getattr(persona, field))
            with pytest.raises(HTTPException) as refused:
                await _patch(db, model, persona, {"audience_roles": []})
            assert refused.value.status_code == 422
            assert refused.value.detail["error_code"] == "PERSONA_EMPTY_AUDIENCE_NARROWING"
            async with factory() as check:
                stored = await check.get(Persona, persona.id)
                assert getattr(stored, field) == before and stored.audience_roles == ["analyst"]


@pytest.mark.parametrize("kind", _KINDS)
async def test_null_denial_flag_keeps_its_committed_value(tenant_schema_pool, kind):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            model, persona = await _seed(db, kind)
            field = f"no_{kind}_access"
            await acquire_model_definition_lock(db, model.id)
            setattr(persona, field, True)
            await db.commit()
            response = await _patch(db, model, persona, {field: None})
            assert getattr(response, field) is True
            async with factory() as check:
                assert getattr(await check.get(Persona, persona.id), field) is True
