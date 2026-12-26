"""Shared effective-persona resolution for all services.

Resolves the authoritative persona for a request, considering:
1. Locked persona from the authenticated context (embed tokens).
2. Model modellers and platform operators with persona choice.
3. Technical persona holder — auto-resolves to the technical persona.
4. Audience-based assignment for regular users.
5. No persona on an open model; refusal on a model requiring a persona.

Resolution matrix (Q2):
- Embed with locked persona -> use locked; reject conflicts.
- Tenant administrators on restricted models -> standard audience assignment,
  unless they have a modeller binding for the model.
- Technical persona holder -> auto-resolve to technical persona.
- Assigned to 1 persona -> auto-resolve; reject other picks.
- Assigned to N>1 personas -> must pick from assigned list; reject omission.
- No assignment -> refusal when the model requires a persona; otherwise the
  default surface or a voluntary persona filter.
"""
from __future__ import annotations

import logging
import contextlib
import contextvars
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.middleware import (
    CurrentEmbedUser,
    CurrentServiceUser,
    CurrentUser,
    has_privileged_platform_role,
    is_canonical_human_system_admin,
    is_human_tenant_admin,
)
from shared.auth.project_access import effective_binding_role
from shared.auth.roles import PROJECT_MODELER_ROLE, project_role_level
from shared.auth.service_principal import KPI_SNAPSHOT_PRINCIPAL, KPI_SNAPSHOT_SCOPES
from shared.db.models import LocalUser, Model, Persona, PersonaTagRestriction, PersonaUser

logger = logging.getLogger(__name__)

def caller_roles(user: CurrentUser) -> set[str]:
    bag: set[str] = set()
    role = getattr(user, "role", None)
    if role:
        bag.add(role)
    extra = getattr(user, "roles", None)
    if extra:
        bag.update(extra)
    return bag


def is_privileged_by_role(user: CurrentUser) -> bool:
    return has_privileged_platform_role(user)


# Request-local memo for the two metadata reads shared by
# resolve_effective_persona and holds_technical_persona (Bug-11203): one
# query needs both, and assignments/bindings cannot change between the two
# reads of the same request. The memo is OPT-IN per request context
# (``persona_read_memo``), so services that write personas inside a request
# (model-service) see no change at all.
_PERSONA_READ_MEMO: "contextvars.ContextVar[dict | None]" = contextvars.ContextVar(
    "tessallite_persona_read_memo", default=None,
)


@contextlib.contextmanager
def persona_read_memo():
    """Memoize persona assignment/binding reads within this request context.

    The dict is created here, in this context: child tasks of the request
    share it deliberately, and no other request can observe it.
    """
    token = _PERSONA_READ_MEMO.set({})
    try:
        yield
    finally:
        _PERSONA_READ_MEMO.reset(token)


def _persona_memo_key(kind: str, db: AsyncSession, user: CurrentUser, model_id: UUID) -> tuple:
    return (
        kind,
        id(db),
        str(model_id),
        str(getattr(user, "user_id", "") or getattr(user, "email", "")),
    )


def _explicit_audience_match(persona: Persona, roles: set[str]) -> bool:
    """True when the persona names at least one of the caller's roles."""
    return bool(persona.audience_roles and set(persona.audience_roles) & roles)


def is_builtin_technical_persona(persona: Persona | None) -> bool:
    """Whether this row is the model's declared built-in persona."""
    return getattr(persona, "is_builtin_technical", False) is True


def persona_includes_hidden(persona: Persona | None) -> bool:
    """Only the declared built-in persona can include hidden fields."""
    return (
        is_builtin_technical_persona(persona)
        and getattr(persona, "includes_hidden_columns", False) is True
    )


