"""Cookie issuance for browser sign-ins and token clients."""
from __future__ import annotations

import secrets

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from shared.auth import browser_logout
from shared.auth.jwt import decode_access_token
from shared.config.settings import get_settings

_SPA_CLIENTS = frozenset({"spa", "web"})
_TOKEN_CLIENTS = frozenset({"excel", "plugin", "pat", "api"})
_LEGACY_LOGOUT_PENDING_COOKIE = "legacy_logout_pending"


def _cookie_secure() -> bool:
    return get_settings().COOKIE_SECURE


def new_browser_csrf() -> str:
    return f"b1.{secrets.token_urlsafe(32)}"


def set_auth_cookies(
    response: Response,
    token: str,
    *,
    max_age_seconds: int,
    csrf_token: str | None = None,
    renew: bool = False,
) -> None:
    """Set the access credential; only sign-in can select a browser session."""
    csrf = csrf_token or secrets.token_urlsafe(32)
    sid = browser_logout.session_id(csrf)
    options = {"secure": _cookie_secure(), "samesite": "lax", "path": "/"}
    response.set_cookie(
        key=browser_logout.access_cookie(sid) if sid else "access_token",
        value=token, httponly=True, max_age=max_age_seconds, **options,
    )
    if not (sid and renew):
        response.set_cookie(
            key=browser_logout.CSRF_COOKIE if sid else "csrf_token",
            value=csrf, httponly=False,
            max_age=browser_logout.SELECTOR_MAX_AGE_SECONDS if sid else max_age_seconds,
            **options,
        )


async def set_browser_login_cookies(
    response: Response, request: Request, token: str, *, max_age_seconds: int, csrf_token: str,
) -> None:
    sid = browser_logout.session_id(csrf_token)
    if sid is None:
        raise ValueError("A browser sign-in requires a browser CSRF token")
    await browser_logout.begin_session(sid, decode_access_token(token))
    clear_auth_cookies(response, request.cookies.get(browser_logout.CSRF_COOKIE))
    set_auth_cookies(response, token, max_age_seconds=max_age_seconds, csrf_token=csrf_token)


def clear_auth_cookies(response: Response, browser_csrf: str | None = None) -> None:
    """Clear the retired cookies and the named browser's access cookie."""
    response.delete_cookie("access_token", path="/")
    response.delete_cookie("csrf_token", path="/")
    response.delete_cookie(browser_logout.COOKIE_NAME, path=browser_logout.COOKIE_PATH)
    sid = browser_logout.session_id(browser_csrf)
    if sid is not None:
        # A late logout response must not erase the selector set by sign-in.
        response.delete_cookie(browser_logout.access_cookie(sid), path="/")


def mark_legacy_logout_pending(response: Response, *, pending: bool) -> None:
    if pending:
        response.set_cookie(
            _LEGACY_LOGOUT_PENDING_COOKIE, "1", path="/", samesite="lax",
            secure=_cookie_secure(), max_age=browser_logout.SELECTOR_MAX_AGE_SECONDS,
        )
    else:
        response.delete_cookie(_LEGACY_LOGOUT_PENDING_COOKIE, path="/", secure=_cookie_secure())


def omit_access_token_in_body(request: Request | None) -> bool:
    """True when the JSON login body must not echo the JWT (F-021-05).

    The SPA authenticates via the httpOnly cookie. Putting ``access_token`` in
    JSON duplicates the secret into JS-accessible memory. Excel/plugin clients
    that cannot use cookies still receive the token when they identify as such.
    """
    if request is None:
        return False
    client = (request.headers.get("x-tessallite-client") or "").strip().lower()
    if client in _TOKEN_CLIENTS:
        return False
    if client in _SPA_CLIENTS:
        return True
    xhr = (request.headers.get("x-requested-with") or "").strip().lower()
    return xhr in ("xmlhttprequest", "tessallitespa")


async def login_response(
    *,
    token: str,
    role: str | None,
    tenant_id: str | None,
    max_age_seconds: int,
    request: Request,
    csrf_token: str | None = None,
    renew: bool = False,
) -> JSONResponse:
    """Build a ``JSONResponse`` with auth cookies set.

    The JSON body always returns ``role``, ``tenant_id``, and ``expires_in``.
    ``access_token`` is omitted for the SPA (cookie is the session) and included
    for Excel/plugin/API clients (F-021-05).
    """
    body: dict = {"expires_in": max_age_seconds}
    if not (browser_logout.session_id(csrf_token) or omit_access_token_in_body(request)):
        body["access_token"] = token
    if role:
        body["role"] = role
    if tenant_id:
        body["tenant_id"] = tenant_id

    resp = JSONResponse(content=body)
    if not renew and browser_logout.session_id(csrf_token):
        await set_browser_login_cookies(resp, request, token, max_age_seconds=max_age_seconds, csrf_token=csrf_token)
    else:
        set_auth_cookies(resp, token, max_age_seconds=max_age_seconds, csrf_token=csrf_token, renew=renew)
    return resp
