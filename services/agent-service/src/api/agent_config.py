"""Project Agent Configuration CRUD.

Endpoints:
  GET    /projects/{project_id}/agent/config        — fetch (or empty 404)
  PUT    /projects/{project_id}/agent/config        — upsert config
  GET    /projects/{project_id}/agent/models        — list allow-list models
  PUT    /projects/{project_id}/agent/models        — replace allow-list (idempotent)
  GET    /projects/{project_id}/agent/model-context/{model_id}
  PUT    /projects/{project_id}/agent/model-context/{model_id}

Phase Agent-A1 surface only — judge / recipes / webhook tabs land in B & C.

Tenant-scoped DB; project bindings checked via UserAccessBinding (admin or
modeller). Enabling the agent requires an LLM config (answer_llm_config_id)
and at least one model in the allow-list. All other fields are optional.
"""
from __future__ import annotations

import json
import logging
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator, model_validator
from sqlalchemy import select

from shared.auth.project_access import load_scoped_record
from shared.config.settings import get_settings
from shared.db.models import (
    AgentJudgeRubric,
    LLMProviderConfig,
    Model,
    Project,
    ProjectAgentConfig,
    ProjectAgentModel,
    ProjectAgentModelContext,
)
from shared.audit.agent import audit_management
from shared.db.session import get_tenant_db
# The service's ONE body-parameter foreign-key scope predicate; see
# src/api/_body_scope.py for why the hand-rolled copies were consolidated.
from src.guardrails.block import effective_judge_mode
from src.api._body_scope import ensure_ref_in_project
# Bug-8349 — reuse the canonical secret generator (plaintext + Fernet-
# encrypted bytes) so agent-service's auto-generated secret is produced the
# same way model-service's create_webhook produces one for a brand new
# WebhookEndpoint, instead of hand-rolling a second secrets.token_urlsafe
# call site.
from shared.webhooks.dispatcher import generate_signing_secret
# Bug-8411 — validate the project's agent webhook event subscription against
# the single catalogue the dispatcher itself filters on, so the API cannot
# accept a name no emit site will ever produce.
from shared.webhooks.agent_event_types import (
    InvalidAgentEventFilters,
    validate_agent_event_filters,
)
# Bug-6045 — refuse an SSRF-unsafe webhook URL at the admin surface (before it
# is ever stored), reusing the same guard the dispatcher and the platform-wide
# webhook path use so the acceptance policy cannot drift.
from shared.webhooks.ssrf import validate_webhook_url
# The stored-value contract shared with project import, which writes the same
# row from a bundle.
from shared.schemas.domains.agent_config import (
    AgentConfigFields, AgentConfigUpsert, JudgeMode, validate_agent_enablement,
)
from src.auth.middleware import (
    CurrentEmbedUser,
    CurrentServiceUser,
    CurrentUser,
    forbid_embed_user,
    is_human_tenant_admin_or_system_admin,
    require_capability,
    require_service_scope_or_non_embed,
)
# Bug-8445 / Bug-8446 — the service's ONE project authorization primitive.
# Every gate below is a named wrapper over it; see src/auth/project_access.py.
from src.auth.project_access import (
    ANY_ROLE,
    MODELER_BINDING_ROLES,
    require_project_chat_access,
    require_project_role,
)
from shared.auth.service_principal import SCOPE_AGENT_REFRESH
from src.derived.context import (
    derive_all_for_project,
    derive_model_context,
)

from src.prompt.content import prompt_text


# Shipped content supplies values only for the original first-creation fields.
_DEFAULTS = json.loads(prompt_text("project_defaults.json"))
_TEMPLATE_DEFAULTS = {
    key: _DEFAULTS["template"][key] for key in (
        "display_name", "project_brief", "agent_role", "tone_overrides", "brand_guidelines",
        "safety_policy", "content_rules", "disclosure_text", "enable_agent_log_screen",
        "conversation_retention_days", "chart_renderer",
    )
}

logger = logging.getLogger(__name__)

settings = get_settings()
router = APIRouter(prefix="/projects/{project_id}/agent", tags=["agent-config"])


# ---------------------------------------------------------------------------
# RBAC helpers — thin, named wrappers over the service's ONE authorization
# primitive (Bug-8445 / Bug-8446, ``src/auth/project_access.py``).
#
# Each wrapper owns exactly two things: the tier's policy parameters, and this
# module's ``get_tenant_db`` symbol (which a large number of tests patch, and
# which resolves from THIS module's globals at call time because the wrapper
# body references the bare name). The authorization decision itself — admin
# bypass, principal-type refusal, project predicate, role predicate, canonical
# identity comparison, and the uniform deny of a binding-less project
# (F-021-04 cutover, Bug-9442) — lives in one place and cannot drift between
# copies again.
# ---------------------------------------------------------------------------

# Bug-1082 — role vocabulary unification. The platform stores exactly one
# spelling, "modeler" (model-service rbac.py ROLE_HIERARCHY, the SPA
# AccessRole type, migration 0014 user_access_bindings; verified live: no
# tenant schema holds a "modeller" binding). Bug-1079/1070 added an interim
# accept-both ("modeller") because the agent-service gates matched the
# legacy spelling only; that interim is now removed and every agent-service
# gate matches the canonical "modeler" alone. "admin" remains a valid
# project-binding role (distinct from the JWT-level tenant_admin).
#
# Re-exported from the primitive so the vocabulary itself has one home too.
_MODELER_BINDING_ROLES = MODELER_BINDING_ROLES


