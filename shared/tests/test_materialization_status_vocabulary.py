"""Lane 5 (owner option C): aggregates, pockets and Named Query results share one
status vocabulary. Guard: every family's stored and API-settable statuses are words of
``shared.materialization.status``, and no aggregate code path compares with the retired
word ``active``."""
from __future__ import annotations

import re
from pathlib import Path

from shared.db.models import NamedQueryArtifact
from shared.materialization import status
from shared.schemas.domains.aggregates_security import (
    ALLOWED_AGGREGATE_STATUSES,
    HEALTHY_AGGREGATE_STATUSES,
    USER_SETTABLE_AGGREGATE_STATUSES,
)

ROOT = Path(__file__).resolve().parents[2]


def test_every_family_uses_the_one_vocabulary():
    assert set(ALLOWED_AGGREGATE_STATUSES) <= status.ALL
    assert set(USER_SETTABLE_AGGREGATE_STATUSES) <= status.ALL
    assert status.SERVABLE in HEALTHY_AGGREGATE_STATUSES
    checks = [c for c in NamedQueryArtifact.__table__.constraints if "status IN" in str(getattr(c, "sqltext", ""))]
    named_query_words = set(re.findall(r"'(\w+)'", str(checks[0].sqltext)))
    assert named_query_words <= status.ALL and status.SERVABLE in named_query_words


def test_no_aggregate_code_path_uses_the_retired_active_word():
    offenders = []
    for path in list((ROOT / "services").glob("*/src/**/*.py")) + list((ROOT / "shared").glob("**/*.py")):
        if "tests" in path.parts or "migrations" in path.parts:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"AggregateDefinition\.status\s*(==|!=)\s*\"active\"|agg\w*\.status\s*(==|!=)\s*\"active\"", line):
                offenders.append(f"{path.relative_to(ROOT)}:{number}")
    assert offenders == []
