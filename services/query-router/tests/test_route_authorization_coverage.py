"""Bug-8588: every query-router API route reaches a project-binding terminal.

Every query-router API route addresses a model (path ``{model_id}``, query
``project_id`` / ``model_id``, a measure, or a request body naming the model or
a connection), so the rule is total: every mounted ``/api/v1`` route must reach,
through its handler or dependencies, a terminal authorization primitive keyed
by identity - the shared project-binding check (directly or via
``load_authorized_model``), or a tenant-admin-only gate. Authentication
(``get_current_user``) and capability checks (``require_capability``) certify
nothing. Analysis is ``shared/tests/route_scope_contract.py``; the synthetic
test proves an authentication-only route is reported.
"""
from __future__ import annotations

import importlib.util
import sys
import textwrap

import pytest

from shared.tests import route_scope_contract as contract

TERMINALS = frozenset({
    "shared.auth.project_access:ensure_project_model_access",
    "shared.auth.project_access:load_authorized_model",
    "shared.auth.middleware:require_tenant_admin",
    "shared.auth.middleware:require_system_admin",
    "shared.auth.middleware:require_service_scope_or_tenant_admin.<locals>._check",
    # Platform status routes (runtime workarea capacity) hold no tenant or
    # project data; the canonical human system-admin gate is stricter than
    # the tenant-admin gate above.
    "shared.auth.middleware:require_system_admin",
})
# Process probes carry no tenant or project data.
_UNAUTHENTICATED = frozenset({"/liveness", "/readiness", "/health", "/metrics"})


def _analyzer(extra_roots=()):
    return contract.Analyzer(
        roots=(contract.service_src("query-router"), contract.SHARED_ROOT, *extra_roots),
        terminals=TERMINALS,
    )


def _uncertified(routes, analyzer):
    return [
        f"{contract.route_key(r)} -> {contract.endpoint_identity(r)}"
        for r in routes
        if r.path not in _UNAUTHENTICATED
        and not contract.route_evidence(analyzer, r).terminal_params
    ]


def test_bug_8588_every_api_route_reaches_an_authorization_terminal():
    from src.main import app

    routes = contract.iter_api_routes(app.routes)
    api = [r for r in routes if r.path not in _UNAUTHENTICATED]
    assert len(api) >= 27, f"route enumeration collapsed: {len(api)}"
    assert {r.path for r in routes} - {r.path for r in api} <= _UNAUTHENTICATED
    missing = _uncertified(routes, _analyzer())
    assert not missing, (
        "query-router routes that reach no project-binding terminal (Bug-8588):\n"
        + "\n".join(missing)
    )


_SYNTHETIC = '''
from uuid import UUID
from fastapi import Depends, FastAPI
from shared.auth.middleware import get_current_user, require_capability
from shared.auth.project_access import load_authorized_model

app = FastAPI()


@app.get("/api/v1/models/{model_id}/open")
async def open_route(model_id: UUID, user=Depends(get_current_user), _c=Depends(require_capability("query"))):
    return model_id


@app.get("/api/v1/models/{model_id}/gated")
async def gated(model_id: UUID, user=Depends(get_current_user), db=None):
    await load_authorized_model(db, user, model_id=model_id)
'''


def test_bug_8588_authentication_and_capability_alone_are_reported(tmp_path):
    path = tmp_path / "qr_synthetic_routes.py"
    path.write_text(textwrap.dedent(_SYNTHETIC), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("qr_synthetic_routes_8588", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        routes = contract.iter_api_routes(module.app.routes)
        missing = _uncertified(routes, _analyzer(extra_roots=(tmp_path,)))
    finally:
        sys.modules.pop(spec.name, None)
    assert len(missing) == 1 and "/open" in missing[0], missing
