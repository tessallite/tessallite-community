"""Import another service's real modules without mixing its src package with ours.

Each service has its own src tree. Set aside the model-service modules during
the synchronous import and keep a separate module cache for each service.
"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from types import ModuleType

_SERVICES = Path(__file__).resolve().parents[2]
_service_trees: dict[str, dict[str, ModuleType]] = {}


def _src_modules() -> dict[str, ModuleType]:
    return {
        name: module for name, module in sys.modules.items()
        if name == "src" or name.startswith("src.")
    }


def import_service(service: str, *names: str) -> tuple[ModuleType, ...]:
    """Resolve absolute src imports from the named service, including dependencies."""
    root = str(_SERVICES / service)
    tree = _service_trees.setdefault(service, {})
    own = _src_modules()
    for name in own:
        del sys.modules[name]
    sys.modules.update(tree)
    sys.path.insert(0, root)
    try:
        modules = tuple(importlib.import_module(name) for name in names)
        for module in modules:
            if not module.__file__.startswith(root + os.sep):
                raise ImportError(f"{module.__name__} did not load from {root}")
    finally:
        sys.path.remove(root)
        tree.update(_src_modules())
        for name in _src_modules():
            del sys.modules[name]
        sys.modules.update(own)
    return modules