def widens_visibility(persona: Persona) -> bool:
    """True when the persona WIDENS access rather than narrowing it.

    Two persona flags widen visibility past the model's default surface,
    so both are privilege-granting rather than voluntary filters:

    * The built-in Technical persona, which can expose explicitly hidden
      fields. It always needs its explicit audience even if hidden fields
      were disabled on an older model.
    * ``bypass_row_security`` — skips the row-level-security predicate
      entirely, so the holder reads every row regardless of RLS rules
      (F-008-30 / Bug-6136).

    A widening persona is a privileged surface: it is granted only on an
    explicit, non-empty audience-role match, is never "available to
    everyone" via an empty audience list, and is never a legitimate
    voluntary pick for a non-privileged caller.
    """
    return bool(
        is_builtin_technical_persona(persona)
        or getattr(persona, "bypass_row_security", False)
    )


# An identifier no measure, dimension or hierarchy carries.
NO_ACCESS_ID = "__no_access__"
_LIST_AND_SETTING = {
    "measure": ("included_measure_ids", "no_measure_access"),
    "dimension": ("included_dimension_ids", "no_dimension_access"),
    "hierarchy": ("included_hierarchy_ids", "no_hierarchy_access"),
}


def persona_allowed_ids(persona: Any, kind: str) -> list:
    """The identifiers of one kind a persona may use; the one reader of its lists.

    An empty list is no restriction. A persona given no access to the kind
    answers with one identifier that no object carries, so every reader's
    "restricted to these identifiers" branch restricts it to nothing. Accepts
    a persona row or its dictionary form.
    """
    list_field, setting = _LIST_AND_SETTING[kind]
    read = persona.get if isinstance(persona, dict) else lambda name: getattr(persona, name, None)
    if read(setting) is True:
        return [NO_ACCESS_ID]
    return list(read(list_field) or [])


def narrows_visibility(
    persona: Persona, *, has_tag_restrictions: bool = False,
) -> bool:
    """True when the persona NARROWING access rather than being a filter-only
    or unrestricted surface.

    F-008-03: an empty ``audience_roles`` list historically meant "available
    to everyone". Combined with a measure/dimension/hierarchy allow-list,
    default filters, or CLS tag restrictions, that assigned a locking
    persona to every caller and could deny the whole tenant (complex SQL
    403, hidden measures). Narrowing personas require an explicit role
    match, the same way widening personas already do.
    """
    if any(persona_allowed_ids(persona, kind) for kind in _LIST_AND_SETTING):
        return True
    if persona.default_filters:
        return True
    return bool(has_tag_restrictions)


class PersonaAudienceNarrowingError(ValueError):
    """A narrowing persona was persisted (or imported) with an empty audience.

    F-008-03 / Bug-9266: after explicit-audience assignment, an allow-listed
    persona with no ``audience_roles`` is assigned to nobody, so the
    restriction never applies. Reject at every writer instead.
    """


def payload_narrows_visibility(
    *,
    included_measure_ids=None,
    included_dimension_ids=None,
    included_hierarchy_ids=None,
    default_filters=None,
    restricted_tag_ids=None,
) -> bool:
    """True when a persona payload would narrow visibility (F-008-03).

    Filter-only empty everything (no allow-lists, no default filters, no
    tag restrictions) is unrestricted and may keep an empty audience.
    """
    if included_measure_ids:
        return True
    if included_dimension_ids:
        return True
    if included_hierarchy_ids:
        return True
    if default_filters:
        return True
    if restricted_tag_ids:
        return True
    return False


def reject_empty_audience_narrowing(
    audience_roles,
    *,
    included_measure_ids=None,
    included_dimension_ids=None,
    included_hierarchy_ids=None,
    default_filters=None,
    restricted_tag_ids=None,
) -> None:
    """Refuse a narrowing persona that names no audience role (F-008-03).

    Shared by REST create/update, YAML import, and snapshot ``_insert_personas``.
    """
    if audience_roles:
        return
    if not payload_narrows_visibility(
        included_measure_ids=included_measure_ids,
        included_dimension_ids=included_dimension_ids,
        included_hierarchy_ids=included_hierarchy_ids,
        default_filters=default_filters,
        restricted_tag_ids=restricted_tag_ids,
    ):
        return
    raise PersonaAudienceNarrowingError(
        "Set at least one audience role for a persona with field limits, "
        "default filters, or column restrictions. The audience determines "
        "who receives those settings."
    )