async def _require_project_modeller(
    project_id: UUID, current_user: CurrentUser
) -> None:
    """Modeller or admin role on the project (or a human tenant/system admin).

    Configuration tier. F-021-04 HARD CUTOVER (decision #9, Bug-9442): this
    tier used to bootstrap-open (decision D2) so first-run setup of a brand-new
    tenant worked before any binding existed. That first-arriver grant is
    removed — a binding-less project denies every ordinary caller, and only a
    human tenant/system admin (who passes by role, before any binding lookup)
    can set the project up or repair it.
    """
    await require_project_role(
        project_id,
        current_user,
        db_factory=get_tenant_db,
        roles=_MODELER_BINDING_ROLES,
        detail="Modeller or Admin access required",
    )


async def _authorize_refresh_derived(
    project_id: UUID, current_user: CurrentUser
) -> None:
    """Authorize a call to the derived-context refresh endpoints.

    Bug-6814 (receiving half). The refresh endpoints are reachable two ways:

    * A human modeller/admin from the agent panel — must satisfy
      ``_require_project_modeller`` exactly as before.
    * The model-service deploy fan-out, which authenticates with a
      short-lived internal service token carrying the ``agent.refresh-derived``
      scope. That token's synthetic subject (``service:model-service-deploy``)
      matches no ``UserAccessBinding``, so the human modeller gate 403's it in
      any populated tenant and the deploy-triggered refresh silently fails
      end-to-end (only a zero-binding bootstrap tenant slipped through).

    A validly-scoped service principal is ALREADY authorized by its verified
    scope — it must bypass the human binding lookup rather than be forced
    through it. The bypass is gated STRICTLY on the typed
    ``CurrentServiceUser`` class carrying ``SCOPE_AGENT_REFRESH`` in its
    ``service_scopes`` (both of which are set only by
    ``validate_service_payload`` from a signature-verified service JWT — never
    from a spoofable header or client-supplied claim). Any non-service caller
    falls through to the unchanged human modeller gate, so no human
    authorization path is opened or weakened.

    The route dependency ``require_service_scope_or_non_embed(SCOPE_AGENT_REFRESH)``
    already rejects a service token lacking the scope before the handler runs;
    the scope check here is a defence-in-depth re-verification so the bypass
    can never widen past the exact scope even if a future caller wires this
    helper behind a different (or missing) gate.
    """
    if isinstance(current_user, CurrentServiceUser):
        if SCOPE_AGENT_REFRESH in getattr(current_user, "service_scopes", ()):
            return
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Service token scope required",
        )
    await _require_project_modeller(project_id, current_user)


async def _require_blocked_original_access(
    project_id: UUID, current_user: CurrentUser
) -> None:
    """F-023-01 (round 2) — strict gate for surfaces that can disclose
    judge-blocked original answers (``/agent/calibration``, ``/agent/log``).

    A tenant with zero ``UserAccessBinding`` rows fails CLOSED. This gate has
    always denied a binding-less project (it carried the old
    ``bootstrap_open=False``); F-021-04 HARD CUTOVER (decision #9, Bug-9442)
    made that behaviour uniform across every tier, so there is no longer a
    weaker configuration tier to distinguish it from. Access requires a
    privileged role on the JWT (tenant_admin / system_admin) or an explicit
    admin/modeller binding on the project (or tenant-wide).
    """
    await require_project_role(
        project_id,
        current_user,
        db_factory=get_tenant_db,
        roles=_MODELER_BINDING_ROLES,
        detail=(
            "Tenant admin role or an explicit project Modeller/Admin "
            "binding is required to view judge trace data"
        ),
    )


async def _require_project_viewer(
    project_id: UUID, current_user: CurrentUser
) -> None:
    """Read access to this project's agent surfaces.

    Bug-8444 — this gate used to accept ANY ``UserAccessBinding`` row for the
    caller anywhere in the tenant, with no ``project_id`` predicate, which
    made it a cross-project read: a user bound only to project B could read
    project A's agent config. That response body carries ``webhook_url``,
    and Bug-8350 established that a webhook URL "commonly embeds a bearer
    token or API key, in the path as much as the query string" — so the leak
    was a cross-project secret disclosure, not just metadata. It now uses the
    same project predicate as ``_require_project_modeller`` above (a binding
    on THIS project, or a tenant-wide binding with a NULL ``project_id``).
    Bindings written by the platform always carry a ``project_id``
    (``model-service/src/api/access.py``, ``model-service/src/auth/jit.py``),
    so the predicate cannot lock out a legitimately-bound reader.

    Any role is still sufficient (this is the read tier, unlike
    ``_require_project_modeller``). F-021-04 HARD CUTOVER (decision #9,
    Bug-9442): a binding-less project no longer bootstrap-opens even on this
    configuration-read surface — an ordinary caller with no binding is denied,
    the same as every other tier; only a human tenant/system admin passes.
    """
    await require_project_role(
        project_id,
        current_user,
        db_factory=get_tenant_db,
        roles=ANY_ROLE,
        detail="No project binding found",
    )


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class AgentConfigResponse(AgentConfigFields):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    project_id: UUID
    webhook_configured: bool = False
    # Bug-8553 — this is an ephemeral save result, not persisted state. GET
    # responses keep the default false; PATCH/PUT set it only for a save that
    # changed the receiver and rotated an existing signing secret.
    webhook_secret_rotated: bool = False
    # QSE-17 — not persisted. Set when the stored query_shapes document fails
    # the current platform validator so a tenant admin sees the problem on the
    # settings page instead of only as a refused question.
    query_shapes_warning: Optional[str] = None


