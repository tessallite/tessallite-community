"""Author model personas and inspect their access policies.

Populated include lists allow only the listed objects. Empty lists impose no
restriction of their own, and explicit no-access flags deny an object kind.
The measure, dimension and hierarchy delete routes use
``strip_id_from_personas`` to remove deleted references from persona policies.
"""
from __future__ import annotations

import hmac
import json
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, StrictBool
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.attributes import flag_modified

from shared.auth.project_access import load_scoped_record
from shared.config.settings import get_settings
from shared.security.restricted_column_closure import ScopedColumns, restricted_columns_by_persona
from shared.db.model_write_lock_guard import model_write_lock_exempt
from shared.db.models import (
    DataTag,
    Dimension,
    HierarchyDefinition,
    Measure,
    Model,
    ModelColumn,
    ModelParameter,
    ModelTable,
    ModelVersion,
    Persona,
    PersonaTagRestriction,
    ProjectPersonaModelScope,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
)
from shared.schemas.domains.aggregates_security import (
    is_persona_dimension_id,
    persona_filter_value_is_valid,
    persona_parameter_value_is_valid,
)
from shared.db.session import get_tenant_db
from shared.deploy_resolver_core import index_snapshot_rows
from shared.security.persona_filter_keys import UNRESOLVED_DIMENSION_FILTER_PREFIX
from shared.auth.roles import MODEL_TECHNICAL_ROLE
from src.api._measure_rename_publication import previous_published_version
from shared.security.persona_resolver import (
    load_persona_or_fail,
    TECHNICAL_PERSONA_NAME,
    TECHNICAL_PERSONA_SLUG,
    PersonaAudienceNarrowingError,
    has_project_modeller_binding,
    is_builtin_technical_persona,
    load_technical_persona,
    payload_narrows_visibility,
    persona_allowed_ids,
    persona_includes_hidden,
    reject_empty_audience_narrowing,
    require_persona_for_model,
    reserved_technical_identity_error,
    resolve_persona_catalogue,
)
from shared.schemas.pydantic_models import (
    PersonaCreate,
    PersonaResolution,
    PersonaResponse,
    PersonaUpdate,
)
from shared.audit.logger import audit_required
from shared.webhooks.dispatcher import emit_webhook_logged as emit_webhook
from src.api._model_lock import acquire_model_definition_lock
from src.api._security_epoch import bump_security_epoch
from src.api._scope import ensure_model_in_project
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role, role_can_author


router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}",
    tags=["personas"],
)


_INCLUDED_FIELDS = (
    "included_measure_ids",
    "included_dimension_ids",
    "included_hierarchy_ids",
)
_NO_ACCESS_FIELDS = ("no_measure_access", "no_dimension_access", "no_hierarchy_access")


def _effective_lists(values: dict) -> dict:
    """The three lists as every reader sees them, for the audience guard."""
    return {
        f"included_{kind}_ids": persona_allowed_ids(values, kind)
        for kind in ("measure", "dimension", "hierarchy")
    }


# Canonical seeded "Technical" persona. Every model gets one at creation so the
# hidden-columns technical catalogue (surfaced by the gateway as
# ``<slug>_technical``) is available immediately. Mirrors migrations 0042 (seed)
# + 0124 (audience gate); those only seeded models that predated the migration,
# so models created afterwards had an inert technical flow (Bug-6138).
TECHNICAL_PERSONA_DESCRIPTION = (
    "Auto-seeded technical view — shows every column including those "
    "marked hidden on the business view."
)


class PersonaParameterCollision(BaseModel):
    """One stored legacy key, tied to no dimension, named like a deployed parameter.

    A dimension UUID key is never reported: it targets its dimension, and a
    same-named ``@parameter`` override applies independently. The value is
    deliberately not returned: filter values may contain sensitive business
    data.
    """

    persona_id: UUID
    persona_name: str
    persona_slug: str
    default_filter_key: str
    parameter_name: str
    suggested_key: str


class PersonaParameterCollisionPreflightResponse(BaseModel):
    """Read-only persisted-persona/deployed-parameter collision report."""

    model_id: UUID
    deployed_version_id: UUID | None
    collisions: list[PersonaParameterCollision]


class PersonaAccessPolicy(BaseModel):
    require_persona: StrictBool


class PersonaAccessPolicyResponse(PersonaAccessPolicy):
    can_edit: bool


async def seed_technical_persona(db, model_id: UUID) -> Persona:
    """Seed (or return the existing) canonical Technical persona for a model.

    Idempotent: if the declared Technical persona already exists on the
    model (imported bundle, migration 0042, or a re-run) it is returned
    unchanged. The row is flushed but NOT committed — the caller owns the
    transaction boundary so model creation and persona seeding commit atomically.

    The persona exposes hidden columns (``includes_hidden_columns=True``) and is
    gated to the ``model_technical`` audience role, matching migration 0124 so a
    non-technical viewer is not force-locked into the technical view.
    """
    # Bug-7982 R7 (review round 5, F1): this helper is part of a WHOLESALE
    # REBUILD of snapshot-owned state into a model created in the caller's own
    # transaction, so it is a DELIBERATE non-holder of the per-model
    # definition lock. The exemption is declared HERE, not at each call site:
    # round 5 found 13 call sites where the caller exempted
    # rehydrate_into_live and then wrote personas/model_versions unexempt two
    # lines later, flooding the runtime write guard's report and muting it for
    # real violations.
    async with model_write_lock_exempt(
        db, "seed: canonical Technical persona for a model created in this transaction"
    ):
        existing = await load_technical_persona(db, model_id)
        if existing is not None:
            return existing
        persona = Persona(
            model_id=model_id,
            name=TECHNICAL_PERSONA_NAME,
            slug=TECHNICAL_PERSONA_SLUG,
            description=TECHNICAL_PERSONA_DESCRIPTION,
            included_measure_ids=[],
            included_dimension_ids=[],
            included_hierarchy_ids=[],
            audience_roles=[MODEL_TECHNICAL_ROLE],
            default_filters={},
            bypass_row_security=False,
            includes_hidden_columns=True,
            is_builtin_technical=True,
        )
        db.add(persona)
        await db.flush()
        return persona


