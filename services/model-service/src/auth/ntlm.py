"""NTLMv2 server side for XMLA Windows sign-in.

Implements the acceptor half of MS-NLMP connection-oriented authentication,
NTLMv2 only: build the CHALLENGE message, parse the AUTHENTICATE message and
check its NTLMv2 response and message integrity code (MIC) against a stored
NT hash. Pure functions; no I/O. LM, NTLMv1 and anonymous responses are
refused. Session signing and sealing are not used: the transport is HTTPS and
NTLM only authenticates the HTTP request.

Checks an NT hash supplied by the token or local-password owner. See
``docs/architecture/architecture_xmla-windows-sign-in.md``.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import struct
import time
from dataclasses import dataclass

from passlib.hash import nthash

logger = logging.getLogger(__name__)

SIGNATURE = b"NTLMSSP\x00"
NEGOTIATE, CHALLENGE, AUTHENTICATE = 1, 2, 3

# NegotiateFlags (MS-NLMP 2.2.2.5).
_UNICODE = 0x00000001
_OEM = 0x00000002
_REQUEST_TARGET = 0x00000004
_SIGN = 0x00000010
_SEAL = 0x00000020
_NTLM = 0x00000200
_ALWAYS_SIGN = 0x00008000
_TARGET_TYPE_SERVER = 0x00020000
_EXTENDED_SESSIONSECURITY = 0x00080000
_TARGET_INFO = 0x00800000
_VERSION = 0x02000000
_128 = 0x20000000
_KEY_EXCH = 0x40000000
_56 = 0x80000000

_SERVER_FLAGS = (
    _UNICODE | _REQUEST_TARGET | _NTLM | _ALWAYS_SIGN | _TARGET_TYPE_SERVER
    | _EXTENDED_SESSIONSECURITY | _TARGET_INFO | _VERSION
)
# Echoed only when the client asks for them; harmless without session security.
_ECHOED_FLAGS = _SIGN | _SEAL | _128 | _56 | _KEY_EXCH

# AV pair ids (MS-NLMP 2.2.2.1).
_AV_EOL, _AV_NB_COMPUTER, _AV_NB_DOMAIN = 0, 1, 2
_AV_DNS_COMPUTER, _AV_DNS_DOMAIN, _AV_FLAGS, _AV_TIMESTAMP = 3, 4, 6, 7
_AV_FLAG_MIC_PRESENT = 0x00000002
_AV_FLAG_UNVERIFIED_TARGET = 0x00000004
_AV_TARGET_NAME, _AV_CHANNEL_BINDINGS = 9, 10

# Product version 10.0 build 0, NTLM revision 15 (MS-NLMP 2.2.2.10).
_VERSION_BYTES = struct.pack("<BBH3xB", 10, 0, 0, 0x0F)
_FILETIME_EPOCH_OFFSET = 116444736000000000
_MIC_OFFSET = 72


class NtlmError(ValueError):
    """The message is malformed or uses a refused NTLM variant."""


@dataclass(frozen=True)
class Authenticate:
    user: str
    domain: str
    workstation: str
    flags: int
    nt_response: bytes
    encrypted_session_key: bytes
    mic: bytes | None
    raw: bytes

    @property
    def login_name(self) -> str:
        """The Tessallite e-mail the client typed as its user name.

        Windows sends an e-mail-shaped user name either whole with an empty
        domain, or split at the ``@`` into user and domain.
        """
        if "@" in self.user or not self.domain:
            return self.user
        return f"{self.user}@{self.domain}"


def message_type(token: bytes) -> int | None:
    """The NTLM message type of *token*, or ``None`` when it is not NTLM."""
    if len(token) < 12 or not token.startswith(SIGNATURE):
        return None
    return struct.unpack_from("<I", token, 8)[0]


def nt_hash(secret: str) -> bytes:
    """MD4 of the UTF-16LE secret (MS-NLMP NTOWFv1 input to NTOWFv2)."""
    return nthash.raw(secret)


def _av_pairs(pairs: list[tuple[int, bytes]]) -> bytes:
    out = b"".join(struct.pack("<HH", av_id, len(v)) + v for av_id, v in pairs)
    return out + struct.pack("<HH", _AV_EOL, 0)


def _parse_av_pairs(blob: bytes) -> dict[int, bytes]:
    pairs: dict[int, bytes] = {}
    pos = 0
    while pos + 4 <= len(blob):
        av_id, length = struct.unpack_from("<HH", blob, pos)
        pos += 4
        if av_id == _AV_EOL:
            return pairs
        if pos + length > len(blob):
            break
        pairs[av_id] = blob[pos:pos + length]
        pos += length
    raise NtlmError("AV pair list is not terminated")


def build_challenge(
    negotiate: bytes,
    *,
    target: str,
    dns_domain: str,
    server_challenge: bytes | None = None,
    now: float | None = None,
) -> tuple[bytes, bytes]:
    """Return ``(challenge_message, server_challenge)`` for a NEGOTIATE message."""
    if message_type(negotiate) != NEGOTIATE or len(negotiate) < 16:
        raise NtlmError("not an NTLM negotiate message")
    client_flags = struct.unpack_from("<I", negotiate, 12)[0]
    if not client_flags & _UNICODE:
        raise NtlmError("client does not offer Unicode")
    flags = _SERVER_FLAGS | (client_flags & _ECHOED_FLAGS)
    challenge = server_challenge or os.urandom(8)
    filetime = int((now if now is not None else time.time()) * 10_000_000) + _FILETIME_EPOCH_OFFSET
    name = target.upper().encode("utf-16-le")
    dns = dns_domain.lower().encode("utf-16-le")
    target_info = _av_pairs([
        (_AV_NB_DOMAIN, name),
        (_AV_NB_COMPUTER, name),
        (_AV_DNS_DOMAIN, dns),
        (_AV_DNS_COMPUTER, dns),
        (_AV_TIMESTAMP, struct.pack("<Q", filetime)),
    ])
    header_len = 56
    name_off = header_len
    info_off = name_off + len(name)
    header = (
        SIGNATURE
        + struct.pack("<I", CHALLENGE)
        + struct.pack("<HHI", len(name), len(name), name_off)
        + struct.pack("<I", flags)
        + challenge
        + b"\x00" * 8
        + struct.pack("<HHI", len(target_info), len(target_info), info_off)
        + _VERSION_BYTES
    )
    return header + name + target_info, challenge


def _field(msg: bytes, offset: int) -> bytes:
    length, _max, start = struct.unpack_from("<HHI", msg, offset)
    if start + length > len(msg):
        raise NtlmError("field runs past the end of the message")
    return msg[start:start + length]


def parse_authenticate(msg: bytes) -> Authenticate:
    if message_type(msg) != AUTHENTICATE or len(msg) < 64:
        raise NtlmError("not an NTLM authenticate message")
    flags = struct.unpack_from("<I", msg, 60)[0]
    encoding = "utf-16-le" if flags & _UNICODE else "latin-1"

    def text(offset: int) -> str:
        try:
            return _field(msg, offset).decode(encoding)
        except UnicodeDecodeError as exc:
            raise NtlmError("undecodable name field") from exc

    nt_response = _field(msg, 20)
    if len(nt_response) <= 24 or nt_response[16:18] != b"\x01\x01":
        raise NtlmError("only NTLMv2 responses are accepted")
    # The MIC slot is only meaningful when the client's AV flags say it sent
    # one; ``verify`` reads it only then.
    has_mic_slot = len(msg) >= _MIC_OFFSET + 16
    return Authenticate(
        user=text(36),
        domain=text(28),
        workstation=text(44),
        flags=flags,
        nt_response=nt_response,
        encrypted_session_key=_field(msg, 52),
        mic=msg[_MIC_OFFSET:_MIC_OFFSET + 16] if has_mic_slot else None,
        raw=msg,
    )


def _hmac_md5(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.md5).digest()


def _rc4(key: bytes, data: bytes) -> bytes:
    s = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) & 0xFF
        s[i], s[j] = s[j], s[i]
    out = bytearray()
    i = j = 0
    for byte in data:
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
        out.append(byte ^ s[(s[i] + s[j]) & 0xFF])
    return bytes(out)


def ntowf_v2(nt: bytes, user: str, domain: str) -> bytes:
    return _hmac_md5(nt, (user.upper() + domain).encode("utf-16-le"))


def verify(
    auth: Authenticate,
    *,
    nt: bytes,
    server_challenge: bytes,
    negotiate: bytes,
    challenge: bytes,
    tls_server_endpoint: bytes | None = None,
    service_names: tuple[str, ...] = (),
) -> bool:
    """True when *auth* proves knowledge of the secret behind *nt*.

    Checks the NTLMv2 proof and, when the client says it sent one, the MIC
    over the three messages. Supplied endpoint claims must match the server's
    TLS context and configured service name; absent claims retain negotiation.
    """
    proof, blob = auth.nt_response[:16], auth.nt_response[16:]
    response_key = ntowf_v2(nt, auth.user, auth.domain)
    if not hmac.compare_digest(_hmac_md5(response_key, server_challenge + blob), proof):
        return False
    client_av = _parse_av_pairs(blob[28:])
    flags = client_av.get(_AV_FLAGS, b"\x00" * 4)
    if len(flags) != 4:
        return False
    av_flags = struct.unpack("<I", flags)[0]
    binding = client_av.get(_AV_CHANNEL_BINDINGS)
    if binding is not None:
        if len(binding) != 16:
            return False
        if binding != b"\x00" * 16:
            if not tls_server_endpoint:
                logger.warning("NTLM supplied a channel binding without server TLS context")
                return False
            application_data = b"tls-server-end-point:" + tls_server_endpoint
            # GSS channel bindings (MS-NLMP 3.1.2.5), not the Windows
            # SEC_CHANNEL_BINDINGS buffer's offsets and padding.
            packed = struct.pack("<5I", 0, 0, 0, 0, len(application_data)) + application_data
            if not hmac.compare_digest(binding, hashlib.md5(packed).digest()):
                logger.warning("NTLM supplied channel binding does not match the TLS listener")
                return False
    target = client_av.get(_AV_TARGET_NAME)
    if target and not av_flags & _AV_FLAG_UNVERIFIED_TARGET:
        try:
            name = target.decode("utf-16-le").casefold()
        except UnicodeDecodeError:
            return False
        if name not in {service.casefold() for service in service_names}:
            # A service name is public endpoint identity, never the proof,
            # MIC, token or credential hash. repr escapes control characters.
            logger.warning("NTLM supplied service name does not match: %r", name[:512])
            return False
    if not av_flags & _AV_FLAG_MIC_PRESENT:
        return True
    if auth.mic is None:
        return False
    session_base_key = _hmac_md5(response_key, proof)
    exported = session_base_key
    if auth.flags & _KEY_EXCH:
        if len(auth.encrypted_session_key) != 16:
            return False
        exported = _rc4(session_base_key, auth.encrypted_session_key)
    zeroed = auth.raw[:_MIC_OFFSET] + b"\x00" * 16 + auth.raw[_MIC_OFFSET + 16:]
    expected = _hmac_md5(exported, negotiate + challenge + zeroed)
    return hmac.compare_digest(expected, auth.mic)
