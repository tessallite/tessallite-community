"""Project management writes, audit and alias validation against PostgreSQL."""
from types import SimpleNamespace

import httpx
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from shared.db.models import AuditEvent, Dimension, Model, ModelAliasMap, ModelVersion
from src.api import alias_map, llm_config
from src.auth.middleware import CurrentUser
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model

pytestmark = [pytest.mark.integration, pytest.mark.asyncio,
              pytest.mark.skipif(not _DB_URL, reason="scratch PostgreSQL required")]


async def test_management_validates_targets_and_audits_only_committed_changes(tenant_schema_pool, monkeypatch):
    user = SimpleNamespace(tenant_id="tenant", email="admin@example.test", raw_token=None)
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async def sessions(_tenant):
            async with factory() as db:
                yield db

        monkeypatch.setattr(alias_map, "get_tenant_db", sessions)
        monkeypatch.setattr(llm_config, "get_tenant_db", sessions)
        async with factory() as db:
            model = await _seed_model(db)
            project = (await db.get(Model, model)).project_id
            db.add(Dimension(model_id=model, name="region"))
            await db.commit()

        cfg = await llm_config.create_llm_config(project, llm_config.LLMProviderConfigCreate(
            provider="gemini", display_name="shared", model_name="example", api_key="",
            config={"use_operator": True}), user)
        assert cfg.provider == "google" and cfg.config["use_operator"] and not cfg.has_api_key
        with pytest.raises(HTTPException) as foreign:
            await llm_config.delete_llm_config(uuid4(), cfg.id, user)
        assert foreign.value.status_code == 404
        with pytest.raises(HTTPException) as bad_url:
            await llm_config.update_llm_config(project, cfg.id, llm_config.LLMProviderConfigUpdate(
                base_url="https://api.openai.com/v1"), user)
        assert bad_url.value.status_code == 400
        async def ping(_client, url, **kwargs):
            assert kwargs["params"]["project_id"] == str(project)
            if _client.timeout.read <= 30:
                raise httpx.ReadTimeout("no time for the optimizer to deliver the result")
            return httpx.Response(200, json={"ok": True, "latency_ms": 12})

        monkeypatch.setattr(httpx.AsyncClient, "post", ping)
        monkeypatch.setattr(llm_config, "system_snapshot_get", lambda key: 30)
        tested = await llm_config.test_llm_config(project, cfg.id, user)
        assert tested.success and tested.latency_ms == 12
        adhoc = llm_config.LLMConnectionTestRequest(
            provider="google", model_name="example", api_key="", config={"use_operator": True},
        )
        tested = await llm_config.test_llm_config_adhoc(project, adhoc, user)
        assert tested.success and tested.latency_ms == 12
        await llm_config.delete_llm_config(project, cfg.id, user)

        pairs = {"area": "region"}
        await alias_map.replace_alias_map(project, model, alias_map.AliasMapReplace(alias_map=pairs), user)
        for method, body in [
            (alias_map.replace_alias_map, alias_map.AliasMapReplace(alias_map={"area": "typo"})),
            (alias_map.import_alias_map, alias_map.AliasMapImport(alias_map={"area": "typo"})),
        ]:
            with pytest.raises(HTTPException) as bad_target:
                await method(project, model, body, user)
            assert bad_target.value.status_code == 400

        async with factory() as db:
            assert (await db.get(ModelAliasMap, model)).alias_map == pairs
            events = (await db.scalars(select(AuditEvent).where(AuditEvent.actor_email == user.email))).all()
            assert sorted(e.action for e in events) == ["alias_map.replace", "llm_config.create", "llm_config.delete", "llm_config.test", "llm_config.test_adhoc"]
            assert all(e.detail["project_id"] == str(project) for e in events)

        # Bug-18187: a consumer reads the published aliases over the fields its
        # persona binds; only an authoring read sees the draft map.
        region, hidden = str(uuid4()), str(uuid4())
        async with factory() as db:
            version = ModelVersion(model_id=model, version_number=1, created_by="author", snapshot_json={
                "dimensions": [{"id": region, "name": "territory"}, {"id": hidden, "name": "salary_band"}],
                "model_alias_map": {"alias_map": {"zone": "territory", "pay": "salary_band"}},
            })
            db.add(version)
            await db.flush()
            (await db.get(Model, model)).deployed_version_id = version.id
            await db.commit()
            version_id = str(version.id)
        persona = uuid4()

        async def router_surface(model_id, _user, *, persona_id, **_kwargs):
            assert persona_id in (None, str(persona))
            return {
                "model_id": model_id, "deployed_version_id": version_id, "persona_id": persona_id,
                "fact_group_id": None, "measures": [], "dimensions": [region], "hierarchies": [],
                "columns": [], "user_defined_attributes": [], "targets": [],
            }

        monkeypatch.setattr("src.api._field_surface.bound_field_surface", router_surface)
        viewer = CurrentUser(user_id="viewer", tenant_id="tenant", email="viewer@example.test", role="viewer")
        author = CurrentUser(user_id="author", tenant_id="tenant", email="author@example.test", role="tenant_admin")
        for reader, scope in ((viewer, {}), (author, {"deployed_only": True}), (author, {"persona_id": persona})):
            served = await alias_map.get_alias_map(project, model, reader, **scope)
            assert served.alias_map == {"zone": "territory"}
        assert (await alias_map.get_alias_map(project, model, author)).alias_map == pairs


