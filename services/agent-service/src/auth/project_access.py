"""Agent management and chat address an entire project.

A model grant alone cannot authorize either surface. Management also
excludes embed principals, while chat enforces their project scope.

Why the per-module wrappers stay
--------------------------------
Callers do NOT import ``require_project_role`` directly; each module keeps a
named wrapper (``_require_project_viewer`` and friends). That is deliberate,
for two independent reasons:

* ``tests/test_project_route_authorization_coverage.py`` certifies a route by
  AST-matching an awaited bare ``Name`` against a known set of gate names.
  Keeping the names keeps that guard meaningful.
* A large number of existing tests patch ``src.api.<module>.get_tenant_db``.
  This module therefore never imports ``get_tenant_db``: the caller passes its
  own module-level symbol in as ``db_factory``, and because a wrapper body
  references the bare name, it resolves from the wrapper's OWN module globals
  at call time — so every existing patch target keeps working unchanged. That
  session-factory indirection is the ONLY thing the wrappers own; the whole
  authorization decision lives here.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable, Optional
from uuid import UUID

from fastapi import HTTPException, status

from shared.auth.project_access import effective_binding_role, ensure_project_model_access
from src.auth.middleware import (
    CurrentEmbedUser,
    CurrentServiceUser,
    CurrentUser,
    is_human_tenant_admin_or_system_admin,
)

# Bug-1082 — the platform stores exactly one spelling, "modeler" (model-service
# rbac.py ROLE_HIERARCHY, the SPA AccessRole type, migration 0014
# user_access_bindings). "admin" is a valid PROJECT-binding role, distinct from
# the JWT-level tenant_admin.
MODELER_BINDING_ROLES: tuple[str, ...] = ("admin", "modeler")

# Every role is accepted at the read tier; expressed as None rather than as an
# enumeration so a role added to the platform later is admitted at the read
# tier without another edit here.
ANY_ROLE: Optional[tuple[str, ...]] = None


async def require_project_role(
    project_id: UUID,
    current_user: CurrentUser,
    *,
    db_factory: Callable[..., Any],
    roles: Optional[Iterable[str]] = ANY_ROLE,
    detail: str,
) -> None:
    """Authorize ``current_user`` against ``project_id``, or raise 403.

    ``db_factory`` is the CALLER's ``get_tenant_db`` symbol (see the module
    docstring for why it is injected rather than imported).

    ``roles`` restricts the accepted binding roles; ``None`` accepts any role
    (the read tier).

    Zero-binding projects deny every ordinary caller — F-021-04 HARD CUTOVER
    (Wave C decision #9, Bug-9442). This primitive used to carry a
    ``bootstrap_open`` parameter: when a tenant had ZERO bindings anywhere it
    admitted any authenticated caller on "first-run setup" configuration
    surfaces (the accepted-risk decision D2). Decision #9 removed that
    first-arriver grant everywhere — a binding-less project is a LEGACY state
    that only a human tenant/system admin may repair (via model-service),
    never a self-service claim. There is therefore no longer any posture in
    which a binding-less project admits an ordinary user: the branch is gone,
    not merely gated. Content surfaces (``_require_blocked_original_access``)
    already denied under the old ``bootstrap_open=False``; the configuration
    surfaces now share that same fail-closed behaviour.

    Principal types are decided BEFORE any binding lookup:

    * a human tenant admin or canonical human system admin passes by role;
    * an embed token and a service principal are refused outright. Neither has
      a ``UserAccessBinding`` — model-service only ever writes bindings for
      human identities — so previously they fell through to the lookup, missed,
      and then hit the ``bootstrap_open`` branch, which ADMITTED them in any
      tenant that happened to have no bindings yet. Refusing by type is
      strictly fail-closed and is independent of the cutover above. Embed
      tokens are additionally rejected upstream by ``forbid_embed_user`` on
      every route that calls this, and a service principal that is legitimately
      authorized reaches its route through a scope dependency and must return
      before calling this (see ``agent_config._authorize_refresh_derived``) —
      AUTH-RR-01: a service principal is scope-authorized at the route level
      and must never enter human binding lookup.
    """
    if is_human_tenant_admin_or_system_admin(current_user):
        return

    if isinstance(current_user, (CurrentEmbedUser, CurrentServiceUser)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )

    async for db in db_factory(current_user.tenant_id):
        role = await effective_binding_role(
            db, current_user.user_id, project_id=project_id, current_user=current_user,
        )
        if role is not None and (roles is None or role in roles):
            return
        break

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=detail,
    )


async def require_project_chat_access(
    db,
    current_user: CurrentUser,
    *,
    project_id: UUID,
    min_role: str = "viewer",
) -> None:
    """Chat admits scoped embeds. No service scope authorizes conversation access.

    Human callers need a project binding because these routes can span models.
    """
    if isinstance(current_user, CurrentServiceUser):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Service tokens cannot access conversational surfaces",
        )
    await ensure_project_model_access(
        db, current_user, project_id=project_id, min_role=min_role,
    )
