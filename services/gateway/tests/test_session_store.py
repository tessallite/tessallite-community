"""Unit tests for ``services/gateway/src/dax/session_store.py``.

Locks in the persistence contract: sessions survive a simulated
process restart (reloading the module) and expire after the TTL.
"""
from __future__ import annotations

import json
import time
import types
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest
from cryptography.fernet import Fernet, MultiFernet
from jose import jwt

from src.auth.base import settings, verify_jwt_token
from src.dax import session_store


@pytest.fixture
def tmp_cache(tmp_path, monkeypatch):
    path = tmp_path / "sessions.json"
    monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(path))
    session_store._reset_for_tests()
    yield path
    session_store._reset_for_tests()


async def test_put_and_get_round_trip(tmp_cache):
    await session_store.put("sid-1", "token-abc", principal=_OWNER)
    assert await session_store.get("sid-1") == "token-abc"
    assert await session_store.contains("sid-1") is True
    assert await session_store.size() == 1


async def test_get_missing_session_returns_none(tmp_cache):
    assert await session_store.get("sid-unknown") is None
    assert await session_store.contains("sid-unknown") is False


async def test_delete_removes_entry(tmp_cache):
    await session_store.put("sid-1", "token-abc", principal=_OWNER)
    await session_store.delete("sid-1")
    assert await session_store.get("sid-1") is None
    assert await session_store.size() == 0


async def test_session_persists_across_simulated_restart(tmp_cache):
    """The critical invariant: writing a session and then forgetting
    the in-memory state (simulating a ``docker restart``) must still
    return the token on the next lookup."""
    await session_store.put("sid-persistent", "token-xyz", principal=_OWNER)
    await session_store.flush_now()
    # Simulate process restart by clearing the in-memory state.
    session_store._reset_for_tests()
    assert await session_store.get("sid-persistent") == "token-xyz"


async def test_expired_sessions_are_dropped_on_read(tmp_cache):
    # Write an entry with an artificially old timestamp directly to
    # the file, then read it through the public API.
    payload = {
        "sid-stale": {
            "token": "ancient",
            "account_owner": list(_OWNER),
            "last_used_at": time.time() - (session_store._session_ttl_seconds() + 60),
        },
        "sid-fresh": {
            "token": "new",
            "account_owner": list(_OWNER),
            "last_used_at": time.time(),
        },
    }
    tmp_cache.write_bytes(_TEST_FERNET.encrypt(json.dumps(payload).encode()))
    session_store._reset_for_tests()

    with patch.object(session_store, "_get_fernet", return_value=_TEST_FERNET):
        assert await session_store.get("sid-stale") is None
        assert await session_store.get("sid-fresh") == "new"


async def test_empty_session_id_is_ignored(tmp_cache):
    await session_store.put("", "token", principal=_OWNER)
    await session_store.put("sid-1", "", principal=_OWNER)
    assert await session_store.size() == 0
    assert await session_store.get("") is None


_TEST_FERNET_KEY = Fernet.generate_key()
_TEST_FERNET = Fernet(_TEST_FERNET_KEY)


async def test_encrypted_flush_produces_non_plaintext_file(tmp_cache):
    """Flushed file must not contain plaintext JSON when a Fernet key is configured."""
    with patch.object(session_store, "_get_fernet", return_value=_TEST_FERNET):
        await session_store.put("sid-enc", "secret-token", principal=_OWNER)
        await session_store.flush_now()
    raw = tmp_cache.read_bytes()
    assert b"secret-token" not in raw
    assert b"sid-enc" not in raw


async def test_encrypted_round_trip_across_restart(tmp_cache):
    """Session survives a restart when the crash-recovery file is encrypted."""
    with patch.object(session_store, "_get_fernet", return_value=_TEST_FERNET):
        await session_store.put("sid-enc2", "token-encrypted", principal=_OWNER)
        await session_store.flush_now()
        session_store._reset_for_tests()
        assert await session_store.get("sid-enc2") == "token-encrypted"


