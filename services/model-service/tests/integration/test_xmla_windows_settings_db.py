"""Password sign-in settings and retained hashes share a real transaction."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from shared.db.models import LocalUser, TenantSetting
from shared.config.settings import get_settings
from shared.security.credential_crypto import encrypt_blob
from src.auth.local_backend import verify_password
import src.api.auth as auth
import src.api.admin as admin_api
import src.api.xmla_windows_settings as xs

from .test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not _DB_URL, reason="no test DB URL")]


@pytest.mark.parametrize("initially_enabled", [True, False, None])
async def test_password_disable_rolls_back_deletion_failure_and_retries(monkeypatch, initially_enabled):
    tenant = f"ntlm-settings-{uuid4().hex}"
    admin = SimpleNamespace(tenant_id=tenant, email="admin@example.test", user_id="admin", role="admin")
    encrypted = encrypt_blob(bytes(range(16)))
    async with _isolated_schema(tables=["local_users", "tenant_settings"]) as (factory, _):
        async with factory() as db:
            db.add(LocalUser(username="local", email="local@example.test", hashed_password="unused",
                             ntlm_password_hash_encrypted=encrypted))
            for key, value in ((xs._DELEGATING, []), (xs._NTLM, False),
                               (xs.ntlm_password.SETTING, initially_enabled)):
                if value is not None:
                    db.add(TenantSetting(key=key, value_json=value))
            await db.commit()

        async def tenant_db(_tenant):
            assert _tenant == tenant
            async with factory() as db:
                yield db

        async def audit_required(_db, **_kwargs):
            pass

        monkeypatch.setattr("shared.db.session.get_tenant_db", tenant_db)
        monkeypatch.setattr(xs, "audit_required", audit_required)
        forget = xs.ntlm_password.forget_all

        async def failing_deletion(db):
            await forget(db)
            # A real database error aborts the transaction after deleting rows.
            await db.execute(text("SELECT 1 / 0"))

        monkeypatch.setattr(xs.ntlm_password, "forget_all", failing_deletion)
        with pytest.raises(DBAPIError):
            await xs.put_xmla_windows_settings(tenant, xs.XmlaWindowsSettings(), current_user=admin)

        async with factory() as db:
            setting = await db.get(TenantSetting, xs.ntlm_password.SETTING)
            assert (setting.value_json if setting else None) is initially_enabled
            assert (await db.execute(select(LocalUser.ntlm_password_hash_encrypted))).scalar_one() == encrypted

        monkeypatch.setattr(xs.ntlm_password, "forget_all", forget)
        saved = await xs.put_xmla_windows_settings(tenant, xs.XmlaWindowsSettings(), current_user=admin)
        assert saved.ntlm_password_sign_in is False
        async with factory() as db:
            assert (await db.get(TenantSetting, xs.ntlm_password.SETTING)).value_json is False
            assert (await db.execute(select(LocalUser.ntlm_password_hash_encrypted))).scalar_one() is None


@pytest.mark.parametrize("writer", ["sign_in", "reset", "rotation"])
@pytest.mark.parametrize("first", ["writer", "disable"])
async def test_password_hash_writers_serialize_with_disable(monkeypatch, writer, first):
    tenant = f"ntlm-race-{uuid4().hex}"
    admin = SimpleNamespace(tenant_id=tenant, email="admin@example.test", user_id="admin", role="admin")
    password = "New-local-password-1"
    old_key = Fernet.generate_key()
    monkeypatch.setattr(get_settings(), "CREDENTIAL_ENCRYPTION_KEY_PREVIOUS", old_key.decode())
    initial_hash = Fernet(old_key).encrypt(bytes(range(16))) if writer == "rotation" else None
    async with _isolated_schema(tables=["local_users", "tenant_settings", "project_settings", "audit_events"]) as (factory, _):
        async with factory() as db:
            user = LocalUser(username="local", email="local@example.test", hashed_password="unused",
                             ntlm_password_hash_encrypted=initial_hash)
            db.add(user)
            for key, value in ((xs._DELEGATING, []), (xs._NTLM, False), (xs.ntlm_password.SETTING, True)):
                db.add(TenantSetting(key=key, value_json=value))
            await db.commit()
            user_id = user.id

        async with factory() as writer_db, factory() as disable_db:
            writer_db.info["tenant_id"] = tenant
            # Prime a replica's enabled cache before the setting can change.
            assert await xs.ntlm_password.enabled(writer_db)
            pids = {name: (await db.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                    for name, db in (("writer", writer_db), ("disable", disable_db))}
            assert pids["writer"] != pids["disable"]
            user = await writer_db.get(LocalUser, user_id)
            ready, release = asyncio.Event(), asyncio.Event()

            async def writer_session(_tenant):
                yield writer_db

            async def disable_session(_tenant):
                yield disable_db

            async def audit_required(_db, **_kwargs):
                pass

            monkeypatch.setattr(auth, "get_tenant_db", writer_session)
            monkeypatch.setattr(admin_api, "get_tenant_maintenance_db", writer_session)
            monkeypatch.setattr("shared.db.session.get_tenant_db", disable_session)
            monkeypatch.setattr(xs, "audit_required", audit_required)
            monkeypatch.setattr(auth, "audit_required", audit_required)
            monkeypatch.setattr(admin_api, "system_audit", audit_required)
            commit, forget = writer_db.commit, xs.ntlm_password.forget_all

            async def paused_commit():
                if first == "writer":
                    ready.set()
                    await release.wait()
                await commit()

            async def paused_forget(db):
                await forget(db)
                if first == "disable":
                    ready.set()
                    await release.wait()

            monkeypatch.setattr(writer_db, "commit", paused_commit)
            monkeypatch.setattr(xs.ntlm_password, "forget_all", paused_forget)

            rotate = admin_api._rotate_model_blobs

            async def rotate_users(db, model, *args):
                # Other credential families are outside this hash's boundary.
                if model is LocalUser:
                    await rotate(db, model, *args)

            monkeypatch.setattr(admin_api, "_rotate_model_blobs", rotate_users)

            class SystemDb:
                async def execute(self, _statement):
                    row = SimpleNamespace(slug=tenant, encrypted_db_url=encrypt_blob(b"database-url"))
                    return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [row]))

                async def commit(self):
                    pass

            async def write():
                if writer == "sign_in":
                    await xs.ntlm_password.remember(writer_db, user, password)
                elif writer == "rotation":
                    await admin_api.rotate_credentials(sys_db=SystemDb(), current_user=admin)
                else:
                    await auth.reset_user_password(str(user_id), auth.UserPasswordReset(password=password),
                                                   current_user=admin)

            async def disable():
                await xs.put_xmla_windows_settings(tenant, xs.XmlaWindowsSettings(), current_user=admin)

            operations = {"writer": write, "disable": disable}
            second = "disable" if first == "writer" else "writer"
            holder = writer_db if first == "writer" else disable_db
            tasks = [asyncio.create_task(operations[first]())]
            try:
                async with asyncio.timeout(15):
                    await ready.wait()
                    tasks.append(asyncio.create_task(operations[second]()))
                    # Observe the real PostgreSQL wait, rather than infer it
                    # from task scheduling or an arbitrary delay.
                    while not (await holder.execute(
                        text("SELECT :holder = ANY(pg_blocking_pids(:waiter))"),
                        {"holder": pids[first], "waiter": pids[second]},
                    )).scalar_one():
                        assert not tasks[1].done(), "concurrent operation bypassed synchronization"
            finally:
                release.set()
                outcomes = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 15)
                for outcome in outcomes:
                    if isinstance(outcome, BaseException):
                        raise outcome

            assert (await writer_db.execute(select(TenantSetting.value_json).where(
                TenantSetting.key == xs.ntlm_password.SETTING))).scalar_one() is False
            assert (await writer_db.execute(select(LocalUser.ntlm_password_hash_encrypted))).scalar_one() is None
            if writer == "reset":
                hashed = (await writer_db.execute(select(LocalUser.hashed_password))).scalar_one()
                assert verify_password(password, hashed)
