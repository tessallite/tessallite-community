"""Run the model-service consumer in its own import namespace against real PG."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import uuid

import httpx
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

service_root = Path(__file__).resolve().parents[3] / "model-service"
sys.path.insert(0, str(service_root))
sys.path.insert(1, str(service_root.parents[1]))


async def consume(data):
    from src.api import _field_surface, field_compatibility
    from src.auth.middleware import CurrentUser

    engine = create_async_engine(os.environ["TESSALLITE_VERSIONING_DB_URL"])
    schema = data["schema"]
    assert schema.replace("_", "").isalnum()
    @event.listens_for(engine.sync_engine, "checkout")
    def search_path(connection, _record, _proxy):
        cursor = connection.cursor()
        cursor.execute(f'SET search_path TO "{schema}"')
        cursor.close()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async def tenant_db(_tenant):
        async with factory() as db:
            yield db
    field_compatibility.get_tenant_db = tenant_db
    client_type = httpx.AsyncClient
    requests = []
    def reply(request):
        requests.append(request)
        return httpx.Response(200, json=data["surface"])
    def client(*args, **kwargs):
        return client_type(*args, **kwargs, transport=httpx.MockTransport(reply))
    _field_surface.httpx.AsyncClient = client
    user = CurrentUser(user_id="field-compat-user", tenant_id="field-compat-tenant",
                       email="analyst@fieldcompat.test", role="tenant_admin", raw_token="field-compat-token")
    surface = data["surface"]
    try:
        result = await field_compatibility.get_field_compatibility(
            project_id=uuid.UUID(data["project"]), model_id=uuid.UUID(surface["model_id"]),
            persona_id=uuid.UUID(surface["persona_id"]) if surface["persona_id"] else None,
            fact_group_id=uuid.UUID(surface["fact_group_id"]) if surface["fact_group_id"] else None,
            measure_ids=None, dimension_ids=None, field_surface_only=False,
            context_dimension_ids=None, filter_dimension_ids=None, measure_filters=None,
            model_persona=None, model_fact_group=None, expected_deployed_version_id=None,
            current_user=user, _=None,
        )
        assert len(requests) == 1
        assert requests[0].headers["authorization"] == "Bearer field-compat-token"
        return result
    finally:
        await engine.dispose()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(consume(json.load(sys.stdin)))))
