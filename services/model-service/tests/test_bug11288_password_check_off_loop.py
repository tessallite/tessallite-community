"""Bug-11288 — bcrypt work does not run on the request loop's thread.

A cost-12 check takes about 0.3 s. Run on the event-loop thread it stalls every
other model-service request for that long; a cross-tenant discovery login pays
one per active tenant plus the dummy, about 3 s with 9 tenants.
"""
from __future__ import annotations

import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.auth import local_backend, pat


def _recording(result):
    threads: list[threading.Thread] = []

    def check(*_args):
        threads.append(threading.current_thread())
        return result

    return check, threads


@pytest.mark.asyncio
async def test_login_password_check_runs_off_the_loop_thread():
    db = AsyncMock()
    found = MagicMock()
    found.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=found)
    check, threads = _recording(False)
    with patch("src.auth.local_backend.verify_password", check):
        assert await local_backend.authenticate_user(db, "missing@corp.com", "pw") is None
    assert threads and threads[0] is not threading.current_thread()


@pytest.mark.asyncio
async def test_token_check_runs_off_the_loop_thread():
    db = AsyncMock()
    found = MagicMock()
    found.first.return_value = None
    db.execute = AsyncMock(return_value=found)
    plaintext, _prefix, _hash = pat.generate_token()
    check, threads = _recording(False)
    with patch("src.auth.pat.verify_password", check):
        assert await pat.validate_pat(db, token=plaintext) is None
    assert threads and threads[0] is not threading.current_thread()
