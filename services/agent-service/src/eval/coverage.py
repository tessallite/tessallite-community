"""Coverage gate for the agent process-flow specification.

Reads step and exit ids from section 3 of
``docs/strategy/strategy_agent-process-flow-specification.md`` and compares
them to the scenario catalogue. A new process branch cannot ship without a
catalogue row that lists its id in ``covers``.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

try:
    _REPO_ROOT = Path(__file__).resolve().parents[5]
except IndexError:
    _REPO_ROOT = Path(__file__).resolve().parents[-1]
SPEC_PATH = (
    _REPO_ROOT
    / "docs"
    / "strategy"
    / "strategy_agent-process-flow-specification.md"
)
CATALOGUE_PATH = (
    Path(__file__).resolve().parents[2]
    / "tests"
    / "scenarios"
    / "catalogue.yaml"
)

_STEP_ROW = re.compile(r"^\| ([A-Z][0-9]+[a-z]?) \|")
_EXIT_ROW = re.compile(r"^\| \*\*(X-[A-Z]+)")
_SECTION_3 = re.compile(r"^## 3\. ", re.MULTILINE)
_SECTION_4 = re.compile(r"^## 4\. ", re.MULTILINE)


def specification_ids(spec_text: str | None = None) -> frozenset[str]:
    """Return every step and exit id defined in specification section 3."""
    text = spec_text if spec_text is not None else SPEC_PATH.read_text(encoding="utf-8")
    start = _SECTION_3.search(text)
    end = _SECTION_4.search(text)
    if start is None or end is None or end.start() <= start.start():
        raise ValueError("could not locate specification section 3")
    body = text[start.start() : end.start()]
    ids: set[str] = set()
    for line in body.splitlines():
        step = _STEP_ROW.match(line)
        if step:
            ids.add(step.group(1))
            continue
        exit_id = _EXIT_ROW.match(line)
        if exit_id:
            ids.add(exit_id.group(1))
    if not ids:
        raise ValueError("specification section 3 declared no step ids")
    return frozenset(ids)


def catalogue_cover_ids(entries: list[dict[str, Any]]) -> frozenset[str]:
    covered: set[str] = set()
    for entry in entries:
        covers = entry.get("covers") or []
        if not isinstance(covers, list):
            raise ValueError(f"scenario {entry.get('id')!r} covers must be a list")
        for item in covers:
            if not isinstance(item, str) or not item:
                raise ValueError(f"scenario {entry.get('id')!r} has a blank cover id")
            covered.add(item)
    return frozenset(covered)


def uncovered_ids(entries: list[dict[str, Any]], spec_text: str | None = None) -> list[str]:
    required = specification_ids(spec_text)
    covered = catalogue_cover_ids(entries)
    return sorted(required - covered)
