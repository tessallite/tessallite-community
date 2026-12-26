"""Real-PostgreSQL proof for Bug-9377: simultaneous first-ever SSO saves.

``SELECT ... FOR UPDATE`` locks nothing while no ``sso.config`` row exists, so
two concurrent first saves could each merge onto an empty overlay and the
second ``INSERT ... ON CONFLICT DO UPDATE`` would overwrite the first. The
per-tenant advisory lock serialises them, so the second save merges onto the
first. Only real PostgreSQL can show the interleaving; this suite skips unless
an approved disposable PostgreSQL URL is supplied.

Run:
    cd tessallite/services/model-service
    TESSALLITE_TESTING=1 \
    TESSALLITE_VERSIONING_DB_URL=postgresql+asyncpg://user:pw@localhost:5432/db \
      pytest tests/integration/test_bug9377_sso_first_save_concurrency_db.py -v
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from shared.auth.middleware import CurrentUser
from shared.db.models import TenantSetting
from src.api import sso

from tests.integration.test_versioning_consistency_db import (  # noqa: E402
    _DB_URL,
    _isolated_schema,
)

pytestmark = [pytest.mark.integration]


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no disposable versioning DB URL configured")
async def test_concurrent_first_saves_keep_both_sections(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        admin = CurrentUser(
            user_id="sso-admin",
            tenant_id="disposable-sso-tenant",
            email="sso-admin@example.com",
        )

        async def _tenant_db(_tenant_id):
            async with factory() as session:
                yield session

        oidc_only = {"oidc": {
            "issuer": "https://issuer.example", "client_id": "cid", "client_secret": "tenant-secret",
        }}
        saml_only = {"saml": {"idp_metadata_url": "https://idp.example/meta"}}

        with (
            patch("src.api.sso.get_tenant_db", _tenant_db),
            patch("src.api.sso.audit_required", new=AsyncMock()),
        ):
            await asyncio.gather(
                sso.put_sso_config(oidc_only, admin),
                sso.put_sso_config(saml_only, admin),
            )

        async with factory() as verify:
            row = (
                await verify.execute(
                    select(TenantSetting).where(TenantSetting.key == sso.SSO_CONFIG_KEY)
                )
            ).scalar_one()
        stored = row.value_json
        assert stored["oidc"].get("issuer") == "https://issuer.example", (
            f"Bug-9377: the OIDC half of a concurrent first save was lost: {stored}"
        )
        assert stored["saml"].get("idp_metadata_url") == "https://idp.example/meta", (
            f"Bug-9377: the SAML half of a concurrent first save was lost: {stored}"
        )