class AgentConfigPatch(BaseModel):
    enabled: Optional[bool] = None
    display_name: Optional[str] = None
    project_brief: Optional[str] = None
    agent_role: Optional[str] = None
    tone_preset: Optional[str] = Field(default=None, pattern="^(professional|friendly)$")
    tone_overrides: Optional[str] = None
    brand_guidelines: Optional[str] = None
    safety_policy: Optional[str] = None
    content_rules: Optional[str] = None
    planner_guidance: Optional[str] = None
    default_locale: Optional[str] = None
    disclosure_text: Optional[str] = None
    webhook_url: Optional[str] = None
    # Bug-8411 — omitted means "leave the subscription alone" (PATCH
    # semantics); it must NOT reset to the wildcard default.
    webhook_event_filters: Optional[list[str]] = None
    # Query shape editor: full registry document or None for built-in.
    query_shapes: Optional[dict] = None
    primary_model_id: Optional[UUID] = None
    answer_llm_config_id: Optional[UUID] = None
    judge_llm_config_id: Optional[UUID] = None
    aggregate_llm_config_id: Optional[UUID] = None
    glossary_llm_config_id: Optional[UUID] = None
    judge_mode: Optional[JudgeMode] = None
    judge_rubric_id: Optional[UUID] = None
    judge_block_visibility: Optional[str] = Field(
        default=None, pattern="^(transparent|opaque)$"
    )
    show_thought_process: Optional[bool] = None
    show_semantic_query: Optional[bool] = None
    show_physical_query: Optional[bool] = None
    feedback_enabled: Optional[bool] = None
    conversation_retention_days: Optional[int] = None
    enable_agent_log_screen: Optional[bool] = None
    session_history_depth: Optional[int] = None
    daily_token_budget: Optional[int] = None
    daily_cost_budget_usd: Optional[float] = None
    max_query_complexity: Optional[int] = None
    agent_output_format: Optional[str] = Field(
        default=None, pattern="^(json|plain|markup|html|rich_html)$"
    )
    chart_type_selector: Optional[str] = Field(
        default=None, pattern="^(none|llm|auto)$"
    )
    chart_renderer: Optional[str] = Field(
        default=None, pattern="^(echarts|html)$"
    )
    chart_max_rows: Optional[int] = Field(default=None, ge=1)
    chart_color_palette: Optional[str] = Field(
        default=None,
        pattern="^(default|tessallite|muted|high_contrast|colorblind_safe)$",
    )
    chart_size: Optional[str] = Field(default=None, pattern="^(sm|md|lg)$")
    include_data_table: Optional[bool] = None

    @model_validator(mode="after")
    def validate_changes(self):
        # Validate only submitted fields against the replacement contract.
        # In particular omission is legal where an explicit null is not.
        AgentConfigUpsert.model_validate(self.model_dump(exclude_unset=True))
        return self


def _preserve_hidden_receiver(fields: dict, current_user: CurrentUser) -> None:
    """Round-tripping a redacted settings form must not erase its receiver."""
    if "webhook_url" in fields and not (fields["webhook_url"] or "").strip():
        if not is_human_tenant_admin_or_system_admin(current_user):
            fields.pop("webhook_url")


def _agent_config_response(
    record: ProjectAgentConfig, current_user: CurrentUser, *, webhook_secret_rotated: bool = False
) -> AgentConfigResponse:
    """Build the response while keeping the rotation signal request-scoped."""
    from src.planning.matcher import stored_registry_problems

    try:
        effective_judge_mode(record)
    except ValueError as exc:
        raise HTTPException(409, "Invalid agent judge mode") from exc
    warning = None
    problems = stored_registry_problems(getattr(record, "query_shapes", None))
    if problems:
        warning = "; ".join(problems)
    response = AgentConfigResponse.model_validate(record)
    return response.model_copy(
        update={
            "webhook_configured": bool((response.webhook_url or "").strip()),
            "webhook_url": response.webhook_url if is_human_tenant_admin_or_system_admin(current_user) else None,
            "webhook_secret_rotated": webhook_secret_rotated,
            "query_shapes_warning": warning,
        }
    )


class AgentModelContextUpsert(BaseModel):
    model_overview: Optional[str] = None
    analytical_capabilities: Optional[str] = None
    abbreviation_conflict_rules: Optional[str] = None
    example_questions: list = Field(default_factory=list)


