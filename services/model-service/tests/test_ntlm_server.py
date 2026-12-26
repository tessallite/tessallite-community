"""NTLMv2 server checks for XMLA Windows sign-in (Bug-10554).

The published MS-NLMP 4.2.4 values pin the cryptography; the exchange tests
drive the server with a client written separately from the spec.
"""
from __future__ import annotations

import struct

import pytest

from src.auth import ntlm

from .ntlm_client import authenticate_message, negotiate_message

# MS-NLMP 4.2.4 (NTLMv2 authentication) common values.
_USER, _DOMAIN, _PASSWORD = "User", "Domain", "Password"
_SERVER_CHALLENGE = bytes.fromhex("0123456789abcdef")
_CLIENT_CHALLENGE = b"\xaa" * 8
_AV_PAIRS = bytes.fromhex(
    "02000c00" "44006f006d00610069006e00"    # MsvAvNbDomainName "Domain"
    "01000c00" "530065007200760065007200"    # MsvAvNbComputerName "Server"
    "00000000"                               # MsvAvEOL
)
_TEMP = (
    b"\x01\x01" + b"\x00" * 6 + b"\x00" * 8 + _CLIENT_CHALLENGE
    + b"\x00" * 4 + _AV_PAIRS + b"\x00" * 4
)


def test_published_vectors():
    nt = ntlm.nt_hash(_PASSWORD)
    assert nt.hex() == "a4f49c406510bdcab6824ee7c30fd852"
    key = ntlm.ntowf_v2(nt, _USER, _DOMAIN)
    assert key.hex() == "0c868a403bfd7a93a3001ef22ef02e3f"
    proof = ntlm._hmac_md5(key, _SERVER_CHALLENGE + _TEMP)
    assert proof.hex() == "68cd0ab851e51c96aabc927bebef6a1c"
    session_base_key = ntlm._hmac_md5(key, proof)
    assert session_base_key.hex() == "8de40ccadbc14a82f15cb0ad0de95ca3"
    assert ntlm._rc4(session_base_key, b"\x55" * 16).hex() == "c5dad2544fc9799094ce1ce90bc9d03e"


def test_published_response_verifies_and_wrong_secret_does_not():
    auth = ntlm.Authenticate(
        user=_USER, domain=_DOMAIN, workstation="COMPUTER", flags=0,
        nt_response=bytes.fromhex("68cd0ab851e51c96aabc927bebef6a1c") + _TEMP,
        encrypted_session_key=b"", mic=None, raw=b"",
    )
    kwargs = dict(server_challenge=_SERVER_CHALLENGE, negotiate=b"", challenge=b"")
    assert ntlm.verify(auth, nt=ntlm.nt_hash(_PASSWORD), **kwargs)
    assert not ntlm.verify(auth, nt=ntlm.nt_hash("password"), **kwargs)


def _exchange(**client):
    negotiate = negotiate_message()
    challenge, server_challenge = ntlm.build_challenge(
        negotiate, target="TESSALLITE", dns_domain="tessallite",
    )
    message = authenticate_message(negotiate, challenge, **client)
    auth = ntlm.parse_authenticate(message)
    return auth, dict(server_challenge=server_challenge, negotiate=negotiate, challenge=challenge)


def test_challenge_message_shape():
    challenge, server_challenge = ntlm.build_challenge(
        negotiate_message(), target="tessallite", dns_domain="Tessallite",
    )
    assert ntlm.message_type(challenge) == ntlm.CHALLENGE
    assert challenge[24:32] == server_challenge
    flags = struct.unpack_from("<I", challenge, 20)[0]
    assert flags & 0x00800000  # target info present
    assert flags & 0x40000000  # key exchange echoed because the client asked
    name_len, _max, name_off = struct.unpack_from("<HHI", challenge, 12)
    assert challenge[name_off:name_off + name_len].decode("utf-16-le") == "TESSALLITE"


@pytest.mark.parametrize("key_exch", [True, False])
def test_full_exchange_with_mic(key_exch):
    secret = "tesspat_ab12cd34_secret"
    auth, ctx = _exchange(
        user="ana@example.com", domain="", password=secret, key_exch=key_exch,
    )
    assert auth.login_name == "ana@example.com"
    assert ntlm.verify(auth, nt=ntlm.nt_hash(secret), **ctx)
    assert not ntlm.verify(auth, nt=ntlm.nt_hash(secret + "x"), **ctx)


def test_user_name_split_at_the_at_sign_is_rejoined():
    auth, ctx = _exchange(user="ana", domain="example.com", password="pw")
    assert auth.login_name == "ana@example.com"
    assert ntlm.verify(auth, nt=ntlm.nt_hash("pw"), **ctx)


def test_altered_mic_fails():
    auth, ctx = _exchange(user="ana@example.com", domain="", password="pw", tamper_mic=True)
    assert not ntlm.verify(auth, nt=ntlm.nt_hash("pw"), **ctx)


def test_response_bound_to_its_own_challenge():
    auth, ctx = _exchange(user="ana@example.com", domain="", password="pw")
    other = dict(ctx, server_challenge=bytes(8))
    assert not ntlm.verify(auth, nt=ntlm.nt_hash("pw"), **other)


def test_ntlm_v1_response_is_refused():
    message = bytearray(authenticate_message(
        negotiate_message(),
        ntlm.build_challenge(negotiate_message(), target="T", dns_domain="t")[0],
        user="ana", domain="", password="pw", send_mic=False,
    ))
    # Shrink the NT response field to the 24-byte NTLMv1 size.
    struct.pack_into("<HH", message, 20, 24, 24)
    with pytest.raises(ntlm.NtlmError, match="NTLMv2"):
        ntlm.parse_authenticate(bytes(message))


def test_non_ntlm_tokens():
    assert ntlm.message_type(b"\x60\x82kerberos-spnego") is None
    with pytest.raises(ntlm.NtlmError):
        ntlm.parse_authenticate(b"NTLMSSP\x00" + struct.pack("<I", 3) + b"\x00" * 20)
