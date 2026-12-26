"""Auth backend protocol and chain for pluggable authentication.

Each backend implements ``authenticate`` which takes credentials and returns
a ``UserIdentity`` on success or ``None`` when it rejects them, and raises
when it cannot answer (for example an unreachable directory). The
``AuthChain`` tries backends in order — the first to return a non-None
identity wins. Discovery stops on a backend error. For direct sign-in a later,
independent backend (a local account while the directory is down) can still
accept the sign-in. Only when none accepts does the outage decide the outcome.

Token validation is unchanged: every service uses the shared JWT decode
in ``shared/auth/jwt.py``.  Backends affect only the *issuance* path in
model-service's login endpoint.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from shared.db.tenant_readiness import TenantReadinessError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class UserIdentity:
    """Canonical identity produced by any auth backend."""
    email: str
    display_name: str = ""
    groups: list[str] = field(default_factory=list)
    source_backend: str = ""
    raw_claims: dict[str, Any] = field(default_factory=dict)
    # F-021-04: whether the IdP actually RETURNED the configured groups claim.
    # ``groups=[]`` is ambiguous — it can mean "the IdP omitted group claims"
    # (indeterminate, must NOT revoke) or "the IdP authoritatively returned an
    # empty group set" (de-provisioning signal, MUST revoke SSO-derived grants).
    # Backends set this True only when the configured groups attribute/claim key
    # was present in the assertion/token (even if its value was empty). The JIT
    # reconciliation consumes it to revoke on a present-empty claim while
    # retaining grants when the claim is genuinely absent. Defaults to False so
    # any backend that does not populate it fails closed (no spurious revoke).
    groups_claim_present: bool = False
    directory_id: str | None = None
    pat_id: UUID | None = None
    recovery_token_version: int | None = None
    # Account token version read with the local password hash it verified;
    # session issuance refuses the proof once that version has moved on.
    local_password_token_version: int | None = None


@dataclass(frozen=True)
class AuthOutcome:
    status: str
    identity: UserIdentity | None = None
    backend_name: str | None = None
    error: Exception | None = None
    password_checked: bool = False

    @property
    def authenticated(self) -> bool:
        return self.status == "authenticated" and self.identity is not None

    @property
    def backend_error(self) -> bool:
        return self.status == "backend_error"


@runtime_checkable
class AuthBackend(Protocol):
    """Pluggable authentication backend."""

    name: str

    async def authenticate(
        self, *, tenant_id: str, email: str, password: str, **kwargs: Any
    ) -> UserIdentity | None:
        """A ``UserIdentity`` for valid credentials, ``None`` for rejected
        ones; raise when the credentials could not be checked."""
        ...


class IdentityRefused(Exception):
    """The provider vouched for a sign-in whose identity cannot be used.

    The message is shown to the person signing in, so it names what the
    provider sent and what an administrator has to change.
    """


class AuthChain:
    """Ordered list of backends: the first to authenticate wins.

    A backend that answers the same for every tenant sets
    ``deployment_wide = True``. A caller that checks one sign-in against
    several tenants passes one ``deployment_results`` dict for the whole
    request, so such a backend (a directory bind) sees the password once.
    """

    def __init__(self, backends: list[AuthBackend]) -> None:
        self._backends = list(backends)

    async def authenticate_outcome(
        self, *, tenant_id: str, email: str, password: str,
        continue_on_error: bool = True, deployment_results: dict | None = None, **kwargs: Any,
    ) -> AuthOutcome:
        """``authenticated`` by the first backend that accepts the sign-in;
        otherwise ``backend_error`` when any backend could not answer (an
        outage is not a wrong password, since the unavailable backend might
        have accepted it), else ``rejected``."""
        unavailable: AuthOutcome | None = None
        password_checked = False
        for backend in self._backends:
            shared = deployment_results is not None and getattr(backend, "deployment_wide", False)
            if shared and backend.name in deployment_results:
                identity, error = deployment_results[backend.name]
            else:
                identity, error = None, None
                try:
                    identity = await backend.authenticate(
                        tenant_id=tenant_id, email=email, password=password, **kwargs
                    )
                except TenantReadinessError:
                    # Preserve the common tenant serving boundary's typed 503.
                    raise
                except Exception as exc:
                    logger.warning(
                        "Auth backend %r could not check the credentials of %s: %s",
                        backend.name, email, exc, exc_info=True,
                    )
                    error = exc
                if shared:
                    deployment_results[backend.name] = (identity, error)
            if error is not None:
                if unavailable is None:
                    unavailable = AuthOutcome(
                        status="backend_error", backend_name=backend.name, error=error,
                        password_checked=password_checked,
                    )
                if not continue_on_error:
                    return unavailable
                continue
            # A completed local rejection also paid for a password check.
            password_checked |= getattr(backend, "checks_password_hash", False) is True
            if identity is not None:
                logger.info("User %s authenticated via %s", email, backend.name)
                return AuthOutcome(
                    status="authenticated",
                    identity=identity,
                    password_checked=password_checked,
                    backend_name=backend.name,
                )
        return unavailable or AuthOutcome(status="rejected", password_checked=password_checked)

    @property
    def backend_names(self) -> list[str]:
        return [b.name for b in self._backends]
