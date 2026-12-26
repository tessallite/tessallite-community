"""
Auth backend interface and JWT validation for the gateway service.

Primary authentication: JWT issued by model-service.
Google IAM and LDAP are scaffolded but disabled in V1.

Bug-7322 (gateway consumer half): session-revocation enforcement.
The model-service bumps ``token_version`` on deactivation, role change,
email change, and password reset.  ``verify_jwt_token`` validates the JWT
signature and expiry, but that is not enough: the gateway must also confirm
the session has not been revoked (user deactivated, demoted, or
token_version stale).  Because the gateway has no direct DB access
(gateway-only-data-access invariant), it calls the model-service
``/api/v1/auth/users/me`` endpoint, which runs ``_validate_regular_session``
internally on each request.
"""
from __future__ import annotations

import base64
import logging
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol
from uuid import UUID

import httpx
from jose import JWTError, jwt
from jose.exceptions import ExpiredSignatureError

from shared.auth.pat_session import PAT_ACCESS_REVISION_HEADER
from shared.config.settings import get_settings
from shared.middleware.internal_bypass import internal_request_headers
from src.dax import credential_cache

logger = logging.getLogger(__name__)

settings = get_settings()

_SESSION_VALIDATION_RETRY_AFTER_DEFAULT = 15
_SESSION_VALIDATION_RETRY_AFTER_MAX = 60


class SessionValidationUnavailable(ValueError):
    """The session authority could not answer whether a token is still live."""

    def __init__(
        self,
        retry_after_seconds: int = _SESSION_VALIDATION_RETRY_AFTER_DEFAULT,
        message: str = "Session validation unavailable",
    ) -> None:
        self.retry_after_seconds = max(
            1,
            min(int(retry_after_seconds), _SESSION_VALIDATION_RETRY_AFTER_MAX),
        )
        self.retry_after = self.retry_after_seconds
        super().__init__(message)


class SessionTokenExpired(ValueError):
    """A correctly signed session token has expired."""


# ---------------------------------------------------------------------------
# Token payload
# ---------------------------------------------------------------------------

@dataclass
class TokenPayload:
    sub: str          # user email or user_id
    tenant_id: str
    exp: int
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def account_owner(self) -> tuple[str, str] | None:
        return tenant_account_owner(self.tenant_id, self.extra.get("account_id"))


def tenant_account_owner(tenant_id: object, account_id: object) -> tuple[str, str] | None:
    """Canonical tenant and immutable account ID from an authenticated identity."""
    if not isinstance(tenant_id, str) or not tenant_id or not isinstance(account_id, str):
        return None
    try:
        return tenant_id, str(UUID(account_id))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Base64url canonical encoding validation
# ---------------------------------------------------------------------------
# Module-level decode table (built once, reused on every call).
_B64URL_DECODE: list[int] = [-1] * 256
for _b, _c in enumerate(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"):
    _B64URL_DECODE[_c] = _b


# ---------------------------------------------------------------------------
# JWT validation (used by both JDBC and XMLA paths)
# ---------------------------------------------------------------------------

def _validate_base64url_canonical(token: str) -> None:
    """Reject JWTs with non-canonical base64url encoding.

    Base64url uses 6 bits per character.  When the encoded byte count is
    not a multiple of 3, the last base64url character contains 2 or 4
    padding bits that MUST be zero in a canonically-encoded token.  The
    ``jose`` library decodes and compares the raw HMAC bytes, but it does
    NOT enforce canonical encoding.  That means two different token
    strings (differing only in the padding bits of the last character)
    can decode to the same HMAC value and both pass signature
    verification -- an attacker who flips a padding bit produces a
    visually different token that ``jose`` still accepts.

    This pre-check rejects any token whose base64url parts have non-zero
    padding bits, closing the gap before ``jose.jwt.decode`` runs.
    """
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Invalid JWT: expected 3 dot-separated parts")

    for part in parts:
        if not part:
            raise ValueError("Invalid JWT: empty segment")

        # Validate all characters are valid base64url
        for ch in part:
            if _B64URL_DECODE[ord(ch)] < 0 if ord(ch) < 256 else True:
                raise ValueError("Invalid JWT: non-base64url character")

        # Check canonical padding bits on the last character.
        # Number of encoded bytes = ceil(len(part) * 6 / 8) when decoding;
        # the remainder determines how many trailing bits are padding:
        #   len % 4 == 0 -> 0 padding bits
        #   len % 4 == 1 -> invalid (can't represent whole bytes)
        #   len % 4 == 2 -> 4 padding bits (last char upper 2 bits used)
        #   len % 4 == 3 -> 2 padding bits (last char upper 4 bits used)
        remainder = len(part) % 4
        if remainder == 1:
            raise ValueError("Invalid JWT: invalid base64url segment length")

        if remainder in (2, 3):
            last_val = _B64URL_DECODE[ord(part[-1])]
            padding_bits = 4 if remainder == 2 else 2
            mask = (1 << padding_bits) - 1
            if last_val & mask:
                raise ValueError(
                    "Invalid JWT: non-canonical base64url encoding"
                )


def verify_jwt_token(token: str, *, verify_expiration: bool = True) -> TokenPayload:
    """
    Validate a JWT token signed by model-service.

    An expired cached token may identify a session's original principal when
    comparing it with a newly authenticated credential. It never admits a
    request: authentication callers retain expiration validation by default.

    Raises:
        ValueError on invalid signature, expiry, or missing claims.
    """
    # Defence-in-depth: reject non-canonical base64url BEFORE the HMAC
    # check so that padding-bit-only mutations cannot slip through the
    # jose library's byte-level signature comparison.
    _validate_base64url_canonical(token)

    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
            options={"verify_exp": verify_expiration},
        )
    except ExpiredSignatureError as exc:
        raise SessionTokenExpired("Session has expired") from exc
    except JWTError as exc:
        raise ValueError(f"Invalid JWT: {exc}") from exc

    sub = payload.get("sub")
    tenant_id = payload.get("tenant_id", "")
    exp = payload.get("exp", 0)

    if not sub:
        raise ValueError("JWT missing 'sub' claim")

    return TokenPayload(
        sub=sub,
        tenant_id=tenant_id,
        exp=exp,
        extra={k: v for k, v in payload.items() if k not in ("sub", "tenant_id", "exp")},
    )


