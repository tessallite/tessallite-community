"""Double-submit cookie CSRF protection middleware.

For every state-changing request (POST, PUT, PATCH, DELETE) that relies on
cookie-based auth, the client must send an ``X-CSRF-Token`` header whose
value matches the selected credential's CSRF cookie.

CSRF validation activates only when:
- The request is a state-changing method (POST/PUT/PATCH/DELETE), AND
- Authentication will use a cookie, as decided by
  ``shared.auth.credential.select_credential`` (the same selector the auth
  dependency uses; Bug-10208).

Bug-7325: previously any ``Authorization`` header — including an empty value,
a malformed value, or an expired token — disabled CSRF. When the auth chain
falls back to the cookie (because the header value is invalid), the request
is effectively cookie-authenticated and CSRF must still apply. Now only a
properly formed ``Bearer <non-empty-token>`` header suppresses CSRF, because
that header value will be consumed by the auth chain and never falls back to
the cookie.
"""
from __future__ import annotations

import logging

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from shared.auth.credential import select_credential

logger = logging.getLogger(__name__)

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Request headers every web-app API client sends (frontend/src/api/browserSession.ts,
# csrfInterceptor). A service reached from another origin must allow all of them
# in CORS, or the browser refuses each request at preflight.
BROWSER_CORS_HEADERS = (
    "Authorization", "Content-Type", "Accept", "Accept-Language",
    "X-CSRF-Token", "X-Requested-With", "X-Tessallite-Client",
)


class CSRFMiddleware(BaseHTTPMiddleware):
    """Validate CSRF double-submit cookie on cookie-authenticated writes."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint,
    ) -> Response:
        if request.method in _SAFE_METHODS:
            return await call_next(request)

        # Bug-7325 / Bug-10208: CSRF applies exactly when authentication will
        # use the cookie. Both decide through the same selector, so no header
        # shape can exempt a request that authenticates with the cookie.
        credential = select_credential(request)
        if credential.source != "cookie":
            return await call_next(request)

        cookie_val = credential.csrf
        header_val = request.headers.get("x-csrf-token")

        if not cookie_val or not header_val or cookie_val != header_val:
            logger.warning(
                "CSRF validation failed: path=%s method=%s",
                request.url.path, request.method,
            )
            return JSONResponse(
                status_code=403,
                content={"detail": "CSRF validation failed"},
            )

        return await call_next(request)
