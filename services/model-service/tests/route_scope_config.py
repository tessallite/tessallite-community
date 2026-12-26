"""model-service configuration for ``shared/tests/route_scope_contract.py``.

Not a test module. The three route-scope guards (Bug-8588, Bug-8880/8883,
Bug-8931) build their analyser here so they share one definition of this
service's binders and authorization terminals.
"""
from __future__ import annotations

import pathlib
from typing import Iterable

from shared.tests.route_scope_contract import SHARED_ROOT, Analyzer, service_src

MODEL_SERVICE_SRC = service_src("model-service")

# ``_scope`` binders build their ownership predicate dynamically
# (``scoped_select`` joins through the ownership-parent map), so the evidence
# shapes cannot see it. (child, parent) in each binder's own parameter names.
BINDERS: dict[str, tuple[tuple[str, str], ...]] = {
    "src.api._scope:ensure_ref_in_model": (("ref_id", "model_id"), ("model_id", "project_id")),
    "src.api._scope:ensure_refs_in_model": (("ref_ids", "model_id"), ("model_id", "project_id")),
    "src.api._scope:ensure_target_in_model": (("target_id", "model_id"), ("model_id", "project_id")),
    "src.api._scope:ensure_calendar_table_in_model": (
        ("calendar_table_id", "model_id"), ("model_id", "project_id"),
    ),
    "src.api._scope:ensure_ref_in_project": (("ref_id", "project_id"),),
    "src.api._scope:scoped_select": (("model_id", "project_id"),),
    "src.api._scope:_lookup_scoped": (("ref_id", "model_id"), ("model_id", "project_id")),
}
STATEMENT_MODEL_SCOPERS = frozenset({"src.api._scope:scoped_select"})

# Terminal project-binding authorization primitives, by identity. A route
# addressing a project is certified only if one of these receives its project
# parameter (or a parameter already proven to belong to that project).
#   * require_role(...)'s dependency: the per-request UserAccessBinding lookup.
#   * ensure_project_model_access: the shared binding check (reached through
#     load_authorized_model and the service-local wrappers).
#   * resolve_listable_model_scope: the model LIST authorization.
#   * require_tenant_admin: tenant-wide admin, stricter than any project role;
#     certifies without a project parameter.
TERMINALS = frozenset({
    "src.auth.rbac:require_role.<locals>._dependency",
    "shared.auth.project_access:ensure_project_model_access",
    "src.auth.rbac:resolve_listable_model_scope",
    "shared.auth.middleware:require_tenant_admin",
})
PROJECTLESS_TERMINALS = frozenset({"shared.auth.middleware:require_tenant_admin"})


def make_analyzer(extra_roots: Iterable[pathlib.Path] = ()) -> Analyzer:
    return Analyzer(
        roots=(MODEL_SERVICE_SRC, SHARED_ROOT, *extra_roots),
        terminals=TERMINALS,
        binders=BINDERS,
        statement_model_scopers=STATEMENT_MODEL_SCOPERS,
    )
