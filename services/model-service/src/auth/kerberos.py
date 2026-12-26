"""Kerberos acceptance for XMLA Windows sign-in.

Accepts the SPNEGO/Kerberos token a domain-joined Analysis Services client
sends in ``Authorization: Negotiate``, using the keytab of the gateway's HTTP
service principal (``KRB5_KTNAME``). GSSAPI checks the ticket, its expiry and
replay; this module only reports the authenticated client principal.

Kerberos is available only when the keytab is configured and the ``gssapi``
package (with the system Kerberos library) is installed.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from shared.config.settings import get_settings

logger = logging.getLogger(__name__)

try:
    import gssapi as _gssapi
except ImportError:  # the image without libkrb5 cannot accept tickets
    _gssapi = None  # type: ignore[assignment]


@dataclass(frozen=True)
class KerberosResult:
    principal: str
    response_token: bytes | None
    #: The realm of this service's own principal (``HTTP/host@REALM``): the
    #: directory's realm, against which a client principal is matched.
    service_realm: str | None = None


class KerberosRejected(Exception):
    """The token is not a valid ticket for this service."""


def kerberos_available() -> bool:
    return _gssapi is not None and bool(get_settings().KRB5_KTNAME)


def _accept(token: bytes) -> KerberosResult:
    # python-gssapi can defer a failed step's error to the next attribute
    # read (``complete``, ``initiator_name``), so every read stays inside.
    try:
        creds = _gssapi.Credentials(usage="accept")
        ctx = _gssapi.SecurityContext(creds=creds, usage="accept")
        response = ctx.step(token)
        if not ctx.complete:
            # Kerberos completes in one leg; a continuation means another
            # mechanism inside SPNEGO, which is not accepted here.
            raise KerberosRejected("negotiation did not complete in one leg")
        principal = str(ctx.initiator_name)
        target = str(ctx.target_name or "")
    except _gssapi.exceptions.GSSError as exc:
        raise KerberosRejected(str(exc)) from exc
    realm = target.rsplit("@", 1)[1] if "@" in target else None
    return KerberosResult(principal=principal, response_token=response or None, service_realm=realm)


async def accept_kerberos(token: bytes) -> KerberosResult:
    """Validate *token* against the service keytab (blocking call off-loop)."""
    if not kerberos_available():
        raise KerberosRejected("Kerberos is not configured")
    return await asyncio.to_thread(_accept, token)