class AgentModelContextResponse(AgentModelContextUpsert):
    model_config = ConfigDict(from_attributes=True)

    project_id: UUID
    model_id: UUID
    calendar_aliases: list = Field(default_factory=list)
    dimension_aliases: list = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _validate_webhook_url(webhook_url: Optional[str]) -> None:
    """Bug-6045 — reject an SSRF-unsafe webhook URL at config-write time.

    A blank/None value clears the webhook and is always accepted. A non-blank
    value must pass the shared SSRF pre-flight (http(s) scheme, no internal
    hostname, no non-global literal IP); otherwise a 400 is returned so the
    modeller sees an immediate, clear error rather than a silent send-time
    DLQ."""
    if webhook_url is None or not webhook_url.strip():
        return
    try:
        validate_webhook_url(webhook_url)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Webhook URL rejected: {exc}",
        )


def _validate_query_shapes(document: Optional[dict]) -> None:
    """Reject a shape registry document the matcher could not load."""
    if document is None:
        return
    from src.planning.matcher import load_default_registry_document, parse_shape_registry
    from src.planning.shape_registry_schema import RegistryValidationError

    try:
        parse_shape_registry(document, builtin=load_default_registry_document())
    except RegistryValidationError as exc:
        raise HTTPException(status_code=422, detail={"query_shapes": exc.problems}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"query_shapes": [str(exc)]}) from exc


def _validate_webhook_event_filters(filters: Optional[list]) -> None:
    """Bug-8411 — reject an unknown, empty or malformed agent webhook
    subscription at the API boundary.

    The rule itself lives in ``shared/webhooks/agent_event_types``
    (``validate_agent_event_filters``) rather than here, because this is not
    the only write path: project import writes the same column straight from
    an untyped bundle. Keeping the rule in one place is what stops the two
    writers drifting — the Codex cross-family gate found them already drifted,
    with import accepting a JSON string that then read as "deliver
    everything". This function is just the HTTP-status adapter.

    An EMPTY list is rejected rather than coerced. That is the exact trap
    Bug-7330 sprang on the platform-wide webhook endpoint: an empty
    ``event_filters`` list was silently read as match-all, so a subscriber
    who deliberately deselected every event carried on receiving all of
    them.
    """
    try:
        validate_agent_event_filters(filters)
    except InvalidAgentEventFilters as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc),
        )


def _apply_webhook_secret_lifecycle(
    record: ProjectAgentConfig, *, previous_url: Optional[str]
) -> bool:
    """Own the signing secret's whole lifecycle against the receiver it
    belongs to. Two rules, one function, because they are the same rule.

    **First configuration (Bug-8349).** Auto-generate a signing secret the
    first time a webhook URL is configured, mirroring model-service's
    ``create_webhook`` (which always generates one at endpoint-creation time).
    Without this, ``webhook_signing_secret`` stays NULL until an operator hits
    ``POST .../rotate-secret``, and every event dispatches unsigned by
    default — the exact fail-open the dispatcher now refuses to send.

    **Receiver change (Bug-8410).** Rotate the secret whenever the stored
    ``webhook_url`` changes to a DIFFERENT non-blank value. The previous
    behaviour reused the existing secret across any number of URL changes, on
    the stated reasoning that "an existing secret is never silently
    overwritten by an unrelated config edit". That reasoning is right for an
    unrelated edit (a ``display_name`` change) and wrong for this one: the
    secret was generated for, and shared with, receiver A. Leaving it in place
    when the destination becomes receiver B means A's operator — who has the
    secret written down — can forge events that B will accept as authentic,
    and B is verifying with a credential its own operator never issued. A
    credential is scoped to the party it was shared with; changing the party
    ends its life.

    The comparison is on the FULL URL, not just scheme+host. A webhook URL's
    path and query routinely carry the bearer material (Bug-8350's repro put
    the token in the path), so ``…/hooks/v1`` and ``…/hooks/v2`` on one host
    can be two different credentials at two different consumers. Comparing
    less would silently skip the rotation in exactly the case that matters
    most.

    Consequence, deliberately accepted and consistent with what first-time
    configuration has always done: the new secret is not known to anyone until
    the modeller calls ``POST .../rotate-secret``, which is the only surface
    that returns a plaintext. Until they do, receiver B rejects the signature
    and the events land in the DLQ with the receiver's own 4xx — visible,
    recoverable, and never a silent delivery to a party holding the wrong
    credential. Documented in the user guide and the agent-settings help page.
    """
    url = (record.webhook_url or "").strip()
    if not url:
        # No receiver configured: nothing to protect, and clearing the URL
        # must not destroy a secret the modeller may still be re-pointing.
        return False
    if record.webhook_signing_secret is None:
        _plaintext, encrypted = generate_signing_secret()
        record.webhook_signing_secret = encrypted
        # The first configuration creates a secret; it does not rotate an
        # existing receiver credential and therefore does not raise the
        # Bug-8553 save notice.
        return False
    if url != (previous_url or "").strip():
        _plaintext, encrypted = generate_signing_secret()
        record.webhook_signing_secret = encrypted
        logger.warning(
            "Agent webhook receiver changed for project %s; the signing "
            "secret was rotated so the previous receiver can no longer sign "
            "or verify events for this project. Call "
            "POST /agent/webhook/rotate-secret to obtain the new secret and "
            "share it with the new receiver.",
            record.project_id,
        )
        return True
    return False