async def strip_id_from_personas(
    db,
    *,
    model_id: UUID,
    object_id: UUID,
    object_class: str,
    actor_email: str,
) -> list[str]:
    """Remove ``object_id`` from every persona on ``model_id``.

    ``object_class`` is one of ``measure | dimension | hierarchy``. Returns
    the names of personas that were touched, so the caller can surface
    them to the user as a warning.

    Bug-7793: also sweeps ``ProjectPersonaModelScope`` rows for the same
    model_id. Project persona scopes carry ``included_measure_ids`` and
    ``included_dimension_ids`` JSONB arrays that reference the same objects
    as model-level personas. Without this sweep, deleting a measure or
    dimension left dangling UUIDs in the project-persona scope arrays,
    silently shrinking the agent's grounded attribute set with no
    operator-visible cause.
    """
    field_map = {
        "measure": "included_measure_ids",
        "dimension": "included_dimension_ids",
        "hierarchy": "included_hierarchy_ids",
    }
    field = field_map.get(object_class)
    if field is None:
        raise ValueError(f"Unknown persona object_class {object_class!r}")
    result = await db.execute(
        select(Persona).where(Persona.model_id == model_id)
    )
    touched: list[str] = []
    custom_persona_changed = False
    target = str(object_id)
    for p in result.scalars().all():
        ids = list(getattr(p, field) or [])
        if target in ids:
            remaining_ids = [i for i in ids if i != target]
            changes = {field: remaining_ids}
            if not remaining_ids:
                # The empty list alone would grant access to every field of this kind.
                changes[f"no_{object_class}_access"] = True
            await _apply_persona_cleanup(db, p, actor_email, changes)
            touched.append(p.name)
            custom_persona_changed = custom_persona_changed or not is_builtin_technical_persona(p)

    # Bug-7793: sweep project-persona model scopes (agent-facing). These
    # carry included_measure_ids and included_dimension_ids but NOT
    # included_hierarchy_ids, so we only sweep for measure/dimension.
    scope_field_map = {
        "measure": "included_measure_ids",
        "dimension": "included_dimension_ids",
    }
    scope_changed = False
    scope_field = scope_field_map.get(object_class)
    if scope_field is not None:
        scope_result = await db.execute(
            select(ProjectPersonaModelScope).where(
                ProjectPersonaModelScope.model_id == model_id
            )
        )
        for scope in scope_result.scalars().all():
            ids = list(getattr(scope, scope_field) or [])
            if target in ids:
                remaining = [i for i in ids if i != target]
                setattr(scope, scope_field, remaining)
                scope_changed = True
                await audit_required(
                    db, action="security.persona_update", severity="critical",
                    actor_email=actor_email, target_type="project_persona",
                    target_id=scope.project_persona_id,
                    detail={
                        "model_id": str(model_id), "changed_fields": [scope_field],
                        "before": {scope_field: ids}, "after": {scope_field: remaining},
                        # Project scopes have no no-access flag. Empty means unrestricted.
                        "widens_access": not remaining,
                    },
                )

    if custom_persona_changed:
        await require_persona_for_model(db, model_id)
    if touched or scope_changed:
        await bump_security_epoch(db, model_id)
    return touched


def _has_mandatory_filters(persona: Persona) -> bool:
    # Explicit @ keys are parameter overrides.
    return any(not key.startswith("@") for key in (persona.default_filters or {}))


def _to_response(
    p: Persona,
    restricted_column_ids: list[UUID] | None = None,
    cls_blocked_measure_ids: list[UUID] | None = None,
    cls_blocked_dimension_ids: list[UUID] | None = None,
) -> PersonaResponse:
    includes_hidden = persona_includes_hidden(p)
    return PersonaResponse(
        id=p.id,
        model_id=p.model_id,
        name=p.name,
        slug=p.slug,
        description=p.description,
        included_measure_ids=[UUID(s) for s in (p.included_measure_ids or [])],
        included_dimension_ids=[UUID(s) for s in (p.included_dimension_ids or [])],
        included_hierarchy_ids=[UUID(s) for s in (p.included_hierarchy_ids or [])],
        no_measure_access=bool(getattr(p, "no_measure_access", False)),
        no_dimension_access=bool(getattr(p, "no_dimension_access", False)),
        no_hierarchy_access=bool(getattr(p, "no_hierarchy_access", False)),
        audience_roles=list(p.audience_roles or []),
        default_filters=dict(p.default_filters or {}),
        has_mandatory_filters=_has_mandatory_filters(p),
        bypass_row_security=bool(getattr(p, "bypass_row_security", False)),
        includes_hidden_columns=includes_hidden,
        can_enable_hidden_columns=is_builtin_technical_persona(p) and not includes_hidden,
        restricted_column_ids=restricted_column_ids or [],
        cls_blocked_measure_ids=cls_blocked_measure_ids or [],
        cls_blocked_dimension_ids=cls_blocked_dimension_ids or [],
        created_at=p.created_at,
        updated_at=p.updated_at,
    )


async def _restricted_columns_by_persona(
    db, persona_ids: list[UUID],
) -> dict[UUID, list[UUID]]:
    return {
        persona_id: sorted(columns)
        for persona_id, columns in (await restricted_columns_by_persona(db, persona_ids)).items()
    }


def _catalogue_policy_revision(
    persona: Persona,
    restricted: list[UUID],
    *,
    applies_by_default: bool,
    automatic_selection_allowed: bool,
) -> str:
    """Compare live catalogue inputs without disclosing the underlying policy."""
    policy = (
        str(persona.id),
        persona.slug,
        persona.includes_hidden_columns,
        sorted({str(column_id) for column_id in restricted}),
        [sorted({str(item) for item in persona_allowed_ids(persona, kind)})
         for kind in ("measure", "dimension", "hierarchy")],
        persona.default_filters or {},
        persona.bypass_row_security,
        applies_by_default,
        automatic_selection_allowed,
    )
    payload = json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
    # A keyed digest prevents guessing the policy from candidate filter values
    # or column IDs. The deployment key also keeps the revision stable across replicas.
    return hmac.digest(
        get_settings().JWT_SECRET_KEY.encode(),
        b"persona-catalogue-policy:" + payload,
        "sha256",
    ).hex()


