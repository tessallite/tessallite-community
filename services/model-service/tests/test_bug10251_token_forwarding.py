"""Bug-10251: one helper module chooses the credential forwarded to query-router."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from src.auth.forwarding import forward_token, forward_user_token


def _request(headers=None, cookies=None):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if cookies:
        raw.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    return Request({"type": "http", "headers": raw, "method": "GET", "path": "/"})


def test_forward_token_uses_the_header_or_the_session_cookie():
    assert forward_token(_request(headers={"Authorization": "Bearer hdr"})) == "hdr"
    assert forward_token(_request(cookies={"access_token": "ck"})) == "ck"


def test_forward_token_refuses_a_request_without_a_credential():
    with pytest.raises(HTTPException) as exc:
        forward_token(_request())
    assert exc.value.status_code == 401


def test_forward_user_token_reads_the_credential_auth_selected():
    assert forward_user_token(SimpleNamespace(raw_token="ck")) == "ck"
    assert forward_user_token(SimpleNamespace(raw_token=None)) == ""