# ---------------------------------------------------------------------------
# Upstream session-revocation check (Bug-7322)
# ---------------------------------------------------------------------------

def _session_retry_after(resp: httpx.Response) -> int:
    """Return a bounded numeric retry hint from the authority response."""
    try:
        raw = resp.headers.get("Retry-After", "")
        return max(1, min(int(raw), _SESSION_VALIDATION_RETRY_AFTER_MAX))
    except (AttributeError, TypeError, ValueError):
        return _SESSION_VALIDATION_RETRY_AFTER_DEFAULT


def _issued_pat_access_revision(token: str) -> str | None:
    """Read the expected revision for a gateway-verified bearer."""
    try:
        payload = jwt.get_unverified_claims(token)
    except JWTError:
        return None
    if payload.get("pat_session") is True:
        return payload.get("pat_access_revision") or ""
    return None


async def validate_session_upstream(token: str) -> None:
    """Confirm that the JWT session is still valid by calling model-service.

    Calls ``GET /api/v1/auth/users/me`` with the token.  Model-service runs
    ``_validate_regular_session`` (checks is_active, role, token_version)
    before returning. A 401 rejects the session. The signed token distinguishes
    expiry from other causes of rejection.

    Only an explicit 200 response proves the session is live.  Authentication
    rejection and temporary authority unavailability remain separate outcomes.
    """
    url = f"{settings.MODEL_SERVICE_URL}/api/v1/auth/users/me"
    headers = {
        "Authorization": f"Bearer {token}",
        **internal_request_headers(),
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client:
            resp = await client.get(url, headers=headers)
    except Exception as exc:
        logger.warning(
            "Session validation unavailable (model-service unreachable): %s",
            type(exc).__name__,
        )
        raise SessionValidationUnavailable() from exc

    if resp.status_code in (401, 403):
        # A revoked token (account or tenant disabled, token version bumped)
        # must not be served again from the sign-in cache: the client's next
        # request signs in afresh and gets the current answer.
        credential_cache.invalidate_token(token)
    if resp.status_code == 401:
        try:
            verify_jwt_token(token)
        except SessionTokenExpired:
            raise
        except ValueError:
            pass  # Rejected irrespective of the local validation outcome.
        logger.info("Session revoked by model-service (401)")
        raise ValueError("Session has been revoked")

    if resp.status_code == 403:
        logger.info("Session rejected by model-service (403)")
        raise ValueError("Session has been rejected")

    if resp.status_code != 200:
        logger.warning(
            "Session validation authority unavailable (HTTP %d)",
            resp.status_code,
        )
        raise SessionValidationUnavailable(
            _session_retry_after(resp),
            message=(
                f"Session validation failed (HTTP {resp.status_code}); "
                "authority unavailable"
            ),
        )

    issued_revision = _issued_pat_access_revision(token)
    live_revision = getattr(resp, "headers", {}).get(PAT_ACCESS_REVISION_HEADER)
    if issued_revision is not None or isinstance(live_revision, str):
        if not isinstance(live_revision, str):
            raise SessionValidationUnavailable(message="Directory access could not be verified")
        if live_revision != issued_revision:
            # The cached login, catalogue and buffered rows used the old grants.
            credential_cache.invalidate_token(token)
            raise ValueError("Directory access changed; reconnect to continue")

# ---------------------------------------------------------------------------
# Auth backend Protocol
# ---------------------------------------------------------------------------

def extract_basic_credentials(authorization: str) -> Optional[tuple[str, str]]:
    """
    Parse an HTTP Basic auth header into (email, password).

    Returns (email, password) if the header is a valid Basic credential,
    or None if it is absent, malformed, or not a Basic scheme.
    """
    if not authorization.startswith("Basic "):
        return None
    try:
        decoded = base64.b64decode(authorization[6:]).decode("utf-8")
        parts = decoded.split(":", 1)
        if len(parts) == 2:
            return parts[0], parts[1]
    except Exception:
        pass
    return None


class AuthBackend(Protocol):
    """Interface that all auth backends must satisfy."""

    async def authenticate(self, credentials: dict[str, str]) -> Optional[TokenPayload]:
        """
        Validate credentials and return a TokenPayload on success, None on failure.

        credentials keys depend on backend:
          - JWT:        {"token": "..."}
          - Google IAM: {"id_token": "..."}
          - LDAP:       {"username": "...", "password": "..."}
        """
        ...

    @property
    def is_enabled(self) -> bool:
        """Return True if this backend is enabled per settings."""
        ...
