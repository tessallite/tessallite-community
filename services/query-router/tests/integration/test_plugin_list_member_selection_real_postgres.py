"""Governed plugin filters keep SQL NULL, empty text and literal text distinct.

The Excel list-aware analytical functions translate a spilled SQL Named List
member into the plugin filter vocabulary: SQL NULL uses IS NULL, empty text and
literal text use equality or IN membership. This test runs those governed
predicates through the real plugin endpoint and PostgreSQL source and asserts
the known measure value for each of the five members.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from jose import jwt
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.auth import middleware
from shared.config.settings import get_settings
from shared.db import session
from shared.db.models import LocalUser, UserAccessBinding
from shared.tests.named_set_boundary import named_set_model
from shared.tests.real_pg import registered_tenant_authority, require_real_pg_urls
from src.api import plugin
from src.semantic.snapshot_resolver import reset_request_pins

pytestmark = [
    pytest.mark.integration, pytest.mark.asyncio,
    pytest.mark.real_snapshot_resolver, pytest.mark.real_population_resolvers,
]

_LITERAL_RESERVED = "~TessalliteKey:v1:~n:bnVsbA"
_FACTS = [
    (None, "North", 10),
    ("", "North", 20),
    ("NULL", "North", 30),
    ("US", "North", 40),
    (_LITERAL_RESERVED, "North", 99),
]


async def test_plugin_list_member_filters_return_each_member_value(monkeypatch):
    url, = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    tenant = "plugin-list-selection"
    email = "list-selector@example.test"
    account_id = uuid.uuid4()
    settings = get_settings()
    token = jwt.encode({
        "sub": email,
        "account_id": str(account_id),
        "tenant_id": tenant,
        "role": "member",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    }, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)

    async with (
        named_set_model(aggregation="sum", facts=_FACTS) as config,
        registered_tenant_authority(url, monkeypatch, tenant_id=tenant),
    ):
        engine = create_async_engine(
            url, connect_args={"server_settings": {"search_path": config["schema"]}},
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as db:
                db.add(LocalUser(
                    id=account_id, username=email, email=email,
                    role="member", hashed_password="unused",
                ))
                db.add(UserAccessBinding(
                    user_identity=email, role="model_viewer", project_id=uuid.UUID(config["project_id"]),
                ))

            async def tenant_db(tenant_id):
                assert tenant_id == tenant
                async with factory() as db:
                    db.info["tenant_id"] = tenant_id
                    reset_request_pins()
                    yield db

            monkeypatch.setattr(session, "get_tenant_db", tenant_db)
            monkeypatch.setattr(middleware, "get_tenant_db", tenant_db)
            monkeypatch.setattr(plugin, "get_tenant_db", tenant_db)
            app = FastAPI()
            app.include_router(plugin.router)

            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                async def ask(*, filters=None, dimensions=None):
                    body = {
                        "project_id": config["project_id"],
                        "model_id": config["model_id"],
                        "measures": ["value"],
                    }
                    if filters is not None:
                        body["filters"] = filters
                    if dimensions is not None:
                        body["dimensions"] = dimensions
                    response = await client.post(
                        "/api/v1/plugin/execute", json=body,
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    assert response.status_code == 200, response.text
                    return response.json()["data"]

                selected = {
                    "SQL NULL": await ask(filters=[{"dimension": "customer", "operator": "is_null"}]),
                    "empty text": await ask(filters=[
                        {"dimension": "customer", "operator": "eq", "values": [""]},
                    ]),
                    "literal NULL": await ask(filters=[
                        {"dimension": "customer", "operator": "eq", "values": ["NULL"]},
                    ]),
                    "literal US": await ask(filters=[
                        {"dimension": "customer", "operator": "eq", "values": ["US"]},
                    ]),
                    "literal reserved prefix": await ask(filters=[
                        {"dimension": "customer", "operator": "eq", "values": [_LITERAL_RESERVED]},
                    ]),
                }
                assert {name: rows[0]["value"] for name, rows in selected.items()} == {
                    "SQL NULL": 10,
                    "empty text": 20,
                    "literal NULL": 30,
                    "literal US": 40,
                    "literal reserved prefix": 99,
                }

                grouped = await ask(
                    dimensions=["customer"],
                    filters=[{
                        "dimension": "customer", "operator": "in",
                        "values": ["", "NULL", "US", _LITERAL_RESERVED],
                    }],
                )
                assert {row["customer"]: row["value"] for row in grouped} == {
                    "": 20,
                    "NULL": 30,
                    "US": 40,
                    _LITERAL_RESERVED: 99,
                }
        finally:
            await engine.dispose()
