"""XMLA Windows sign-in relay state (Bug-10554).

Power BI's Analysis Services engine signs in with ``Authorization: Negotiate``
(Kerberos on a domain-joined machine, NTLM otherwise) and never sends Basic.
The gateway relays each token to the model service, which verifies it. The
only state kept here is the model service's NTLM handshake between the
negotiate and authenticate legs, which the client sends on one TCP
connection; it is keyed by that connection and lives for one minute.

A signed-in Windows session is not kept per connection: a client port can be
reused by another connection, so a request without credentials goes through
the XMLA session header or a new sign-in, as for Basic. Nothing in front of
the XMLA endpoint may share one upstream connection between clients.
Authority: ``docs/architecture/architecture_xmla-windows-sign-in.md``.
"""
from __future__ import annotations

import base64
import threading
import time
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes

from starlette.requests import Request

from shared.config.bootstrap import system_snapshot_get

# Matches the model service's handshake lifetime: the two NTLM legs arrive
# milliseconds apart on one connection.
_HANDSHAKE_TTL_SECONDS = 60
_MAX_ENTRIES = 10_000

SCHEMES = ("negotiate", "ntlm")
DELEGATED_IDENTITY_STATE_KEY = "windows_delegated_identity"

_lock = threading.Lock()
_handshakes: dict[tuple, tuple[str, float]] = {}


def tls_server_endpoint(cert_file: str) -> str | None:
    """RFC5929 endpoint digest, snapshotted when the TLS listener starts.

    Only the public leaf certificate is read. An undefined signature hash
    cannot supply channel-binding context (RFC5929 section 4.1).
    """
    certificate = x509.load_pem_x509_certificate(Path(cert_file).read_bytes())
    try:
        algorithm = certificate.signature_hash_algorithm
    except UnsupportedAlgorithm:
        return None
    if algorithm is None:
        return None
    if algorithm.name in {"md5", "sha1"}:
        algorithm = hashes.SHA256()
    return base64.b64encode(certificate.fingerprint(algorithm)).decode("ascii")


def enabled() -> bool:
    try:
        return bool(system_snapshot_get("xmla.windows_auth.enabled"))
    except Exception:  # noqa: BLE001 — an unreadable setting keeps Basic only
        return False


def connection_key(request: Request) -> tuple | None:
    client = request.scope.get("client")
    return tuple(client) if client else None


def remember_handshake(key: tuple | None, handshake: str) -> None:
    if key is None:
        return
    now = time.monotonic()
    with _lock:
        for stale in [k for k, (_h, exp) in _handshakes.items() if exp <= now]:
            del _handshakes[stale]
        while len(_handshakes) >= _MAX_ENTRIES:
            _handshakes.pop(next(iter(_handshakes)))
        _handshakes[key] = (handshake, now + _HANDSHAKE_TTL_SECONDS)


def take_handshake(key: tuple | None) -> str | None:
    if key is None:
        return None
    with _lock:
        entry = _handshakes.pop(key, None)
    if entry is None or entry[1] <= time.monotonic():
        return None
    return entry[0]


def _reset_for_tests() -> None:
    with _lock:
        _handshakes.clear()