@pytest.mark.parametrize("destination", ["restore", "copy", "revoked"])
async def test_operator_selection_requires_a_live_destination_grant(tenant_schema_pool, monkeypatch, destination):
    from uuid import UUID
    from shared.db.models import LLMProviderConfig, ProjectAgentConfig
    from shared.llm.adapter import build_adapter, to_llm_config
    from shared.model_snapshot.project_rehydrator import import_project, plan_project_import
    from shared.model_snapshot.project_serialiser import export_project
    from shared.semantic.model_alerts import list_open_alerts

    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as db:
            model_id = await _seed_model(db)
            model = await db.get(Model, model_id)
            model.slug = f"m_{model_id.hex[:8]}"
            project_id = model.project_id
            provider = LLMProviderConfig(
                project_id=project_id, provider="openai", display_name="Shared", model_name="example",
                config={"use_operator": True},
            )
            db.add(provider)
            await db.flush()
            db.add(ProjectAgentConfig(project_id=project_id, answer_llm_config_id=provider.id))
            await db.commit()
            bundle = await export_project(project_id, db, tenant_slug="source", sections={"agent_config", "llm_configs"})
            if destination == "revoked":
                provider.config = {}
                await db.commit()

        options = {"mode": "create", "project_slug_override": "copy"} if destination == "copy" else {"mode": "replace"}
        async with factory() as db:
            db.info["tenant_id"] = "source"
            preview = await plan_project_import(bundle, db, **options)
        async with factory() as db:
            db.info["tenant_id"] = "source"
            imported = await import_project(bundle, db, **options)
            await db.commit()
        assert preview["warnings"] == imported["warnings"]
        async with factory() as db:
            target = UUID(imported["project_id"])
            assignment = await db.scalar(select(ProjectAgentConfig).where(ProjectAgentConfig.project_id == target))
            restored = await db.get(LLMProviderConfig, assignment.answer_llm_config_id)
            assert restored.project_id == target and restored.encrypted_api_key is None
            alerts = await list_open_alerts(db, model_id=UUID(imported["id_map"]["models"][str(model_id)]))
            if destination == "restore":
                assert not imported["warnings"]
                assert build_adapter(to_llm_config(restored)).config.api_key == "unused"
            else:
                warning, = imported["warnings"]
                assert warning.code == "project_import.operator_key_unavailable"
                assert any(a.category == "import" and a.detail == warning.detail for a in alerts)
                with pytest.raises(ValueError, match="No API key"):
                    build_adapter(to_llm_config(restored))
