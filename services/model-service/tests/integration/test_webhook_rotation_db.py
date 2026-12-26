"""Rotate stored credentials, and retry webhook snapshots, using a real tenant transaction."""
import base64
import hmac
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import select

from shared.config.settings import get_settings
from shared.db.models import (
    AuditEvent,
    PhysicalCleanupTask,
    Project,
    ProjectAgentConfig,
    ProjectSetting,
    TenantSetting,
    WebhookDelivery,
    WebhookEndpoint,
)
from shared.physical_cleanup import _detached_connection
from shared.security.credential_crypto import decrypt_json, decrypt_str, encrypt_json, encrypt_str
from shared.webhooks import dispatcher
from src.api import admin
from src.api.git_settings import GitSettingsWrite, _merged, resolve_git_remote
from src.auth.oidc_backend import get_oidc_config
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not _DB_URL, reason="requires PostgreSQL")]


@pytest.fixture
def set_rotation_keys(monkeypatch):
    monkeypatch.setattr(admin, "system_audit", AsyncMock())

    def set_keys(current, previous=""):
        monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", current)
        monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY_PREVIOUS", previous)
        get_settings.cache_clear()

    yield set_keys
    get_settings.cache_clear()


_OPERATOR = SimpleNamespace(email="operator@example.test")


class SystemDb:
    def __init__(self, tenant):
        self.tenant = tenant

    async def execute(self, _statement):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [self.tenant]))

    async def commit(self):
        pass


@pytest.mark.asyncio
async def test_queued_webhooks_retry_after_the_previous_key_is_removed(
    tenant_schema_pool, monkeypatch, set_rotation_keys,
):
    """Bug-15371: Re-key a pending delivery without changing its receiver or signature."""
    old_key, current_key = (Fernet.generate_key().decode() for _ in range(2))
    set_rotation_keys(old_key)
    tenant = SimpleNamespace(slug="rotation-fixture", encrypted_db_url=encrypt_str("tenant-dsn"))
    original_secret, replacement_secret = "original-receiver-key", "replacement-receiver-key"
    original_url, replacement_url = "https://old.example.com/events", "https://new.example.com/events"
    old_secret = encrypt_str(original_secret)
    old_url = dispatcher.seal_destination_url(original_url)
    due = datetime.now(timezone.utc)
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async def tenant_session(_slug):
            async with factory() as db:
                yield db

        async with factory() as db:
            endpoint = WebhookEndpoint(
                name="Repointed endpoint", url=replacement_url,
                signing_secret=encrypt_str(replacement_secret),
            )
            db.add(endpoint)
            await db.flush()
            endpoint_id = endpoint.id
            deliveries = {}
            for label, target in (
                ("old", old_url), ("legacy", original_url), ("corrupt", "enc:invalid!"),
            ):
                delivery = WebhookDelivery(
                    endpoint_id=endpoint_id, event_type="model.deployed", payload={"label": label},
                    next_attempt_at=due, status="pending",
                    signing_secret_snapshot=old_secret, destination_url_snapshot=target,
                )
                db.add(delivery)
                deliveries[label] = delivery
            await db.commit()
            ids = {label: delivery.id for label, delivery in deliveries.items()}

        set_rotation_keys(current_key, previous=old_key)
        current_secret = encrypt_str(original_secret)
        current_url = dispatcher.seal_destination_url(original_url)
        async with factory() as db:
            current = WebhookDelivery(
                endpoint_id=endpoint_id, event_type="model.deployed", payload={"label": "current"},
                next_attempt_at=due, status="pending",
                signing_secret_snapshot=current_secret, destination_url_snapshot=current_url,
            )
            db.add(current)
            await db.commit()
            ids["current"] = current.id

        monkeypatch.setattr(admin, "get_tenant_maintenance_db", tenant_session)
        monkeypatch.setattr(dispatcher, "get_tenant_db", tenant_session)
        sys_db = SystemDb(tenant)
        with pytest.raises(HTTPException) as error:
            await admin.rotate_credentials(sys_db=sys_db, current_user=_OPERATOR)
        assert error.value.status_code == 500
        assert "Dual-key window is still active" in error.value.detail

        async with factory() as db:
            row = await db.get(WebhookDelivery, ids["old"])
            assert (row.signing_secret_snapshot, row.destination_url_snapshot) == (old_secret, old_url)
            await db.delete(await db.get(WebhookDelivery, ids["corrupt"]))
            await db.commit()

        async with factory() as writer:
            # Load the endpoint before the sweep and keep the pre-sweep ciphertext.
            endpoint_before_rotation = await writer.get(WebhookEndpoint, endpoint_id)
            result = await admin.rotate_credentials(sys_db=sys_db, current_user=_OPERATOR)
            assert result["rotated"]["webhook_delivery_secrets"] == 2
            assert result["rotated"]["webhook_delivery_urls"] == 1
            event = (await writer.execute(select(AuditEvent).where(
                AuditEvent.action == "credentials.rotate",
            ))).scalar_one()
            assert event.actor_email == _OPERATOR.email
            assert event.target_name == tenant.slug
            assert event.detail["webhook_delivery_secrets"] == 2
            callback = await dispatcher.enqueue_signed_callback(
                writer, endpoint=endpoint_before_rotation, event_type="model.deployed",
                payload={"label": "callback"},
            )
            ids["callback"] = callback.id
            await writer.commit()

        set_rotation_keys(current_key)
        delivered = {}

        async def receive(url, body, signature, _event_type):
            label = json.loads(body)["payload"]["label"]
            secret = replacement_secret if label == "callback" else original_secret
            timestamp, digest = signature.split(",", 1)
            signed_bytes = timestamp.removeprefix("t=").encode() + b"." + body
            assert digest.removeprefix("v1=") == hmac.digest(secret.encode(), signed_bytes, "sha256").hex()
            delivered[label] = url
            return True, 204, None

        monkeypatch.setattr(dispatcher, "_post_once", receive)
        assert await dispatcher.drain_pending_deliveries(tenant.slug) == 4
        assert delivered == {
            "old": original_url, "legacy": original_url,
            "current": original_url, "callback": replacement_url,
        }
        async with factory() as db:
            for label in delivered:
                row = await db.get(WebhookDelivery, ids[label])
                assert row.status == "delivered"
            current = await db.get(WebhookDelivery, ids["current"])
            assert (current.signing_secret_snapshot, current.destination_url_snapshot) == (
                current_secret, current_url,
            )
            legacy = await db.get(WebhookDelivery, ids["legacy"])
            assert legacy.destination_url_snapshot == original_url