def _payload_narrows_visibility(
    *,
    included_measure_ids=None,
    included_dimension_ids=None,
    included_hierarchy_ids=None,
    default_filters=None,
    restricted_tag_ids=None,
) -> bool:
    return payload_narrows_visibility(
        included_measure_ids=included_measure_ids,
        included_dimension_ids=included_dimension_ids,
        included_hierarchy_ids=included_hierarchy_ids,
        default_filters=default_filters,
        restricted_tag_ids=restricted_tag_ids,
    )


def _reject_empty_audience_narrowing(
    audience_roles,
    *,
    included_measure_ids=None,
    included_dimension_ids=None,
    included_hierarchy_ids=None,
    default_filters=None,
    restricted_tag_ids=None,
) -> None:
    """F-008-03: a narrowing persona with an empty audience is inert after
    explicit-audience assignment. Reject at save time (shared helper).
    """
    try:
        reject_empty_audience_narrowing(
            audience_roles,
            included_measure_ids=included_measure_ids,
            included_dimension_ids=included_dimension_ids,
            included_hierarchy_ids=included_hierarchy_ids,
            default_filters=default_filters,
            restricted_tag_ids=restricted_tag_ids,
        )
    except PersonaAudienceNarrowingError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "PERSONA_EMPTY_AUDIENCE_NARROWING",
                "message": str(exc),
            },
        ) from exc


class ClsClosureBase:
    """Model-wide CLS closure inputs (measures and dimensions) loaded ONCE per
    request and reused across every persona.

    ``list_personas`` computes the CLS overlay for every persona in a model; the
    measures/dimensions are identical for all of them, so re-loading them per
    persona turned an N-persona listing into N model-wide scans (quadratic on
    large models). Load them once and pass this bundle to each
    ``_cls_blocked_object_ids`` call. Only the persona-specific restricted set
    stays per-call. ``calculated_field_columns`` (user-defined attribute id ->
    the column ids it reads) and ``columns`` (the model's column rows) are
    loaded only when a field is backed by a calculation that needs them."""

    __slots__ = ("measures", "dims", "calculated_field_columns", "columns")

    def __init__(self, measures, dims, calculated_field_columns=None, columns=()):
        self.measures = measures
        self.dims = dims
        self.calculated_field_columns = calculated_field_columns or {}
        self.columns = list(columns)


async def _load_cls_closure_base(db, model_id: UUID) -> "ClsClosureBase":
    measures = list(
        (
            await db.execute(select(Measure).where(Measure.model_id == model_id))
        ).scalars().all()
    )
    dims = list(
        (
            await db.execute(
                select(Dimension).where(Dimension.model_id == model_id)
            )
        ).scalars().all()
    )
    calculated_field_columns: dict[str, set[str]] = {}
    if any(getattr(f, "user_defined_attribute_id", None) is not None for f in (*measures, *dims)):
        attribute_ids = list((await db.execute(
            select(UserDefinedAttribute.id).where(UserDefinedAttribute.model_id == model_id)
        )).scalars().all())
        calculated_field_columns = {str(a): set() for a in attribute_ids}
        if attribute_ids:
            refs = (await db.execute(
                select(
                    UserDefinedAttributeColumnRef.attribute_id,
                    UserDefinedAttributeColumnRef.column_id,
                ).where(UserDefinedAttributeColumnRef.attribute_id.in_(attribute_ids))
            )).all()
            for attribute_id, column_id in refs:
                calculated_field_columns.setdefault(str(attribute_id), set()).add(str(column_id))
    columns: list[dict] = []
    if any(getattr(d, "calc_expression", None) for d in dims):
        rows = (await db.execute(
            select(ModelColumn.id, ModelColumn.model_table_id, ModelColumn.column_name)
            .join(ModelTable, ModelColumn.model_table_id == ModelTable.id)
            .where(ModelTable.model_id == model_id)
        )).all()
        columns = [
            {"id": str(i), "model_table_id": str(t), "column_name": n} for i, t, n in rows
        ]
    return ClsClosureBase(measures, dims, calculated_field_columns, columns)


async def _cls_blocked_object_ids(
    db, model_id: UUID, restricted_column_ids: list[UUID] | None,
    *, base: "ClsClosureBase | None" = None,
) -> tuple[list[UUID], list[UUID]]:
    """Apply the shared closure to the authoring model for the canvas overlay."""
    if not restricted_column_ids:
        return [], []
    if base is None:
        base = await _load_cls_closure_base(db, model_id)
    cls = ScopedColumns(
        restricted_column_ids, base.measures,
        calculated_field_columns=base.calculated_field_columns, columns=base.columns,
    )
    return (
        [measure.id for measure in base.measures if not cls.allows(measure)],
        [dimension.id for dimension in base.dims if not cls.allows(dimension)],
    )


def _serialise_uuid_list(values) -> list[str]:
    return [str(v) for v in (values or [])]


def _persona_audit_state(persona: Persona, restricted_tag_ids: list[UUID] | None) -> dict:
    """Capture the stored persona policy without evaluating its access."""
    fields = (
        "name", "slug", *_INCLUDED_FIELDS, *_NO_ACCESS_FIELDS,
        "audience_roles", "default_filters", "bypass_row_security",
        "includes_hidden_columns",
    )
    return {
        **{field: getattr(persona, field) for field in fields},
        "restricted_tag_ids": sorted(_serialise_uuid_list(restricted_tag_ids)),
    }


