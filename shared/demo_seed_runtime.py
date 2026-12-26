"""Startup boundary for command-line demo importers."""
from __future__ import annotations

import os
from contextlib import contextmanager

from shared.config.runtime_secrets import read_required_secret


def resolve_seed_mounts() -> None:
    """Resolve mounts before any import that caches settings or opens an engine."""
    values = {
        name: read_required_secret(name)
        for name in ("SYSTEM_DATABASE_URL", "CREDENTIAL_ENCRYPTION_KEY")
        if name + "_FILE" in os.environ
    }
    for name, value in values.items():
        os.environ[name] = value
        # A second bundle in the same invocation must still have one authority.
        del os.environ[name + "_FILE"]


@contextmanager
def _seed_errors(module_name: str):
    """Withhold raw configuration errors only at the command-line boundary."""
    try:
        yield
    except Exception as exc:
        if module_name != "__main__":
            raise
        raise SystemExit(f"Demo seed failed ({type(exc).__name__}); credentials withheld") from None


@contextmanager
def seed_startup(module_name: str):
    """Keep mount resolution and settings-dependent imports in the same guard."""
    with _seed_errors(module_name):
        resolve_seed_mounts()
        yield


def run_seed(main) -> None:
    with _seed_errors("__main__"):
        raise SystemExit(main())