@pytest.mark.asyncio
async def test_settings_agent_and_cleanup_credentials_survive_removal_of_the_previous_key(
    tenant_schema_pool, monkeypatch, set_rotation_keys,
):
    """Bug-13604: the rotation sweep re-keys the tenant OIDC client secret, tenant and
    project Git tokens, agent webhook signing secrets and the credentials of cleanup
    tasks that can still run, so each stays readable once only the new key is set.
    A runnable credential no configured key can read fails the sweep."""
    old_key, current_key, lost_key = (Fernet.generate_key().decode() for _ in range(3))
    set_rotation_keys(old_key)
    tenant = SimpleNamespace(slug="rotation-fixture", encrypted_db_url=encrypt_str("tenant-dsn"))
    own_project, fallback_project = uuid4(), uuid4()
    sso_config = {
        "saml": {"idp_metadata_url": "https://idp.example.com/metadata"},
        "oidc": {
            "issuer": "https://idp.example.com", "client_id": "tessallite", "scopes": "openid email",
            "client_secret_enc": base64.b64encode(encrypt_str("oidc-client-secret")).decode("ascii"),
        },
    }
    tenant_git = _merged({}, GitSettingsWrite(
        remote_url="https://git.example.com/tenant.git", branch="models", token="tenant-token",
    ))
    project_git = _merged({"extra": "kept"}, GitSettingsWrite(
        remote_url="https://git.example.com/project.git", token="project-token",
    ))
    cleanup = {
        "artifact_kind": "aggregate", "model_id": uuid4(), "project_id": own_project,
        "connection_id": uuid4(), "connection_type": "postgresql",
        "connection_display_name": "Deleted source", "target_schema": "agg",
        "requested_by": "model_delete",
    }
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async def tenant_session(_slug):
            async with factory() as db:
                yield db

        async with factory() as db:
            db.add_all([
                Project(id=own_project, slug="own", display_name="Own remote"),
                Project(id=fallback_project, slug="fallback", display_name="Tenant remote"),
            ])
            await db.flush()
            pending, lost = uuid4(), uuid4()
            old_agent_secret = encrypt_str("agent-secret")
            db.add_all([
                TenantSetting(key="sso.config", value_json=sso_config),
                TenantSetting(key="git_remote", value_json=tenant_git),
                ProjectSetting(project_id=own_project, key="git_remote", value_json=project_git),
                ProjectAgentConfig(project_id=own_project, webhook_signing_secret=old_agent_secret),
                PhysicalCleanupTask(
                    id=pending, artifact_id=uuid4(), qualified_table_name="agg.pending",
                    encrypted_credentials=encrypt_json({"password": "cleanup-password"}), **cleanup,
                ),
                PhysicalCleanupTask(
                    id=lost, artifact_id=uuid4(), qualified_table_name="agg.lost",
                    encrypted_credentials=Fernet(lost_key.encode()).encrypt(b"{}"), **cleanup,
                ),
            ])
            await db.commit()

        set_rotation_keys(current_key, previous=old_key)
        monkeypatch.setattr(admin, "get_tenant_maintenance_db", tenant_session)
        sys_db = SystemDb(tenant)
        with pytest.raises(HTTPException) as error:
            await admin.rotate_credentials(sys_db=sys_db, current_user=_OPERATOR)
        assert error.value.status_code == 500
        async with factory() as db:
            # The failed tenant keeps every row as it was; a finished task's
            # credentials are never used again, so it does not block the sweep.
            agent = (await db.execute(select(ProjectAgentConfig))).scalar_one()
            assert agent.webhook_signing_secret == old_agent_secret
            (await db.get(PhysicalCleanupTask, lost)).status = "succeeded"
            await db.commit()

        result = await admin.rotate_credentials(sys_db=sys_db, current_user=_OPERATOR)
        counts = {key: result["rotated"][key] for key in (
            "sso_client_secrets", "git_tokens", "agent_webhook_secrets", "cleanup_task_credentials",
        )}
        assert counts == {
            "sso_client_secrets": 1, "git_tokens": 2,
            "agent_webhook_secrets": 1, "cleanup_task_credentials": 1,
        }
        again = await admin.rotate_credentials(sys_db=sys_db, current_user=_OPERATOR)
        assert not any(again["rotated"].values())

        set_rotation_keys(current_key)
        async with factory() as db:
            stored_sso = (await db.get(TenantSetting, "sso.config")).value_json
            assert stored_sso["saml"] == sso_config["saml"]
            assert {k: v for k, v in stored_sso["oidc"].items() if k != "client_secret_enc"} == {
                k: v for k, v in sso_config["oidc"].items() if k != "client_secret_enc"
            }
            oidc = get_oidc_config(stored_sso)
            assert (oidc["issuer"], oidc["client_secret"]) == ("https://idp.example.com", "oidc-client-secret")

            own_remote = await resolve_git_remote(db, own_project)
            fallback_remote = await resolve_git_remote(db, fallback_project)
            assert (own_remote.url, own_remote.token) == (project_git["remote_url"], "project-token")
            assert (fallback_remote.url, fallback_remote.branch, fallback_remote.token) == (
                tenant_git["remote_url"], "models", "tenant-token",
            )
            assert (await db.get(ProjectSetting, (own_project, "git_remote"))).value_json["extra"] == "kept"

            config = (await db.execute(
                select(ProjectAgentConfig).where(ProjectAgentConfig.project_id == own_project)
            )).scalar_one()
            assert decrypt_str(config.webhook_signing_secret) == "agent-secret"
            task = await db.get(PhysicalCleanupTask, pending)
            assert decrypt_json(_detached_connection(task).encrypted_credentials) == {
                "password": "cleanup-password",
            }
