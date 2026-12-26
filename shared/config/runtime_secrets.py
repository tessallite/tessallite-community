"""Fail-closed reading of required runtime secrets.

Bug-10212: ``scripts/seed_acme_demo_project.py`` imported this from
``deploy/investor-demo/runtime_config.py``, which Bug-10153 removed with the
investor-demo-rc deployment, leaving the demo seed unimportable. The function
now lives in ``shared`` so every caller (local deploy, reseed, tests) reaches
it.

A secret comes from exactly one source: the environment variable ``NAME`` or a
mounted file named by ``NAME_FILE``. There are no defaults, and secret values
never appear in an error message.
"""
from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path


class RuntimeConfigError(ValueError):
    """Required runtime configuration is absent or ambiguous."""


def _normalise_names(name_or_names: str | Sequence[str]) -> tuple[str, ...]:
    names = (name_or_names,) if isinstance(name_or_names, str) else tuple(name_or_names)
    if not names or any(not isinstance(name, str) or not name for name in names):
        raise RuntimeConfigError("runtime configuration contains an invalid variable name")
    if any(name.endswith("_FILE") for name in names):
        raise RuntimeConfigError("runtime configuration names must not end with _FILE")
    if len(set(names)) != len(names):
        raise RuntimeConfigError("runtime configuration contains duplicate variable names")
    return names


def _validate_secret(value: str, *, source_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise RuntimeConfigError(f"required runtime secret {source_name} is empty")
    if "\x00" in value:
        raise RuntimeConfigError(f"required runtime secret {source_name} contains a NUL byte")
    return value


def _read_secret_file(path_text: str, *, source_name: str) -> str:
    if not isinstance(path_text, str) or not path_text:
        raise RuntimeConfigError(f"required secret file path {source_name} is empty")
    path = Path(path_text)
    if not path.is_file():
        raise RuntimeConfigError(f"required secret file {source_name} is unavailable")
    try:
        value = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise RuntimeConfigError(f"required secret file {source_name} could not be read") from exc
    # Secret mounts conventionally end with one newline; other whitespace may
    # be part of the credential.
    return _validate_secret(value.rstrip("\r\n"), source_name=source_name)


def read_required_secret(
    name_or_names: str | Sequence[str],
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Read one required secret from exactly one environment/file source.

    With aliases, setting more than one of them is rejected even when the
    values match: one authority is safer than silently picking one.
    """
    names = _normalise_names(name_or_names)
    env = os.environ if environ is None else environ
    sources: list[tuple[str, str, str]] = []
    for name in names:
        if name in env:
            sources.append(("value", name, env[name]))
        file_name = f"{name}_FILE"
        if file_name in env:
            sources.append(("file", file_name, env[file_name]))

    if not sources:
        joined = ", ".join((*names, *(f"{name}_FILE" for name in names)))
        raise RuntimeConfigError(f"required runtime secret is missing; set one of: {joined}")
    if len(sources) > 1:
        raise RuntimeConfigError(
            "required runtime secret has ambiguous sources: "
            + ", ".join(source[1] for source in sources)
        )
    kind, source_name, raw_value = sources[0]
    if kind == "file":
        return _read_secret_file(raw_value, source_name=source_name)
    return _validate_secret(raw_value, source_name=source_name)
