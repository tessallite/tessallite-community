"""Per-model versioning + deploy endpoints.

  GET    /projects/{p}/models/{m}/versions                         — list
  POST   /projects/{p}/models/{m}/versions                         — Save (create snapshot)
  GET    /projects/{p}/models/{m}/versions/{v}                     — fetch JSON
  GET    /projects/{p}/models/{m}/versions/{a}/diff/{b}            — diff two versions
  GET    /projects/{p}/models/{m}/pending-changes                  — unsaved + saved-undeployed diffs
  POST   /projects/{p}/models/{m}/discard-draft                    — reset draft to the last saved or the deployed version
  POST   /projects/{p}/models/{m}/versions/{v}/revert              — hard revert (appends new version)
  POST   /projects/{p}/models/{m}/deploy                           — deploy version
  POST   /projects/{p}/models/{m}/undeploy                         — clear deploy pointer

Version metadata is viewer-readable. Snapshots, comparisons and Git history
require modeller authority, as do Save, Deploy, Undeploy and Discard Draft.
Revert requires administrator authority.
"""
from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Iterator, Literal, Optional
from uuid import UUID, uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from shared.artifact_version_gate import serving_columns
from shared.auth.project_access import load_scoped_record
from shared.task_admission import TaskAdmission
from shared.audit.logger import audit, audit_required
from shared.physical_cleanup import delete_cleanup_detail
from shared.webhooks.dispatcher import emit_webhook_logged as emit_webhook
from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.connection_behaviour import strip_profile
from shared.aggregate_table_ops import drop_aggregate_physical_table
from shared.artifact_version_gate import POCKET_DEFINITION_CHANGE_REASON, artifact_incompatible_sql
from shared.db.model_draft_revision import MODEL_REVISION_HEADER
from shared.db.models import AggregateDefinition, DataSource, DataTarget, KPI, Model, ModelVersion, NamedQuery, NamedQueryArtifact, NamedSet, PendingKpiReeval, PocketDefinition, ProjectAgentModel, QueryLog, QueryMissLog
from shared.db.session import get_system_db, get_tenant_db
from shared.deploy_resolver_core import snapshot_connection_types
from shared.importers.import_warnings import ImportWarningResponse
from shared.model_snapshot.import_contracts import (
    REVERT_CERTIFICATION_KEY,
    SnapshotDestinationReferenceError,
    normalize_retired_kpi_trend,
    validate_snapshot_version,
)
from shared.model_snapshot import (
    OneFactViolationError,
    RehydrationMode,
    SnapshotSchemaError,
    SnapshotVersionError,
    normalise_snapshot_join_orientations,
    rehydrate_into_live,
)
from shared.auth import authority_fence
from shared.model_snapshot.preflight import (
    validate_destination_references,
    validate_snapshot_values,
    validate_snapshot_variant_eligibility,
)
from shared.model_snapshot.rehydrator import reject_retired_snapshot_fields, validate_snapshot_attribute_namespace
from shared.model_snapshot.differ import diff_snapshots
from shared.model_snapshot.import_contracts import validate_live_row_security
from shared.miss_reason_taxonomy import merge_miss_reason, model_change_reason
from shared.model_change_impact import model_change_impact, trace_witnessed_workloads
from src.api._measure_rename_probe import probe_measure_rename
from src.api._publication_operands import validate_publication_operands
from src.api._publication_references import kpi_reference_problems
from src.api._publication_sources import (
    PublicationSourceMeasurement, SourceProbe, measure_publication_sources, source_probe,
)
from src.api._measure_rename_publication import (
    MeasureRenameCheck,
    carry_measure_references_at_publication,
    carry_named_queries_into_saved_version,
    prepare_measure_rename,
    validate_persona_default_filters_for_publication,
    previous_measure_version,
)
from shared.model_snapshot.serialiser import SnapshotReferenceError, without_sampled_source_values
from shared.semantic.graph_order import fact_anchor_violation, unjoined_alias_violation
from shared.semantic.model_validator import (
    attribute_validation_error,
    retire_invalid_aggregates,
    snapshot_definition_faults,
)
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.api.calendar import check_calendar_keys_ahead, validate_calendar_publication_keys
from src.api._model_lock import acquire_model_definition_lock
from src.api._scope import scoped_select
from src.auth.rbac import require_role, role_can_author
from shared.aggregate_rebuild_trigger import trigger_model_refresh
from src.cold_start_trigger import trigger_predictive_cold_start
from src.kpi_reeval_trigger import trigger_post_deploy_kpi_reeval
from src.api.git_settings import GitNotConfigured, git_target
from src.auth.model_access import ensure_model_access as _ensure_model_access
from src.licensing_guard import enforce_demo_source_locked, is_demo_source_locked
from src.named_set_deploy_resolver import (
    NamedSetSnapshotInvalidError,
    capture_saved_named_set_publications,
    capture_named_set_certification_for_restore,
    clear_deleted_named_set_certifications,
    reconcile_restored_named_set_certification,
    record_deleted_named_set_certifications,
    restore_named_set_certification_history,
)

logger = logging.getLogger(__name__)
_settings = get_settings()


async def _consistent_snapshot(tenant_id: str, model_id: UUID) -> dict:
    """Prepare query definitions against the same snapshot used by Save and diff.

    Rebuild list-builder SQL and carry safe Named Query references into this
    snapshot. The repeatable-read session does not change draft rows.
    """
    from shared.model_snapshot.consistent_read import consistent_read_session
    from shared.model_snapshot.serialiser import snapshot_model, with_saved_version_policy
    from src.api.named_sets import _with_saved_query

    async with consistent_read_session(tenant_id) as db:
        snapshot = await snapshot_model(model_id, db)
        model = await db.get(Model, model_id)
        try:
            await capture_saved_named_set_publications(db, model_id, snapshot)
        except NamedSetSnapshotInvalidError as exc:
            raise HTTPException(status_code=409, detail=f"{exc.error_code}: {exc}") from exc
        for row in snapshot.get("named_sets", []):
            definition = row.get("builder_definition") or {}
            if definition.get("type") in {"topN", "filter"}:
                row["builder_definition"] = await _with_saved_query(
                    definition, model_id, db,
                )
        if snapshot.get("named_queries"):
            previous = await previous_measure_version(db, model)
            if previous is not None:
                carry_named_queries_into_saved_version(previous.snapshot_json, snapshot, model.slug)
        return with_saved_version_policy(snapshot, model)


async def _draft_snapshot(tenant_id: str, model_id: UUID) -> dict:
    """The draft as Save stores it; a reference Save cannot store is a 409."""
    try:
        return await _consistent_snapshot(tenant_id, model_id)
    except SnapshotReferenceError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot save model version: {exc}",
        ) from exc


async def _validate_join_population_on_deploy(
    tenant_db: AsyncSession,
    *,
    model_id: UUID,
    deployed_version_id: UUID,
    deploy_epoch: int,
    snapshot: dict[str, Any],
    probe: SourceProbe,
    verdicts: dict[str, Any] | None,
) -> list[Any]:
    """Classify this model's joins against the source at deploy time (Bug-8615).

    Governance contract:
    ``docs/architecture/architecture_join-population-governance.md``
    (invariants 1, 4, 5, 6). This hook remains fail-open for measurement and
    stages evidence rows into ``tenant_db``; the deploy handler applies the G5
    policy to the returned rows. ``snapshot`` is the immutable
    definition graph selected for this deploy; source credentials remain
    resolved from live operational state only.

    The classifier replaces previous verdicts even when validation is off or
    an edge cannot be measured on one connection, so health reports the
    current deploy's evidence.

    Deploy is a SYNCHRONOUS request, so the classifier is given a wall-clock
    probe budget (``model.join_population_probe_budget_seconds``). Without it a
    wide model on a merely-slow source could hold the deploy open for
    joins x 3 x the source statement timeout; with it the remaining joins record
    an unmeasured verdict and the deploy proceeds.

    When supplied, ``verdicts`` have already been measured and checked against
    the selected snapshot, probe policy and connection.
    """
    try:
        import shared.semantic.join_population_validator as _jpv

        return await _jpv.validate_model_joins_on_deploy(
            db=tenant_db,
            model_id=model_id,
            deployed_version_id=deployed_version_id,
            deploy_epoch=deploy_epoch,
            threshold=probe.threshold,
            budget_seconds=probe.budget,
            measure=probe.measure,
            tenant_session=tenant_db,
            snapshot=snapshot,
            verdicts=verdicts,
        )
    except Exception:
        # The validator already swallows its own failures; this is the last
        # backstop so a deploy can never fail because of join classification.
        logger.warning(
            "join population validation skipped for model %s",
            model_id, exc_info=True,
        )
        return []


async def _validate_fact_group_paths_on_deploy(
    tenant_db: AsyncSession,
    *,
    model_id: UUID,
    deployed_version_id: UUID,
    deploy_epoch: int,
    snapshot: dict[str, Any],
    probe: SourceProbe,
    verdicts: list[Any] | None,
) -> tuple[list[Any], list[Any]]:
    """Analyse the selected version's FactGroups and prove its path pairs (Lane 3a).

    Returns ``(items, verdicts)``. The model's ``join_path_checks`` are replaced
    in the deploy transaction, like ``join_population_checks``, so a proof never
    outlives the deploy that measured it. Measurement is fail-open; the caller
    decides the gate with ``blocking_items``. ``verdicts`` is reused as for
    ``_validate_join_population_on_deploy``.
    """
    from sqlalchemy import delete

    from shared.db.models import JoinPathCheck
    from shared.semantic.fact_group_assistant import analyse_fact_groups
    from shared.semantic.join_path_validator import (
        path_graph_from_snapshot,
        prove_path_pairs,
    )

    items = analyse_fact_groups(
        snapshot.get("tables") or [],
        snapshot.get("joins") or [],
        snapshot.get("fact_groups") or [],
    )
    if verdicts is None:
        verdicts = await prove_path_pairs(
            items=items,
            graph=path_graph_from_snapshot(snapshot),
            conn_obj=probe.conn_obj,
            connector=probe.connector,
            measure=probe.measure and probe.conn_obj is not None,
            budget_seconds=probe.budget,
            tenant_session=tenant_db,
        )
    await tenant_db.execute(delete(JoinPathCheck).where(JoinPathCheck.model_id == model_id))
    for verdict in verdicts:
        tenant_db.add(JoinPathCheck(
            model_id=model_id,
            deployed_version_id=deployed_version_id,
            deploy_epoch=deploy_epoch,
            item_key=verdict.item_key,
            pair_key=verdict.pair.key,
            fact_group_id=verdict.group_id,
            anchor_table_id=verdict.pair.anchor_table_id,
            target_table_id=verdict.pair.target_table_id,
            planned_join_ids=list(verdict.pair.planned),
            alternative_join_ids=list(verdict.pair.alternative),
            measured=verdict.measured,
            equivalent=verdict.equivalent,
            metrics=verdict.metrics,
            reason=verdict.reason,
        ))
    return items, verdicts


def _validate_snapshot_for_deploy(
    snapshot: Any, version_id: UUID, version_number: int
) -> None:
    """Bug-7151: fail closed on missing, malformed, or empty snapshots.

    A deployed snapshot is an immutable contract that BI clients rely on.
    If the snapshot is not a dict, has no schema_version, or contains zero
    semantic content (no measures AND no dimensions AND no columns), the
    deploy MUST be rejected rather than silently falling back to mutable
    live metadata.

    Raises HTTPException(409) with a descriptive detail on failure.
    """
    try:
        validate_snapshot_version(snapshot)
        reject_retired_snapshot_fields(snapshot)
        validate_snapshot_attribute_namespace(snapshot)
    except (SnapshotSchemaError, SnapshotVersionError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Version v{version_number} ({version_id}) contains an invalid "
                f"snapshot declaration: {exc}"
            ),
        ) from exc
    # Bug-11510: a version saved before the join-orientation migration can
    # still carry legacy join tokens (e.g. join_type=many_to_one). Revert and
    # Discard normalise a copy; Deploy publishes the stored snapshot as-is, so
    # refuse instead of serving the pre-migration join orientation.
    # Bug-11620: strict, so a join whose join_type/cardinality is not a string
    # (or whose orientation cannot be resolved) is refused, not left unchanged.
    try:
        normalised_joins = normalise_snapshot_join_orientations(
            snapshot, strict=True
        ).get("joins")
    except SnapshotSchemaError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Version v{version_number} ({version_id}) has a malformed "
                f"join declaration: {exc}. Save a new version before deploying."
            ),
        ) from exc
    if normalised_joins != snapshot.get("joins"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Version v{version_number} ({version_id}) was saved with "
                "legacy join types that do not declare a join orientation. "
                "Revert to this version (which saves it as a new version with "
                "the join orientations declared) and deploy that version."
            ),
        )
    # At least one semantic category must be populated.
    has_measures = bool(snapshot.get("measures"))
    has_dimensions = bool(snapshot.get("dimensions"))
    has_columns = bool(snapshot.get("columns"))
    if not has_measures and not has_dimensions and not has_columns:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Version v{version_number} ({version_id}) has an empty "
                "snapshot with no measures, dimensions, or columns. An empty "
                "model cannot be deployed. Add model content and Save before "
                "deploying."
            ),
        )

    # P3-C6: every canonical fact occurrence in a deployable snapshot must have
    # exactly one FactGroup owner. The check validates membership only; it does
    # not choose a runtime group or reclassify measures.
    anchor_error = fact_anchor_violation(
        snapshot.get("tables") or [],
        fact_groups=snapshot.get("fact_groups") or [],
    )
    if anchor_error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Version v{version_number} ({version_id}) violates the "
                f"fact-population contract: {anchor_error} Save a version "
                "with exactly one FactGroup owner per canonical fact before "
                "deploying."
            ),
        )

    alias_error = unjoined_alias_violation(snapshot.get("tables") or [], normalised_joins or [])
    if alias_error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=alias_error)

    # F-013-14 / F-101-11 / F-016-12 (Bug-9052): refuse a semantically INVALID
    # snapshot. The empty-shape check above only proves the model has content,
    # not that its content is servable. A measure/dimension flagged
    # ``is_invalid`` (the binder skips the matcher and falls back to source for
    # these — wrong-numbers risk) or a UDA that never validated / carries a
    # validation error (a generated date-hierarchy key invalidated by schema
    # drift is the exemplar) publishes cleanly today and then fails or misroutes
    # at query time. Deploy is not a health certificate unless it refuses these.
    invalid: list[str] = []
    for m in snapshot.get("measures") or []:
        if isinstance(m, dict) and m.get("is_invalid"):
            invalid.append(f"measure '{m.get('name') or m.get('id')}'")
    for d in snapshot.get("dimensions") or []:
        if isinstance(d, dict) and d.get("is_invalid"):
            invalid.append(f"dimension '{d.get('name') or d.get('id')}'")
    for u in snapshot.get("user_defined_attributes") or []:
        if not isinstance(u, dict):
            continue
        # A UDA is unservable when it never validated or carries a validation
        # error. ``validated`` is set True only on a successful validate, so
        # ``validated is False`` reliably marks an invalid/unvalidated UDA.
        if reason := attribute_validation_error(u.get("validated"), u.get("validation_error")):
            invalid.append(f"attribute '{u.get('name') or u.get('id')}' ({reason})")
    if invalid:
        raise _invalid_objects_refusal(invalid, version_id, version_number)
    # An explicitly selected version can be old imported history. Reapply
    # value admission to the stored definition before making it serve.
    try:
        validate_snapshot_values(snapshot)
    except SnapshotSchemaError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Version v{version_number} ({version_id}) contains an invalid snapshot declaration: {exc}",
        ) from exc

    unresolved = kpi_reference_problems(snapshot)
    if unresolved:
        cap = system_snapshot_get("deploy.refusal_examples")
        shown = "; ".join(unresolved[:cap])
        more = "" if len(unresolved) <= cap else f" (and {len(unresolved) - cap} more)"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Version v{version_number} ({version_id}) contains references "
                f"that cannot be resolved: {shown}{more}. Correct them and Save "
                "a new version before deploying."
            ),
        )