def is_in_audience(
    persona: Persona,
    roles: set[str],
    *,
    has_tag_restrictions: bool = False,
) -> bool:
    """Single audience predicate shared by resolution and listing (I-1).

    Regular personas: an empty ``audience_roles`` list means "available
    to everyone"; a non-empty list requires an intersection with the
    caller's roles.

    Visibility-widening personas (hidden-columns technical view, or
    ``bypass_row_security``; F-008-04 / F-008-30): privileged surfaces —
    they require an explicit, non-empty audience-role match and are never
    "for everyone" via an empty audience list. Otherwise an empty-audience
    bypass/technical persona would be silently assigned to every regular
    user, skipping RLS or exposing hidden columns tenant-wide. The grant
    role is :data:`shared.auth.roles.MODEL_TECHNICAL_ROLE` for seeded
    Technical personas.

    Visibility-narrowing personas (F-008-03): allow-lists, default
    filters, or CLS tag restrictions also require an explicit role match.
    Filter-only empty everything + empty audience stays "everyone".
    """
    if widens_visibility(persona) or narrows_visibility(
        persona, has_tag_restrictions=has_tag_restrictions,
    ):
        return _explicit_audience_match(persona, roles)
    return not persona.audience_roles or bool(
        set(persona.audience_roles) & roles
    )


async def _personas_given_to_account(
    db: AsyncSession, user: CurrentUser, persona_ids: list[UUID],
) -> set[UUID]:
    """Which of these personas user management gave to the caller's account.

    ``user_id`` of a human caller is the account's e-mail, which is unique; the
    account id is checked too when the session carries one.
    """
    if isinstance(user, (CurrentEmbedUser, CurrentServiceUser)) or not user.user_id:
        return set()
    query = (
        select(PersonaUser.persona_id)
        .join(LocalUser, LocalUser.id == PersonaUser.user_id)
        .where(
            PersonaUser.persona_id.in_(persona_ids),
            func.lower(LocalUser.email) == str(user.user_id).lower(),
        )
    )
    account_id = getattr(user, "account_id", None)
    if account_id is not None:
        query = query.where(LocalUser.id == account_id)
    return set((await db.execute(query)).scalars().all())


async def get_assigned_personas(
    db: AsyncSession, user: CurrentUser, model_id: UUID,
) -> list[Persona]:
    """Return personas in the model that the user is assigned to.

    A persona is assigned when an administrator gave it to the account in user
    management (``PersonaUser``), or when its audience admits one of the
    caller's roles (``is_in_audience``). An empty audience never assigns a
    persona that widens or narrows visibility.
    """
    memo = _PERSONA_READ_MEMO.get()
    key = _persona_memo_key("assigned", db, user, model_id)
    if memo is not None and key in memo:
        return memo[key]
    result = await db.execute(
        select(Persona).where(Persona.model_id == model_id)
    )
    all_personas = list(result.scalars().all())
    roles = caller_roles(user)
    tagged: set = set()
    if all_personas:
        # Bug-9263: a failed tag-restriction lookup used to treat every
        # persona as untagged. A CLS-only empty-audience persona then
        # looked unrestricted and was assigned to everyone (tenant lock)
        # while the failure was hidden. Fail the request instead.
        try:
            raw = (
                await db.execute(
                    select(PersonaTagRestriction.persona_id).where(
                        PersonaTagRestriction.persona_id.in_(
                            [p.id for p in all_personas]
                        )
                    )
                )
            ).scalars().all()
            tagged = set()
            for item in raw:
                pid = getattr(item, "id", item)
                tagged.add(UUID(str(pid)))
        except HTTPException:
            raise
        except Exception:
            logger.exception(
                "Bug-9263: PersonaTagRestriction lookup failed; "
                "refusing persona assignment rather than treating every "
                "persona as untagged"
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error_code": "PERSONA_ASSIGNMENT_UNAVAILABLE",
                    "message": (
                        "Persona assignment could not be determined "
                        "because a tag-restriction lookup failed. Retry "
                        "the request."
                    ),
                },
            )
    value = [
        p for p in all_personas
        if is_in_audience(p, roles, has_tag_restrictions=p.id in tagged)
    ]
    by_role = {p.id for p in value}
    others = [p.id for p in all_personas if p.id not in by_role]
    if others:
        held = by_role | await _personas_given_to_account(db, user, others)
        value = [p for p in all_personas if p.id in held]
    if memo is not None:
        memo[key] = value
    return value


