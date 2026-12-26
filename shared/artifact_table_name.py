"""Physical names for newly generated accelerator and saved-result tables."""

import re
import secrets


def new_artifact_table_name(prefix: str, seed: str | None, suffix: str | None = None) -> str:
    """Keep generated names valid for Hive metastore and PostgreSQL identifiers.

    Persisted names are never rewritten here; callers use this only when assigning
    a new physical identity (including an imported artifact's destination name).
    """
    token = suffix if suffix and re.fullmatch(r"[A-Za-z0-9]{1,8}", suffix) else secrets.token_hex(4)
    safe_seed = re.sub(r"[^A-Za-z0-9]", "", seed or "") or secrets.token_hex(6)
    # Leave room for the longest refresh suffix ("__staging") under
    # PostgreSQL's 63-byte identifier limit.
    safe_seed = safe_seed[: 54 - len(prefix) - len(token) - 2]
    return f"{prefix}_{safe_seed}_{token}"
