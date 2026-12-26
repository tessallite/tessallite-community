"""Test-only NTLMv2 client, written from MS-NLMP independently of ``src.auth.ntlm``.

It plays the Windows side of the exchange so the server code is checked
against messages it did not build itself.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import struct

try:  # cryptography >= 43
    from cryptography.hazmat.decrepit.ciphers.algorithms import ARC4
except ImportError:  # pragma: no cover - older cryptography
    from cryptography.hazmat.primitives.ciphers.algorithms import ARC4
from cryptography.hazmat.primitives.ciphers import Cipher
from passlib.hash import nthash

UNICODE, NTLM, ALWAYS_SIGN, ESS = 0x1, 0x200, 0x8000, 0x80000
TARGET_INFO, VERSION, N128, KEY_EXCH, N56 = 0x800000, 0x2000000, 0x20000000, 0x40000000, 0x80000000
CLIENT_FLAGS = UNICODE | NTLM | ALWAYS_SIGN | ESS | TARGET_INFO | VERSION | N128 | KEY_EXCH | N56


def md5_hmac(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.md5).digest()


def rc4(key: bytes, data: bytes) -> bytes:
    return Cipher(ARC4(key), mode=None).encryptor().update(data)


def negotiate_message(flags: int = CLIENT_FLAGS) -> bytes:
    return (
        b"NTLMSSP\x00" + struct.pack("<II", 1, flags)
        + struct.pack("<HHI", 0, 0, 40) * 2
        + struct.pack("<BBH3xB", 10, 0, 19041, 15)
    )


def _field(msg: bytes, offset: int) -> bytes:
    length, _max, start = struct.unpack_from("<HHI", msg, offset)
    return msg[start:start + length]


def authenticate_message(
    negotiate: bytes,
    challenge: bytes,
    *,
    user: str,
    domain: str,
    password: str,
    send_mic: bool = True,
    key_exch: bool = True,
    tamper_mic: bool = False,
    channel_bindings: bytes | None = None,
    target_name: str | None = None,
    unverified_target: bool = False,
) -> bytes:
    server_challenge = challenge[24:32]
    target_info = _field(challenge, 40)
    # Rebuild the AV pairs without the terminator, add MsvAvFlags (MIC present).
    pairs, pos = b"", 0
    while True:
        av_id, length = struct.unpack_from("<HH", target_info, pos)
        if av_id == 0:
            break
        pairs += target_info[pos:pos + 4 + length]
        pos += 4 + length
    if send_mic:
        pairs += struct.pack("<HHI", 6, 4, 0x2 | (0x4 if unverified_target else 0))
    if channel_bindings is not None:
        pairs += struct.pack("<HH", 10, len(channel_bindings)) + channel_bindings
    if target_name is not None:
        target = target_name.encode("utf-16-le")
        pairs += struct.pack("<HH", 9, len(target)) + target
    pairs += struct.pack("<HH", 0, 0)

    nt = nthash.raw(password)
    response_key = md5_hmac(nt, (user.upper() + domain).encode("utf-16-le"))
    temp = (
        b"\x01\x01" + b"\x00" * 6 + struct.pack("<Q", 133_000_000_000_000_000)
        + os.urandom(8) + b"\x00" * 4 + pairs + b"\x00" * 4
    )
    proof = md5_hmac(response_key, server_challenge + temp)
    nt_response = proof + temp
    session_base_key = md5_hmac(response_key, proof)
    flags = CLIENT_FLAGS if key_exch else CLIENT_FLAGS & ~KEY_EXCH
    if key_exch:
        exported = os.urandom(16)
        encrypted_key = rc4(session_base_key, exported)
    else:
        exported, encrypted_key = session_base_key, b""

    payload_parts = [
        b"\x00" * 24,                       # LM response: Z(24) with NTLMv2
        nt_response,
        domain.encode("utf-16-le"),
        user.encode("utf-16-le"),
        "WORKSTATION".encode("utf-16-le"),
        encrypted_key,
    ]
    offset, fields, payload = 88, b"", b""
    for part in payload_parts:
        fields += struct.pack("<HHI", len(part), len(part), offset)
        payload += part
        offset += len(part)
    header = (
        b"NTLMSSP\x00" + struct.pack("<I", 3) + fields + struct.pack("<I", flags)
        + struct.pack("<BBH3xB", 10, 0, 19041, 15)
    )
    message = header + b"\x00" * 16 + payload
    mic = md5_hmac(exported, negotiate + challenge + message)
    if tamper_mic:
        mic = bytes([mic[0] ^ 0xFF]) + mic[1:]
    if send_mic:
        message = header + mic + payload
    return message