async def load_persona_or_fail(
    db: AsyncSession, persona_id: UUID | str, model_id: UUID,
) -> Persona:
    try:
        uid = UUID(str(persona_id))
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Persona not found for model",
        )
    memo = _PERSONA_READ_MEMO.get()
    key = ("persona", id(db), model_id, uid)
    if memo is not None and key in memo:
        return memo[key]
    result = await db.execute(
        select(Persona).where(Persona.id == uid, Persona.model_id == model_id)
    )
    persona = result.scalar_one_or_none()
    if persona is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Persona not found for model",
        )
    if memo is not None:
        memo[key] = persona
    return persona


# Reserved presentation names of the model's seeded Technical persona.
TECHNICAL_PERSONA_SLUG = "technical"
TECHNICAL_PERSONA_NAME = "Technical"


async def require_persona_for_model(db: AsyncSession, model_id: UUID) -> None:
    """Set the live policy in the same transaction as a custom persona write."""
    await db.execute(
        update(Model)
        .where(Model.id == model_id, Model.require_persona.is_(False))
        .values(require_persona=True)
    )


async def _model_requires_persona(db: AsyncSession, model_id: UUID) -> bool:
    memo = _PERSONA_READ_MEMO.get()
    key = ("require-persona", id(db), model_id)
    if memo is not None and key in memo:
        return memo[key]
    required = await db.scalar(
        select(Model.require_persona).where(Model.id == model_id)
    ) is True
    if memo is not None:
        memo[key] = required
    return required


async def has_platform_persona_choice(
    db: AsyncSession, current_user: CurrentUser, model_id: UUID,
) -> bool:
    """Whether platform authority alone permits selecting any persona."""
    return is_privileged_by_role(current_user) and (
        not is_human_tenant_admin(current_user)
        or not await _model_requires_persona(db, model_id)
    )