def _invalid_objects_refusal(
    invalid: list[str], version_id: UUID, version_number: int
) -> HTTPException:
    cap = system_snapshot_get("deploy.refusal_examples")
    shown = ", ".join(invalid[:cap])
    more = "" if len(invalid) <= cap else f" (and {len(invalid) - cap} more)"
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f"Version v{version_number} ({version_id}) contains invalid "
            f"model objects that would fail at query time: {shown}{more}. "
            "Fix or remove these objects and Save a new version before "
            "deploying."
        ),
    )


# Per-replica tenant/model hints disappear on restart. Committed versions,
# the KPI outbox and scheduled sweeps survive. Derived context notifications
# are best effort. Completion releases each slot.
# BACKGROUND_TASK_MAX_ENTRIES includes reservations and running tasks.
_background_tasks: set[asyncio.Task] = set()
_task_admission = TaskAdmission(_background_tasks)
router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}",
    tags=["versions"],
)


async def _notify_agent_service_refresh_derived(
    tenant_id: str,
    project_ids: list[UUID],
) -> None:
    """Fire-and-forget POST to agent-service /refresh-derived for each project.

    Failures are logged and swallowed — a publish must never fail because an
    optional auto-derived refresh hook could not reach the agent service.

    Bug-6814: uses an internal service token (mirroring Bug-6204's query-router
    pattern) instead of forwarding the caller's bearer. The caller may be a
    project-scoped modeler whose token the agent-service rejects, and forwarding
    a user token to an internal service is a privilege-escalation vector if the
    agent-service trusts model-service without audience scoping.
    """
    if not project_ids:
        return
    import httpx
    from shared.auth.service_principal import (
        SCOPE_AGENT_REFRESH,
        create_service_access_token,
    )

    service_token = create_service_access_token(
        principal="model-service-deploy",
        tenant_id=tenant_id,
        role="tenant_admin",
        ttl_minutes=1,
        scopes=[SCOPE_AGENT_REFRESH],
    )
    headers = {
        "Authorization": f"Bearer {service_token}",
        "X-Tenant-Id": tenant_id,
    }
    try:
        async with httpx.AsyncClient(timeout=system_snapshot_get("deploy.agent_refresh_timeout_seconds")) as client:
            for pid in project_ids:
                try:
                    await client.post(
                        f"{_settings.AGENT_SERVICE_URL}/api/v1/projects/{pid}/agent/refresh-derived",
                        headers=headers,
                    )
                except Exception as exc:
                    logger.warning(
                        "agent-service refresh-derived failed for project=%s: %s",
                        pid, exc,
                    )
    except Exception as exc:
        logger.warning("agent-service refresh-derived hook crashed: %s", exc)


def _kick_aggregate_rebuild(tenant_id: str, model_id: UUID) -> None:
    """Bug-10636: rebuild the aggregates the new deployment superseded, now.

    Deploy/revert stales each aggregate that failed the reuse check
    (``_stale_incompatible_artifacts``); the matcher refuses them until they
    are rebuilt. Without this kick only the predictive cold start rebuilt its
    own aggregates at once, and every other aggregate (manual, recommended)
    waited up to an hour for the scheduled refresh sweep, so the model's
    queries ran on the source meanwhile. The scheduler's refresh-model route
    selects exactly the aggregates the matcher refuses. Fire-and-forget and
    best-effort: the sweep stays the fallback, and the rebuild can take minutes,
    so it has a separate timeout.
    """
    _task_admission.try_start(
        trigger_model_refresh(
            tenant_id,
            model_id,
            timeout=system_snapshot_get("deploy.aggregate_rebuild_timeout_seconds"),
            publication=True,
        ),
        on_full="Publication capacity reached. Skipped immediate aggregate refresh.",
    )


async def _drop_retired_aggregate_tables(tenant_db: AsyncSession, model_id: UUID) -> None:
    """Drop the tables of aggregates a change of model version just retired.

    The retirement commits with the version change, where there is no access
    to the target (F-013-02); the tables are reclaimed after the commit, so
    "retired means the table is dropped" holds (Bug-5346). Callers run this as
    the last step after their commit: the change is already committed and
    announced, so a failure here is logged and rolled back and can neither
    fail the request nor skip another step. A table left behind is dropped by
    the retirement sweep.
    """
    try:
        retired = (
            await tenant_db.execute(
                select(AggregateDefinition).where(
                    AggregateDefinition.model_id == model_id,
                    AggregateDefinition.status == "retired",
                    AggregateDefinition.physical_table_purged_at.is_(None),
                )
            )
        ).scalars().all()
        if retired:
            for agg in retired:
                await drop_aggregate_physical_table(agg, tenant_db, reason="version_change")
            await tenant_db.commit()
    except Exception:
        logger.exception("Dropping retired aggregate tables failed for model %s", model_id)
        try:
            await tenant_db.rollback()
        except Exception:
            logger.warning("Rollback after the retired-table drop failed for model %s", model_id)


async def _evict_query_router_cache(model_id: UUID, tenant_id: str) -> None:
    """Bug-5235: call the query-router's cache-eviction endpoint after
    deploy/undeploy/revert so the semantic-binding cache does not serve stale
    data.

    Best-effort, awaited with a short timeout (default 3 s).  We intentionally await
    rather than fire-and-forget so the cache is cleared before the next query
    can bind against stale data.  On failure the deploy/undeploy still
    succeeds, but the error is logged at WARNING so ops can investigate.

    Bug-6204: the query-router's ``DELETE /cache/models/{id}`` requires
    ``tenant_admin``, but Deploy/Undeploy/Revert are authorised at ``modeler``
    (or via a project binding). Forwarding the *caller's* bearer therefore made
    the eviction silently 403 for a project-scoped modeler — the deploy
    succeeded but the stale cache was never cleared, so the model kept serving
    the previous shape for up to the cache TTL. Mint a short-lived internal
    tenant-admin service token for this trusted system-to-system call instead of
    the user token (the same inter-service pattern the glossary bootstrap uses).
    """
    if not tenant_id:
        return
    import httpx
    from shared.auth.service_principal import (
        SCOPE_CACHE_EVICT,
        create_service_access_token,
    )

    # Short-lived (1 min): this elevated token is used only for the immediate
    # eviction call and never returned to the user, so it should not carry a
    # full user-session TTL (matches the glossary bootstrap bounded-token pattern).
    service_token = create_service_access_token(
        principal="model-service-deploy",
        tenant_id=tenant_id,
        role="tenant_admin",
        ttl_minutes=1,
        scopes=[SCOPE_CACHE_EVICT],
    )
    url = f"{_settings.QUERY_ROUTER_URL}/api/v1/cache/models/{model_id}"
    headers = {"Authorization": f"Bearer {service_token}"}
    try:
        async with httpx.AsyncClient(timeout=system_snapshot_get("deploy.router_eviction_timeout_seconds")) as client:
            resp = await client.delete(url, headers=headers)
            if resp.status_code >= 400:
                logger.warning(
                    "query-router cache eviction returned %s for model=%s",
                    resp.status_code, model_id,
                )
    except Exception as exc:
        logger.warning(
            "query-router cache eviction failed for model=%s: %s",
            model_id, exc,
        )


