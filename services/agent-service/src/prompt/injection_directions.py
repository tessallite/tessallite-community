"""Load the shipped injection-directions file for planner, narrator and judge."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

_PATH = Path(__file__).resolve().parents[2] / "config" / "injection_directions.txt"
_ROLES = ("planner", "narrator", "judge")


@lru_cache(maxsize=1)
def _sections() -> dict[str, str]:
    if not _PATH.is_file():
        raise FileNotFoundError(f"Injection directions file missing: {_PATH}")
    text = _PATH.read_text(encoding="utf-8")
    current = ""
    buckets: dict[str, list[str]] = {role: [] for role in ("shared", *_ROLES)}
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("## "):
            heading = line[3:].strip().lower()
            current = heading if heading in buckets else ""
            continue
        if current and line:
            buckets[current].append(line)
    missing = [name for name, lines in buckets.items() if not lines]
    if missing:
        raise ValueError(f"Injection directions missing sections: {missing}")
    return {name: "\n".join(lines) for name, lines in buckets.items()}


def load_injection_directions(role: str) -> str:
    """Shared block plus the named role addition."""
    key = role.strip().lower()
    if key not in _ROLES:
        raise ValueError(f"Unknown injection-directions role: {role!r}")
    parts = _sections()
    return parts["shared"] + "\n\n" + parts[key]