async def _audit_persona_update(db, persona: Persona, actor_email: str, before: dict, after: dict) -> None:
    changed = [field for field in before if before[field] != after[field]]
    if not changed:
        return
    # Surface definition constraints before the required writer wraps a flush failure.
    await db.flush()
    widens = (
        any(field in changed and after[field] for field in (
            "bypass_row_security", "includes_hidden_columns",
        ))
        or bool(set(before["restricted_tag_ids"]) - set(after["restricted_tag_ids"]))
    )
    await audit_required(
        db, action="security.persona_update", severity="critical",
        actor_email=actor_email, target_type="persona", target_id=persona.id,
        target_name=persona.name,
        detail={
            "model_id": str(persona.model_id),
            "changed_fields": changed,
            "before": {field: before[field] for field in changed},
            "after": {field: after[field] for field in changed},
            "widens_access": widens,
        },
    )


async def _apply_persona_cleanup(db, persona: Persona, actor_email: str, changes: dict) -> None:
    """Modelling operations replace policy fields without changing tag restrictions."""
    before = _persona_audit_state(persona, None)
    for field, value in changes.items():
        setattr(persona, field, value)
    await _audit_persona_update(db, persona, actor_email, before, _persona_audit_state(persona, None))


def _reject_reserved_technical_identity(**kwargs) -> None:
    """Bug-10649: the built-in Technical persona's name and slug are locked."""
    reason = reserved_technical_identity_error(**kwargs)
    if reason:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error_code": "PERSONA_NAME_RESERVED", "message": reason},
        )


async def _load_or_404(db, model_id: UUID, persona_id: UUID) -> Persona:
    try:
        return await load_persona_or_fail(db, persona_id, model_id)
    except HTTPException as exc:
        raise HTTPException(status_code=404, detail="Persona not found") from exc


async def _existing_ids(db, table, model_id: UUID, ids) -> set[str]:
    wanted = [str(i) for i in (ids or [])]
    if not wanted:
        return set()
    rows = (
        await db.execute(
            select(table.id).where(
                table.model_id == model_id, table.id.in_(wanted)
            )
        )
    ).scalars().all()
    return {str(r) for r in rows}


def _filter_value_is_valid(raw) -> bool:
    """F-008-16: one default_filters value shape check (no DB needed)."""
    return persona_filter_value_is_valid(raw)


async def _validate_persona_scope(
    db,
    model_id: UUID,
    *,
    project_id: UUID | None = None,
    included_measure_ids=None,
    included_dimension_ids=None,
    included_hierarchy_ids=None,
    default_filters=None,
) -> None:
    """Reject persona payloads that reference objects outside the model or
    carry malformed default filters (F-008-16, F-008-21), fail closed.

    Stale/foreign include ids silently behaved as "deny everything they were
    meant to allow"; an unvalidated default-filter key surfaced as a runtime
    502 for the whole audience. Both are caught at save time with 422.
    """
    # F-008-21: every include id must exist in the model.
    for ids, table, kind in (
        (included_measure_ids, Measure, "measure"),
        (included_dimension_ids, Dimension, "dimension"),
        (included_hierarchy_ids, HierarchyDefinition, "hierarchy"),
    ):
        wanted = [str(i) for i in (ids or [])]
        if not wanted:
            continue
        found = await _existing_ids(db, table, model_id, wanted)
        missing = [i for i in wanted if i not in found]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "error_code": "PERSONA_INCLUDE_NOT_IN_MODEL",
                    "message": (
                        f"These {kind} ids do not belong to this model and "
                        f"cannot be included: {', '.join(missing)}."
                    ),
                },
            )

    # Dimension IDs and explicit @parameter names occupy separate namespaces.
    if default_filters:
        parameter_descriptors: dict[str, tuple[str, str]] = {}
        for row in (
            await db.execute(
                select(ModelParameter).where(ModelParameter.model_id == model_id)
            )
        ).scalars().all():
            # The test seam supplies plain names; production supplies ORM rows.
            # Treat an untyped legacy row as a string parameter while preserving
            # the same namespace lookup for both forms.
            authored = str(getattr(row, "name", row))
            canonical = authored if authored.startswith("@") else f"@{authored}"
            param_type = str(getattr(row, "param_type", "string"))
            parameter_descriptors[authored.lower()] = (canonical, param_type)
            parameter_descriptors[canonical.lower()] = (canonical, param_type)
        unknown_parameter_keys = [
            k for k in default_filters
            if k.startswith("@") and k.lower() not in parameter_descriptors
        ]
        if unknown_parameter_keys:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "error_code": "PERSONA_DEFAULT_FILTER_UNKNOWN_PARAMETER",
                    "message": (
                        "These explicit parameter targets are not declared on "
                        f"this model: {', '.join(unknown_parameter_keys)}."
                    ),
                },
            )
        dimension_keys = {key for key in default_filters if not key.startswith("@")}
        valid_keys = {key for key in dimension_keys if is_persona_dimension_id(key)}
        draft_ids = await _existing_ids(db, Dimension, model_id, valid_keys)
        bad_keys = sorted(dimension_keys - draft_ids)
        if valid_keys - draft_ids and project_id is not None:
            model = await load_scoped_record(
                db, Model, model_id, project_id=project_id, populate_existing=True
            )
            published = await previous_published_version(db, model, family="dimensions") if model else None
            if published is not None:
                published_ids = index_snapshot_rows(published.snapshot_json, "dimensions")
                bad_keys = [key for key in bad_keys if key not in valid_keys or key not in published_ids]
        if bad_keys:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "error_code": "PERSONA_DEFAULT_FILTER_UNKNOWN_DIMENSION",
                    "message": (
                        "These default-filter keys are not dimensions on this "
                        f"model: {', '.join(bad_keys)}."
                    ),
                },
            )
        bad_dimension_values = [
            k for k, v in default_filters.items()
            if not k.startswith("@") and not _filter_value_is_valid(v)
        ]
        bad_parameter_values = [
            k for k, v in default_filters.items()
            if k.startswith("@")
            and k.lower() in parameter_descriptors
            and not persona_parameter_value_is_valid(v, parameter_descriptors[k.lower()][1])
        ]
        if bad_dimension_values:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "error_code": "PERSONA_DEFAULT_FILTER_INVALID",
                    "message": (
                        "These default-filter values use an unsupported "
                        "operator or shape (a dict must be a single "
                        "{operator: value}; BETWEEN needs exactly two bounds): "
                        f"{', '.join(bad_dimension_values)}."
                    ),
                },
            )
        if bad_parameter_values:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "error_code": "PERSONA_PARAMETER_VALUE_INVALID",
                    "message": (
                        "These explicit parameter values do not match their "
                        "declared types (strings, numbers, booleans, non-empty "
                        "scalar arrays, or exact ordered date ranges): "
                        f"{', '.join(bad_parameter_values)}."
                    ),
                },
            )