async def _enqueue_pending_kpi_reeval(
    tenant_db: AsyncSession,
    *,
    model_id: UUID,
    project_id: UUID,
    epoch: int,
) -> None:
    """Bug-7982 finding 6: durable outbox for the post-deploy/revert KPI re-eval.

    Written INSIDE the deploy/revert transaction so it commits atomically with the
    ``deploy_epoch`` bump. The fire-and-forget in-process trigger deletes it on a
    successful re-eval; if the process exits between the commit and the trigger,
    the row survives and the scheduler sweep drains it (logs that the re-eval is
    overdue, re-evaluates, deletes). Without this, a process death in that gap
    leaves ``$KPIs`` silently withheld until the next hourly sweep with NO signal.

    Skipped when the model has no deployed KPIs (nothing to re-evaluate). One row
    per model (unique on model_id); a newer deploy overwrites it with its epoch.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    has_deployed_kpi = (
        await tenant_db.execute(
            select(KPI.id).where(
                KPI.model_id == model_id, KPI.is_deployed.is_(True)
            ).limit(1)
        )
    ).first()
    if has_deployed_kpi is None:
        return
    now = datetime.now(timezone.utc)
    await tenant_db.execute(
        pg_insert(PendingKpiReeval)
        .values(
            model_id=model_id, project_id=project_id,
            requested_for_epoch=epoch, requested_at=now,
        )
        .on_conflict_do_update(
            constraint="uq_pending_kpi_reeval_model",
            set_={
                "project_id": project_id,
                "requested_for_epoch": epoch,
                "requested_at": now,
            },
        )
    )


async def _stale_incompatible_artifacts(
    tenant_db: AsyncSession,
    model_id: UUID,
    new_version_id: UUID,
    new_epoch: int,
) -> None:
    """F-013-02 / F-013-03 (Bug-8250): atomically stale every materialised
    aggregate, pocket AND Named Query artifact that was NOT built for the new
    deployed ``(version_id, epoch)``.

    Deploy/revert moves the model's semantic definition. An aggregate or pocket
    physically built under the previous definition may hold old numbers, so it
    must not serve as the current result. The runtime matchers already fail
    closed on the built-for gate, but staling here drives the refresh lifecycle
    (marks the artifact non-servable + surfaces it for rebuild) so a stale
    artifact is visibly out of date and rebuilds before re-entry, instead of
    silently sitting fresh-but-refused.

    Bug-8431 lane: the "rebuilds before re-entry" half of that contract is
    enforced by the scheduler's due-selection — ``sweep._refresh_tenant`` for
    aggregates and ``pocket_refresh.refresh_due_pockets`` for pockets — which
    treat BOTH the staleness flag and, authoritatively, a build binding that no
    longer matches the deployed pointer as always-due. The derived binding check
    is what makes the guarantee hold even if the staleness write below is later
    clobbered by a concurrent in-flight refresh's success path (Bug-8431): the
    refresh stamps its BUILD-START binding (Bug-8412), so the mismatch survives
    the flag being cleared. A superseded aggregate is additionally forced onto
    the FULL rebuild path (``incremental_refresh_aggregate``), because a partial
    rebuild would leave superseded rows in place and then stamp the artifact
    current.

    Runs inside the caller's deploy/revert transaction so the staling commits
    atomically with the pointer/epoch move. Artifacts already built for the new
    pointer (e.g. a fresh deploy of the same version whose artifacts were built
    after the last refresh) are left untouched. Retired/failed rows are ignored.
    """
    # Bug-8250 re-gate: the incompatibility predicate comes from the SAME module
    # as the Python comparator both runtime matchers call
    # (``shared.artifact_version_gate``), not from a second copy written out
    # here. The duplicated copy this replaces was the counter-example to the
    # "single source of truth" claim: it silently encoded a STRICTER rule than
    # the Python gate (which coerced a NULL epoch to 0 and let such an artifact
    # serve), so deploy staled a row the matcher would then have accepted.
    await tenant_db.execute(
        update(AggregateDefinition)
        .where(
            AggregateDefinition.model_id == model_id,
            AggregateDefinition.status == "fresh",
            AggregateDefinition.is_stale.is_(False),
            artifact_incompatible_sql(
                *serving_columns(AggregateDefinition),
                new_version_id,
                new_epoch,
            ),
        )
        .values(is_stale=True)
    )
    # Pockets: flip fresh -> stale on any row whose build binding differs. The
    # matcher only considers status="fresh" pockets, so "stale" makes them
    # non-servable and eligible for a rebuild.
    await tenant_db.execute(
        update(PocketDefinition)
        .where(
            PocketDefinition.model_id == model_id,
            PocketDefinition.status == "fresh",
            PocketDefinition.retired_at.is_(None),
            artifact_incompatible_sql(
                *serving_columns(PocketDefinition),
                new_version_id,
                new_epoch,
            ),
        )
        .values(
            status="stale",
            invalidation_reason=POCKET_DEFINITION_CHANGE_REASON,
            publication_rebuild=True,
            reuse_version_id=None, reuse_epoch=None, build_select_sql=None,
            row_manifest=None,
            active_refresh_run_id=None,
            built_for_version_id=None,
            built_for_epoch=None,
            population_eligibility="unknown",
            population_eligibility_reason=None,
            population_proof_fingerprint=None,
        )
    )
    # F-013-03: Named Query artifacts are the third materialised family and were
    # NOT staled on deploy/revert, so after a Deploy that moved the definition a
    # fresh NQ artifact kept advertising "fresh" while the serve-time built-for
    # gate silently refused it — acceleration missed until the next cron tick
    # (or forever, if no policy). Flip fresh -> stale in the SAME transaction on
    # any artifact whose build binding no longer matches the new pointer.
    # NamedQueryArtifact carries no model_id, so scope via its named_queries.
    await tenant_db.execute(
        update(NamedQueryArtifact)
        .where(
            NamedQueryArtifact.named_query_id.in_(
                select(NamedQuery.id).where(NamedQuery.model_id == model_id)
            ),
            NamedQueryArtifact.status == "fresh",
            NamedQueryArtifact.retired_at.is_(None),
            artifact_incompatible_sql(
                *serving_columns(NamedQueryArtifact),
                new_version_id,
                new_epoch,
            ),
        )
        .values(status="stale", publication_rebuild=True)
    )


async def _mark_model_change_affected_misses(
    tenant_db: AsyncSession, model_id: UUID, previous_version_id: UUID | None,
    selected_snapshot: dict, *, new_version_id: UUID, new_epoch: int,
) -> None:
    """Exclude known workload whose declared value changed on publication.

    Both inputs are served definitions, never a mutable draft or a bare epoch
    mismatch. ``shared.model_change_impact`` owns which changes affect which
    workload (constitution 4.13); requested fields are the miss logger's
    binder-produced query references.

    ``new_version_id`` and ``new_epoch`` identify the annotating publication.
    Each excluded row records them as its served definition (Bug-11558).
    Callers move and flush the deploy pointer first, so a miss logger holding
    the model row's share lock either commits before this read or sees the new
    pointer (Bug-11712).
    """
    if previous_version_id is None:
        return
    old = (await tenant_db.execute(select(ModelVersion.snapshot_json).where(
        ModelVersion.model_id == model_id, ModelVersion.id == previous_version_id,
    ))).scalar_one_or_none()
    if not isinstance(old, dict):
        return
    impact = model_change_impact(old, selected_snapshot)
    if impact.is_empty:
        return
    from sqlalchemy import Text, and_, cast, or_
    from sqlalchemy.dialects.postgresql import JSONB, array

    predicates = []
    for column, names in ((QueryMissLog.requested_dimensions, impact.dimensions),
                          (QueryMissLog.requested_measures, impact.measures)):
        if names:
            predicates.append(column.has_any(array(sorted(names))))
    # Witnesses are read in one set-based query before any row is locked.
    witnessed = await trace_witnessed_workloads(
        tenant_db, model_id, impact,
        select(QueryMissLog.query_fingerprint).where(QueryMissLog.model_id == model_id),
    )
    for persona_id, fingerprints in witnessed.items():
        persona_match = (QueryMissLog.persona_id.is_(None) if persona_id is None
                         else QueryMissLog.persona_id == persona_id)
        predicates.append(and_(persona_match, QueryMissLog.query_fingerprint.in_(sorted(fingerprints))))
    for name, groups in impact.conformed_groups.items():
        # The log keeps the fact group the query selected; one fingerprint has one
        # group. Demand whose group is unchanged stays, unproven demand does not.
        uses_name = cast(func.lower(cast(QueryMissLog.requested_dimensions, Text)), JSONB).has_any(array([name]))
        unchanged = select(QueryLog.id).where(
            QueryLog.model_id == model_id,
            QueryLog.query_fingerprint == QueryMissLog.query_fingerprint,
            QueryLog.persona_id.is_not_distinct_from(QueryMissLog.persona_id),
            QueryLog.fact_group_id.is_not(None),
            QueryLog.fact_group_id.not_in(sorted(groups)),
        ).exists() if groups is not None else None
        predicates.append(uses_name if unchanged is None else and_(uses_name, ~unchanged))
    if not predicates:
        return
    selection = select(QueryMissLog).where(QueryMissLog.model_id == model_id, or_(*predicates))
    await _annotate_model_change_misses(tenant_db, selection, new_version_id, new_epoch)


async def _annotate_model_change_misses(tenant_db, selection, new_version_id, new_epoch):
    rows = (await tenant_db.execute(selection.with_for_update())).scalars().all()
    for miss in rows:
        # Reuse the one histogram writer to preserve legacy/evicted totals
        # without adding a fabricated miss at publication time.
        miss.miss_reason_counts_json = merge_miss_reason(
            miss.miss_reason_counts_json, None, miss.last_seen_at, legacy_reason=miss.miss_reason,
            legacy_occurrence_count=miss.occurrence_count,
            legacy_first_seen_at=miss.first_seen_at,
        )
        miss.miss_reason = model_change_reason(miss.miss_reason)
        miss.served_version_id = new_version_id
        miss.served_deploy_epoch = new_epoch


async def _prune_old_versions(
    tenant_db: AsyncSession,
    model_id: UUID,
) -> None:
    """F-013-17: enforce the ``versions.retention_count`` policy.

    Keeps the newest N saved versions per model plus its last publication
    (even while the model is undeployed), so dependent definitions can always
    be reconciled against the version they were authored for. When the setting is 0 (the default)
    this is a no-op, so existing tenants accumulate versions exactly as
    before until an admin opts in. Commits its own deletion so a prune
    failure cannot roll back the just-saved version. Never raises — a
    retention sweep must not fail the Save.

    opus5 finding 3: this runs AFTER the Save committed (which released the
    Save's advisory lock, across a synchronous git commit), so it must
    re-establish its OWN consistency: acquire the per-model lock and re-read
    ``Model.deployed_version_id`` in its own transaction. Reading the pointer
    before the lock (as a caller-passed value) risks deleting the version a
    concurrent deploy just published, dangling ``models.deployed_version_id``
    (which has no FK).
    """
    try:
        from shared.config.resolver import get_setting

        keep = await get_setting(
            "versions.retention_count",
            tenant_session=tenant_db,
            model_id=model_id,
        )
        keep = int(keep or 0)
        if keep <= 0:
            return  # 0 = keep all (default) — no prune, so no lock needed

        # We ARE going to delete versions. Acquire the per-model lock so a
        # concurrent deploy/revert cannot move the deployed pointer between our
        # read and our delete, then re-read the pointer UNDER the lock (never a
        # caller-passed value read outside this critical section).
        await acquire_model_definition_lock(tenant_db, model_id)
        retained_publication_id = (
            await tenant_db.execute(
                select(func.coalesce(Model.deployed_version_id, Model.last_published_version_id))
                .where(Model.id == model_id)
            )
        ).scalar_one_or_none()

        # Newest `keep` version ids are retained; everything older is a
        # candidate for deletion, except the deployed version.
        rows = await tenant_db.execute(
            select(ModelVersion.id)
            .where(ModelVersion.model_id == model_id)
            .order_by(ModelVersion.version_number.desc())
        )
        all_ids = [r[0] for r in rows.all()]
        retained = set(all_ids[:keep])
        if retained_publication_id is not None:
            retained.add(retained_publication_id)
        to_delete = [vid for vid in all_ids[keep:] if vid not in retained]
        if not to_delete:
            await tenant_db.rollback()  # nothing to delete; release the lock
            return

        await tenant_db.execute(
            delete(ModelVersion).where(ModelVersion.id.in_(to_delete))
        )
        await tenant_db.commit()
        logger.info(
            "Pruned %d old version(s) for model %s (retention_count=%d)",
            len(to_delete), model_id, keep,
        )
    except Exception:
        logger.exception(
            "Version retention prune failed for model %s (non-fatal)", model_id
        )
        try:
            await tenant_db.rollback()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class VersionItem(BaseModel):
    id: UUID
    version_number: int
    summary: Optional[str]
    created_at: datetime
    created_by: str
    is_deployed: bool
    # Bug-6295 / Bug-8402: export bundles of schema_version 2+ carry each
    # version's own snapshot, and the importer restores it, so imported
    # history is normally revertible. This flag stays True only for a version
    # with no faithful snapshot (an old-format bundle, a placeholder, or one
    # that cannot be rebound); such a version cannot be reverted to and the
    # UI must not offer revert/restore for it.
    snapshot_unavailable: bool = False
    git_save_status: str = "unknown"
    git_save_error: Optional[str] = None
    git_save_attempts: int = 0
    git_deploy_status: str = "unknown"
    git_deploy_error: Optional[str] = None
    git_deploy_attempts: int = 0
    git_sync_attempt_limit: int


class VersionsListResponse(BaseModel):
    items: list[VersionItem]


class CreateVersionBody(BaseModel):
    summary: Optional[str] = None


class VersionDetailResponse(BaseModel):
    id: UUID
    version_number: int
    summary: Optional[str]
    created_at: datetime
    created_by: str
    is_deployed: bool
    snapshot: dict[str, Any]
    source_connection_types: dict[str, str] | None = None
    # Bug-6295: see VersionItem. When True the ``snapshot`` is a placeholder and
    # the real historical shape is unrecoverable.
    snapshot_unavailable: bool = False
    git_save_status: str = "unknown"
    git_save_error: Optional[str] = None
    git_save_attempts: int = 0
    git_deploy_status: str = "unknown"
    git_deploy_error: Optional[str] = None
    git_deploy_attempts: int = 0


def join_types_would_be_inferred(snapshot: Any) -> bool:
    """True when restoring or importing needs to infer a legacy join type.

    An inferred orientation needs modeller review before publication. Malformed
    declarations are handled by the snapshot validation for each operation.
    """
    if not isinstance(snapshot, dict):
        return False
    try:
        normalised = normalise_snapshot_join_orientations(snapshot, strict=True)
    except SnapshotSchemaError:
        return False
    return normalised.get("joins") != snapshot.get("joins")


class RevertBody(BaseModel):
    confirm: str  # must equal the version_id or the legacy phrase "revert to v{N}"


class DeployPrecondition(BaseModel):
    demo_source_locked: StrictBool
    deployed_version_id: UUID | None


class DeployBody(BaseModel):
    version_id: Optional[UUID] = None  # omit -> deploy latest saved version
    expected_deployment: DeployPrecondition | None = None


class GitRetryBody(BaseModel):
    operation: Literal["save", "deploy"]


# G-013-01 (Bug-9171): pending-change surface. ``unsaved`` is the live/draft vs
# the latest SAVED version; ``saved_undeployed`` is the latest saved version vs
# the currently DEPLOYED version. Both ``diff`` payloads carry the same shape the
# version-diff endpoint returns (``diff_snapshots`` output).
class PendingUnsaved(BaseModel):
    base_version: Optional[int]  # latest saved version_number (None = never saved)
    base_version_unavailable: bool  # last saved version is an imported placeholder
    diff: dict[str, Any] | None  # None when the draft cannot be serialized
    draft_error: str | None = None


class PendingSavedUndeployed(BaseModel):
    deployed_version: Optional[int]  # currently-serving version_number (None = none)
    saved_version: Optional[int]  # latest saved version_number (None = never saved)
    diff: dict[str, Any]


class PendingChangesResponse(BaseModel):
    unsaved: PendingUnsaved
    saved_undeployed: PendingSavedUndeployed


class DiscardDraftBody(BaseModel):
    # "saved": the latest saved version (an undeployed model only).
    # "deployed": the deployed version; the deploy pointer does not move.
    to: Literal["saved", "deployed"] = "saved"
    # The version number the caller confirmed. When it is no longer the target
    # (a save or deploy ran since), the discard is refused, nothing restored.
    expected_version: Optional[int] = None


class DiscardDraftResponse(BaseModel):
    status: str
    restored_to_version: int
    # Bug-11710: set when the draft received join types inferred from legacy
    # tokens; they reach consumers only when the modeller saves and deploys.
    join_types_note: Optional[str] = None
    restore_warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Authorization (binding-only — F-021-04 hard cutover, decision #9)
# ---------------------------------------------------------------------------
# There is NO zero-binding bootstrap-admin grant: a project with no binding for
# the caller denies. Human tenant/system admins still bypass.



def _to_item(
    v: ModelVersion, deployed_id: Optional[UUID], *, include_summary: bool = True,
) -> VersionItem:
    return VersionItem(
        id=v.id,
        version_number=v.version_number,
        summary=v.summary if include_summary else None,
        created_at=v.created_at,
        created_by=v.created_by,
        is_deployed=(deployed_id == v.id),
        snapshot_unavailable=bool(getattr(v, "snapshot_unavailable", False)),
        git_save_status=getattr(v, "git_save_status", None) or "unknown",
        git_save_error=getattr(v, "git_save_error", None),
        git_save_attempts=getattr(v, "git_save_attempts", None) or 0,
        git_deploy_status=getattr(v, "git_deploy_status", None) or "unknown",
        git_deploy_error=getattr(v, "git_deploy_error", None),
        git_deploy_attempts=getattr(v, "git_deploy_attempts", None) or 0,
        git_sync_attempt_limit=get_settings().GIT_SYNC_RETRY_LIMIT,
    )


def _git_failure_code(exc: Exception) -> str:
    """Finite, credential-free failure codes for persisted/API outcomes."""
    from shared.git.model_repo import GitConflictError, GitError, GitVersionMismatchError
    from shared.model_snapshot.yaml_serialiser import YamlExportUnsupportedError

    if isinstance(exc, YamlExportUnsupportedError):
        return exc.code

    if isinstance(exc, GitVersionMismatchError):
        return "remote_version_mismatch"
    if isinstance(exc, GitConflictError):
        return "concurrent_push"
    if isinstance(exc, GitError):
        diagnostic = exc.stderr.lower()
        if any(marker in diagnostic for marker in (
            "authentication", "authorization", "access denied", "permission denied",
            "invalid credentials", "http 401", "http 403", " 401", " 403",
        )):
            return "credentials_rejected"
        return "remote_unavailable"
    return "sync_failed"


def _git_layout(snapshot: dict) -> dict:
    return snapshot.get("canvas_layout") or snapshot.get("model", {}).get("canvas_layout") or {}


def _git_snapshot_files(snapshot: dict) -> tuple[str, dict]:
    from shared.model_snapshot.yaml_serialiser import snapshot_to_yaml

    return snapshot_to_yaml(snapshot, for_git_history=True), _git_layout(snapshot)


def _legacy_git_files(snapshot: dict) -> tuple[Iterator[str], dict]:
    from shared.model_snapshot.yaml_serialiser import legacy_git_artifacts

    return legacy_git_artifacts(snapshot), _git_layout(snapshot)


async def _record_git_outcome(
    tenant_db: AsyncSession, version_id: UUID, operation: str,
    outcome: str, error: str | None = None, attempts: int | None = None,
    *, model_id: UUID, expected_attempts: int | None = None,
) -> bool:
    fields = {f"git_{operation}_status": outcome, f"git_{operation}_error": error}
    if attempts is not None:
        fields[f"git_{operation}_attempts"] = attempts
    try:
        # Bug-11381: Git I/O runs after the metadata commit, which released its lock.
        # Bookkeeping is another short definition write on the same owner.
        await acquire_model_definition_lock(tenant_db, model_id)
        write = update(ModelVersion).where(
            ModelVersion.id == version_id, ModelVersion.model_id == model_id,
        )
        if expected_attempts is not None:
            # An earlier network operation must not overwrite a newer claim.
            write = write.where(getattr(ModelVersion, f"git_{operation}_attempts") == expected_attempts)
        result = await tenant_db.execute(write.values(**fields))
        await tenant_db.commit()
        return result.rowcount != 0
    except Exception:
        try:
            await tenant_db.rollback()
        except Exception:
            pass
        logger.warning("Git %s outcome could not be recorded for version %s", operation, version_id)
        return False


# ---------------------------------------------------------------------------
# Versions
# ---------------------------------------------------------------------------

@router.get(
    "/versions",
    response_model=VersionsListResponse,
)
async def list_versions(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    role: str = require_role("viewer"),
) -> VersionsListResponse:
    items: list[VersionItem] = []
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        model = await _ensure_model_access(project_id, model_id, current_user, tenant_db)
        # The list shows each version's label and state, never its content.
        # A snapshot is megabytes of JSON, and decoding one runs on the
        # service's event loop: fetching every version's snapshot here made
        # every other request wait for the list (Bug-11090). ``raiseload``
        # makes a later read of the snapshot from these rows an error instead
        # of a hidden fetch.
        rows = await tenant_db.execute(
            select(ModelVersion)
            .options(defer(ModelVersion.snapshot_json, raiseload=True))
            .where(ModelVersion.model_id == model_id)
            .order_by(ModelVersion.version_number.desc())
        )
        # Save summaries are free text and can name fields outside the
        # caller's persona surface.
        include_summary = role_can_author(role)
        items = [
            _to_item(v, model.deployed_version_id, include_summary=include_summary)
            for v in rows.scalars().all()
        ]
    return VersionsListResponse(items=items)


@router.post(
    "/versions/{version_id}/git-sync/retry",
    response_model=VersionItem,
    dependencies=[require_role("modeler")],
)
async def retry_version_git_sync(
    project_id: UUID,
    model_id: UUID,
    version_id: UUID,
    body: GitRetryBody,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> VersionItem:
    """Retry one failed/unknown Git step without changing model metadata.

    Bug-10482: the checks and the attempt claim run under the model lock; the
    claim commits (releasing the lock and the transaction) before the network
    push, as save/revert/deploy do. Bug-10476: a version older than the
    model's newest is tagged on a commit off the branch, so retrying it never
    rewrites the branch's current model files back to the old version.
    """
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        model = await _ensure_model_access(project_id, model_id, current_user, tenant_db)
        await acquire_model_definition_lock(tenant_db, model_id)
        await tenant_db.refresh(model, ["deployed_version_id"])
        version = (await tenant_db.execute(
            scoped_select(ModelVersion, model_id=model_id, project_id=project_id)
            .where(ModelVersion.id == version_id)
        )).scalar_one_or_none()
        if version is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Version not found")
        await tenant_db.refresh(version)
        if version.snapshot_unavailable:
            raise HTTPException(status.HTTP_409_CONFLICT, "This version has no saved snapshot to sync")
        if body.operation == "deploy" and model.deployed_version_id != version_id:
            raise HTTPException(status.HTTP_409_CONFLICT, "Only the currently serving version can retry its Git deploy tag")
        if getattr(version, f"git_{body.operation}_status") == "success":
            raise HTTPException(status.HTTP_409_CONFLICT, "Git sync already succeeded")
        attempts = getattr(version, f"git_{body.operation}_attempts", 0) or 0
        if attempts >= get_settings().GIT_SYNC_RETRY_LIMIT:
            raise HTTPException(status.HTTP_409_CONFLICT, "Git sync retry limit reached")
        if body.operation == "deploy" and version.git_save_status != "success":
            raise HTTPException(status.HTTP_409_CONFLICT, "Retry the version's Git save before its deploy tag")

        newer_exists = (await tenant_db.execute(
            select(select(ModelVersion.id).where(
                ModelVersion.model_id == model_id,
                ModelVersion.version_number > version.version_number,
            ).exists())
        )).scalar_one()
        snapshot = version.snapshot_json
        model_slug = model.slug
        summary, author, version_number = version.summary, version.created_by, version.version_number
        # Claim the attempt (the step is in flight, so its outcome is unknown)
        # and commit, releasing the model lock before any network I/O.
        if not await _record_git_outcome(
            tenant_db, version_id, body.operation, "unknown", None, attempts + 1,
            model_id=model_id,
        ):
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Git sync retry could not be started")

        try:
            target = await git_target(tenant_db, project_id)
            if target is None:
                raise GitNotConfigured()
            if body.operation == "save":
                from shared.git.model_repo import ensure_model_version

                model_yaml, layout = _git_snapshot_files(snapshot)
                await asyncio.to_thread(
                    ensure_model_version,
                    remote=target[0], project_slug=target[1], model_slug=model_slug,
                    model_yaml=model_yaml,
                    layout_json=layout, summary=summary,
                    author_email=author, version_number=version_number,
                    update_branch=not newer_exists,
                    version_id=version_id,
                )
            else:
                from shared.git.model_repo import tag_deploy

                await asyncio.to_thread(
                    tag_deploy, remote=target[0], project_slug=target[1],
                    model_slug=model_slug, version_number=version_number, version_id=version_id,
                    legacy_files=lambda: _legacy_git_files(snapshot),
                )
        except GitNotConfigured:
            outcome, error = "not_configured", None
        except Exception as exc:
            outcome, error = "failure", _git_failure_code(exc)
            logger.warning("Git %s retry failed for version %s: %s", body.operation, version_id, error)
        else:
            outcome, error = "success", None
        item = _to_item(version, model.deployed_version_id)
        setattr(item, f"git_{body.operation}_attempts", attempts + 1)
        recorded = await _record_git_outcome(
            tenant_db, version_id, body.operation, outcome, error,
            model_id=model_id, expected_attempts=attempts + 1,
        )
        if recorded:
            setattr(item, f"git_{body.operation}_status", outcome)
            setattr(item, f"git_{body.operation}_error", error)
        return item
    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "tenant database session unavailable")


@router.post(
    "/versions",
    response_model=VersionItem,
    dependencies=[require_role("modeler")],
)
async def create_version(
    project_id: UUID,
    model_id: UUID,
    body: CreateVersionBody = Body(default_factory=CreateVersionBody),
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> VersionItem:
    """Save: take a snapshot of the live state into a new version row.

    F-013-10: ``version_number`` is computed as ``max+1`` then inserted, a
    check-then-act gap. The ``UNIQUE(model_id, version_number)`` constraint
    means two concurrent Saves race; the loser used to surface as an
    unhandled 500. We now catch the unique violation and retry once with a
    freshly-recomputed number (the doc claimed this retry existed; now it
    does).

    F-013-08: a Save emits a ``model.save`` (info) audit event so version
    history is traceable in the audit trail, matching the deploy/undeploy
    events.
    """
    out: Optional[VersionItem] = None
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        model = await _ensure_model_access(project_id, model_id, current_user, tenant_db)
        actor = current_user.email or current_user.user_id
        # Bug-6202: capture the scalar model attributes we need after the retry
        # loop NOW, while the session state is fresh. A retry rolls the session
        # back on a unique-version collision, which expires every ORM object;
        # touching ``model.display_name`` / ``model.deployed_version_id`` after
        # that triggers a lazy refresh that raises in an async session
        # (MissingGreenlet), turning the handled 409 back into a 500.
        model_display_name = model.display_name
        model_slug = model.slug
        deployed_version_id = model.deployed_version_id
        # Bug-7150/Bug-7982: acquire the per-model advisory lock before
        # snapshotting. This serialises Save against Save/deploy/revert AND every
        # model-definition/governance writer (named-set create/update/certify/
        # deprecate/revert/refresh), which all take the SAME key via
        # ``acquire_model_definition_lock`` — so two Saves cannot race the version
        # number and no writer can mutate live state mid-Save.
        # pg_advisory_xact_lock is released automatically on commit/rollback.
        await acquire_model_definition_lock(tenant_db, model_id)
        # Re-read the deploy pointer UNDER the lock so the value is committed-fresh
        # (a deploy could have committed between the access check and the lock).
        # NOTE: this value feeds ONLY the ``_to_item`` response ``is_deployed``
        # flag below — the retention prune re-reads the pointer under its OWN lock
        # (opus5 R4 finding 3), so do NOT assume the prune self-protects from this
        # local; keep this refresh for a correct Save response.
        await tenant_db.refresh(model, ["deployed_version_id"])
        deployed_version_id = model.deployed_version_id
        # Bug-7980 (F-013-06): definition/governance writers now DO take the
        # per-model advisory lock, but ``project_rehydrator`` (project import) is a
        # deliberate non-holder, so the lock alone cannot guarantee a
        # point-in-time-consistent multi-SELECT snapshot. Take the snapshot in a
        # dedicated REPEATABLE READ transaction so every read observes one
        # consistent committed state and no concurrent writer (locked or not) is
        # partially observed. Snapshot once; it does not change between retries.
        snap = await _draft_snapshot(current_user.tenant_id, model_id)
        last_error: Optional[IntegrityError] = None
        _MAX_ATTEMPTS = 2
        for _attempt in range(_MAX_ATTEMPTS):
            last_q = await tenant_db.execute(
                select(ModelVersion.version_number)
                .where(ModelVersion.model_id == model_id)
                .order_by(ModelVersion.version_number.desc())
                .limit(1)
            )
            next_n = (last_q.scalar_one_or_none() or 0) + 1
            version = ModelVersion(
                model_id=model_id,
                version_number=next_n,
                snapshot_json=snap,
                summary=body.summary,
                created_by=actor,
                git_save_status="unknown",
                git_save_attempts=1,
            )
            tenant_db.add(version)
            try:
                await tenant_db.flush()
            except IntegrityError as exc:
                # Concurrent Save took this version number first. Roll back
                # the failed INSERT and recompute max+1 on the next pass.
                last_error = exc
                await tenant_db.rollback()
                # opus5 finding 6: the rollback released the transaction-scoped
                # advisory lock. Re-acquire it before the NEXT attempt so the
                # recompute+insert stays serialised against concurrent Saves.
                # Skip on the final attempt (the loop is about to exit to the 409).
                if _attempt + 1 < _MAX_ATTEMPTS:
                    await acquire_model_definition_lock(tenant_db, model_id)
                continue
            await audit(
                tenant_db, action="model.save", severity="info",
                actor_email=current_user.email,
                target_type="model", target_id=model_id,
                target_name=model_display_name,
                detail={"version_number": next_n},
            )
            await tenant_db.commit()
            await tenant_db.refresh(version)
            out = _to_item(version, deployed_version_id)

            # Git version tracking: commit the model snapshot to the tenant's
            # git repo. Best-effort -- git failure never fails the save.
            try:
                from shared.git.model_repo import commit_model as git_commit_model
                target = await git_target(tenant_db, project_id)
                if target is None:
                    raise GitNotConfigured()
                model_yaml, layout = _git_snapshot_files(snap)
                await asyncio.to_thread(
                    git_commit_model,
                    remote=target[0],
                    project_slug=target[1],
                    model_slug=model_slug,
                    model_yaml=model_yaml,
                    layout_json=layout,
                    summary=body.summary,
                    author_email=actor,
                    version_number=next_n,
                    version_id=out.id,
                )
            except GitNotConfigured:
                git_outcome, git_error = "not_configured", None
            except Exception as exc:
                git_outcome, git_error = "failure", _git_failure_code(exc)
                logger.warning(
                    "Git commit failed for model %s v%d: %s (non-fatal)",
                    model_id, next_n, git_error,
                )
            else:
                git_outcome, git_error = "success", None
            if await _record_git_outcome(
                tenant_db, out.id, "save", git_outcome, git_error,
                model_id=model_id, expected_attempts=1,
            ):
                out.git_save_status = git_outcome
                out.git_save_error = git_error

            # F-013-17: bound unbounded version growth. Default keep-all (0)
            # leaves behaviour unchanged; a configured count prunes the oldest
            # versions beyond the newest N, never touching the deployed one.
            # The prune re-reads the deployed pointer under its OWN lock (opus5
            # finding 3), so it is not passed the pre-commit value here.
            await _prune_old_versions(tenant_db, model_id)
            break
        else:
            # Both attempts collided — surface a clear 409 rather than a 500.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Concurrent Save collided on a version number; retry.",
            ) from last_error
    assert out is not None
    return out


@router.get(
    "/versions/{version_id}",
    response_model=VersionDetailResponse,
    dependencies=[require_role("modeler")],
)
async def get_version(
    project_id: UUID,
    model_id: UUID,
    version_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    include_source_connection_types: bool = False,
) -> VersionDetailResponse:
    out: Optional[VersionDetailResponse] = None
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        model = await _ensure_model_access(project_id, model_id, current_user, tenant_db)
        v = await load_scoped_record(tenant_db, ModelVersion, version_id, model_id=model_id)
        if v is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Version not found",
            )
        out = VersionDetailResponse(
            id=v.id,
            version_number=v.version_number,
            summary=v.summary,
            created_at=v.created_at,
            created_by=v.created_by,
            is_deployed=(model.deployed_version_id == v.id),
            snapshot=without_sampled_source_values(v.snapshot_json),
            source_connection_types=(
                await snapshot_connection_types(tenant_db, project_id, v.snapshot_json or {})
                if include_source_connection_types else None
            ),
            snapshot_unavailable=bool(getattr(v, "snapshot_unavailable", False)),
            git_save_status=getattr(v, "git_save_status", None) or "unknown",
            git_save_error=getattr(v, "git_save_error", None),
            git_save_attempts=getattr(v, "git_save_attempts", None) or 0,
            git_deploy_status=getattr(v, "git_deploy_status", None) or "unknown",
            git_deploy_error=getattr(v, "git_deploy_error", None),
            git_deploy_attempts=getattr(v, "git_deploy_attempts", None) or 0,
        )
    assert out is not None
    return out


@router.get(
    "/versions/{version_a_id}/diff/{version_b_id}",
    dependencies=[require_role("modeler")],
)
async def diff_versions(
    project_id: UUID,
    model_id: UUID,
    version_a_id: UUID,
    version_b_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> dict:
    """Return a structured diff between version A (old) and version B (new)."""
    out: Optional[dict] = None
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        await _ensure_model_access(project_id, model_id, current_user, tenant_db)
        va = await load_scoped_record(tenant_db, ModelVersion, version_a_id, model_id=model_id)
        vb = await load_scoped_record(tenant_db, ModelVersion, version_b_id, model_id=model_id)
        if va is None:
            raise HTTPException(status_code=404, detail="Version A not found")
        if vb is None:
            raise HTTPException(status_code=404, detail="Version B not found")
        out = {
            "version_a": va.version_number,
            "version_b": vb.version_number,
            "diff": _compare_version_snapshots(va.snapshot_json or {}, vb.snapshot_json or {}),
        }
    assert out is not None
    return out


def _compare_version_snapshots(old: dict, new: dict) -> dict:
    try:
        return diff_snapshots(old, new)
    except SnapshotSchemaError as exc:
        raise HTTPException(status_code=409, detail=f"Cannot compare model snapshots: {exc}") from exc


@router.get(
    "/pending-changes",
    response_model=PendingChangesResponse,
    dependencies=[require_role("modeler")],
)
async def pending_changes(
    project_id: UUID,
    model_id: UUID,
    http_response: Response,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PendingChangesResponse:
    """The two pending change sets the Model Builder surfaces
    so a modeller can SEE and review what changed before saving / deploying.

      unsaved          = latest SAVED version  ->  live/draft (consistent_snapshot)
      saved_undeployed = deployed version      ->  latest SAVED version

    Both sets reuse the shared snapshot differ (``diff_snapshots``) and the same
    ``consistent_snapshot`` serialiser Save uses — there is no second differ. The
    draft-vs-saved comparison is the ONLY one the existing version-diff endpoint
    cannot serve (the live draft is not a saved version), which is why this read
    endpoint exists; saved-vs-deployed is computed here too so the surface is one
    round-trip with a single partitioned contract.
    """
    out: Optional[PendingChangesResponse] = None
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        model = await _ensure_model_access(project_id, model_id, current_user, tenant_db)
        # Read before the draft snapshot below, so the answer reflects at least
        # this revision; the Model Builder ignores an answer older than a write
        # it has already made.
        http_response.headers[MODEL_REVISION_HEADER] = str(model.dependency_revision or 0)
        # Latest SAVED version (max version_number) and its snapshot.
        latest = (
            await tenant_db.execute(
                select(ModelVersion)
                .where(ModelVersion.model_id == model_id)
                .order_by(ModelVersion.version_number.desc())
                .limit(1)
            )
        ).scalars().first()
        # Deployed version snapshot (None when the model is undeployed).
        deployed: Optional[ModelVersion] = None
        if model.deployed_version_id is not None:
            deployed = await load_scoped_record(tenant_db, ModelVersion, model.deployed_version_id, model_id=model_id)

        # A draft definition that Save would refuse only blocks its own diff.
        # The saved and deployed snapshots can still be compared.
        draft_error = None
        try:
            live_snapshot = await _consistent_snapshot(current_user.tenant_id, model_id)
        except SnapshotReferenceError as exc:
            live_snapshot = None
            draft_error = str(exc)

        def _prep(snap: Any) -> dict:
            return snap if isinstance(snap, dict) else {}

        latest_unavailable = bool(
            latest is not None and getattr(latest, "snapshot_unavailable", False)
        )
        latest_s = _prep(latest.snapshot_json) if latest is not None else {}
        deployed_s = _prep(deployed.snapshot_json) if deployed is not None else {}

        # unsaved: what the draft changed since the last Save. When the model has
        # never been saved (latest is None) the whole draft is unsaved -> diff vs
        # an empty snapshot shows every element as added. When the last saved
        # version is an imported placeholder its shape is unrecoverable; flag it
        # and skip the misleading whole-model diff.
        unsaved_diff: dict[str, Any] | None
        if live_snapshot is None:
            unsaved_diff = None
        elif latest_unavailable:
            unsaved_diff = {}
        else:
            # Bug-11511: Discard/Revert rehydrate live from a join-orientation
            # normalised copy of the saved snapshot, so compare the draft with
            # that same normalised copy; the stored version stays unchanged.
            unsaved_diff = _compare_version_snapshots(
                normalise_snapshot_join_orientations(latest_s), live_snapshot
            )

        # saved_undeployed: what a Deploy of the latest saved version would change
        # relative to what is serving now. Only meaningful once a version exists;
        # when nothing is deployed the entire saved model is pending its first
        # deploy (diff vs an empty snapshot).
        if latest is None:
            saved_undeployed_diff: dict[str, Any] = {}
        else:
            saved_undeployed_diff = _compare_version_snapshots(deployed_s, latest_s)

        out = PendingChangesResponse(
            unsaved=PendingUnsaved(
                base_version=(latest.version_number if latest is not None else None),
                base_version_unavailable=latest_unavailable,
                diff=unsaved_diff,
                draft_error=draft_error,
            ),
            saved_undeployed=PendingSavedUndeployed(
                deployed_version=(
                    deployed.version_number if deployed is not None else None
                ),
                saved_version=(latest.version_number if latest is not None else None),
                diff=saved_undeployed_diff,
            ),
        )
    assert out is not None
    return out


def _source_binding(connection_id: Any, default_schema: Any, config: Any) -> tuple:
    """The parts of a source row that the demo source lock fixes."""
    return (
        str(connection_id or ""),
        default_schema,
        strip_profile(config) if isinstance(config, dict) else config,
    )


async def _enforce_restore_source_lock(
    model_id: UUID, snapshot: dict[str, Any], tenant_db: AsyncSession, tenant_id: str,
) -> None:
    if await _restore_changes_source_bindings(model_id, snapshot, tenant_db):
        await enforce_demo_source_locked(tenant_id)


async def _restore_changes_source_bindings(
    model_id: UUID, snapshot: dict[str, Any], tenant_db: AsyncSession,
) -> bool:
    """Detect any addition, removal or repointing of a locked demo source.

    The rehydrator upserts every snapshot source and deletes the live ones the
    snapshot lacks, so the same comparison covers create, update and delete.
    """
    live = {
        str(row.id): _source_binding(row.project_connection_id, row.default_schema, row.config)
        for row in (await tenant_db.execute(
            select(
                DataSource.id, DataSource.project_connection_id,
                DataSource.default_schema, DataSource.config,
            ).where(DataSource.model_id == model_id)
        )).all()
    }
    rows = snapshot.get("data_sources")
    restored = {
        str(row.get("id")): _source_binding(
            row.get("project_connection_id"), row.get("default_schema"), row.get("config", {}),
        )
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
    }
    return restored != live


async def _restore_changes_target_bindings(
    model_id: UUID, snapshot: dict[str, Any], tenant_db: AsyncSession,
) -> bool:
    """Whether restoring ``snapshot`` adds, removes or repoints a materialisation target."""
    def binding(connection_id: Any, target_type: Any, config: Any) -> tuple:
        if isinstance(config, dict):
            config = {k: v for k, v in config.items() if k != "project_id"}
        return _source_binding(connection_id, target_type, config)

    live = {
        str(row.id): binding(row.project_connection_id, row.target_type, row.config)
        for row in (await tenant_db.execute(
            select(
                DataTarget.id, DataTarget.project_connection_id,
                DataTarget.target_type, DataTarget.config,
            ).where(DataTarget.model_id == model_id)
        )).all()
    }
    rows = snapshot.get("data_targets")
    restored = {
        str(row.get("id")): binding(
            row.get("project_connection_id"), row.get("target_type"), row.get("config", {}),
        )
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
    }
    return restored != live


async def _restore_version_definition(
    model: Model,
    snapshot: dict[str, Any],
    tenant_db: AsyncSession,
    *,
    tenant_id: str,
    publish: bool,
    actor: str,
    preserve_named_query_runtime: bool = False,
    deployed_draft: bool = False,
    target_version_id: UUID | None = None,
    restore_warnings: list[ImportWarningResponse] | None = None,
    publication_checks: ModelPublicationChecks | None = None,
) -> dict[str, Any]:
    """Restore under the model lock; only a publishing restore may touch live dependencies.

    ``deployed_draft`` restores the draft from the deployed version itself
    without publishing: the materialised tables were built for that version
    and keep serving, and a restore that would change a source or target
    connection is refused before any write.
    """
    # Bug-12088 / Bug-11778..11780: the rehydrator also rewrites connections,
    # access links and artifact state. An unchanged deploy pointer alone does
    # not make its writes draft-only. Both version restore routes use this
    # boundary, with deployment state refreshed under their definition lock.
    if model.deployed_version_id is not None and not publish and not deployed_draft:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Cannot restore a draft while this model is deployed: restoring "
                "can change live connections, access settings and materialised "
                "tables. Undeploy the model first, then restore, review the draft "
                "and join types, save and deploy. No model or access settings "
                "were changed."
            ),
        )
    restored_snapshot = without_sampled_source_values(
        deepcopy(normalise_snapshot_join_orientations(snapshot, strict=True))
    )
    if isinstance(restored_snapshot.get("model"), dict):
        restored_snapshot["model"]["slug"] = model.slug
    if deployed_draft:
        if (
            await _restore_changes_source_bindings(model.id, restored_snapshot, tenant_db)
            or await _restore_changes_target_bindings(model.id, restored_snapshot, tenant_db)
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "The draft's source or target connections differ from the "
                    "deployed version, and the deployed model's materialised "
                    "tables depend on them, so the draft cannot be reset here. "
                    "Change the connections back, or ask an administrator to "
                    "revert to the deployed version. Nothing was changed."
                ),
            )
    # Publishing restores already checked the exact source bindings in this
    # transaction before resolving publication dependencies.
    elif publication_checks is None:
        await _enforce_restore_source_lock(model.id, restored_snapshot, tenant_db, tenant_id)
    named_set_rows = restored_snapshot.get("named_sets")
    named_set_ids = {
        str(row["id"]) for row in (named_set_rows if isinstance(named_set_rows, list) else [])
        if isinstance(row, dict) and row.get("id")
    }
    named_sets_query = select(NamedSet).where(NamedSet.model_id == model.id)
    live_sets = list(await tenant_db.scalars(named_sets_query))
    surviving_sets = [row for row in live_sets if str(row.id) in named_set_ids]
    dropped_sets = [row for row in live_sets if str(row.id) not in named_set_ids]
    previous_certification = {}
    try:
        if dropped_sets:
            await record_deleted_named_set_certifications(tenant_db, model, dropped_sets)
        if named_set_ids:
            surviving_ids = {str(row.id) for row in surviving_sets}
            deleted_ids: list[UUID] = []
            for raw_id in named_set_ids - surviving_ids:
                try:
                    deleted_ids.append(UUID(raw_id))
                except ValueError:
                    continue
            previous_certification = await capture_named_set_certification_for_restore(
                tenant_db, model, surviving_sets, deleted_ids=deleted_ids,
            )
    except NamedSetSnapshotInvalidError as exc:
        raise HTTPException(status_code=409, detail=f"{exc.error_code}: {exc}") from exc
    await rehydrate_into_live(
        model.id, restored_snapshot, tenant_db,
        mode=RehydrationMode.RESTORE,
        restore_governance=False,
        restore_shared_calculations=False,
        preserve_aggregates=True,
        preserve_pockets=True,
        preserve_named_query_runtime=preserve_named_query_runtime or publish,
        publishing_restore=publish,
        keep_serving_artifacts=deployed_draft,
        restore_warnings=restore_warnings,
        actor=actor,
    )
    if named_set_ids:
        restored_sets = [
            row for row in await tenant_db.scalars(named_sets_query.execution_options(populate_existing=True))
            if str(row.id) in named_set_ids
        ]
        # Preserve the historical rows for definition and membership. The new
        # version carries the certification and eligibility after this restore.
        baseline = reconcile_restored_named_set_certification(
            restored_sets, previous_certification, restored_snapshot,
        )
        restored_snapshot[REVERT_CERTIFICATION_KEY] = baseline
        await restore_named_set_certification_history(
            tenant_db, restored_sets, previous_certification,
            target_version_id=target_version_id, actor=actor,
        )
        await clear_deleted_named_set_certifications(
            tenant_db, model.id, [row.id for row in restored_sets],
        )
    return normalize_retired_kpi_trend(restored_snapshot)


@router.post(
    "/discard-draft",
    response_model=DiscardDraftResponse,
    dependencies=[require_role("modeler")],
)
async def discard_draft(
    project_id: UUID,
    model_id: UUID,
    body: DiscardDraftBody = Body(default_factory=DiscardDraftBody),
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> DiscardDraftResponse:
    """Reset the live/DRAFT model, throwing away unsaved edits.

    ``to="saved"`` restores the latest SAVED version. This requires an
    undeployed model: rehydration also rewrites live serving dependencies that
    are not pinned in a snapshot.

    ``to="deployed"`` restores the DEPLOYED version. The materialised tables
    were built for that version, so they keep serving; a draft whose source or
    target connections differ from it is refused before any write.

    Neither appends a version, moves the deploy pointer or bumps
    ``deploy_epoch``; every saved version is kept and the reset is audited.
    Both reuse ``rehydrate_into_live`` (the same primitive revert uses) with
    the definition-only flags (Bug-6205): governance is preserved and
    materialised aggregates / pockets are left in place. Requires ``modeler``
    — the role that makes draft edits in the first place.
    """
    out: Optional[DiscardDraftResponse] = None
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        model = await _ensure_model_access(project_id, model_id, current_user, tenant_db)
        # F-013-12 pattern: cache display_name before the lock / any rollback can
        # expire the ORM instance and make the audit access lazy-load
        # (MissingGreenlet), as Save/revert already do.
        model_display_name = model.display_name
        # Serialise against Save / deploy / revert and every definition writer
        # under the same per-model advisory lock: a discard is a full live-state
        # rewrite and must not interleave with a concurrent Save or edit.
        await acquire_model_definition_lock(tenant_db, model_id)
        await tenant_db.refresh(model, ["deployed_version_id", "slug"])
        if body.to == "deployed":
            if model.deployed_version_id is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This model has no deployed version to discard to.",
                )
            target = (await tenant_db.execute(
                scoped_select(ModelVersion, model_id=model_id, project_id=project_id)
                .where(ModelVersion.id == model.deployed_version_id)
            )).scalar_one_or_none()
            missing = (
                "The deployed version is no longer available, so the draft "
                "cannot be reset to it."
            )
            unavailable = (
                "The deployed version was imported without its model shape, "
                "so the draft cannot be reset to it."
            )
        else:
            target = (
                await tenant_db.execute(
                    select(ModelVersion)
                    .where(ModelVersion.model_id == model_id)
                    .order_by(ModelVersion.version_number.desc())
                    .limit(1)
                )
            ).scalars().first()
            missing = (
                "This model has no saved version to discard to. Save the "
                "model first, or delete it to abandon it."
            )
            unavailable = (
                "The latest saved version was imported without its model "
                "shape, so the draft cannot be reset to it."
            )
        if target is None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=missing)
        if getattr(target, "snapshot_unavailable", False):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=unavailable)
        if body.expected_version is not None and target.version_number != body.expected_version:
            which = "deployed" if body.to == "deployed" else "latest saved"
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"The {which} version is now v{target.version_number}, not "
                    f"v{body.expected_version}. Nothing was discarded. Review the "
                    "pending changes and confirm again."
                ),
            )
        restore_warnings: list[ImportWarningResponse] = []
        try:
            await _restore_version_definition(
                model, target.snapshot_json, tenant_db,
                tenant_id=current_user.tenant_id,
                publish=False,
                preserve_named_query_runtime=True,
                deployed_draft=body.to == "deployed",
                target_version_id=target.id,
                restore_warnings=restore_warnings,
                actor=current_user.email or current_user.user_id,
            )
        except (OneFactViolationError, SnapshotDestinationReferenceError) as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            )
        except (SnapshotSchemaError, SnapshotVersionError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            )
        await audit_required(
            tenant_db, action="model.discard_draft", severity="info",
            actor_email=current_user.email,
            target_type="model", target_id=model_id,
            target_name=model_display_name,
            detail={
                "restored_to_version": target.version_number, "discarded_to": body.to,
                **delete_cleanup_detail(tenant_db, []),
            },
        )
        await tenant_db.commit()
        out = DiscardDraftResponse(
            status="ok", restored_to_version=target.version_number,
            restore_warnings=[warning.detail for warning in restore_warnings],
            join_types_note=(
                f"Version v{target.version_number} was saved with old join "
                "types that do not say which rows each join keeps. The draft "
                "now has a join type inferred for each; the deployed model was "
                "not changed. Check the join types before you save and deploy."
            ) if join_types_would_be_inferred(target.snapshot_json) else None,
        )
    assert out is not None
    return out


@router.post(
    "/versions/{version_id}/revert",
    dependencies=[require_role("admin")],
)
async def revert_to_version(
    project_id: UUID,
    model_id: UUID,
    version_id: UUID,
    body: RevertBody = Body(...),
    current_user: CurrentUser = Depends(forbid_embed_user),
    system_db: AsyncSession = Depends(get_system_db),
) -> dict:
    """Revert: rehydrate the chosen version into live state and record the
    result as a NEW version at the top of the history.

    Bug-7906 (DATA LOSS): revert used to execute
    ``DELETE FROM model_versions WHERE version_number > N``, permanently
    destroying every version created after the reverted-to point. Version
    history is an audit and recovery record; a revert must never erase it.

    Contract (restore-as-new-version):
    - No existing version row is ever deleted by a revert.
    - Reverting to version ``N`` appends a NEW version ``max(version_number)+1``
      whose ``snapshot_json`` copies ``N``'s definition and captures the
      effective named-set certification. Its summary is ``"Revert to v{N}"``.
    - Because the newest version now represents live state, the deploy pointer
      (when the model was deployed) follows to the NEW version, not to ``N``.
    - Governance (personas, data tags, row security) remains current.
      Named-set approval carries forward only for the definition it covered.
    - The revert-created version is authentic (``snapshot_unavailable`` defaults
      to False), so it is itself revertible/deployable and lets a user move
      forward again to any state that previously existed.
    """
    # A publishing revert measures the restored definition on the source
    # before any lock is held; the publication reuses it when it still applies.
    measured_sources = None
    calendar_keys_checked: frozenset = frozenset()
    async for probe_db in get_tenant_db(current_user.tenant_id):
        probe_model = await _ensure_model_access(project_id, model_id, current_user, probe_db)
        candidate = (await probe_db.execute(
            scoped_select(ModelVersion, model_id=model_id, project_id=project_id)
            .where(ModelVersion.id == version_id)
        )).scalar_one_or_none()
        if (
            candidate is not None
            and not getattr(candidate, "snapshot_unavailable", False)
            and probe_model.deployed_version_id is not None
            and body.confirm.strip().lower() in {str(candidate.id), f"revert to v{candidate.version_number}"}
            and not join_types_would_be_inferred(candidate.snapshot_json)
        ):
            restorable = normalise_snapshot_join_orientations(candidate.snapshot_json)
            measured_sources = await measure_publication_sources(
                probe_db, model_id=model_id, snapshot=restorable, system_session=system_db,
            )
            calendar_keys_checked = await check_calendar_keys_ahead(
                probe_db, project_id=project_id, snapshot=restorable, current_user=current_user,
            )
    async with authority_fence.publication_tenant_db(current_user.tenant_id, get_tenant_db) as tenant_db:
        model = await _ensure_model_access(project_id, model_id, current_user, tenant_db)
        # F-013-12 (Bug-8998): cache display_name NOW, before the lock/retry and
        # any rollback can expire the ORM instance. The audit calls below run on
        # a possibly-expired ``model``; a lazy ``model.display_name`` load there
        # raises MissingGreenlet and 500s what looks like a failed revert. Save
        # already caches this scalar for the same reason.
        model_display_name = model.display_name
        # Derived-grain routing (spec §7.6.2): revert moves the deploy pointer and
        # bumps deploy_epoch, so it MUST serialise against deploy under the same
        # per-model advisory lock. Without it a concurrent deploy + revert do not
        # exclude each other and can lose an epoch update, leaving attribute-
        # relationship evidence tagged to an epoch the router trust predicate
        # (rule 3) would wrongly accept. Bug-7982: the SAME lock is taken by every
        # named-set definition/governance writer, so a concurrent governance
        # change cannot commit between this revert's governance capture and its
        # commit (which would be silently lost). Released on commit/rollback.
        await authority_fence.acquire_authority_fence(
            tenant_db, tenant_id=current_user.tenant_id, exclusive=False,
            system_db=system_db, project_id=project_id,
        )
        model = await tenant_db.get(Model, model_id, populate_existing=True)
        if model is None:
            raise HTTPException(status_code=404, detail="Model was deleted before publication")
        await acquire_model_definition_lock(tenant_db, model_id)
        # Use the deployment and access policy committed by the previous lock
        # holder when advancing the epoch and recording the restored version.
        await tenant_db.refresh(model, [
            "deploy_epoch", "deployed_version_id", "last_published_version_id", "require_persona", "slug",
        ])
        model_slug = model.slug
        # Bug-11803: ownership constrains the read, before the snapshot is loaded.
        v = (await tenant_db.execute(
            scoped_select(ModelVersion, model_id=model_id, project_id=project_id)
            .where(ModelVersion.id == version_id)
        )).scalar_one_or_none()
        if v is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Version not found",
            )
        # Bug-6295 / Bug-8402: a version flagged snapshot_unavailable has no
        # faithful snapshot. v2+ export bundles DO carry per-version snapshots,
        # so this is only an old-format import, a placeholder, or a version
        # that could not be rebound. Its snapshot_json is a placeholder;
        # reverting would rehydrate an empty definition, and the
        # previous behaviour of stamping today's live shape onto every imported
        # version silently served the wrong model under an old label. Refuse the
        # revert outright rather than restore a shape we cannot reproduce.
        if getattr(v, "snapshot_unavailable", False):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Cannot revert to this version: it was imported from a "
                    "backup/bundle that did not carry its historical model "
                    "shape, so the original definition is unrecoverable. "
                    "Reverting would not reproduce that version. Deploy the "
                    "current model or import a bundle that includes per-version "
                    "snapshots instead."
                ),
            )
        # Bug-9380: a deployed revert re-stamps the deploy pointer and bumps
        # deploy_epoch, so the reverted-to snapshot must pass the same deploy
        # gate that a regular Deploy enforces (Bug-7151). Without this, a
        # malformed, empty, or semantically invalid snapshot that the deploy
        # endpoint would reject can be reverted onto and silently become the
        # serving definition. Only checked when the model is deployed — an
        # undeployed revert serves nothing. Bug-11510: the version revert
        # appends and deploys is the join-orientation-normalised copy, so that
        # copy is what the gate checks.
        # Bug-11710: a join type inferred from a legacy cardinality token is not
        # proven to keep the rows the legacy rendering kept, so a revert never
        # publishes one. A deployed restore that needs this review is refused
        # below, before rehydration can change any live serving dependency.
        was_deployed = model.deployed_version_id is not None
        join_types_inferred = join_types_would_be_inferred(v.snapshot_json)
        publish = was_deployed and not join_types_inferred
        # Bug-5655 / Bug-5236: accept a language-neutral confirmation token
        # (the version ID as a string) in addition to the legacy English
        # phrase "revert to v{N}". This removes the hardcoded English
        # dependency so non-English UIs can use the version ID instead.
        legacy_phrase = f"revert to v{v.version_number}"
        confirmed = body.confirm.strip()
        if (
            confirmed.lower() != legacy_phrase.lower()
            and confirmed != str(v.id)
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"confirm must equal the version ID ({v.id!s}) "
                    f"or '{legacy_phrase}'"
                ),
            )
        if was_deployed and join_types_inferred:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Cannot revert to v{v.version_number} while deployed. This version "
                    "uses legacy joins whose join types must be inferred and reviewed. "
                    "Choose a version with explicit join types to stay online. "
                    "Undeploy first only if you need this version, then revert, "
                    "review the inferred joins and deploy. Nothing was changed."
                ),
            )
        publication_checks = (await prepare_model_publication(
            tenant_db, model, v, current_user=current_user, system_db=system_db,
            restored_snapshot=normalise_snapshot_join_orientations(v.snapshot_json),
            calendar_keys_checked=calendar_keys_checked,
        )) if publish else None
        restore_warnings: list[ImportWarningResponse] = []
        try:
            restored_snapshot = await _restore_version_definition(
                model, v.snapshot_json, tenant_db,
                tenant_id=current_user.tenant_id,
                publish=publish,
                target_version_id=v.id,
                restore_warnings=restore_warnings,
                publication_checks=publication_checks,
                actor=current_user.email or current_user.user_id,
            )
        except (OneFactViolationError, SnapshotDestinationReferenceError) as exc:
            # F-013-09: a two-fact snapshot cannot be reverted onto — 409, the
            # same conflict class the deploy gate and one-fact table guard use.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            )
        except (SnapshotSchemaError, SnapshotVersionError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            )
        # Bug-7906 (DATA LOSS): do NOT delete newer versions. Reverting is a
        # forward-moving operation — it appends a NEW version that captures the
        # reverted-to shape, preserving the full history (including every
        # version created after the reverted-to point) so it can be inspected
        # or moved forward to again. The per-model advisory lock acquired above
        # (``acquire_model_definition_lock``) serialises this against Save and
        # every other definition writer, so a plain ``max(version_number)+1``
        # cannot race the version number here.
        actor = current_user.email or current_user.user_id
        last_q = await tenant_db.execute(
            select(ModelVersion.version_number)
            .where(ModelVersion.model_id == model_id)
            .order_by(ModelVersion.version_number.desc())
            .limit(1)
        )
        next_n = (last_q.scalar_one_or_none() or 0) + 1
        restored_version = ModelVersion(
            id=uuid4(),
            model_id=model_id,
            version_number=next_n,
            # The reverted-to DEFINITION with legacy join tokens normalised on
            # a copy so the stored historical row ``v`` stays untouched while
            # live and the newly appended version agree.
            snapshot_json=restored_snapshot,
            summary=f"Revert to v{v.version_number}" + (
                " (join types inferred: check them before deploying)"
                if join_types_inferred else ""
            ),
            created_by=actor,
            git_save_status="unknown",
            git_save_attempts=1,
            git_deploy_attempts=1 if publish else 0,
        )
        tenant_db.add(restored_version)
        await tenant_db.flush()
        if publish:
            await stage_model_publication(
                tenant_db, model, restored_version, project_id=project_id,
                model_id=model_id, model_display_name=model_display_name,
                current_user=current_user, system_db=system_db, checks=publication_checks,
                measured_sources=measured_sources,
            )
        else:
            # Revert advances the epoch even when the model has no deployed version.
            model.deploy_epoch = (getattr(model, "deploy_epoch", 0) or 0) + 1
            await retire_invalid_aggregates(model_id, tenant_db)
        # Restoring a definition keeps live governance. Archive the resulting
        # policies so an initial Git push and a later retry see the same state.
        from shared.model_snapshot.serialiser import snapshot_governance, with_saved_version_policy

        restored_snapshot = with_saved_version_policy(
            {**restored_version.snapshot_json, **await snapshot_governance(model_id, tenant_db)},
            model,
        )
        restored_version.snapshot_json = restored_snapshot
        # F-013-08: revert rewrites live state and moves the deploy pointer, so
        # it gets a critical audit event — heavier than model.delete's severity.
        # (Bug-7906: it no longer deletes history; it appends a new version.)
        manual_cleanup = delete_cleanup_detail(tenant_db, [])
        # The audit may be the only surviving location for an unverified table.
        record_revert = audit_required if manual_cleanup else audit
        await record_revert(
            tenant_db, action="model.revert", severity="critical",
            actor_email=current_user.email,
            target_type="model", target_id=model_id,
            target_name=model_display_name,
            detail={
                **manual_cleanup,
                "reverted_to_version": v.version_number,
                "restored_as_version": next_n,
                "was_deployed": was_deployed,
                "published": publish,
                "join_types_inferred": join_types_inferred,
            },
        )
        if not publish:
            await _evict_query_router_cache(model_id, current_user.tenant_id)
        # Bug-11381: a later best-effort Git write may roll back its own
        # transaction and expire these ORM rows. Keep the committed facts.
        restored_version_id = restored_version.id
        reverted_to_number = v.version_number
        committed_epoch = model.deploy_epoch
        await tenant_db.commit()

        # Git restore commit: record the revert in the tenant git repo.
        try:
            from shared.git.model_repo import commit_restore as git_commit_restore
            target = await git_target(tenant_db, project_id)
            if target is None:
                raise GitNotConfigured()
            model_yaml, revert_canvas = _git_snapshot_files(restored_snapshot)
            await asyncio.to_thread(
                git_commit_restore,
                remote=target[0],
                project_slug=target[1],
                model_slug=model_slug,
                model_yaml=model_yaml,
                layout_json=revert_canvas,
                author_email=current_user.email or current_user.user_id,
                restored_from=reverted_to_number,
                # Bug-7906: the restore is recorded as the NEWLY-APPENDED version
                # (next_n), not the reverted-to number. Tagging v{v.version_number}
                # would collide with the tag commit_model already created for that
                # save, failing the whole restore commit for a git-working tenant.
                new_version=next_n,
                version_id=restored_version_id,
            )
        except GitNotConfigured:
            git_outcome, git_error = "not_configured", None
        except Exception as exc:
            git_outcome, git_error = "failure", _git_failure_code(exc)
            logger.warning(
                "Git restore commit failed for model %s: %s (non-fatal)",
                model_id, git_error,
            )
        else:
            git_outcome, git_error = "success", None
        await _record_git_outcome(
            tenant_db, restored_version_id, "save", git_outcome, git_error,
            model_id=model_id, expected_attempts=1,
        )
        if publish:
            if git_outcome == "success":
                try:
                    from shared.git.model_repo import tag_deploy
                    await asyncio.to_thread(
                        tag_deploy, remote=target[0], project_slug=target[1],
                        model_slug=model_slug, version_number=next_n, version_id=restored_version_id,
                    )
                except Exception as exc:
                    deploy_git_outcome, deploy_git_error = "failure", _git_failure_code(exc)
                    logger.warning("Git revert deploy tag failed for version %s: %s", restored_version_id, deploy_git_error)
                else:
                    deploy_git_outcome, deploy_git_error = "success", None
            elif git_outcome == "not_configured":
                deploy_git_outcome, deploy_git_error = "not_configured", None
            else:
                deploy_git_outcome, deploy_git_error = "failure", "save_not_synced"
            await _record_git_outcome(
                tenant_db, restored_version_id, "deploy", deploy_git_outcome, deploy_git_error,
                model_id=model_id, expected_attempts=1,
            )

        if publish:
            await finish_model_publication(
                tenant_db, project_id=project_id, model_id=model_id,
                model_display_name=model_display_name, version_id=restored_version_id,
                committed_epoch=committed_epoch, current_user=current_user,
            )
        else:
            from src.kpi_cache import get_kpi_cache
            get_kpi_cache().invalidate_model(model_id)

        # F-013-08: emit a webhook so downstream consumers (audit pipelines,
        # ops alerting) learn that production state was rewritten.
        await emit_webhook(current_user.tenant_id, "model.reverted", {
            "model_id": str(model_id),
            "model_name": model_display_name,
            "reverted_to_version": reverted_to_number,
            "actor": current_user.email,
        })

        if not publish:
            await _refresh_agent_context(tenant_db, current_user.tenant_id, model_id)
            await _drop_retired_aggregate_tables(tenant_db, model_id)

        # Bug-7142: surface preserved-governance state so the frontend can
        # inform the user that personas, data tags, row-security rules, and
        # KPI governance were NOT rolled back (restore_governance=False).
        return {
            "status": "ok",
            "reverted_to": str(version_id),
            "governance_preserved": True,
            "governance_preserved_note": (
                "Personas, data tags, row-security rules, and KPI governance "
                "were preserved from the live model and not rolled back to the "
                "reverted version."
            ),
            # Bug-11710: the modeller confirms inferred join types by deploying.
            "published": publish,
            "join_types_inferred": join_types_inferred,
            "restore_warnings": [warning.detail for warning in restore_warnings],
            "join_types_note": (
                f"Version v{reverted_to_number} was saved with old join types "
                "that do not say which rows each join keeps. A join type was "
                "inferred for each and the result was saved as a new version. "
                "Check the join types, then deploy to publish them."
            ) if join_types_inferred else None,
        }


# ---------------------------------------------------------------------------
# Deploy / Undeploy (Phase 5)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ModelPublicationChecks:
    measure_rename: MeasureRenameCheck | None


async def _validate_publication_definition(
    tenant_db: AsyncSession, model_id: UUID, version: ModelVersion, snapshot: dict[str, Any],
) -> None:
    if faults := await snapshot_definition_faults(model_id, snapshot, tenant_db):
        raise _invalid_objects_refusal(faults, version.id, version.version_number)


async def prepare_model_publication(
    tenant_db: AsyncSession,
    model: Model,
    selected_version: ModelVersion,
    *,
    current_user: CurrentUser,
    system_db: AsyncSession,
    latest: bool = False,
    restored_snapshot: dict[str, Any] | None = None,
    calendar_keys_checked: frozenset = frozenset(),
) -> ModelPublicationChecks:
    """Validate the selected definition and probe a measure rename before publication writes.

    ``calendar_keys_checked`` are the calendar key checks that passed before the
    caller's locks, so a slow source is not awaited again while they are held.
    """
    snapshot = selected_version.snapshot_json if restored_snapshot is None else restored_snapshot
    _validate_snapshot_for_deploy(snapshot, selected_version.id, selected_version.version_number)
    # The stored flags above are the verdicts of the last edit; the validator
    # judges the definitions being published as they are.
    await _validate_publication_definition(tenant_db, model.id, selected_version, snapshot)
    if restored_snapshot is not None:
        await _enforce_restore_source_lock(model.id, snapshot, tenant_db, current_user.tenant_id)
        # A deleted connection must be named before a calendar or workload
        # probe tries to use it. Keep the references pinned through rehydration.
        try:
            await validate_destination_references(
                snapshot, tenant_db, project_id=model.project_id, restoring=True,
            )
        except SnapshotDestinationReferenceError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    else:
        try:
            await validate_snapshot_variant_eligibility(snapshot, action="published")
        except SnapshotSchemaError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    await validate_calendar_publication_keys(
        tenant_db, project_id=model.project_id, snapshot=snapshot, current_user=current_user,
        checked_ahead=calendar_keys_checked,
    )
    await validate_persona_default_filters_for_publication(tenant_db, model.id, snapshot)
    rename_check = await prepare_measure_rename(
        tenant_db, model, selected_version, snapshot, current_user, restoring=restored_snapshot is not None,
    )
    await probe_measure_rename(
        tenant_db, model, selected_version, rename_check, tenant_id=current_user.tenant_id,
        system_db=system_db, latest=latest,
    )
    # The probe releases and reacquires the definition lock. A source drift write
    # can commit in that window without moving the saved or deployed version.
    if rename_check is not None and rename_check.before.queries:
        await _validate_publication_definition(tenant_db, model.id, selected_version, snapshot)
    return ModelPublicationChecks(rename_check)


async def stage_model_publication(
    tenant_db: AsyncSession,
    model: Model,
    selected_version: ModelVersion,
    *,
    project_id: UUID,
    model_id: UUID,
    model_display_name: str,
    current_user: CurrentUser,
    system_db: AsyncSession,
    checks: ModelPublicationChecks,
    measured_sources: PublicationSourceMeasurement | None = None,
    probe_before_locks: bool = False,
) -> dict[str, int]:
    """Check and stage publication under the caller's lock and transaction.

    A publishing revert stages the restored live dependencies first so source
    probes use the restored connections. Evidence belongs to the new version
    and commits with the pointer, audit and KPI outbox. ``measured_sources``
    is the source measurement the caller took before its locks; it is reused
    only where it still applies.
    """
    version_id = selected_version.id
    snapshot = selected_version.snapshot_json
    # Publication preparation may release the model lock for router probes.
    # Check the live policies after it has reacquired the lock for this write.
    try:
        await validate_live_row_security(
            snapshot, tenant_db, model_id=model_id, project_id=project_id, enabled_predicates_only=True,
        )
    except SnapshotSchemaError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Deployment refused because live row security does not fit this version. "
                f"Correct the identified rule or choose a compatible version. {exc}"
            ),
        ) from exc
    await validate_persona_default_filters_for_publication(tenant_db, model_id, snapshot)
    probe = await source_probe(tenant_db, model_id=model_id, snapshot=snapshot, system_session=system_db)
    if measured_sources is not None and not measured_sources.applies_to(snapshot, probe):
        if probe_before_locks:
            raise HTTPException(status_code=409, detail=(
                "The version, source connection or join validation settings changed "
                "while the source was being checked. Retry publication."
            ))
        measured_sources = None
    if probe_before_locks:
        # An unavailable measurement records unmeasured evidence. It must never
        # turn into a second source wait while publication holds its locks.
        probe = replace(probe, measure=False)
    current_epoch = getattr(model, "deploy_epoch", None)
    next_deploy_epoch = (current_epoch or 0) + 1
    previous_measures = await previous_measure_version(tenant_db, model)

    # Bug-8615 / G5: classify before mutating the deploy pointer or
    # staging any other publish state.  The validator remains fail-open
    # for source failures, but a successfully measured threshold breach is
    # an explicit modeller action gate.
    join_population_checks = await _validate_join_population_on_deploy(
        tenant_db,
        model_id=model_id,
        deployed_version_id=version_id,
        deploy_epoch=next_deploy_epoch,
        snapshot=snapshot,
        probe=probe,
        verdicts=measured_sources.join_verdicts if measured_sources is not None else None,
    )
    from shared.semantic.join_population_validator import (
        blocking_join_population_rows,
        snapshot_join_labels,
        snapshot_table_labels,
    )
    blocking_checks = blocking_join_population_rows(
        join_population_checks, threshold=probe.threshold,
    )
    if blocking_checks:
        selected_labels = snapshot_join_labels(snapshot)
        offending = [
            {
                **selected_labels.get(
                    str(getattr(row, "join_id", "")),
                    {"join_id": str(getattr(row, "join_id", ""))},
                ),
                "population_participation": str(
                    getattr(row, "population_participation", "undeclared")
                ),
                "status": str(getattr(row, "status", "BLOCKED")),
                "row_effect_ratio": getattr(row, "row_effect_ratio", None),
                "reason": getattr(row, "reason", None),
            }
            for row in blocking_checks
        ]
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "JOIN_POPULATION_BLOCKED",
                "message": (
                    "Deployment refused because measured join-population "
                    "effects exceed the system threshold. Declare each "
                    "offending join's population role accurately "
                    "(population_defining when it defines base rows) or "
                    "fix the join/source data, then deploy again."
                ),
                "threshold": probe.threshold,
                "joins": offending,
            },
        )

    # A structurally invalid fact grouping refuses publication. Path evidence
    # helps the modeller resolve ambiguities that the router refuses per query.
    from shared.semantic.fact_group_assistant import blocking_items, item_payload
    from shared.semantic.join_path_validator import (
        proven_pair_keys,
        unmeasured_pair_keys,
    )

    assistant_items, path_verdicts = await _validate_fact_group_paths_on_deploy(
        tenant_db,
        model_id=model_id,
        deployed_version_id=version_id,
        deploy_epoch=next_deploy_epoch,
        snapshot=snapshot,
        probe=probe,
        verdicts=measured_sources.path_verdicts if measured_sources is not None else None,
    )
    path_proofs = {verdict.pair.key: verdict for verdict in path_verdicts}
    proven_paths = proven_pair_keys(path_verdicts)
    unmeasured_paths = unmeasured_pair_keys(path_verdicts)
    blocking_assistant_items = blocking_items(assistant_items)
    if blocking_assistant_items:
        # Bug-14742: name the fact group and tables, so the refusal is
        # actionable from any deploy screen, not only the Model Builder.
        table_names = snapshot_table_labels(snapshot)
        group_names = {
            str(row.get("id")): row.get("name") or row.get("slug")
            for row in snapshot.get("fact_groups") or []
            if isinstance(row, dict)
        }

        def refusal_item(item: Any) -> dict[str, Any]:
            payload = item_payload(item, path_proofs)
            payload["group_name"] = group_names.get(str(item.group_id)) if item.group_id else None
            payload["table_names"] = [table_names.get(str(t), str(t)) for t in item.table_ids]
            return payload

        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "FACT_GROUP_ASSISTANT_BLOCKED",
                "message": (
                    "Deployment refused because the fact group declarations "
                    "are invalid. Open the fact-group assistant in the "
                    "Model Builder, apply one of the offered options, save "
                    "and deploy again."
                ),
                "items": [refusal_item(i) for i in blocking_assistant_items],
            },
        )

    try:
        await validate_publication_operands(tenant_db, model, snapshot)
    except SnapshotSchemaError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    previous_version_id = model.deployed_version_id
    # previous_measure_version resolves the retained publication when offline
    # and verifies snapshot ownership. Undeploy consumes one epoch. Require
    # that exact predecessor, never an arbitrary earlier build of the version.
    previous_epoch = current_epoch
    if previous_version_id is None and previous_epoch is not None:
        previous_epoch -= 1
    had_publication = bool(
        previous_version_id or getattr(model, "last_published_version_id", None)
        or getattr(model, "last_deployed_at", None)
    )
    model.deployed_version_id = version_id
    model.last_published_version_id = version_id
    model.last_deployed_at = datetime.now(timezone.utc)
    # Bug-7140: bump deploy_epoch so multi-replica caches keyed on
    # (model_id, deployed_version_id, deploy_epoch) see a new key.
    model.deploy_epoch = next_deploy_epoch
    # Bug-11712: write the pointer before reading workload, so a miss
    # logged concurrently is either visible here or judged by the logger
    # against this publication.
    await tenant_db.flush()
    await carry_measure_references_at_publication(
        tenant_db, model, previous_measures, selected_version,
        had_publication=had_publication, rename_check=checks.measure_rename,
    )
    await _mark_model_change_affected_misses(
        tenant_db, model_id, previous_version_id, snapshot,
        new_version_id=version_id, new_epoch=next_deploy_epoch,
    )

    # Bug-10969: the model version changed, so the aggregates that no
    # longer fit the model are retired; their tables are dropped after the
    # commit.
    await retire_invalid_aggregates(model_id, tenant_db)

    from src.api._artifact_reuse import carry_checked_artifacts
    await carry_checked_artifacts(
        tenant_db, model_id, previous_measures, previous_epoch, version_id, next_deploy_epoch, snapshot,
    )

    # Withdraw every generation that lacked proof for the new deployment
    # in the same transaction as the pointer move.
    await _stale_incompatible_artifacts(
        tenant_db, model_id=model_id,
        new_version_id=version_id, new_epoch=model.deploy_epoch,
    )

    await audit(
        tenant_db, action="model.deploy", severity="warn",
        actor_email=current_user.email,
        target_type="model", target_id=model_id,
        target_name=model_display_name,
        detail={"version_id": str(version_id)},
    )
    # Bug-7982 finding 6: enqueue the durable post-deploy KPI re-eval outbox
    # row in THIS transaction (before commit) so a process crash between the
    # commit and the fire-and-forget trigger below cannot silently lose the
    # re-eval and leave $KPIs withheld until the next hourly sweep.
    await _enqueue_pending_kpi_reeval(
        tenant_db, model_id=model_id, project_id=project_id,
        epoch=model.deploy_epoch,
    )

    # Evict before commit to narrow the stale-data window.
    await _evict_query_router_cache(model_id, current_user.tenant_id)

    # The binding preflight can commit read-only transactions before this one.
    authority_fence.release_calendar_storage_with_publication(tenant_db)
    return {
        "open_items": len(assistant_items),
        "proven_path_pairs": len(proven_paths),
        "unmeasured_path_pairs": len(unmeasured_paths),
        "warnings": [
            item_payload(item, path_proofs)
            for item in assistant_items
            if item.path_pairs
        ],
    }


async def _refresh_agent_context(tenant_db: AsyncSession, tenant_id: str, model_id: UUID) -> None:
    # B4.5 — notify agent-service to refresh auto-derived per-model
    # context (calendar_aliases, dimension_aliases)
    # for every project whose agent has this model on its allow-list.
    # Fire-and-forget; never fail the publish on this call.
    agent_project_ids = list(
        (
            await tenant_db.execute(
                select(ProjectAgentModel.project_id)
                .where(ProjectAgentModel.model_id == model_id)
                .distinct()
            )
        ).scalars().all()
    )
    if agent_project_ids:
        _task_admission.try_start(
            _notify_agent_service_refresh_derived(
                tenant_id=tenant_id,
                project_ids=agent_project_ids,
            ),
            on_full="Publication capacity reached. Skipped immediate agent context refresh.",
        )


async def finish_model_publication(
    tenant_db: AsyncSession,
    *,
    project_id: UUID,
    model_id: UUID,
    model_display_name: str,
    version_id: UUID,
    committed_epoch: int,
    current_user: CurrentUser,
) -> None:
    """Run the publication notifications and refreshes after the caller commits."""

    # Invalidate KPI evaluation cache for this model
    from src.kpi_cache import get_kpi_cache
    get_kpi_cache().invalidate_model(model_id)

    await emit_webhook(current_user.tenant_id, "model.published", {
        "model_id": str(model_id),
        "model_name": model_display_name,
        "version_id": str(version_id),
        "actor": current_user.email,
    })

    # Bug-8029: a fresh deploy must kick the optimizer's durable predictive
    # cold-start pipeline so predictive candidates are generated now instead
    # of waiting for the next scheduled predictive sweep tick. Fire-and-
    # forget / best-effort / idempotent per deployed version — the helper
    # swallows all failures and never blocks or fails the deploy.
    _task_admission.try_start(
        trigger_predictive_cold_start(current_user.tenant_id, model_id),
        on_full="Publication capacity reached. Skipped immediate predictive cold start.",
    )
    _kick_aggregate_rebuild(current_user.tenant_id, model_id)

    # Bug-7982 completion round (availability): this deploy just bumped
    # deploy_epoch, so the $KPIs serve predicate (Bug-7982 residual 2)
    # withholds every kpi_latest row still stamped with the OLD epoch until
    # re-evaluated — up to an hour of silent, empty-looking $KPIs if left to
    # the scheduled hourly sweep. Kick a re-evaluation NOW so it is
    # repopulated in seconds. Fire-and-forget / best-effort: never blocks or
    # fails the deploy; the sweep remains the fallback.
    try:
        deployed_kpi_ids = list(
            (
                await tenant_db.execute(
                    select(KPI.id).where(
                        KPI.model_id == model_id, KPI.is_deployed.is_(True),
                    )
                )
            ).scalars().all()
        )
        if deployed_kpi_ids:
            _task_admission.try_start(
                trigger_post_deploy_kpi_reeval(
                    current_user.tenant_id, project_id, model_id, deployed_kpi_ids,
                    deploy_epoch=committed_epoch,
                ),
                on_full="Publication capacity reached. Skipped immediate KPI reevaluation.",
            )
        await _refresh_agent_context(tenant_db, current_user.tenant_id, model_id)
    except Exception:
        # A lost request connection cannot undo the committed publication.
        # The KPI outbox remains available to the scheduler.
        logger.exception(
            "Post-publication database follow-up failed for model %s at epoch %s",
            model_id, committed_epoch,
        )
    await _drop_retired_aggregate_tables(tenant_db, model_id)


async def _deployable_version(
    tenant_db: AsyncSession, model_id: UUID, version_id: UUID | None,
) -> ModelVersion:
    """The version a deploy request selects: the given one, else the latest saved."""
    if version_id is None:
        # Deploy latest saved version. Bug-6295: imported history rows are
        # non-servable placeholders (snapshot_unavailable) with a {} snapshot
        # — never deploy one. Select the highest-numbered AUTHENTIC version so
        # deploy-latest resolves a real snapshot even when placeholder history
        # sits above it (e.g. a model imported with history but no authentic
        # version appended). ``is_distinct_from(True)`` keeps NULL/False rows.
        latest = (await tenant_db.execute(
            select(ModelVersion)
            .where(
                ModelVersion.model_id == model_id,
                ModelVersion.snapshot_unavailable.is_distinct_from(True),
            )
            .order_by(ModelVersion.version_number.desc())
            .limit(1)
        )).scalar_one_or_none()
        if latest is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Model has no deployable saved version; click Save "
                    "first. (Imported version history alone cannot be "
                    "deployed — its historical shapes are unavailable.)"
                ),
            )
        return latest
    v = await load_scoped_record(tenant_db, ModelVersion, version_id, model_id=model_id)
    if v is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Version not found for this model",
        )
    return v


@router.post("/deploy", dependencies=[require_role("modeler")])
async def deploy_model(
    project_id: UUID,
    model_id: UUID,
    body: DeployBody = Body(default_factory=DeployBody),
    current_user: CurrentUser = Depends(forbid_embed_user),
    system_db: AsyncSession = Depends(get_system_db),
) -> dict:
    expected = body.expected_deployment
    # Licensing may refresh through the system database. Check it before
    # publication reserves a system connection for the authority fence.
    if expected is not None and (
        await is_demo_source_locked(current_user.tenant_id) != expected.demo_source_locked
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The tenant source lock changed. Review and retry publication.",
        )
    # Measure the selected version on the source before any lock is held; the
    # publication below reuses the result when it still applies.
    measured_sources = None
    calendar_keys_checked: frozenset = frozenset()
    async for probe_db in get_tenant_db(current_user.tenant_id):
        await _ensure_model_access(project_id, model_id, current_user, probe_db)
        candidate = await _deployable_version(probe_db, model_id, body.version_id)
        _validate_snapshot_for_deploy(candidate.snapshot_json, candidate.id, candidate.version_number)
        measured_sources = await measure_publication_sources(
            probe_db, model_id=model_id, snapshot=candidate.snapshot_json, system_session=system_db,
        )
        calendar_keys_checked = await check_calendar_keys_ahead(
            probe_db, project_id=project_id, snapshot=candidate.snapshot_json, current_user=current_user,
        )
    async with authority_fence.publication_tenant_db(current_user.tenant_id, get_tenant_db) as tenant_db:
        model = await _ensure_model_access(project_id, model_id, current_user, tenant_db)
        model_slug = model.slug
        # F-013-12 (Bug-8998): cache display_name before lock/retry/rollback can
        # expire the ORM instance (see revert). Save caches it for the same reason.
        model_display_name = model.display_name
        # Derived-grain routing (spec §7.6.2): serialise deploy verification +
        # pointer/epoch movement under a per-model durable advisory lock so a
        # concurrent deploy/revert cannot interleave and leave attribute-
        # relationship evidence tagged to an epoch the router trust predicate
        # (rule 3) would wrongly accept. The lock is released automatically on
        # commit/rollback. Mirrors the Save-path lock (Bug-7150) keyed on the same
        # 63-bit model id, so Save and deploy also serialise against each other.
        await authority_fence.acquire_authority_fence(
            tenant_db, tenant_id=current_user.tenant_id, exclusive=False,
            system_db=system_db, project_id=project_id,
        )
        model = await tenant_db.get(Model, model_id, populate_existing=True)
        if model is None:
            raise HTTPException(status_code=404, detail="Model was deleted before publication")
        await acquire_model_definition_lock(tenant_db, model_id)
        # Reread the model row under the lock so the epoch we bump below is the
        # committed current epoch, not a value read before a racing deploy won.
        await tenant_db.refresh(model, ["deploy_epoch", "deployed_version_id", "last_published_version_id"])
        if expected is not None and model.deployed_version_id != expected.deployed_version_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The deployed version changed. Review and retry publication.",
            )
        selected_version = await _deployable_version(tenant_db, model_id, body.version_id)
        version_id = selected_version.id
        publication_checks = await prepare_model_publication(
            tenant_db, model, selected_version, current_user=current_user,
            system_db=system_db, latest=body.version_id is None, calendar_keys_checked=calendar_keys_checked,
        )

        fact_group_summary = await stage_model_publication(
            tenant_db, model, selected_version, project_id=project_id,
            model_id=model_id, model_display_name=model_display_name,
            current_user=current_user, system_db=system_db, checks=publication_checks,
            measured_sources=measured_sources, probe_before_locks=True,
        )
        selected_version.git_deploy_status = "unknown"
        selected_version.git_deploy_error = None
        selected_version.git_deploy_attempts = 1
        # Bug-11381: outcome bookkeeping can roll back after this commit.
        # Its failure must not expire the response or re-evaluation inputs.
        committed_epoch = model.deploy_epoch
        committed_deployed_at = model.last_deployed_at
        deployed_version_number = selected_version.version_number
        deployed_snapshot = selected_version.snapshot_json
        await tenant_db.commit()

        # Git deploy tag: mark this version as deployed in the tenant git repo.
        try:
            from shared.git.model_repo import tag_deploy as git_tag_deploy
            deployed_v = await load_scoped_record(tenant_db, ModelVersion, version_id, model_id=model_id)
            target = await git_target(tenant_db, project_id)
            if deployed_v and target is not None:
                await asyncio.to_thread(
                    git_tag_deploy,
                    remote=target[0],
                    project_slug=target[1],
                    model_slug=model_slug,
                    version_number=deployed_version_number,
                    version_id=version_id,
                    legacy_files=(
                        (lambda: _legacy_git_files(deployed_snapshot))
                        if getattr(deployed_v, "git_save_status", None) == "success" else None
                    ),
                )
        except Exception as exc:
            git_outcome, git_error = "failure", _git_failure_code(exc)
            logger.warning(
                "Git deploy tag failed for model %s: %s (non-fatal)",
                model_id, git_error,
            )
        else:
            git_outcome, git_error = ("success", None) if target is not None else ("not_configured", None)
        git_recorded = await _record_git_outcome(
            tenant_db, version_id, "deploy", git_outcome, git_error,
            model_id=model_id, expected_attempts=1,
        )

        await finish_model_publication(
            tenant_db, project_id=project_id, model_id=model_id,
            model_display_name=model_display_name, version_id=version_id,
            committed_epoch=committed_epoch, current_user=current_user,
        )

        # Bug-8615 invariant 6: surface the join-population rollup at the point
        # the modeller acted, read from the rows the deploy transaction just
        # committed. The compatibility ``warn_only`` field is false; measured
        # policy blockers were refused before this success path. Empty dict
        # when the summary could not be read (it never raises).
        from src.api.join_population_health import summarise_join_population

        return {
            "status": "ok",
            "deployed_version_id": str(version_id),
            "last_deployed_at": committed_deployed_at.isoformat(),
            "git_deploy_status": git_outcome if git_recorded else "unknown",
            "git_deploy_error": git_error if git_recorded else None,
            "join_population": await summarise_join_population(
                tenant_db, model_id, snapshot=deployed_snapshot,
            ),
            # Lane 3a: what the fact-group assistant still lists after this
            # deploy (non-blocking items) and how its path pairs were proven.
            "fact_group_assistant": fact_group_summary,
        }


@router.post("/undeploy", dependencies=[require_role("modeler")])
async def undeploy_model(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> dict:
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        model = await _ensure_model_access(project_id, model_id, current_user, tenant_db)
        # F-013-12 (Bug-8998): cache display_name before lock/retry/rollback can
        # expire the ORM instance (see revert/deploy).
        model_display_name = model.display_name
        # Derived-grain routing (spec §7.6.2): undeploy clears the deploy pointer
        # and bumps the epoch, so it serialises against deploy/revert under the
        # same per-model advisory lock (the epoch-moving trio must be mutually
        # exclusive so no evidence is left tagged to a lost epoch).
        await acquire_model_definition_lock(tenant_db, model_id)
        await tenant_db.refresh(model, ["deploy_epoch", "deployed_version_id"])
        if model.deployed_version_id is not None:
            model.last_published_version_id = model.deployed_version_id
        model.deployed_version_id = None
        # Bug-7140: bump deploy_epoch so multi-replica caches see the
        # undeploy even when the old (model_id, old_version_id) key
        # lingers in other replicas' in-process caches.
        model.deploy_epoch = (getattr(model, "deploy_epoch", 0) or 0) + 1
        await audit(
            tenant_db, action="model.undeploy", severity="warn",
            actor_email=current_user.email,
            target_type="model", target_id=model_id,
            target_name=model_display_name,
        )

        # Bug-7141: evict the query-router cache BEFORE the DB commit to
        # narrow the window where a concurrent query could bind against
        # stale cached data. For undeploy, the old cache key (model_id,
        # old_version_id) persists until TTL if eviction happens after
        # the pointer is cleared.
        await _evict_query_router_cache(model_id, current_user.tenant_id)

        await tenant_db.commit()

        # Invalidate KPI evaluation cache for this model
        from src.kpi_cache import get_kpi_cache
        get_kpi_cache().invalidate_model(model_id)

        await emit_webhook(current_user.tenant_id, "model.undeployed", {
            "model_id": str(model_id),
            "model_name": model_display_name,
            "actor": current_user.email,
        })

        # Bug-5414: notify agent-service to refresh auto-derived context,
        # mirroring deploy_model's pattern. Without this, the agent's
        # calendar_aliases / dimension_aliases stay stale after undeploy.
        agent_project_ids = list(
            (
                await tenant_db.execute(
                    select(ProjectAgentModel.project_id)
                    .where(ProjectAgentModel.model_id == model_id)
                    .distinct()
                )
            ).scalars().all()
        )
        if agent_project_ids:
            _task_admission.try_start(
                _notify_agent_service_refresh_derived(
                    tenant_id=current_user.tenant_id,
                    project_ids=agent_project_ids,
                ),
                on_full="Publication capacity reached. Skipped immediate agent context refresh.",
            )

        # Bug-7141: eviction moved before commit above (see Bug-7141 comment)
        return {"status": "ok"}
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="tenant database session unavailable",
    )


# ---------------------------------------------------------------------------
# Git history (B4 + B5)
# ---------------------------------------------------------------------------

class GitCommitEntry(BaseModel):
    sha: str
    type: str
    message: str
    version: Optional[int] = None
    tags: list[str] = []
    author: str
    timestamp: str


class GitLogResponse(BaseModel):
    commits: list[GitCommitEntry]


class GitDiffResponse(BaseModel):
    diff_text: str


@router.get(
    "/git/log",
    response_model=GitLogResponse,
    dependencies=[require_role("modeler")],
)
async def git_log(
    project_id: UUID,
    model_id: UUID,
    limit: int = 50,
    offset: int = 0,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> GitLogResponse:
    """Return the git commit log for a model."""
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        model = await _ensure_model_access(
            project_id, model_id, current_user, tenant_db
        )
        try:
            from shared.git.model_repo import get_log
            target = await git_target(tenant_db, project_id)
            if target is None:
                raise GitNotConfigured()
            entries = await asyncio.to_thread(
                get_log,
                remote=target[0],
                project_slug=target[1],
                model_slug=model.slug,
                limit=max(0, min(limit, 200)),
                offset=max(offset, 0),
            )
        except GitNotConfigured as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, "Git is not configured") from exc
        except Exception as exc:
            logger.warning("Git history failed for model %s: %s", model_id, _git_failure_code(exc))
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Git history is unavailable") from exc
        return GitLogResponse(
            commits=[GitCommitEntry(**e) for e in entries]
        )
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="tenant database session unavailable",
    )


@router.get(
    "/git/diff/{sha1}/{sha2}",
    response_model=GitDiffResponse,
    dependencies=[require_role("modeler")],
)
async def git_diff(
    project_id: UUID,
    model_id: UUID,
    sha1: str,
    sha2: str,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> GitDiffResponse:
    """Return the unified diff between two commits for a model."""
    from shared.git.model_repo import InvalidGitRevision, get_diff

    async for tenant_db in get_tenant_db(current_user.tenant_id):
        model = await _ensure_model_access(
            project_id, model_id, current_user, tenant_db
        )
        try:
            target = await git_target(tenant_db, project_id)
            if target is None:
                raise GitNotConfigured()
            diff_text = await asyncio.to_thread(
                get_diff,
                remote=target[0],
                project_slug=target[1],
                model_slug=model.slug,
                sha1=sha1,
                sha2=sha2,
            )
        except InvalidGitRevision as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid Git comparison",
            ) from exc
        except GitNotConfigured as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, "Git is not configured") from exc
        except Exception as exc:
            logger.warning("Git comparison failed for model %s: %s", model_id, _git_failure_code(exc))
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Git comparison is unavailable") from exc
        return GitDiffResponse(diff_text=diff_text)
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="tenant database session unavailable",
    )
