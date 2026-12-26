"""The single rule for which credential a request presents.

Bug-10208 (FMS-07): CSRF exemption and authentication used different
``Authorization`` parsers, so a header such as ``Bearer<TAB>x`` made the CSRF
middleware skip its check while authentication used the cookie. Both now call
:func:`select_credential`, so CSRF is exempt exactly when authentication uses
the header.

Rule:

* An ``Authorization`` header whose scheme (first whitespace-delimited word,
  case-insensitive, surrounding whitespace ignored) is ``Bearer`` selects the
  HEADER. Its token is the remainder, stripped. An empty remainder selects the
  header with no token: authentication fails; it never falls back to a cookie.
* Otherwise the browser selector names the cookie for its current sign-in.
* Without a browser selector, the token-client ``access_token`` cookie is selected when present.
* Otherwise nothing is selected.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from starlette.requests import HTTPConnection

from shared.auth import browser_logout

CredentialSource = Literal["header", "cookie", "none"]


@dataclass(frozen=True)
class SelectedCredential:
    source: CredentialSource
    token: str | None
    csrf: str | None = None

    def admits_cookie_payload(self, payload: dict) -> bool:
        if self.source != "cookie":
            return True
        sid = browser_logout.session_id(self.csrf)
        if sid is not None:
            return payload.get("browser_session_id") == str(sid) and payload.get("aud") is None
        # Pre-cutover cookies carry the same JWT as reporting clients. Only
        # explicitly issued cookies can use this name after the cutover.
        return payload.get("cookie_auth") is True and payload.get("aud") is None


def select_credential(request: HTTPConnection) -> SelectedCredential:
    parts = (request.headers.get("authorization") or "").strip().split(None, 1)
    if parts and parts[0].lower() == "bearer":
        token = parts[1].strip() if len(parts) == 2 else ""
        return SelectedCredential("header", token or None)
    csrf = request.cookies.get(browser_logout.CSRF_COOKIE)
    sid = browser_logout.session_id(csrf)
    if sid is not None:
        token = request.cookies.get(browser_logout.access_cookie(sid))
        return SelectedCredential("cookie" if token else "none", token, csrf)
    cookie_token = request.cookies.get("access_token")
    if cookie_token:
        return SelectedCredential("cookie", cookie_token, request.cookies.get("csrf_token"))
    return SelectedCredential("none", None)