async def _validate_restricted_tags(
    db, model_id: UUID, tag_ids: list[UUID],
) -> None:
    """Reject tag ids that do not belong to the target model (Bug-7051).

    Mirrors the validation in data_tags._validate_tags_in_model but lives
    here so the persona create/update path can validate without importing
    the data_tags module.
    """
    if not tag_ids:
        return
    found = set(
        (
            await db.execute(
                select(DataTag.id).where(
                    DataTag.id.in_(tag_ids), DataTag.model_id == model_id,
                )
            )
        ).scalars().all()
    )
    missing = [str(t) for t in tag_ids if t not in found]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "PERSONA_RESTRICTION_TAG_NOT_IN_MODEL",
                "message": (
                    "These data-tag ids do not belong to this model "
                    f"and cannot be used as restrictions: {', '.join(missing)}."
                ),
            },
        )


async def _persist_tag_restrictions(
    db, persona_id: UUID, tag_ids: list[UUID],
) -> None:
    """Replace all tag restrictions for a persona within the current transaction.

    Bug-7051: called inside the same transaction as persona create/update so
    persona row and restriction rows either both commit or both roll back.
    """
    # Delete existing restrictions (idempotent for create where none exist yet)
    await db.execute(
        delete(PersonaTagRestriction).where(
            PersonaTagRestriction.persona_id == persona_id,
        )
    )
    # Insert the new set
    for tag_id in tag_ids:
        db.add(PersonaTagRestriction(persona_id=persona_id, data_tag_id=tag_id))


async def _load_restricted_tag_ids(db, persona_id: UUID) -> list[UUID]:
    result = await db.execute(
        select(PersonaTagRestriction.data_tag_id).where(
            PersonaTagRestriction.persona_id == persona_id,
        )
    )
    return list(result.scalars().all())


@router.post(
    "/personas",
    response_model=PersonaResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_persona(
    project_id: UUID,
    model_id: UUID,
    body: PersonaCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PersonaResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        _reject_reserved_technical_identity(
            slug=body.slug, name=body.name,
            includes_hidden_columns=body.includes_hidden_columns,
        )
        # F-008-16 / F-008-21: reject foreign include ids and malformed
        # default filters before persisting (fail closed).
        await _validate_persona_scope(
            db, model_id,
            project_id=project_id,
            included_measure_ids=body.included_measure_ids,
            included_dimension_ids=body.included_dimension_ids,
            included_hierarchy_ids=body.included_hierarchy_ids,
            default_filters=body.default_filters,
        )
        # Bug-7051: validate restricted_tag_ids before any mutation so a
        # bad tag id never reaches the insert path.
        if body.restricted_tag_ids is not None:
            await _validate_restricted_tags(db, model_id, body.restricted_tag_ids)
        _reject_empty_audience_narrowing(
            body.audience_roles,
            **_effective_lists(body.model_dump()),
            default_filters=body.default_filters,
            restricted_tag_ids=body.restricted_tag_ids or [],
        )

        p = Persona(
            model_id=model_id,
            name=body.name,
            slug=body.slug,
            description=body.description,
            included_measure_ids=_serialise_uuid_list(body.included_measure_ids),
            included_dimension_ids=_serialise_uuid_list(body.included_dimension_ids),
            included_hierarchy_ids=_serialise_uuid_list(body.included_hierarchy_ids),
            no_measure_access=bool(body.no_measure_access),
            no_dimension_access=bool(body.no_dimension_access),
            no_hierarchy_access=bool(body.no_hierarchy_access),
            audience_roles=list(body.audience_roles or []),
            default_filters=dict(body.default_filters or {}),
            bypass_row_security=bool(body.bypass_row_security),
            includes_hidden_columns=bool(body.includes_hidden_columns),
        )
        db.add(p)
        # Bug-7051: flush (not commit) to get the persona id, then insert
        # tag restrictions before committing — both writes in one
        # transaction. On any failure the whole transaction rolls back so
        # a persona can never exist without its intended restrictions.
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error_code": "PERSONA_NAME_CONFLICT",
                    "message": (
                        f"A persona named '{body.name}' or with slug "
                        f"'{body.slug}' already exists in this model."
                    ),
                },
            )

        # Bug-7051: persist tag restrictions in the SAME transaction
        if body.restricted_tag_ids is not None:
            await _persist_tag_restrictions(db, p.id, body.restricted_tag_ids)
        await require_persona_for_model(db, model_id)

        # Bug-7052 / ER-RLS-001 / Bug-8261: fail-closed audit BEFORE commit so
        # the persona mutation and its audit record are in the SAME
        # transaction. If the audit write fails, the create rolls back too —
        # a security persona is never created without durable evidence.
        await audit_required(
            db, action="security.persona_create", severity="critical",
            actor_email=current_user.email,
            target_type="persona", target_id=p.id,
            target_name=p.name,
            detail={
                "model_id": str(model_id),
                "bypass_row_security": bool(p.bypass_row_security),
                "has_allow_lists": any(
                    persona_allowed_ids(p, kind)
                    for kind in ("measure", "dimension", "hierarchy")
                ),
                "has_default_filters": bool(p.default_filters),
                "has_tag_restrictions": bool(body.restricted_tag_ids),
                "before": None,
                "after": _persona_audit_state(p, body.restricted_tag_ids),
            },
        )

        try:
            await bump_security_epoch(db, model_id)
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error_code": "PERSONA_NAME_CONFLICT",
                    "message": (
                        f"A persona named '{body.name}' or with slug "
                        f"'{body.slug}' already exists in this model."
                    ),
                },
            )
        await db.refresh(p)
        await emit_webhook(current_user.tenant_id, "security.persona_create", {
            "persona_id": str(p.id),
            "name": p.name,
            "model_id": str(model_id),
            "actor": current_user.email,
        })
        restricted = await _restricted_columns_by_persona(db, [p.id])
        blocked_m, blocked_d = await _cls_blocked_object_ids(
            db, model_id, restricted.get(p.id),
        )
        return _to_response(
            p, restricted.get(p.id), blocked_m, blocked_d,
        )