def reserved_technical_identity_error(
    *,
    slug: str | None,
    name: str | None,
    builtin_slug: str | None = None,
    builtin_name: str | None = None,
    allow_builtin_row: bool = False,
    includes_hidden_columns: bool | None = None,
    is_builtin_technical: bool | None = None,
) -> str | None:
    """Return why ``slug``/``name`` break the Technical persona lock, or None.

    ``builtin_slug``/``builtin_name`` are the stored values when the persona
    being updated is the built-in one (stored slug ``technical``); pass None
    for a new persona or for any other persona. ``allow_builtin_row`` accepts
    the exact built-in pair (slug ``technical``, name ``Technical``): import
    re-creates the built-in persona from its exported row, while REST create
    never mints it (only the model-creation seed does). Shared by REST
    create/update and snapshot/YAML/project import (``_insert_personas``).
    """
    slug = (slug or "").strip()
    name = (name or "").strip()
    if builtin_slug is not None:
        if includes_hidden_columns is False:
            return "The built-in Technical persona always includes hidden fields."
        if slug != TECHNICAL_PERSONA_SLUG or name != (builtin_name or TECHNICAL_PERSONA_NAME):
            return (
                f"The built-in {TECHNICAL_PERSONA_NAME} persona cannot be "
                f"renamed: its name '{TECHNICAL_PERSONA_NAME}' and short name "
                f"'{TECHNICAL_PERSONA_SLUG}' are locked."
            )
        return None
    if (
        allow_builtin_row
        and slug == TECHNICAL_PERSONA_SLUG
        and name == TECHNICAL_PERSONA_NAME
    ):
        if is_builtin_technical is False:
            return "The Technical name is reserved for the built-in Technical persona."
        return None
    if is_builtin_technical is True:
        return "The built-in Technical persona must keep its reserved name and short name."
    if slug.lower() == TECHNICAL_PERSONA_SLUG or name.lower() == TECHNICAL_PERSONA_NAME.lower():
        return (
            f"The name '{TECHNICAL_PERSONA_NAME}' and short name "
            f"'{TECHNICAL_PERSONA_SLUG}' are reserved for the built-in "
            f"{TECHNICAL_PERSONA_NAME} persona. Choose another name."
        )
    if includes_hidden_columns is True:
        return "Only the built-in Technical persona can include hidden fields."
    return None


async def has_project_modeller_binding(
    db: AsyncSession, current_user: CurrentUser, model_id: UUID,
) -> bool:
    """Persona decision 4 (owner, 2026-09-23): the project-level Modeller rule.

    True when the caller holds an ``admin``/``modeler`` binding on the model's
    project or on the model itself (a model binding wins over the project
    binding). Embed and service principals have no human bindings.
    """
    if isinstance(current_user, (CurrentEmbedUser, CurrentServiceUser)):
        return False
    memo = _PERSONA_READ_MEMO.get()
    key = _persona_memo_key("modeller-binding", db, current_user, model_id)
    if memo is not None and key in memo:
        return memo[key]
    model = await db.get(Model, model_id)
    if model is None:
        value = False
    else:
        role = await effective_binding_role(
            db, current_user.user_id, project_id=model.project_id, model_id=model_id,
            current_user=current_user,
        )
        value = role is not None and (
            project_role_level(role) <= project_role_level(PROJECT_MODELER_ROLE)
        )
    if memo is not None:
        memo[key] = value
    return value


async def holds_technical_persona(
    db: AsyncSession, current_user: CurrentUser, model_id: UUID,
) -> bool:
    """Whether the caller has the model's technical persona available, used or
    not in the current request: an administrator or Modeller (who default to
    it), or a user assigned a persona that includes hidden columns. An
    authenticated locked persona is a model-scoped grant, including for an
    embed principal; its free-text RLS role is not a grant. Lookup failures
    propagate so a failed transaction cannot continue preparing the request.
    """
    if current_user is None:
        return False
    locked_id = getattr(current_user, "persona_id", None)
    if locked_id is not None:
        try:
            locked = await load_persona_or_fail(db, locked_id, model_id)
        except HTTPException as exc:
            if exc.status_code != status.HTTP_404_NOT_FOUND:
                raise
            return False
        return persona_includes_hidden(locked)
    if isinstance(current_user, (CurrentEmbedUser, CurrentServiceUser)):
        return False
    if (
        await has_platform_persona_choice(db, current_user, model_id)
        or await has_project_modeller_binding(db, current_user, model_id)
    ):
        return persona_includes_hidden(await load_technical_persona(db, model_id))
    return any(persona_includes_hidden(p) for p in await get_assigned_personas(db, current_user, model_id))


async def load_technical_persona(db: AsyncSession, model_id: UUID) -> Persona | None:
    """Resolve the unique declared built-in persona for this model."""
    memo = _PERSONA_READ_MEMO.get()
    key = ("technical-persona", id(db), model_id)
    if memo is not None and key in memo:
        return memo[key]
    persona = (
        await db.execute(
            select(Persona).where(
                Persona.model_id == model_id,
                Persona.is_builtin_technical.is_(True),
            )
        )
    ).scalar_one_or_none()
    if memo is not None:
        memo[key] = persona
    return persona


