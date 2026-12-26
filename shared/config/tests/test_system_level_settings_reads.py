"""A setting with a system level is never read without a system session.

``get_setting`` walks model -> project -> tenant -> system, and reads the
system level only when it is given a system-database session. A key with a
system level read without one never sees the operator's value. A system-only
key is read with ``system_snapshot_get``; a model-and-system key with
``get_setting_model_or_system``.

This check reads every ``get_setting("<literal key>", ...)`` call in the
shared package and the services' source and fails on a key with a system
level called without ``system_session``. A key passed as a variable cannot be checked here.

Test escape: each setting's own tests patched the resolver.
Guard: this file. Tier: T1.
"""
from __future__ import annotations

import ast
from pathlib import Path

from shared.config.registry import has_key

_ROOT = Path(__file__).resolve().parents[3]  # .../tessallite
_LEVELS = ("model", "project", "tenant", "system")


def _sources():
    yield from (_ROOT / "shared").rglob("*.py")
    for src in (_ROOT / "services").glob("*/src"):
        yield from src.rglob("*.py")


def _call_name(node: ast.Call) -> str | None:
    return getattr(node.func, "id", None) or getattr(node.func, "attr", None)


def _get_setting_aliases(tree: ast.Module) -> set[str]:
    """Local names that bind ``shared.config.resolver.get_setting`` in this
    file (Bug-11205: an ``import ... as gs`` alias must not slip the walk)."""
    names = {"get_setting"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith(
            "config.resolver"
        ):
            for alias in node.names:
                if alias.name == "get_setting":
                    names.add(alias.asname or alias.name)
    return names


def test_no_system_only_key_is_read_through_a_tenant_session_alone():
    offenders = []
    checked = 0
    for path in _sources():
        if "tests" in path.parts:
            continue
        source = path.read_text(encoding="utf-8")
        # A call, or an alias import, names get_setting; other files are not
        # parsed.
        if "get_setting" not in source:
            continue
        tree = ast.parse(source)
        aliases = _get_setting_aliases(tree)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and _call_name(node) in aliases):
                continue
            if not (node.args and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                continue
            checked += 1
            key = node.args[0].value
            levels = [level for level in _LEVELS if has_key(key, level)]
            keywords = {keyword.arg for keyword in node.keywords}
            if "system" in levels and "system_session" not in keywords:
                offenders.append(f"{path.relative_to(_ROOT)}:{node.lineno} {key}")
    assert checked > 50, "the scan found too few get_setting calls; the walk is broken"
    assert not offenders, (
        "system-only settings read without a system session (always the default); "
        "read them with system_snapshot_get:\n" + "\n".join(offenders)
    )