@router.get(
    "/personas",
    response_model=list[PersonaResponse],
)
async def list_personas(
    project_id: UUID,
    model_id: UUID,
    for_audience: bool = Query(
        default=False,
        description=(
            "When true, filter by the caller's audience unless the caller may "
            "choose any persona on this model. Viewers always get audience choices."
        ),
    ),
    current_user: CurrentUser = Depends(forbid_embed_user),
    admitted_role: str = require_role("viewer"),
    report_assignment_required: bool = False,
) -> list[PersonaResponse]:
    can_read_policy = role_can_author(admitted_role)
    include_catalogue_revision = for_audience
    for_audience = for_audience or not can_read_policy
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        default_id = None
        automatic_selection_allowed = False
        if for_audience:
            items, default, automatic_selection_allowed = await resolve_persona_catalogue(
                db, current_user, model_id,
                report_assignment_required=report_assignment_required,
            )
            items = sorted(items, key=lambda p: p.name)
            if default is not None:
                default_id = default.id
        else:
            result = await db.execute(
                select(Persona)
                .where(Persona.model_id == model_id)
                .order_by(Persona.name)
            )
            items = list(result.scalars().all())
        restricted = {}
        if can_read_policy or include_catalogue_revision:
            restricted = await _restricted_columns_by_persona(db, [p.id for p in items])
        revisions = {
            p.id: _catalogue_policy_revision(
                p,
                restricted.get(p.id, []),
                applies_by_default=p.id == default_id,
                automatic_selection_allowed=automatic_selection_allowed,
            )
            for p in items
        } if include_catalogue_revision else {}
        if not can_read_policy:
            return [
                PersonaResponse(
                    id=p.id,
                    model_id=p.model_id,
                    name=p.name,
                    slug=p.slug,
                    description=p.description,
                    has_mandatory_filters=_has_mandatory_filters(p),
                    includes_hidden_columns=persona_includes_hidden(p),
                    restricted_column_ids=None,
                    created_at=p.created_at,
                    updated_at=p.updated_at,
                    applies_by_default=p.id == default_id,
                    automatic_selection_allowed=automatic_selection_allowed,
                    catalogue_policy_revision=revisions.get(p.id),
                )
                for p in items
            ]
        # Load the model-wide CLS closure inputs ONCE and reuse them for every
        # persona (was N model-wide scans for an N-persona listing).
        cls_base = await _load_cls_closure_base(db, model_id) if items else None
        out = []
        for p in items:
            blocked_m, blocked_d = await _cls_blocked_object_ids(
                db, model_id, restricted.get(p.id), base=cls_base,
            )
            response = _to_response(p, restricted.get(p.id), blocked_m, blocked_d)
            response.applies_by_default = p.id == default_id
            response.automatic_selection_allowed = automatic_selection_allowed
            response.catalogue_policy_revision = revisions.get(p.id)
            out.append(response)
        return out


