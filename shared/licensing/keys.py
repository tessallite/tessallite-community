"""Public-key registry for license verification (PUBLIC, shipped in the shell).

Maps ``key_id`` -> public key so the verifier supports key rotation: a license
carries the ``key_id`` it was signed with, and the registry holds current + prior
public keys. Only PUBLIC keys live here; the private signing key never ships
(it stays in the issuer / Cloud KMS, see spec §14, D18).

Phase 0 supports Ed25519. ECDSA P-256 (KMS-held) can be added as a second
algorithm without touching callers — verification dispatches on the signature's
algorithm prefix.
"""
from __future__ import annotations

from dataclasses import dataclass

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

ALG_ED25519 = "ed25519"


@dataclass(frozen=True)
class PublicKeyEntry:
    key_id: str
    algorithm: str
    public_key: object  # algorithm-specific public-key object


class KeyRegistry:
    """In-memory registry of verification keys, keyed by ``key_id``.

    Bug-9223: after construction, call ``freeze()`` to prevent further mutation.
    A frozen registry rejects ``add_ed25519`` calls so a compromised runtime
    cannot silently inject a rogue key after startup.
    """

    def __init__(self) -> None:
        self._keys: dict[str, PublicKeyEntry] = {}
        self._frozen: bool = False

    def add_ed25519(self, key_id: str, public_key_raw: bytes) -> None:
        if self._frozen:
            raise RuntimeError(
                "KeyRegistry is frozen: cannot add keys after startup validation"
            )
        # Bug-9223: validate key material length before constructing the key
        # object. Ed25519 public keys are exactly 32 bytes; reject anything
        # else immediately rather than relying on the cryptography library's
        # internal checks (which may vary across versions).
        if len(public_key_raw) != 32:
            raise ValueError(
                f"Ed25519 public key must be exactly 32 bytes, got {len(public_key_raw)}"
            )
        self._keys[key_id] = PublicKeyEntry(
            key_id=key_id,
            algorithm=ALG_ED25519,
            public_key=Ed25519PublicKey.from_public_bytes(public_key_raw),
        )

    def freeze(self) -> None:
        """Bug-9223: prevent further key additions after startup. Once frozen,
        ``add_ed25519`` raises ``RuntimeError`` so a compromised runtime cannot
        silently extend the trust root."""
        self._frozen = True

    @property
    def is_frozen(self) -> bool:
        return self._frozen

    @property
    def key_ids(self) -> frozenset[str]:
        """The set of loaded key_ids (for startup validation logging)."""
        return frozenset(self._keys.keys())

    def get(self, key_id: str) -> PublicKeyEntry | None:
        return self._keys.get(key_id)

    def __contains__(self, key_id: str) -> bool:
        return key_id in self._keys

    def __len__(self) -> int:
        return len(self._keys)
