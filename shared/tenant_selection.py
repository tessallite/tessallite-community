"""One tenant-selection contract for deployment wrappers and startup migrations."""
from __future__ import annotations


def select(registered: list[str], requested: str) -> tuple[list[str], list[str], list[str]]:
    """Return (to upgrade, left out, unknown); reject blank explicit entries."""
    if requested == "":
        return list(registered), [], []
    wanted = [name.strip() for name in requested.split(",")]
    if any(not name for name in wanted):
        raise ValueError("DEPLOY_TENANTS must contain nonempty tenant names separated by commas")
    unknown = [name for name in wanted if name not in registered]
    chosen = list(dict.fromkeys(wanted))
    return chosen, [name for name in registered if name not in chosen], unknown