# Every body-supplied foreign key on the agent-config schemas, mapped to the
# entity that must own it and the noun the rejection names.
#
# All six were written straight into ``project_agent_configs`` by a blanket
# ``setattr`` loop on both PUT and PATCH with nothing proving they belonged to
# the path project. The caller gate (``_require_project_modeller``) proves only
# that the caller may act in the PATH project, so a modeller bound to project A
# could bind project A's agent to:
#   * project B's ``LLMProviderConfig`` (four fields) — a row carrying a
#     Fernet-encrypted provider API key and base_url, so every answer, judge,
#     aggregate and glossary call would run on, and bill to, another project's
#     provider account;
#   * project B's ``AgentJudgeRubric`` — B's rubric TEXT is rendered into A's
#     judge prompt (``src/judge/judge.py`` loads it by id with no scope check),
#     a cross-project content disclosure;
#   * project B's ``Model`` as ``primary_model_id`` — inert at prompt time
#     today (``assembler._apply_model_pin`` only honours a primary that
#     survived the project allow-list), but a persisted cross-project reference
#     that project export, cascade delete and the dependency graph all treat as
#     in-scope.
#
# This mapping is a coverage mechanism, so it is itself somewhere an
# enumeration blind spot can hide: a UUID field added to ``AgentConfigUpsert``
# or ``AgentConfigPatch`` tomorrow would simply not be guarded, silently.
# ``tests/test_body_fk_project_scope.py`` therefore enumerates every UUID-typed
# field on BOTH schemas and fails unless each one is either declared here or
# named in that test's explicit not-a-foreign-key list.
_PROJECT_SCOPED_BODY_REFS: dict[str, tuple[type, str]] = {
    "primary_model_id": (Model, "a model"),
    "answer_llm_config_id": (LLMProviderConfig, "an LLM provider config"),
    "judge_llm_config_id": (LLMProviderConfig, "an LLM provider config"),
    "aggregate_llm_config_id": (LLMProviderConfig, "an LLM provider config"),
    "glossary_llm_config_id": (LLMProviderConfig, "an LLM provider config"),
    "judge_rubric_id": (AgentJudgeRubric, "a judge rubric"),
}


async def _validate_body_refs(db, project_id: UUID, fields: dict) -> None:
    """Prove every body-supplied foreign key in ``fields`` belongs to the path
    project, before anything is written.

    ``fields`` is the payload as a dict — ``model_dump(exclude_unset=True)`` on
    the PATCH path, ``model_dump()`` on the PUT path. The guard keys on the
    field being PRESENT, not on it being truthy, so an explicit ``null``
    (unbind the LLM config, clear the primary model) stays legal and is
    validated as "nothing to check" rather than skipped by a falsy test that
    would also skip a real id of ``UUID(int=0)``.
    """
    for field_name, (entity, noun) in _PROJECT_SCOPED_BODY_REFS.items():
        if field_name not in fields:
            continue
        await ensure_ref_in_project(
            db,
            entity,
            ref_id=fields[field_name],
            project_id=project_id,
            field_name=field_name,
            noun=noun,
        )


def _validate_for_enable(body: AgentConfigFields | ProjectAgentConfig, allow_list_count: int) -> None:
    """Enabling requires an LLM config and at least one allow-listed model."""
    try:
        validate_agent_enablement(body.enabled, body.answer_llm_config_id, allow_list_count)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Endpoints — config
# ---------------------------------------------------------------------------


