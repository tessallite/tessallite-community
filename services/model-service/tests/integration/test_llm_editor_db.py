"""Exercise project credential selection against persisted configurations."""
import json
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from shared.db.models import LLMProviderConfig, Project
from shared.llm.adapter import LLMConfig, build_adapter, to_llm_config
from shared.llm.providers import openai_compat
from shared.schemas.pydantic_models import LLMConnectionTestRequest, LLMProviderConfigUpdate
from shared.security.credential_crypto import encrypt_str
from src.api import llm_config as routes
from src.auth.middleware import CurrentUser
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [pytest.mark.integration, pytest.mark.asyncio,
              pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")]


async def test_edit_and_probe_are_bound_to_project_provider_and_address(monkeypatch, tenant_schema_pool):
    project, other, config_id = uuid4(), uuid4(), uuid4()
    user = CurrentUser(user_id="admin@x", tenant_id="t", email="admin@x", role="tenant_admin")
    address = "https://api.deepseek.com/v1/custom"
    default = "https://api.openai.com/v1"
    original = encrypt_str("original-key")
    calls = []

    async def intercept(request):
        data = json.loads(request.content)
        if request.url.path.endswith("/llm/test-adhoc"):
            # Substitute only the internal HTTP hop. Run the real provider adapter.
            adapter = build_adapter(LLMConfig(display_name="probe", **data))
            return httpx.Response(200, json=await adapter.test())
        calls.append((str(request.url), data["model"], request.headers["Authorization"]))
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(intercept), **kw))
    monkeypatch.setattr(routes, "system_snapshot_get", lambda _: 10)
    monkeypatch.setattr(openai_compat, "system_snapshot_get", lambda _: {"openai": default})

    async with _isolated_schema(tables=("projects", "llm_provider_configs", "audit_events"), pool=tenant_schema_pool) as (factory, _):
        async def sessions(tenant_id):
            assert tenant_id == user.tenant_id
            async with factory() as db:
                yield db

        monkeypatch.setattr(routes, "get_tenant_db", sessions)
        async with factory() as db:
            for pid in (project, other):
                db.add(Project(id=pid, slug=str(pid), display_name="P"))
            await db.flush()
            db.add(LLMProviderConfig(
                id=config_id, project_id=project, provider="deepseek", base_url=address,
                model_name="initial", display_name="Primary", encrypted_api_key=original,
            ))
            await db.commit()

        async def stored():
            async with factory() as db:
                return await db.get(LLMProviderConfig, config_id)

        async def save(**changes):
            return await routes.update_llm_config(project, config_id, LLMProviderConfigUpdate(**changes), user)

        proposal = LLMConnectionTestRequest(
            stored_config_id=config_id, provider="deepseek", base_url=address, model_name="edited",
        )
        for changes in (
            {"provider": "openai", "base_url": None}, {"provider": "openai"},
            {"base_url": None}, {"provider": "openai", "api_key": "  "},
            {"provider": "openai", "api_key": None},
        ):
            with pytest.raises(HTTPException) as exc:
                await save(**changes)
            assert exc.value.status_code == 400
        for pid, changes, status in (
            (other, {}, 404), (project, {"provider": "openai"}, 400),
            (project, {"base_url": None}, 400), (project, {"api_key": "ambiguous"}, 400),
        ):
            with pytest.raises(HTTPException) as exc:
                await routes.test_llm_config_adhoc(pid, proposal.model_copy(update=changes), user)
            assert exc.value.status_code == status
        assert not calls
        response = await routes.test_llm_config_adhoc(project, proposal, user)
        assert response.success and "original-key" not in response.model_dump_json()
        assert calls == [(address + "/chat/completions", "edited", "Bearer original-key")]
        row = await stored()
        assert (row.provider, row.base_url, row.model_name, row.encrypted_api_key) == (
            "deepseek", address, "initial", original,
        )
        await save(base_url=None, api_key="default-key")
        assert (await stored()).base_url is None
        await save(base_url=address, api_key="original-key")
        original = (await stored()).encrypted_api_key
        await save(model_name="edited")
        assert (await stored()).encrypted_api_key == original
        # No output limit is the default; a limit can be set and cleared again.
        limits = [(await stored()).max_tokens]
        for limit in (4096, None):
            await save(max_tokens=limit)
            limits.append((await stored()).max_tokens)
        assert limits == [None, 4096, None]
        await save(provider="openai", api_key="replacement-key")
        row = await stored()
        assert row.provider == "openai" and row.base_url is None
        assert (await build_adapter(to_llm_config(row)).test())["ok"]
        assert calls[1:] == [(default + "/chat/completions", "edited", "Bearer replacement-key")]

        proposal = proposal.model_copy(update={"provider": "openai", "base_url": None})
        async with factory() as db:
            record = await db.get(LLMProviderConfig, config_id)
            record.encrypted_api_key = b"unreadable"
            await db.commit()
        with pytest.raises(HTTPException) as exc:
            await routes.test_llm_config_adhoc(project, proposal, user)
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            await save(model_name="unverified")
        assert exc.value.status_code == 400
        assert len(calls) == 2

        monkeypatch.setattr(routes, "service_account_auth_allowed", lambda: True)
        await save(provider="google", config={
            "google_mode": "vertex_ai", "google_project": "p", "google_location": "global",
        })
        assert (await stored()).encrypted_api_key is None
        with pytest.raises(HTTPException) as exc:
            await save(config={})
        assert exc.value.status_code == 400
