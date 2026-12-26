"""Intent detection was deleted: the planner owns meaning."""
from __future__ import annotations

from pathlib import Path

import pytest


def test_intent_module_is_gone():
    with pytest.raises(ModuleNotFoundError):
        import src.planning.intent  # noqa: F401


def test_processor_does_not_import_intent():
    root = Path(__file__).resolve().parents[1] / "src"
    offenders = []
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "planning.intent" in text or "detect_analytical_intent" in text:
            offenders.append(str(path.relative_to(root.parent)))
    assert offenders == []
