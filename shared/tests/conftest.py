"""Register the existing evidence gate for shared PostgreSQL-only tests."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[2] / "tests"))

from suite_gate import register_tier_gate  # noqa: E402
from shared.tests.authority_fence_fixtures import isolate_authority_fence_for_unit_tests  # noqa: E402,F401


def pytest_configure(config):
    register_tier_gate(config, "tessallite-shared-postgres-suite-gate")