@router.get("/config", response_model=AgentConfigResponse)
async def get_agent_config(
    project_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> AgentConfigResponse:
    await _require_project_viewer(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        result = await db.execute(
            select(ProjectAgentConfig).where(
                ProjectAgentConfig.project_id == project_id
            )
        )
        record = result.scalar_one_or_none()
        if record is None:
            raise HTTPException(status_code=404, detail="Agent not configured")
        return _agent_config_response(record, current_user)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.patch("/config", response_model=AgentConfigResponse)
async def patch_agent_config(
    project_id: UUID,
    body: AgentConfigPatch,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> AgentConfigResponse:
    await _require_project_modeller(project_id, current_user)
    patch_fields = body.model_dump(exclude_unset=True)
    if "webhook_url" in patch_fields:
        _validate_webhook_url(patch_fields["webhook_url"])
    if "webhook_event_filters" in patch_fields:
        _validate_webhook_event_filters(patch_fields["webhook_event_filters"])
    if "query_shapes" in patch_fields:
        _validate_query_shapes(patch_fields["query_shapes"])
    async for db in get_tenant_db(current_user.tenant_id):
        result = await db.execute(
            select(ProjectAgentConfig).with_for_update().where(
                ProjectAgentConfig.project_id == project_id
            )
        )
        record = result.scalar_one_or_none()
        if record is None:
            raise HTTPException(status_code=404, detail="Agent not configured")
        # Body-supplied foreign keys, proven to belong to the PATH project
        # before the setattr loop applies them and before
        # _apply_webhook_secret_lifecycle can rotate the signing secret on a
        # request that is about to be refused. The 404 above comes first on
        # purpose: a missing path resource outranks a bad payload.
        await _validate_body_refs(db, project_id, patch_fields)
        _preserve_hidden_receiver(patch_fields, current_user)
        # Bug-8410 — capture the receiver this project's signing secret was
        # issued for BEFORE the patch overwrites it.
        previous_url = record.webhook_url
        for k, v in patch_fields.items():
            setattr(record, k, v)
        webhook_secret_rotated = _apply_webhook_secret_lifecycle(
            record, previous_url=previous_url
        )
        if getattr(record, "enabled", False):
            count_result = await db.execute(
                select(ProjectAgentModel).where(
                    ProjectAgentModel.project_id == project_id
                )
            )
            allow_count = len(count_result.scalars().all())
            full_body = AgentConfigResponse.model_validate(record)
            _validate_for_enable(full_body, allow_count)
        await audit_management(db, current_user, project_id, "agent_config.patch",
                               fields=sorted(patch_fields), judge_mode=record.judge_mode)
        await db.commit()
        await db.refresh(record)
        return _agent_config_response(
            record, current_user, webhook_secret_rotated=webhook_secret_rotated
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.put(
    "/config",
    response_model=AgentConfigResponse,
    summary="Create or fully replace the project agent config",
    description=(
        "**Full-replace contract (Bug-1029).** This is a true HTTP PUT: the "
        "request body is the complete desired state of the agent config. "
        "An omitted webhook address is preserved for callers who cannot read it. "
        "Other omitted settings return to their defaults — "
        "including `enabled` (defaults to `false`, which disables the agent) "
        "and the LLM-config bindings (`answer_llm_config_id` etc., default "
        "`null`). Send the entire object, not a delta.\n\n"
        "For partial updates that touch only specific fields, use "
        "`PATCH /config`, which merges with `exclude_unset` semantics and is "
        "what the SPA uses. A partial PUT will silently clobber omitted "
        "fields."
    ),
)
async def upsert_agent_config(
    project_id: UUID,
    body: AgentConfigUpsert,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> AgentConfigResponse:
    """Create or fully replace the agent config (PUT = replace, not merge).

    Bug-1029 — `body.model_dump()` is applied without `exclude_unset`, so
    absent fields revert to defaults except a hidden webhook. This is the
    intended PUT semantics (replace the whole resource); the contract is
    documented on the route above and partial callers must use PATCH.
    """
    await _require_project_modeller(project_id, current_user)
    # Validate the submitted receiver before storage.
    _validate_webhook_url(body.webhook_url)
    # Bug-8411 — same for the event subscription.
    _validate_webhook_event_filters(body.webhook_event_filters)
    _validate_query_shapes(body.query_shapes)
    async for db in get_tenant_db(current_user.tenant_id):
        proj = await db.get(Project, project_id, with_for_update=True)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")

        # Body-supplied foreign keys, proven BEFORE any side effect: before the
        # ProjectAgentConfig row is added, before the signing-secret lifecycle
        # runs, and before the first-creation branch INSERTs a default
        # AgentJudgeRubric. A PUT replaces the whole resource, so every field is
        # present — an omitted one arrives as an explicit null, which is a legal
        # unbind and validates as "nothing to check".
        await _validate_body_refs(db, project_id, body.model_dump())

        result = await db.execute(
            select(ProjectAgentConfig).with_for_update().where(
                ProjectAgentConfig.project_id == project_id
            )
        )
        record = result.scalar_one_or_none()

        count_result = await db.execute(
            select(ProjectAgentModel).where(
                ProjectAgentModel.project_id == project_id
            )
        )
        allow_count = len(count_result.scalars().all())
        _validate_for_enable(body, allow_count)

        first_creation = record is None
        # Bug-8410 — the receiver the current secret was issued for, read
        # before the replace overwrites it. A brand-new record has none.
        previous_url = None if first_creation else record.webhook_url
        if record is None:
            record = ProjectAgentConfig(project_id=project_id)
            db.add(record)

        incoming = body.model_dump()
        _preserve_hidden_receiver(incoming, current_user)
        if first_creation:
            for field, default_val in _TEMPLATE_DEFAULTS.items():
                client_val = incoming.get(field)
                if field not in body.model_fields_set or client_val is None or (isinstance(client_val, str) and not client_val.strip()):
                    incoming[field] = default_val

        for k, v in incoming.items():
            setattr(record, k, v)
        webhook_secret_rotated = _apply_webhook_secret_lifecycle(
            record, previous_url=previous_url
        )

        if first_creation and incoming.get("judge_rubric_id") is None:
            rubric = AgentJudgeRubric(
                project_id=project_id,
                name="Standard Quality",
                sections=_DEFAULTS["rubric"],
            )
            db.add(rubric)
            await db.flush()
            record.judge_rubric_id = rubric.id

        await audit_management(db, current_user, project_id, "agent_config.save",
                               fields=sorted(incoming), judge_mode=record.judge_mode)
        await db.commit()
        await db.refresh(record)
        return _agent_config_response(
            record, current_user, webhook_secret_rotated=webhook_secret_rotated
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---------------------------------------------------------------------------
# Endpoints — allow-list (model_ids)
# ---------------------------------------------------------------------------


class AllowListReplace(BaseModel):
    model_ids: list[UUID]

    @field_validator("model_ids")
    @classmethod
    def unique_models(cls, ids: list[UUID]) -> list[UUID]:
        if len(ids) != len(set(ids)):
            raise ValueError("Each model may appear only once")
        return ids


@router.get("/models")
async def list_allow_list(
    project_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[UUID]:
    await _require_project_viewer(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        result = await db.execute(
            select(ProjectAgentModel.model_id).where(
                ProjectAgentModel.project_id == project_id
            )
        )
        return [row[0] for row in result.all()]
    raise HTTPException(status_code=500, detail="DB session exhausted")


class SelectableModel(BaseModel):
    """A selectable model and its optional chat suggestions."""
    id: UUID
    name: str
    example_questions: list[str] = Field(default_factory=list)


def _example_choices(encoded: str | None, model_id: UUID, home: UUID | None) -> dict[str, str]:
    try:
        choices = TypeAdapter(dict[UUID, UUID]).validate_json(encoded) if encoded is not None else {}
    except ValidationError as exc:
        raise HTTPException(422, "Invalid model choices") from exc
    if home is not None and choices.setdefault(model_id, home) != home:
        raise HTTPException(422, "Conflicting model choices")
    return {str(mid): str(choice) for mid, choice in choices.items()}


@router.get("/selectable-models", response_model=list[SelectableModel])
async def list_selectable_models(
    project_id: UUID,
    current_user: CurrentUser = Depends(require_capability("chat")),
    example_model_id: UUID | None = None,
    persona_id: UUID | None = None,
    fact_group_id: UUID | None = None,
    model_personas: str | None = None,
    model_fact_groups: str | None = None,
) -> list[SelectableModel]:
    """Models a chat caller may pin to a conversation: the project agent
    allow-list, further narrowed to the embed token's persona scope when
    present. Reachable by embed users (unlike GET /models) because it drives the
    in-chat model picker. Uses the same scoping helpers as prompt assembly so
    the picker can only ever offer what the agent would actually accept."""
    # Embed tokens may be restricted to a subset of projects.
    if isinstance(current_user, CurrentEmbedUser):
        if (
            current_user.project_ids is not None
            and str(project_id).lower() not in current_user.project_ids
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Embed token does not grant access to this project",
            )

    # Bug-6556 — use the public facade instead of reaching into private
    # assembler internals (_load_model_profiles, _load_persona_scopes,
    # _apply_persona_filter).  Lazy import to avoid a circular import at
    # module load (assembler pulls in pipeline-adjacent modules).
    from src.prompt.assembler import load_selectable_models

    async for db in get_tenant_db(current_user.tenant_id):
        # Bug-8460 — the embed-scope check above is NOT authorization for a
        # regular tenant user: without this, a user bound only to project B
        # could enumerate project A's agent allow-listed model names. Bug-5951
        # fixed exactly this residual on the conversation routes
        # (`conversations._require_project_access_and_agent`) and it was never
        # propagated to this sibling.
        #
        # Bug-8589 HALF A — the gate is the service's CHAT tier, the same one
        # the conversation routes use. It is embed-aware (the in-chat model
        # picker must keep working for an embed token) AND refuses a service
        # principal by type, which the shared terminal it delegates to does
        # not: this route is gated by `require_capability("chat")`, which has
        # no `CurrentServiceUser` branch, so a service token minted for an
        # unrelated scope used to read any project's agent allow-list. Sharing
        # ONE named tier with the conversation routes is what stops the pair
        # drifting apart for a third time.
        await require_project_chat_access(
            db, current_user, project_id=project_id, min_role="viewer",
        )
        from src.api.conversations import _require_agent_enabled
        await _require_agent_enabled(db, project_id)
        allow_q = await db.execute(
            select(ProjectAgentModel.model_id).where(
                ProjectAgentModel.project_id == project_id
            )
        )
        allow_ids = [row for row in allow_q.scalars().all()]

        from src.api.model_personas import require_model_persona_conversation
        require_model_persona_conversation(None, current_user)
        embed_model_ids = None
        if isinstance(current_user, CurrentEmbedUser):
            # Bug-6575 — narrow the picker to the embed token's model_ids
            # allow-list so it never advertises models the caller could not
            # query (matches assemble_prompt / the router's enforce_model_scope).
            embed_model_ids = current_user.model_ids

        from src.exec.model_surface import ExecutorSurfaceUnavailable, RequestedGroupUnavailable

        options = {}
        if example_model_id is not None:
            options = {
                "example_model_id": example_model_id,
                "model_personas": _example_choices(model_personas, example_model_id, persona_id),
                "model_fact_groups": _example_choices(model_fact_groups, example_model_id, fact_group_id),
            }
        try:
            models = await load_selectable_models(
                db, project_id, allow_ids, embed_model_ids=embed_model_ids,
                jwt_token=current_user.raw_token, **options,
            )
        except RequestedGroupUnavailable:
            return []
        except ExecutorSurfaceUnavailable as exc:
            raise HTTPException(503, "Scoped catalogue unavailable") from exc
        return [
            SelectableModel(
                id=m.id, name=m.display_name,
                example_questions=m.example_questions if example_model_id else [],
            )
            for m in models
        ]
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.put("/models")
async def replace_allow_list(
    project_id: UUID,
    body: AllowListReplace,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[UUID]:
    await _require_project_modeller(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        # Validate every model belongs to this project. A foreign or unknown
        # id is a payload fault: 422 through the shared body-FK guard
        # (Bug-8934), before anything is written.
        for mid in body.model_ids:
            m = await ensure_ref_in_project(
                db, Model, ref_id=mid, project_id=project_id,
                field_name="model_ids", required=True,
            )
            if m.deployed_version_id is None:
                logger.warning(
                    "Bug-10098: allow-list for project %s includes undeployed "
                    "model %s (%s); the agent will omit it from the catalogue "
                    "until it is deployed.",
                    project_id, mid, m.slug,
                )
        # Serialize with first configuration creation as well as later enables.
        await db.execute(select(Project.id).where(Project.id == project_id).with_for_update())
        if not body.model_ids:
            cfg = (await db.execute(
                select(ProjectAgentConfig).where(ProjectAgentConfig.project_id == project_id)
                .with_for_update()
            )).scalar_one_or_none()
            if cfg is not None:
                _validate_for_enable(cfg, 0)
        # Replace allow-list atomically.
        existing = await db.execute(
            select(ProjectAgentModel).where(
                ProjectAgentModel.project_id == project_id
            )
        )
        for row in existing.scalars().all():
            await db.delete(row)
        for mid in body.model_ids:
            db.add(ProjectAgentModel(project_id=project_id, model_id=mid))
        await audit_management(db, current_user, project_id, "agent_models.replace")
        await db.commit()
        # Bug-10070 — derive the operational context (calendar
        # aliases, dimension aliases) for every allow-listed model right
        # away, creating the context row where none exists. Best effort: a
        # derivation failure must not undo the allow-list change; the
        # assembler self-heals a missing row on the next turn.
        for mid in body.model_ids:
            try:
                await derive_model_context(db, project_id, mid)
            except Exception:
                logger.warning(
                    "Context derivation failed for project_id=%s model_id=%s "
                    "after allow-list replace; the next agent turn will retry.",
                    project_id, mid, exc_info=True,
                )
                await db.rollback()
        return list(body.model_ids)
    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---------------------------------------------------------------------------
# Endpoints — per-model context
# ---------------------------------------------------------------------------


@router.get(
    "/model-context/{model_id}",
    response_model=AgentModelContextResponse,
)
async def get_model_context(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> AgentModelContextResponse:
    # The record names physical calendar tables and columns: authoring information.
    await _require_project_modeller(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        record = await db.get(ProjectAgentModelContext, (project_id, model_id))
        if record is None:
            raise HTTPException(status_code=404, detail="Context not set")
        return AgentModelContextResponse.model_validate(record)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post(
    "/model-context/{model_id}/refresh-derived",
    response_model=AgentModelContextResponse,
)
async def refresh_derived_context(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(
        require_service_scope_or_non_embed(SCOPE_AGENT_REFRESH)
    ),
) -> AgentModelContextResponse:
    """Recompute calendar_aliases / dimension_aliases
    from current semantic-layer state. Called by the model-service after a
    publish, or directly by the modeller from the agent panel."""
    await _authorize_refresh_derived(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        await audit_management(db, current_user, project_id, "agent_context.refresh", model_id)
        record = await derive_model_context(db, project_id, model_id)
        if record is None:
            # Bug-10070 — derivation creates the row for an allow-listed
            # model, so None now means only "not allow-listed".
            raise HTTPException(
                status_code=404,
                detail=(
                    "Model is not allow-listed for the agent in this project — "
                    "add it under Agent Setup first."
                ),
            )
        return AgentModelContextResponse.model_validate(record)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post(
    "/refresh-derived",
    response_model=list[AgentModelContextResponse],
)
async def refresh_all_derived(
    project_id: UUID,
    current_user: CurrentUser = Depends(
        require_service_scope_or_non_embed(SCOPE_AGENT_REFRESH)
    ),
) -> list[AgentModelContextResponse]:
    await _authorize_refresh_derived(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        await audit_management(db, current_user, project_id, "agent_context.refresh_all")
        rows = await derive_all_for_project(db, project_id)
        return [AgentModelContextResponse.model_validate(r) for r in rows]
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.put(
    "/model-context/{model_id}",
    response_model=AgentModelContextResponse,
)
async def upsert_model_context(
    project_id: UUID,
    model_id: UUID,
    body: AgentModelContextUpsert,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> AgentModelContextResponse:
    await _require_project_modeller(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        m = await load_scoped_record(db, Model, model_id, project_id=project_id)
        if m is None:
            # The model is the addressed PATH resource, so a model outside
            # this project is not found here (Bug-8934); unknown and foreign
            # answer identically.
            raise HTTPException(
                status_code=404,
                detail=f"Model {model_id} not found in this project",
            )
        record = await db.get(ProjectAgentModelContext, (project_id, model_id))
        if record is None:
            record = ProjectAgentModelContext(
                project_id=project_id, model_id=model_id
            )
            db.add(record)
        for k, v in body.model_dump().items():
            setattr(record, k, v)
        await audit_management(db, current_user, project_id, "agent_context.save", model_id)
        await db.commit()
        await db.refresh(record)
        return AgentModelContextResponse.model_validate(record)
    raise HTTPException(status_code=500, detail="DB session exhausted")