_OWNER = ("acme", "2cef7279-0641-4406-9676-8d93ccc8b7b3")
_OTHER_OWNER = ("acme", "c1e1df79-c624-49bc-88fb-40828379852d")
_STATE = {"modely": [{"name": "[Measures].[Net]", "definition": " AS 1"}]}


def _signed_token(subject, account_id, *, expired=False):
    now = datetime.now(timezone.utc)
    claims = {
        "sub": subject,
        "tenant_id": _OWNER[0],
        "exp": now + timedelta(minutes=-1 if expired else 60),
    }
    if account_id is not None:
        claims["account_id"] = account_id
    return jwt.encode(claims, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


@pytest.mark.parametrize("key", [None, _TEST_FERNET])
async def test_a_plaintext_recovery_file_never_supplies_a_token(tmp_cache, key):
    """Guards Bug-14094, Bug-17987, Bug-13688 and Bug-17986."""
    subject = "ana@example.com"
    signed_token = _signed_token(subject, _OWNER[1], expired=True)
    entry = {
        "token": signed_token,
        "principal": [_OWNER[0], subject],
        "last_used_at": time.time(),
        "state": {"calculated_members": _STATE},
    }
    expired = {**entry, "token": "expired-entry", "last_used_at": 0}
    original = json.dumps({"sid-plain": entry, "sid-expired": expired}).encode()
    tmp_cache.write_bytes(original)
    with patch.object(session_store, "_get_fernet", return_value=key):
        assert await session_store.get("sid-plain") is None
        with patch.object(session_store.os, "replace", side_effect=OSError("write failed")) as replace:
            await session_store.flush_now()
        replace.assert_called_once()
        assert tmp_cache.read_bytes() == original
        await session_store.flush_now()
        raw = tmp_cache.read_bytes()
        assert signed_token.encode() not in raw
        assert b"expired-entry" not in raw
        persisted = json.loads(key.decrypt(raw) if key else raw)
        assert "token" not in persisted["sid-plain"]
        assert "sid-expired" not in persisted

        session_store._reset_for_tests()
        assert await session_store.get("sid-plain") is None
        assert await session_store.get_state("sid-plain", "calculated_members") == _STATE
        assert await session_store.put("sid-plain", "other-token", principal=_OTHER_OWNER) is False
        assert await session_store.put("sid-plain", "fresh-token", principal=_OWNER) is True
        assert await session_store.get("sid-plain") == "fresh-token"


@pytest.mark.parametrize("key", [None, _TEST_FERNET])
async def test_gateway_start_rewrites_a_plaintext_recovery_file_without_its_token(tmp_cache, key):
    """Guards Bug-18545, Bug-18569 and Bug-14094: the file is cleaned at startup, with no
    XMLA request. A start that cannot write the cleaned file is refused and
    leaves the file whole; starting again once storage works cleans it, and a
    further start leaves the cleaned file as it is."""
    signed_token = _signed_token("ana@example.com", _OWNER[1])
    entry = {"token": signed_token, "principal": [_OWNER[0], "ana@example.com"],
             "last_used_at": time.time(), "state": {"calculated_members": _STATE}}
    original = json.dumps({"sid-plain": entry}).encode()
    tmp_cache.write_bytes(original)
    with patch.object(session_store, "_get_fernet", return_value=key):
        with patch.object(session_store.os, "replace", side_effect=OSError("disk full")):
            with pytest.raises(RuntimeError, match="plaintext"):
                await session_store.start()
        assert tmp_cache.read_bytes() == original
        await session_store.start()
        cleaned = tmp_cache.read_bytes()
        await session_store.start()
        await session_store.stop()

    assert signed_token.encode() not in cleaned
    persisted = json.loads(key.decrypt(cleaned) if key else cleaned)
    assert persisted["sid-plain"]["account_owner"] == list(_OWNER)
    assert persisted["sid-plain"]["state"] == {"calculated_members": _STATE}
    assert "token" not in persisted["sid-plain"]
    assert tmp_cache.read_bytes() == cleaned


@pytest.mark.parametrize("failure", ["encrypted_read", "plaintext_read", "missing_key", "wrong_key"])
async def test_failed_recovery_preserves_private_state_for_retry(tmp_cache, failure, monkeypatch):
    token = _signed_token("ana@example.com", _OWNER[1])
    groups = {json.dumps(["modely", "countries"]): {
        "catalog": "modely",
        "definition": {"name": "countries", "sources": ["modely"],
                       "parameters": [{"kind": "group", "name": "Europe"}]},
    }}
    state = {"calculated_members": _STATE, "session_cubes": groups}
    plaintext = failure == "plaintext_read"
    if plaintext:
        entry = {"token": token, "principal": [_OWNER[0], "ana@example.com"],
                 "last_used_at": time.time(), "state": state}
        tmp_cache.write_bytes(json.dumps({"sid": entry}).encode())
    else:
        with patch.object(session_store, "_get_fernet", return_value=_TEST_FERNET):
            await session_store.put("sid", token, principal=_OWNER)
            for name, value in state.items():
                await session_store.set_state("sid", name, value)
            await session_store.stop()
        session_store._reset_for_tests()
    original = tmp_cache.read_bytes()
    new_key = Fernet(Fernet.generate_key())
    with monkeypatch.context() as fault:
        if failure.endswith("_read"):
            fault.setattr(session_store, "open", Mock(side_effect=PermissionError), raising=False)
            cause = "Cannot read"
        else:
            fault.setattr(session_store, "_get_fernet", lambda: None if failure == "missing_key" else new_key)
            cause = "Cannot decrypt"
        with pytest.raises(RuntimeError, match=cause) as refused:
            await session_store.start()
        assert str(tmp_cache) in str(refused.value)
        assert token not in str(refused.value)
        assert "Europe" not in str(refused.value)
        with pytest.raises(RuntimeError, match=cause):
            await session_store.put("other", "fresh-token", principal=_OTHER_OWNER)
        await session_store.stop()
        assert tmp_cache.read_bytes() == original

    keys = MultiFernet([new_key, _TEST_FERNET])
    with patch.object(session_store, "_get_fernet", return_value=keys):
        await session_store.start()
        if plaintext:
            assert "token" not in json.loads(keys.decrypt(tmp_cache.read_bytes()))["sid"]
        assert await session_store.get("sid") == (None if plaintext else token)
        assert not await session_store.put("sid", "other-token", principal=_OTHER_OWNER)
        assert await session_store.put("sid", "renewed-token", principal=_OWNER)
        for name, value in state.items():
            assert await session_store.get_state("sid", name) == value
        await session_store.stop()


async def test_incomplete_session_json_is_preserved_for_repair(tmp_cache):
    incomplete = b'{"sid": {"token": "private"'
    tmp_cache.write_bytes(incomplete)
    with pytest.raises(RuntimeError, match="Cannot parse") as refused:
        await session_store.start()
    assert "private" not in str(refused.value)
    assert tmp_cache.read_bytes() == incomplete


@pytest.mark.parametrize("operation", ["renew", "read", "write", "remove_entry", "sign_out"])
async def test_idle_expiry_ends_the_sessions_state_whichever_call_meets_it(
    tmp_cache, monkeypatch, operation,
):
    """Guards Bug-18012: a renewal within the TTL keeps the session's state;
    once the session is idle past the TTL no call carries it into a new sign-in."""
    now = [1_000_000.0]
    monkeypatch.setattr(session_store, "time", types.SimpleNamespace(time=lambda: now[0]))
    ttl = session_store._session_ttl_seconds()
    await session_store.put("sid", "t1", principal=_OWNER)
    await session_store.set_state("sid", "calculated_members", _STATE)
    now[0] += ttl - 1
    assert await session_store.put("sid", "t2", principal=_OWNER) is True
    assert await session_store.get_state("sid", "calculated_members") == _STATE

    now[0] += ttl
    meets_expired_session = {
        "renew": lambda: session_store.put("sid", "t3", principal=_OWNER),
        "read": lambda: session_store.get_state("sid", "calculated_members"),
        "write": lambda: session_store.set_state("sid", "session_cubes", {"cube": 1}),
        "remove_entry": lambda: session_store.delete_state_entry("sid", "calculated_members", "modely"),
        "sign_out": lambda: session_store.drop_token("sid", "t2"),
    }[operation]
    await meets_expired_session()
    assert await session_store.put("sid", "t4", principal=_OWNER) is True

    assert await session_store.get_state("sid", "calculated_members") is None
    assert await session_store.get_state("sid", "session_cubes") is None


async def test_recovery_drops_legacy_declarations_without_a_verified_account(tmp_cache):
    """Guards Bug-13688 and Bug-17986."""
    subject = "ana@example.com"
    entry = {
        "principal": [_OWNER[0], subject],
        "last_used_at": time.time(),
        "state": {"calculated_members": _STATE},
    }
    payload = {
        "sid-no-token": entry,
        "sid-no-claim": {**entry, "token": _signed_token(subject, None)},
        "sid-bad-signature": {**entry, "token": "unverifiable-token"},
        "sid-other-sign-in": {**entry, "token": _signed_token("other@example.com", _OTHER_OWNER[1])},
    }
    tmp_cache.write_bytes(_TEST_FERNET.encrypt(json.dumps(payload).encode()))
    with patch.object(session_store, "_get_fernet", return_value=_TEST_FERNET):
        for sid in payload:
            assert not await session_store.contains(sid)
            assert await session_store.put(sid, "fresh-token", principal=_OWNER)
            assert await session_store.get_state(sid, "calculated_members") is None


async def test_without_a_key_the_recovery_file_holds_no_token(tmp_cache):
    """Guards Bug-14094: with no usable key nothing that signs in is written;
    after a restart the owner signs in again and finds the session's state."""
    with patch.object(session_store, "_get_fernet", return_value=None):
        await session_store.put("sid-nokey", "secret-token", principal=_OWNER)
        await session_store.set_state("sid-nokey", "calculated_members", _STATE)
        await session_store.flush_now()
        assert b"secret-token" not in tmp_cache.read_bytes()

        session_store._reset_for_tests()
        assert await session_store.get("sid-nokey") is None
        assert await session_store.put("sid-nokey", "renewed-token", principal=_OWNER) is True
        assert await session_store.get_state("sid-nokey", "calculated_members") == _STATE


async def test_a_users_sessions_beyond_the_limit_replace_their_least_recently_used(tmp_cache, monkeypatch):
    """Guards Bug-14160 and Bug-17986: quotas follow the immutable account."""
    clock = iter(range(1_000_000, 1_000_100))
    monkeypatch.setattr(session_store, "time", types.SimpleNamespace(time=lambda: next(clock)))
    monkeypatch.setattr(session_store, "_sessions_per_user_limit", lambda: 2)
    original = _signed_token("ana@example.com", _OWNER[1])
    renamed = _signed_token("ana.new@example.com", _OWNER[1])
    await session_store.put("bob-1", "t", principal=_OTHER_OWNER)
    await session_store.put("ana-1", original, principal=verify_jwt_token(original).account_owner)
    await session_store.put("ana-2", original, principal=verify_jwt_token(original).account_owner)
    assert await session_store.get("ana-1") == original     # ana-2 is least recently used

    await session_store.put("ana-3", renamed, principal=verify_jwt_token(renamed).account_owner)

    assert [await session_store.contains(sid) for sid in ("bob-1", "ana-1", "ana-2", "ana-3")] == [
        True, True, False, True,
    ]
    await session_store.put("ana-3", "t2", principal=_OWNER)  # a known session takes no new place
    assert await session_store.size() == 3
