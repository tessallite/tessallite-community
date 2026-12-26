"""Platform-aware Tree-sitter grammar artifact resolution."""
from __future__ import annotations

import os
import platform
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class GrammarArtifact:
    """Resolved paths for one Tree-sitter grammar."""

    grammar_dir: Path
    library_path: Path


_SYSTEM_SUFFIX = {
    "Windows": ".dll",
    "Linux": ".so",
    "Darwin": ".dylib",
}


def resolve_grammar_artifact(
    *,
    grammar_name: str,
    base_dir: Path | str,
    system: str | None = None,
    machine: str | None = None,
) -> GrammarArtifact:
    """Return the native artifact path for the current platform.

    The gateway image build and host-local builds both use ``grammars/.cache``.
    The filename includes the OS and CPU architecture.
    """

    root = Path(base_dir)
    current_system = system or platform.system()
    current_machine = machine or platform.machine()
    suffix = _SYSTEM_SUFFIX.get(current_system)
    if suffix is None:
        suffix = ".dll" if os.name == "nt" else ".so"

    normalized_system = _slug(current_system or "unknown")
    normalized_machine = _slug(current_machine or "unknown")
    cache_path = root / ".cache" / (
        f"{grammar_name}-{normalized_system}-{normalized_machine}{suffix}"
    )
    return GrammarArtifact(
        grammar_dir=root / f"tree-sitter-{grammar_name}",
        library_path=cache_path,
    )


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-") or "unknown"
