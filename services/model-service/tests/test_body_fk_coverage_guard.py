"""Structural guards kept from the first body-FK coverage pass.

Bug-8940: the lock-coverage scanner still imports and finds endpoints.

The route-scope properties this file used to approximate by NAME (Bug-8588
route authorization, Bug-8880 chain binding, Bug-8931 body foreign keys) are
asserted by ``tests/test_route_scope_guards.py``, which analyses what each
handler actually does. The weaker name-based checks were removed so they cannot
be mistaken for that proof, and the Bug-8989 "scoped_select exists" checks
were removed because they asserted nothing about the read path.
"""
from __future__ import annotations


import pytest

import src.api as _api_pkg

pytestmark = pytest.mark.unit


def test_lock_coverage_scanner_imports_cleanly():
    """Bug-8940: the lock-coverage scanner module must import without error,
    proving all its references are resolved.
    """
    from shared.db.model_lock_coverage import (
        discover_api_modules,
        effective_from_source,
        lock_is_effective,
        model_scoped_mutating_endpoints,
    )
    # The discovery must find modules
    modules = discover_api_modules(_api_pkg)
    assert len(modules) > 0, "lock-coverage discovery found no API modules"
    # And the endpoint scanner must work
    endpoints = list(model_scoped_mutating_endpoints(_api_pkg))
    assert len(endpoints) > 0, (
        "lock-coverage endpoint scanner found no model-scoped mutating endpoints"
    )
