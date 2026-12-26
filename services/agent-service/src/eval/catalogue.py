"""Load the process-flow scenario catalogue (data, not code)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from src.eval.coverage import CATALOGUE_PATH

SCRIPTED_ROOT = CATALOGUE_PATH.parent


def load_catalogue(path: Path | None = None) -> list[dict[str, Any]]:
    target = path or CATALOGUE_PATH
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{target} must be a non-empty YAML list")
    seen: set[str] = set()
    entries: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError(f"{target} entries must be objects")
        sid = item.get("id")
        if not isinstance(sid, str) or not sid.strip():
            raise ValueError("catalogue entry is missing id")
        if sid in seen:
            raise ValueError(f"duplicate catalogue id {sid!r}")
        seen.add(sid)
        entries.append(item)
    return entries


def scripted_path(relative: str | None) -> Path | None:
    if not relative:
        return None
    path = SCRIPTED_ROOT / relative
    if not path.is_file():
        raise FileNotFoundError(path)
    return path


def read_scripted_text(relative: str | None) -> str | None:
    path = scripted_path(relative)
    if path is None:
        return None
    return path.read_text(encoding="utf-8")
