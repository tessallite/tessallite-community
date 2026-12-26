"""Portable project settings and their validation at the bundle boundary."""
from __future__ import annotations

from typing import Any

from shared.auth.roles import (
    JIT_DEFAULT_ROLE_ALIASES,
    JIT_DEFAULT_ROLE_KEY,
    normalize_jit_default_role,
)
from shared.config.registry import coerce, get_def, validate
from shared.git.model_repo import GitRemote


def project_import_jit_default_role(settings: dict[str, Any]) -> str | None:
    """Return the effective role of an explicit, validated bundled default."""
    value = settings.get(JIT_DEFAULT_ROLE_KEY)
    role = value["value"] if value is not None else None
    return normalize_jit_default_role(role) if role is not None else None


def validate_project_setting(key: str, value: Any) -> None:
    """Validate an ordinary setting without changing the stored JSON value."""
    if key == JIT_DEFAULT_ROLE_KEY:
        _validate_jit_default_role_setting(value)
        return
    definition = get_def(key, "project")
    coerced = coerce(value, definition)
    if type(value) is not type(coerced) or value != coerced:
        raise ValueError(f"Invalid value for project setting {key!r}")
    validate(value, definition)


def _validate_jit_default_role_setting(value: Any) -> None:
    """Preserve the stored wrapper and legacy role labels used by provisioning."""
    if value is None:
        return
    if isinstance(value, dict) and value.keys() == {"value"}:
        role = value["value"]
        if role is None or (isinstance(role, str) and role in JIT_DEFAULT_ROLE_ALIASES):
            return
    raise ValueError(f"Invalid value for project setting {JIT_DEFAULT_ROLE_KEY!r}")


_GIT_REMOTE_FIELDS = ("remote_url", "branch")


def portable_git_remote_value(value: Any, *, reject_extra_fields: bool) -> dict[str, Any]:
    """Return the validated Git address and branch without any credential fields."""
    if not isinstance(value, dict):
        raise ValueError("git_remote must be an object")

    if reject_extra_fields:
        unexpected = value.keys() - _GIT_REMOTE_FIELDS
        if unexpected:
            fields = ", ".join(f"git_remote.{field}" for field in sorted(unexpected))
            raise ValueError(
                f"Unexpected Git remote fields: {fields}. Use a passphrase envelope for credentials."
            )

    portable = {field: value[field] for field in _GIT_REMOTE_FIELDS if field in value}
    branch = portable.get("branch")
    if branch is not None and not isinstance(branch, str):
        raise ValueError("git_remote.branch must be a string or null")
    try:
        if branch:
            GitRemote(url=portable.get("remote_url"), branch=branch)
        else:
            GitRemote(url=portable.get("remote_url"))
    except (TypeError, ValueError):
        raise ValueError("Invalid git_remote.remote_url or git_remote.branch") from None
    return portable