@router.get(
    "/personas/parameter-collision-preflight",
    response_model=PersonaParameterCollisionPreflightResponse,
)
async def persona_parameter_collision_preflight(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> PersonaParameterCollisionPreflightResponse:
    """Report unresolved legacy keys that share a deployed parameter's name.

    This endpoint is intentionally read-only and uses the deployed version's
    immutable ``model_parameters`` snapshot, not draft ``ModelParameter`` rows.
    The editor calls it on open so a key that refuses every query of its
    persona is visible before a modeller saves; no stored key is rewritten
    implicitly.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        deployed_version_id = getattr(model, "deployed_version_id", None)
        deployed = None
        if deployed_version_id is not None:
            deployed = await load_scoped_record(
                db, ModelVersion, deployed_version_id, model_id=model_id
            )

        snapshot = getattr(deployed, "snapshot_json", None)
        parameter_names: dict[str, str] = {}
        if isinstance(snapshot, dict):
            for item in snapshot.get("model_parameters", []) or []:
                if not isinstance(item, dict):
                    continue
                authored = str(item.get("name") or "").strip()
                if not authored:
                    continue
                canonical = authored if authored.startswith("@") else f"@{authored}"
                parameter_names[canonical.lstrip("@").lower()] = canonical

        result = await db.execute(
            select(Persona)
            .where(Persona.model_id == model_id)
            .order_by(Persona.name, Persona.id)
        )
        collisions: list[PersonaParameterCollision] = []
        for persona in result.scalars().all():
            for key in (persona.default_filters or {}):
                # An explicit parameter or a dimension identity is unambiguous.
                if key.startswith("@") or is_persona_dimension_id(key):
                    continue
                legacy_name = key.removeprefix(UNRESOLVED_DIMENSION_FILTER_PREFIX)
                parameter_name = parameter_names.get(legacy_name.lower())
                if parameter_name is None:
                    continue
                collisions.append(
                    PersonaParameterCollision(
                        persona_id=persona.id,
                        persona_name=persona.name,
                        persona_slug=persona.slug,
                        default_filter_key=key,
                        parameter_name=parameter_name,
                        suggested_key=parameter_name,
                    )
                )

        return PersonaParameterCollisionPreflightResponse(
            model_id=model_id,
            deployed_version_id=(
                deployed.id if deployed is not None else None
            ),
            collisions=collisions,
        )


@router.get("/personas/access-policy", dependencies=[require_role("modeler")])
async def get_persona_access_policy(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PersonaAccessPolicyResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        return PersonaAccessPolicyResponse(
            require_persona=model.require_persona,
            can_edit=await has_project_modeller_binding(db, current_user, model_id),
        )


@router.put("/personas/access-policy", dependencies=[require_role("modeler")])
async def set_persona_access_policy(
    project_id: UUID,
    model_id: UUID,
    body: PersonaAccessPolicy,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PersonaAccessPolicy:
    async for db in get_tenant_db(current_user.tenant_id):
        await acquire_model_definition_lock(db, model_id)
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        if not await has_project_modeller_binding(db, current_user, model_id):
            raise HTTPException(status_code=403, detail="A modeller binding for this model is required")
        if model.require_persona != body.require_persona:
            await audit_required(
                db, action="security.persona_access_policy_update", severity="critical",
                actor_email=current_user.email,
                target_type="model", target_id=model_id, target_name=model.display_name,
                detail={"before": model.require_persona, "require_persona": body.require_persona},
            )
            model.require_persona = body.require_persona
            await bump_security_epoch(db, model_id)
            await db.commit()
        return body


@router.get(
    "/personas/{persona_id}",
    response_model=PersonaResponse,
)
async def get_persona(
    project_id: UUID,
    model_id: UUID,
    persona_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> PersonaResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        p = await _load_or_404(db, model_id, persona_id)
        restricted = await _restricted_columns_by_persona(db, [p.id])
        blocked_m, blocked_d = await _cls_blocked_object_ids(
            db, model_id, restricted.get(p.id),
        )
        return _to_response(
            p, restricted.get(p.id), blocked_m, blocked_d,
        )


@router.patch(
    "/personas/{persona_id}",
    response_model=PersonaResponse,
    dependencies=[require_role("modeler")],
)
async def update_persona(
    project_id: UUID,
    model_id: UUID,
    persona_id: UUID,
    body: PersonaUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PersonaResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        p = await _load_or_404(db, model_id, persona_id)
        is_builtin = is_builtin_technical_persona(p)
        updates = body.model_dump(exclude_unset=True)
        hidden_setting_supplied = "includes_hidden_columns" in updates
        requested_hidden = updates.pop("includes_hidden_columns", None) is True
        includes_hidden = persona_includes_hidden(p)
        if "slug" in updates or "name" in updates or hidden_setting_supplied:
            _reject_reserved_technical_identity(
                slug=updates.get("slug") or p.slug,
                name=updates.get("name") or p.name,
                builtin_slug=p.slug if is_builtin else None,
                builtin_name=p.name if is_builtin else None,
                includes_hidden_columns=requested_hidden if hidden_setting_supplied and (
                    requested_hidden or includes_hidden
                ) else None,
            )
        enable_hidden = requested_hidden and not includes_hidden
        # F-008-16 / F-008-21: validate the EFFECTIVE post-update scope (the
        # incoming value where present, the stored value otherwise) so an
        # update cannot smuggle in a foreign include id or a bad default
        # filter. Fail closed before mutating.
        await _validate_persona_scope(
            db, model_id,
            project_id=project_id,
            included_measure_ids=updates.get("included_measure_ids", p.included_measure_ids),
            included_dimension_ids=updates.get("included_dimension_ids", p.included_dimension_ids),
            included_hierarchy_ids=updates.get("included_hierarchy_ids", p.included_hierarchy_ids),
            default_filters=updates.get("default_filters", p.default_filters),
        )
        # Bug-7051: validate restricted_tag_ids before any mutation
        if "restricted_tag_ids" in updates and updates["restricted_tag_ids"] is not None:
            await _validate_restricted_tags(db, model_id, updates["restricted_tag_ids"])
        before_tags = await _load_restricted_tag_ids(db, p.id)
        after_tags = updates.get("restricted_tag_ids")
        if after_tags is None:
            after_tags = before_tags
        _reject_empty_audience_narrowing(
            updates.get("audience_roles", p.audience_roles),
            **_effective_lists({
                # Included lists clear on explicit null, just as persistence
                # below does; only denial flags ignore null updates.
                **{field: updates.get(field, getattr(p, field)) or [] for field in _INCLUDED_FIELDS},
                **{
                    field: updates[field] if updates.get(field) is not None else getattr(p, field)
                    for field in _NO_ACCESS_FIELDS
                },
            }),
            default_filters=updates.get("default_filters", p.default_filters),
            restricted_tag_ids=after_tags,
        )

        before = _persona_audit_state(p, before_tags)

        if "name" in updates:
            p.name = updates["name"]
        if "slug" in updates:
            p.slug = updates["slug"]
        if "description" in updates:
            p.description = updates["description"]
        if "included_measure_ids" in updates:
            p.included_measure_ids = _serialise_uuid_list(updates["included_measure_ids"])
        if "included_dimension_ids" in updates:
            p.included_dimension_ids = _serialise_uuid_list(updates["included_dimension_ids"])
        if "included_hierarchy_ids" in updates:
            p.included_hierarchy_ids = _serialise_uuid_list(updates["included_hierarchy_ids"])
        for field in _NO_ACCESS_FIELDS:
            if updates.get(field) is not None:
                setattr(p, field, bool(updates[field]))
        if "audience_roles" in updates:
            p.audience_roles = list(updates["audience_roles"] or [])
        if "default_filters" in updates:
            p.default_filters = dict(updates["default_filters"] or {})
            # Python compares 1 == 1.0, so an edit that changes only a
            # number's integer or decimal form would otherwise be skipped.
            flag_modified(p, "default_filters")
        if "bypass_row_security" in updates:
            p.bypass_row_security = bool(updates["bypass_row_security"])
        if enable_hidden:
            p.includes_hidden_columns = True

        after = _persona_audit_state(p, after_tags)
        security_fields = [field for field in updates if field not in ("name", "slug", "description")]
        if enable_hidden:
            security_fields.append("includes_hidden_columns")
        persona_name, persona_slug = p.name, p.slug

        try:
            # Surface definition constraint errors before the required audit
            # can wrap an autoflush failure as an audit write error.
            if updates.get("restricted_tag_ids") is not None:
                await _persist_tag_restrictions(db, p.id, updates["restricted_tag_ids"])
            await _audit_persona_update(db, p, current_user.email, before, after)
            if not is_builtin and updates:
                await require_persona_for_model(db, model_id)
            await bump_security_epoch(db, model_id)
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error_code": "PERSONA_NAME_CONFLICT",
                    "message": (
                        f"A persona with name '{persona_name}' or slug "
                        f"'{persona_slug}' already exists in this model."
                    ),
                },
            )
        await db.refresh(p)
        if security_fields:
            await emit_webhook(current_user.tenant_id, "security.persona_update", {
                "persona_id": str(p.id),
                "name": p.name,
                "model_id": str(model_id),
                "changed_fields": security_fields,
                "actor": current_user.email,
            })
        restricted = await _restricted_columns_by_persona(db, [p.id])
        blocked_m, blocked_d = await _cls_blocked_object_ids(
            db, model_id, restricted.get(p.id),
        )
        return _to_response(
            p, restricted.get(p.id), blocked_m, blocked_d,
        )


@router.delete(
    "/personas/{persona_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_persona(
    project_id: UUID,
    model_id: UUID,
    persona_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        p = await _load_or_404(db, model_id, persona_id)
        _persona_name = p.name
        before = _persona_audit_state(p, await _load_restricted_tag_ids(db, p.id))
        await db.delete(p)
        # Bug-8261: durable, fail-closed audit in the SAME transaction, BEFORE
        # commit. Previously the delete committed first and audit() ran
        # fail-open afterwards, so a persona (including a bypass_row_security
        # surface) could be deleted with the audit write silently lost. Emitting
        # audit_required before the single commit makes the delete and its
        # evidence atomic — an audit-store failure rolls the delete back.
        await audit_required(
            db, action="security.persona_delete", severity="critical",
            actor_email=current_user.email,
            target_type="persona", target_id=persona_id,
            target_name=_persona_name,
            detail={
                "model_id": str(model_id),
                "had_bypass_row_security": bool(before["bypass_row_security"]),
                "before": before,
                "after": None,
            },
        )
        await bump_security_epoch(db, model_id)
        await db.commit()
        await emit_webhook(current_user.tenant_id, "security.persona_delete", {
            "persona_id": str(persona_id),
            "name": _persona_name,
            "model_id": str(model_id),
            "actor": current_user.email,
        })


async def _resolve_object(
    db, p: Persona, kind: str, object_id: UUID,
) -> tuple[bool, str | None]:
    """Explain whether one object is allowed under the persona (F-008-22).

    Covers the three allow-list kinds plus tag restrictions. Empty allow
    list means unrestricted for that kind; tag restrictions are deny-lists,
    so a column under a restricted tag is denied.
    """
    if kind == "measure":
        included = [str(x) for x in persona_allowed_ids(p, "measure")]
        if not included:
            return True, "empty measure allow list — unrestricted"
        if str(object_id) in included:
            return True, None
        m = await load_scoped_record(db, Measure, object_id, model_id=p.model_id)
        name = m.name if m else str(object_id)
        return False, f"Measure '{name}' is not in persona '{p.name}'."
    if kind == "dimension":
        included = [str(x) for x in persona_allowed_ids(p, "dimension")]
        if not included:
            return True, "empty dimension allow list — unrestricted"
        if str(object_id) in included:
            return True, None
        d = await load_scoped_record(db, Dimension, object_id, model_id=p.model_id)
        name = d.name if d else str(object_id)
        return False, f"Dimension '{name}' is not in persona '{p.name}'."
    if kind == "hierarchy":
        included = [str(x) for x in persona_allowed_ids(p, "hierarchy")]
        if not included:
            return True, "empty hierarchy allow list — unrestricted"
        if str(object_id) in included:
            return True, None
        h = await load_scoped_record(
            db, HierarchyDefinition, object_id, model_id=p.model_id
        )
        name = h.name if h else str(object_id)
        return False, f"Hierarchy '{name}' is not in persona '{p.name}'."
    if kind == "tag":
        restricted = set(
            (
                await db.execute(
                    select(PersonaTagRestriction.data_tag_id).where(
                        PersonaTagRestriction.persona_id == p.id
                    )
                )
            ).scalars().all()
        )
        if str(object_id) in {str(t) for t in restricted}:
            return False, (
                f"Persona '{p.name}' is restricted from data tag {object_id} "
                "(its columns are hidden)."
            )
        return True, "tag is not restricted for this persona"
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "error_code": "PERSONA_RESOLUTION_UNKNOWN_KIND",
            "message": f"Unknown object kind {kind!r}.",
        },
    )


@router.get(
    "/personas/{persona_id}/resolution",
    response_model=PersonaResolution,
)
async def resolve_persona(
    project_id: UUID,
    model_id: UUID,
    persona_id: UUID,
    measure_id: UUID | None = Query(default=None),
    dimension_id: UUID | None = Query(default=None),
    hierarchy_id: UUID | None = Query(default=None),
    tag_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> PersonaResolution:
    """Explain why a persona allows or denies one object.

    F-008-22: covers measures, dimensions, hierarchies and tag restrictions
    — exactly one of the four ``*_id`` params must be supplied. The legacy
    ``measure_id`` shape (with ``measure_allowed``) is preserved.
    """
    supplied = [
        ("measure", measure_id),
        ("dimension", dimension_id),
        ("hierarchy", hierarchy_id),
        ("tag", tag_id),
    ]
    chosen = [(k, v) for k, v in supplied if v is not None]
    if len(chosen) != 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error_code": "PERSONA_RESOLUTION_BAD_REQUEST",
                "message": (
                    "Supply exactly one of measure_id, dimension_id, "
                    "hierarchy_id or tag_id."
                ),
            },
        )
    kind, object_id = chosen[0]

    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        p = await _load_or_404(db, model_id, persona_id)
        allowed, reason = await _resolve_object(db, p, kind, object_id)
        return PersonaResolution(
            persona_id=persona_id,
            object_kind=kind,
            object_id=object_id,
            allowed=allowed,
            # Legacy measure fields populated for the existing frontend caller.
            measure_id=object_id if kind == "measure" else None,
            measure_allowed=allowed if kind == "measure" else None,
            reason=reason,
        )
