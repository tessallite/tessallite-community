"""Stable PostgreSQL lock identities, also used by stdlib-only installers."""
import hashlib


def lock_id(name: str) -> int:
    """Stable 60-bit advisory-lock key (same scheme as shared.distributed_lock)."""
    return int(hashlib.sha256(name.encode()).hexdigest()[:15], 16)
