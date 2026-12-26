"""NTLM sign-in with a personal access token follows the token owner's rules (review C-5, C-15).

``validate_pat_ntlm`` lives beside ``validate_pat``: the proof is over the
token's stored NT hash, and the live-row rules are the same (re-read after
the proof; revoked, expired, inactive or other owner refused). The lane's
first version re-implemented those rules in the endpoint and never recorded
the token's last use; one undecryptable token stopped the check for the
user's other tokens.

Guard: this module. Tier: T3.
"""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timedelta, timezone

import pytest

import src.auth.pat as pat
from shared.security.credential_crypto import encrypt_blob

pytestmark = pytest.mark.unit

GOOD, OTHER = b"good-nt-hash-16b", b"other-nt-hash-16"


class _Result:
    def __init__(self, rows=None, scalar=None):
        self._rows, self._scalar = rows or [], scalar

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None

    def scalar_one_or_none(self):
        return self._scalar


class _Db:
    """Answers the candidate, live-row and owner reads in that order."""

    def __init__(self, candidates, fresh, user):
        self._answers = [_Result(candidates), _Result([fresh] if fresh else []), _Result(scalar=user)]

    async def execute(self, _stmt):
        return self._answers.pop(0)


def _user(**kw):
    return types.SimpleNamespace(id=uuid.uuid4(), email="ana@example.com", username="ana",
                                 role="viewer", is_active=True, **kw)


def _fresh(user, *, revoked=None, expires=None):
    return types.SimpleNamespace(user_id=user.id, token_prefix="tesspat_ab12", revoked_at=revoked,
                                 expires_at=expires or datetime.now(timezone.utc) + timedelta(days=1))


@pytest.fixture
def touched(monkeypatch):
    calls = []

    async def touch(db, *, token_prefix, user_id):
        calls.append((token_prefix, user_id))

    monkeypatch.setattr(pat, "touch_last_used", touch)
    return calls


async def test_a_matching_token_signs_in_and_records_its_use(touched):
    user = _user()
    token_id = uuid.uuid4()
    db = _Db([(token_id, encrypt_blob(GOOD))], _fresh(user), user)
    assert await pat.validate_pat_ntlm(db, email="ANA@example.com", verify=lambda h: h == GOOD) == (user, token_id)
    assert touched == [("tesspat_ab12", user.id)]


@pytest.mark.parametrize("fresh_kw", [
    {"revoked": datetime.now(timezone.utc)},
    {"expires": datetime.now(timezone.utc) - timedelta(seconds=1)},
])
async def test_a_token_revoked_or_expired_after_the_proof_is_refused(touched, fresh_kw):
    user = _user()
    token_id = uuid.uuid4()
    db = _Db([(token_id, encrypt_blob(GOOD))], _fresh(user, **fresh_kw), user)
    assert await pat.validate_pat_ntlm(db, email="ana@example.com", verify=lambda h: h == GOOD) is None
    assert touched == []


async def test_an_inactive_owner_is_refused(touched):
    user = _user()
    user.is_active = False
    token_id = uuid.uuid4()
    db = _Db([(token_id, encrypt_blob(GOOD))], _fresh(user), user)
    assert await pat.validate_pat_ntlm(db, email="ana@example.com", verify=lambda h: h == GOOD) is None


async def test_an_undecryptable_token_does_not_stop_the_users_other_tokens(touched):
    user = _user()
    token_id = uuid.uuid4()
    db = _Db([(uuid.uuid4(), b"not-a-fernet-token"), (token_id, encrypt_blob(GOOD))], _fresh(user), user)
    assert await pat.validate_pat_ntlm(db, email="ana@example.com", verify=lambda h: h == GOOD) == (user, token_id)


async def test_no_token_proves_the_sign_in(touched):
    user = _user()
    db = _Db([(1, encrypt_blob(OTHER))], None, None)
    assert await pat.validate_pat_ntlm(db, email="ana@example.com", verify=lambda h: h == GOOD) is None
