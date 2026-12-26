"""NTLM sign-in with a local account's password (Bug-12522).

Owner ruling: with the tenant setting on, a local account's password works
for NTLM sign-in; its NT hash is stored, encrypted, at the next password
sign-in or reset, only for local accounts, and every hash is deleted when the
setting is turned off (``test_xmla_windows_settings.py``).

Guard: this module. Tier: T3.
"""
from __future__ import annotations

import types
import uuid

import pytest

import src.auth.ntlm_password as np
from shared.security.credential_crypto import decrypt_blob, encrypt_blob
from src.auth.ntlm import nt_hash

pytestmark = pytest.mark.unit

PASSWORD = "Ana-local-password-1"


class _Result:
    def __init__(self, user):
        self._user = user

    def scalar_one_or_none(self):
        return self._user


class _Db:
    def __init__(self, user=None):
        self.user, self.commits, self.rollbacks = user, 0, 0

    async def execute(self, _stmt):
        return _Result(self.user)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def _user(**kw):
    values = dict(id=uuid.uuid4(), email="ana@example.com", is_active=True, auth_source="local",
                  ntlm_password_hash_encrypted=None)
    values.update(kw)
    return types.SimpleNamespace(**values)


@pytest.fixture
def setting(monkeypatch):
    state = types.SimpleNamespace(on=True)

    async def get_setting(key, tenant_session=None):
        assert key == np.SETTING
        return state.on

    monkeypatch.setattr(np, "get_setting", get_setting)
    async def lock_setting(_db):
        return state.on

    monkeypatch.setattr(np, "lock_setting", lock_setting)
    return state


async def test_a_password_sign_in_stores_the_nt_hash(setting):
    user, db = _user(), _Db()
    await np.remember(db, user, PASSWORD)
    assert decrypt_blob(user.ntlm_password_hash_encrypted) == nt_hash(PASSWORD)
    assert db.commits == 1


async def test_an_unchanged_password_is_not_rewritten(setting):
    user, db = _user(ntlm_password_hash_encrypted=encrypt_blob(nt_hash(PASSWORD))), _Db()
    await np.remember(db, user, PASSWORD)
    assert db.commits == 0


async def test_a_changed_password_replaces_the_hash(setting):
    user, db = _user(ntlm_password_hash_encrypted=encrypt_blob(nt_hash("old"))), _Db()
    await np.remember(db, user, PASSWORD)
    assert decrypt_blob(user.ntlm_password_hash_encrypted) == nt_hash(PASSWORD)


@pytest.mark.parametrize("why", ["setting off", "directory account"])
async def test_no_hash_without_the_setting_or_for_other_accounts(setting, why):
    setting.on = why != "setting off"
    user = _user(auth_source="local" if why == "setting off" else "ldap")
    db = _Db()
    await np.remember(db, user, PASSWORD)
    assert await np.stored_hash(db, user, PASSWORD) is None
    assert user.ntlm_password_hash_encrypted is None and db.commits == 0


async def test_a_reset_stores_the_new_password_hash(setting):
    stored = await np.stored_hash(_Db(), _user(), PASSWORD)
    assert decrypt_blob(stored) == nt_hash(PASSWORD)


async def test_the_proof_over_the_stored_hash_decides(setting):
    user = _user(ntlm_password_hash_encrypted=encrypt_blob(nt_hash(PASSWORD)))
    assert await np.validate_password_ntlm(_Db(user), email="ANA@example.com",
                                           verify=lambda h: h == nt_hash(PASSWORD)) is user
    assert await np.validate_password_ntlm(_Db(user), email="ana@example.com",
                                           verify=lambda h: False) is None


@pytest.mark.parametrize("change", [{"is_active": False}, {"auth_source": "ldap"},
                                    {"ntlm_password_hash_encrypted": b"not-a-fernet-blob"}])
async def test_inactive_directory_or_unreadable_accounts_are_refused(setting, change):
    user = _user(ntlm_password_hash_encrypted=encrypt_blob(nt_hash(PASSWORD)))
    for key, value in change.items():
        setattr(user, key, value)
    assert await np.validate_password_ntlm(_Db(user), email="ana@example.com",
                                           verify=lambda h: True) is None