PERSONA_CHOICE_REQUIRED_DETAIL = "You have multiple personas assigned — please select one"


def _uses_kpi_default(
    current_user: CurrentUser, model_id: UUID, kpi_composite_home_model_id: UUID | None = None,
) -> bool:
    return (
        isinstance(current_user, CurrentServiceUser)
        and current_user.service_principal == KPI_SNAPSHOT_PRINCIPAL
        and KPI_SNAPSHOT_SCOPES.issubset(current_user.service_scopes)
        and current_user.kpi_model_id is not None
        and current_user.kpi_model_id in (model_id, kpi_composite_home_model_id)
    )


def _default_technical(assigned: list[Persona]) -> Persona | None:
    # Technical-persona holder: get_assigned_personas only includes a
    # hidden-columns persona on an explicit audience-role match
    # (F-008-04), so this branch fires for genuine holders only — never
    # for every viewer because the seeded persona had an empty audience.
    return next(
        (p for p in assigned if persona_includes_hidden(p)),
        None,
    )


async def _technical_holder_choices(
    db: AsyncSession, technical: Persona, assigned: list[Persona], model_id: UUID,
) -> list[Persona]:
    """Personas a Technical holder may use: Technical, their own, and narrower ones.

    Technical is the holder's default. They may name another persona of the
    model, for example to test what its audience sees. A persona that skips row
    security shows rows Technical does not, so it needs its own assignment. When
    the Technical persona itself was given limits, no other persona is known to
    be narrower, so only the assigned ones remain.
    """
    tagged = await db.scalar(
        select(PersonaTagRestriction.persona_id)
        .where(PersonaTagRestriction.persona_id == technical.id)
        .limit(1)
    ) is not None
    if narrows_visibility(technical, has_tag_restrictions=tagged):
        return assigned
    held = {p.id for p in assigned}
    result = await db.execute(select(Persona).where(Persona.model_id == model_id))
    return [
        p for p in result.scalars().all()
        if p.id in held or not widens_visibility(p)
    ]


async def resolve_persona_catalogue(
    db: AsyncSession, current_user: CurrentUser, model_id: UUID,
    *, report_assignment_required: bool = False,
) -> tuple[list[Persona], Persona | None, bool]:
    """Selectable audience, default and whether omitting the ID is allowed."""
    with persona_read_memo():
        try:
            default = await resolve_effective_persona(
                db, current_user=current_user, model_id=model_id, requested_persona_id=None,
            )
        except HTTPException as exc:
            if exc.status_code != status.HTTP_403_FORBIDDEN:
                raise
            if isinstance(exc.detail, dict) and exc.detail.get("error_code") == "PERSONA_ASSIGNMENT_REQUIRED":
                if report_assignment_required:
                    raise
                return [], None, False
            if exc.detail != PERSONA_CHOICE_REQUIRED_DETAIL:
                raise
            default = None
            automatic = False
        else:
            automatic = True

        if _uses_kpi_default(current_user, model_id):
            return [], None, True
        if default is not None and getattr(current_user, "persona_id", None) is not None:
            return [default], default, True
        if (
            await has_platform_persona_choice(db, current_user, model_id)
            or await has_project_modeller_binding(db, current_user, model_id)
        ):
            result = await db.execute(select(Persona).where(Persona.model_id == model_id))
            items = list(result.scalars().all())
        else:
            items = await get_assigned_personas(db, current_user, model_id)
            technical = _default_technical(items)
            if technical is not None:
                items = await _technical_holder_choices(db, technical, items, model_id)
        return items, default, automatic


async def resolve_effective_persona(
    db: AsyncSession,
    *,
    current_user: CurrentUser,
    model_id: UUID,
    requested_persona_id: UUID | str | None,
    kpi_composite_home_model_id: UUID | None = None,
) -> Persona | None:
    """Return the authoritative Persona for a metadata or execution request.

    ``None`` represents the model's default persona. The KPI endpoints may
    admit that persona through the verified service grant for this model.
    For a validated composite operand, the router supplies the home model
    whose deployed composite declared that operand.
    """
    if _uses_kpi_default(current_user, model_id, kpi_composite_home_model_id):
        if requested_persona_id is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="KPI service grant requires its model's default persona",
            )
        return None

    locked_id: str | None = getattr(current_user, "persona_id", None)

    if locked_id is not None:
        if (
            requested_persona_id is not None
            and str(requested_persona_id) != str(locked_id)
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Persona does not match authenticated context",
            )
        return await load_persona_or_fail(db, locked_id, model_id)

    # Canonical system logins keep their Technical default. Modellers derive
    # their default from a binding on the project or model below.
    if await has_platform_persona_choice(db, current_user, model_id):
        if requested_persona_id is not None:
            return await load_persona_or_fail(db, requested_persona_id, model_id)
        if is_canonical_human_system_admin(current_user) or (
            isinstance(current_user, CurrentServiceUser) and current_user.role == PROJECT_MODELER_ROLE
        ):
            technical = await load_technical_persona(db, model_id)
            if persona_includes_hidden(technical):
                return technical
        return None

    is_modeller = await has_project_modeller_binding(db, current_user, model_id)
    if is_modeller:
        if requested_persona_id is not None:
            return await load_persona_or_fail(db, requested_persona_id, model_id)
        technical = await load_technical_persona(db, model_id)
        if persona_includes_hidden(technical):
            return technical

    assigned = await get_assigned_personas(db, current_user, model_id)

    tech = _default_technical(assigned)
    if tech is not None:
        if requested_persona_id is None or str(requested_persona_id) == str(tech.id):
            return tech
        choices = await _technical_holder_choices(db, tech, assigned, model_id)
        chosen = next((p for p in choices if str(p.id) == str(requested_persona_id)), None)
        if chosen is None:
            raise _persona_not_available()
        return chosen

    if not assigned:
        if not is_modeller and await _model_requires_persona(db, model_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "PERSONA_ASSIGNMENT_REQUIRED",
                    "message": "This model requires a persona. Ask a modeller to assign you one.",
                },
            )
        if requested_persona_id is not None:
            try:
                persona = await load_persona_or_fail(db, requested_persona_id, model_id)
            except HTTPException:
                raise _persona_not_available() from None
            # F-008-04 / F-008-30: a voluntary pick may only NARROW
            # visibility. A hidden-columns or bypass_row_security persona
            # WIDENS it (exposes hidden columns / skips RLS), so a
            # non-privileged caller with no assignment may never select
            # one — that is a privilege escalation. Such personas require
            # an explicit audience-role grant.
            if widens_visibility(persona):
                raise _persona_not_available()
            return persona
        return None

    if len(assigned) == 1:
        if requested_persona_id is not None:
            if str(requested_persona_id) != str(assigned[0].id):
                raise _persona_not_available()
        return assigned[0]

    assigned_ids = {str(p.id) for p in assigned}
    if requested_persona_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=PERSONA_CHOICE_REQUIRED_DETAIL,
        )
    req_str = str(requested_persona_id)
    if req_str not in assigned_ids:
        raise _persona_not_available()
    return next(p for p in assigned if str(p.id) == req_str)


def _persona_not_available() -> HTTPException:
    """The one refusal for a persona a caller may not use.

    A persona of another model, one that does not exist and one that exists
    but is not the caller's to choose get the same answer, so a refusal never
    tells which persona ids exist.
    """
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="You are not assigned to this persona",
    )
