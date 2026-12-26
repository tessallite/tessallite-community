"""
Glossary v1 — modeller-curated business term catalog.

See docs/architecture/architecture_solution-detailed-technical-design.md.

Authenticated endpoints (Phase 3):
  GET    /projects/{p}/models/{m}/glossary                 — list entries
  POST   /projects/{p}/models/{m}/glossary                 — create user entry
  POST   /projects/{p}/models/{m}/glossary/bootstrap       — heuristic LLM-style proposal pass
  POST   /projects/{p}/models/{m}/glossary/{eid}/approve   — approve a proposal
  PATCH  /projects/{p}/models/{m}/glossary/{eid}           — edit (creates a new version)
  POST   /projects/{p}/models/{m}/glossary/{eid}/reject    — soft-reject a proposal
  DELETE /projects/{p}/models/{m}/glossary/{eid}           — hard-delete an entry
  POST   /projects/{p}/models/{m}/glossary/share           — issue a public token
  GET/PUT /projects/{p}/models/{m}/glossary/share/policy   — configure public audience and standalone terms

Public endpoints (Phase 4 — no auth, token in path):
  GET    /glossary/public/{token}                          — JSON payload
  GET    /glossary/public/{token}/download.csv             — CSV download
  GET    /glossary/public/{token}/download.xlsx            — XLSX download
  GET    /glossary/public/{token}/download.pdf             — PDF download

The approve/edit actions cascade `proposed_is_hidden` onto the underlying
ModelColumn so the curation workflow doubles as the visibility-flag editor.
Public formats share one deployed glossary payload governed by the model's
current public audience and explicit standalone clearances.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import logging

import httpx
import re
import uuid as _uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Query, status
from fastapi.responses import Response, StreamingResponse
from jose import JWTError, jwt
from pydantic import BaseModel
from sqlalchemy import delete, select, update

from shared.auth.project_access import load_scoped_record
from shared.audit.logger import audit_required
from shared.webhooks.dispatcher import emit_webhook_logged as emit_webhook
from shared.auth.service_principal import (
    SCOPE_GLOSSARY_GENERATE,
    SCOPE_GLOSSARY_STATS_REFRESH,
    create_service_access_token,
)
from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.middleware.action_throttle import consume_action_quota
from shared.middleware.rate_limiter import client_address
from shared.deploy_resolver_core import index_snapshot_rows
from shared.semantic.ai_disclosure import row_restricted_model_ids, tagged_column_ids, withheld_field_ids
from shared.semantic.published_glossary import published_entries, published_translations
from shared.db.models import (
    Dimension,
    EntityTranslation,
    GlossaryAttachment,
    GlossaryBootstrapJob,
    GlossaryEntry,
    GlossaryShareToken,
    GlossarySynonym,
    Join,
    Measure,
    Model,
    ModelColumn,
    ModelTable,
    Persona,
    SourceColumnStatistics,
)
from shared.db.session import get_tenant_db
from shared.security.persona_resolver import widens_visibility
from shared.schemas.pydantic_models import (
    GlossaryAttachmentResponse,
    GlossaryBootstrapResponse,
    GlossaryBulkApproveResponse,
    GlossaryBulkDeleteRequest,
    GlossaryBulkDeleteResponse,
    GlossaryCsvImportRequest,
    GlossaryEntryCreate,
    GlossaryEntryResponse,
    GlossaryEntryUpdate,
)
from src.auth.middleware import (
    CurrentEmbedUser, CurrentUser, forbid_embed_user, get_current_user, require_capability,
)
from src.auth.rbac import caller_has_role, require_role
from src.api._scope import ensure_model_in_project, scoped_select
from src.api._model_lock import acquire_model_definition_lock
from src.api._field_surface import (
    requested_query_scope, bound_field_surface, public_glossary_field_surface, require_target_surface,
)
from src.api.glossary_pdf import build_glossary_pdf
from src.api._stored_samples import entry_samples_visible, visible_stored_sample_targets
from src.deployed_metadata import DeployedFamily, deployed_family

logger = logging.getLogger(__name__)

_settings = get_settings()
_PUBLIC_TOKEN_PURPOSE = "glossary_public"
_PUBLIC_CACHE_HEADERS = {"Cache-Control": "no-store"}

# F-018-03: bootstrap job status is persisted to the per-tenant DB
# (``glossary_bootstrap_jobs``) so any replica can answer a poll and a restart
# does not lose the job. We keep a strong reference to the in-flight asyncio
# task only to stop CPython garbage-collecting an un-referenced task mid-run;
# it is not the source of truth and is intentionally not shared across replicas.
_GLOSSARY_BOOTSTRAP_TASKS: set[asyncio.Task] = set()

# Bounds on the durable job table so it cannot grow without limit.
_JOB_TTL = timedelta(hours=24)        # completed/failed rows expire after this
_JOB_RETENTION_PER_MODEL = 20         # keep at most this many recent rows/model

# Bug-6265: terminal states a bootstrap job can rest in. Anything else is
# in-flight and expected to keep advancing (its ``updated_at`` bumps on each
# phase transition).
_JOB_TERMINAL_STATES = frozenset({"completed", "failed"})

# Bug-6265: stale-job watchdog. The bootstrap runs as a fire-and-forget asyncio
# task; a process restart or a Cloud Run CPU throttle can kill it mid-run,
# leaving the durable row wedged in a non-terminal state forever while the panel
# polls indefinitely. A job whose ``updated_at`` has not advanced within this
# window is considered dead and is failed at read time.
#
# Bug-6812: raised from 15 to 30 minutes. The "generating_glossary" phase makes
# serial LLM calls (one per dimension/measure without a glossary entry) and can
# exceed 15 min on large models with slow providers. Each phase transition
# bumps ``updated_at``, so a truly stuck job will still be caught — only a job
# that makes zero progress for 30 continuous minutes is failed.
_JOB_STALE_TIMEOUT = timedelta(minutes=30)

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/glossary",
    tags=["glossary"],
)


def _coerce_user_uuid(user_id: Any) -> Optional[UUID]:
    """Cast the middleware's string user id to a UUID for the created_by
    column, falling back to None for system callers or malformed ids.
    """
    if user_id in (None, "", "__system__"):
        return None
    try:
        return UUID(str(user_id))
    except (TypeError, ValueError):
        return None


def _mint_glossary_service_token(tenant_id: str) -> str:
    # Bug-7758: use the minimum-privilege role for glossary operations.
    # The previous "tenant_admin" role could grant broader access than
    # intended if any route guard checks only role and not scope.
    return create_service_access_token(
        principal="glossary-bootstrap-service",
        tenant_id=tenant_id,
        role="modeler",
        ttl_minutes=30,
        scopes=[SCOPE_GLOSSARY_STATS_REFRESH, SCOPE_GLOSSARY_GENERATE],
    )


def _job_response(
    job_id: UUID,
    status_value: str,
    message: str | None = None,
) -> GlossaryBootstrapResponse:
    return GlossaryBootstrapResponse(
        proposed_count=0,
        job_id=job_id,
        job_status=status_value,
        message=message,
    )


# ---------------------------------------------------------------------------
# Durable bootstrap-job registry (F-018-03)
# ---------------------------------------------------------------------------

def _serialize_job_result(resp: GlossaryBootstrapResponse | None) -> dict | None:
    """JSON-safe dump of the bootstrap result for the JSONB column."""
    if resp is None:
        return None
    return resp.model_dump(mode="json")


def _deserialize_job_result(data: Any) -> GlossaryBootstrapResponse | None:
    """Rebuild a GlossaryBootstrapResponse from the stored JSONB payload."""
    if not isinstance(data, dict):
        return None
    try:
        return GlossaryBootstrapResponse.model_validate(data)
    except Exception:  # pragma: no cover - defensive against schema drift
        logger.warning("Could not deserialize stored bootstrap job result", exc_info=True)
        return None


async def _sweep_bootstrap_jobs(db: Any, model_id: UUID) -> None:
    """Keep the durable job table bounded: drop rows older than the TTL and
    trim per-model history to the most recent N rows."""
    cutoff = datetime.now(timezone.utc) - _JOB_TTL
    await db.execute(
        delete(GlossaryBootstrapJob).where(GlossaryBootstrapJob.created_at < cutoff)
    )
    keep_ids = (
        await db.execute(
            select(GlossaryBootstrapJob.id)
            .where(GlossaryBootstrapJob.model_id == model_id)
            .order_by(GlossaryBootstrapJob.created_at.desc())
            .limit(_JOB_RETENTION_PER_MODEL)
        )
    ).scalars().all()
    if keep_ids:
        await db.execute(
            delete(GlossaryBootstrapJob)
            .where(GlossaryBootstrapJob.model_id == model_id)
            .where(GlossaryBootstrapJob.id.notin_(keep_ids))
        )


async def _create_bootstrap_job(
    db: Any,
    job_id: UUID,
    project_id: UUID,
    model_id: UUID,
    status_value: str,
    message: str | None,
) -> None:
    await _sweep_bootstrap_jobs(db, model_id)
    db.add(
        GlossaryBootstrapJob(
            id=job_id,
            project_id=project_id,
            model_id=model_id,
            status=status_value,
            message=message,
            result=None,
        )
    )
    await db.commit()


async def _update_bootstrap_job(
    tenant_id: str,
    job_id: UUID,
    *,
    project_id: UUID,
    model_id: UUID,
    status_value: str,
    message: str | None = None,
    result: GlossaryBootstrapResponse | None = None,
) -> bool:
    """Update a job row in its own session (the background task has no request
    session). No-op if the row was swept away.

    Bug-6812: returns False (and skips the write) when the row has already been
    marked "failed" by the stale-job watchdog. This prevents a still-alive
    worker from resurrecting a watchdog-failed job to "completed", which would
    confuse operators and diverge the durable state from the watchdog's
    decision. The worker should bail out on a False return.
    """
    async for db in get_tenant_db(tenant_id):
        job = await load_scoped_record(db, GlossaryBootstrapJob, job_id, project_id=project_id, model_id=model_id)
        if job is None:
            return False
        # Bug-6812: if the watchdog already failed this job, the worker must
        # not override that decision. Bail out so the caller can stop work.
        if job.status == "failed" and status_value != "failed":
            logger.info(
                "Bug-6812: glossary job %s already failed by watchdog; "
                "worker update to %r suppressed", job_id, status_value,
            )
            return False
        job.status = status_value
        if message is not None:
            job.message = message
        if result is not None:
            job.result = _serialize_job_result(result)
        await db.commit()
        return True
    return False


# ---------------------------------------------------------------------------
# Heuristic bootstrap rules
# ---------------------------------------------------------------------------

def _humanise(name: str) -> str:
    """`total_revenue_usd` → `Total revenue usd`."""
    cleaned = re.sub(r"[_\-\.]+", " ", name).strip()
    return cleaned[:1].upper() + cleaned[1:] if cleaned else name


# F-018-10: a glossary term/definition that starts with `= + - @` (or a leading
# tab/CR) becomes an executing formula (`=HYPERLINK`, DDE) when the exported
# CSV/XLSX — distributed through a public, no-login link aimed at non-technical
# users — is opened in Excel. Prefix such cells with a single quote (the
# standard OWASP CSV-injection mitigation) so the spreadsheet treats them as
# text. Applied to both CSV and XLSX cell values.
_FORMULA_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")


def _formula_guard(value: Any) -> str:
    text = "" if value is None else str(value)
    # F-018-16: Excel/Sheets evaluate a cell as a formula even when the trigger
    # character sits behind leading whitespace (" =HYPERLINK(...)"). A
    # first-character-only test let that through. Probe the value with leading
    # blanks stripped as well, and still prefix the ORIGINAL text so the quote
    # neutralises it verbatim.
    probe = text.lstrip(" \t\r\n\v\f")
    if (text and text[0] in _FORMULA_TRIGGERS) or (
        probe and probe[0] in _FORMULA_TRIGGERS
    ):
        return "'" + text
    return text


_MAX_STATS_SAMPLE_VALUES = 20


def _profiled_sample_values(top_values: list | None) -> set[str]:
    values = set()
    for entry in (top_values or [])[:_MAX_STATS_SAMPLE_VALUES]:
        value = entry.get("value") if isinstance(entry, dict) else entry
        if value is not None:
            values.add(str(value))
    return values


def _attach_stats(
    item: dict, s: "SourceColumnStatistics", *,
    reveal_values: bool = True, reveal_population: bool = True,
) -> None:
    """No whole-table population stats on row-restricted models. On an
    unrestricted model, tagged fields retain counts but withhold values."""
    if not reveal_population or s.last_error:
        return
    table_statistics = s.sample_covers_table is not False
    if table_statistics:
        if not s.distinct_count_estimated and s.distinct_count is not None and s.distinct_count > 0:
            item["distinct_count"] = s.distinct_count
        if s.null_ratio is not None:
            item["null_ratio"] = s.null_ratio
    if not reveal_values:
        return
    if table_statistics:
        if s.min_value is not None:
            item["min_value"] = s.min_value
        if s.max_value is not None:
            item["max_value"] = s.max_value
    values = _profiled_sample_values(s.top_values)
    if values:
        item["sample_values"] = sorted(values)


def _sample_values_from_item_stats(
    item: dict | None,
    max_distinct: int,
) -> list[str] | None:
    """Return bounded sample values already captured in column statistics."""
    if not item:
        return None
    raw_values = item.get("sample_values")
    if not raw_values:
        return None
    values = sorted({str(v) for v in raw_values if v is not None})
    if not values or len(values) > max_distinct:
        return None
    return values


def _heuristic_definition_for_dimension(
    dim: Dimension,
    relationships: list[str] | None = None,
) -> str:
    label = dim.display_name or _humanise(dim.name)
    if dim.is_time_dim:
        base = f"{label} — time dimension used for trend analysis and time-based grouping."
    else:
        base = f"{label} — categorical attribute used to group and filter results."
    if relationships:
        base += " Related tables: " + ", ".join(relationships) + "."
    return base


# F-018-14: additivity depends on the aggregation, so the heuristic definition
# must not assert "additive" for every measure. sum/count are additive across
# any grain; min/max are semi-additive (they aggregate over non-time dimensions
# but a max-of-max is still a max, so they are safe to roll up — described as
# "aggregated, not summed"); avg and count_distinct are non-additive (re-deriving
# them from sub-totals is wrong).
_ADDITIVE_AGGS = {"sum", "count"}
_SEMI_ADDITIVE_AGGS = {"min", "max"}


def _additivity_phrase(agg: str) -> str:
    if agg in _ADDITIVE_AGGS:
        return "additive across the model's grain."
    if agg in _SEMI_ADDITIVE_AGGS:
        return (
            "semi-additive — it can be rolled up across dimensions but is not a "
            "running total."
        )
    if agg == "count_distinct":
        return (
            "non-additive — distinct counts cannot be summed from sub-totals and "
            "must be recomputed at each grain."
        )
    if agg == "avg":
        return (
            "non-additive — averages cannot be summed from sub-totals and must be "
            "recomputed at each grain."
        )
    return "aggregated at the model's grain."


def _heuristic_definition_for_measure(
    meas: Measure,
    relationships: list[str] | None = None,
) -> str:
    label = meas.display_name or _humanise(meas.name)
    fn = (meas.default_agg or "sum").lower()
    base = f"{label} — {fn} of the underlying value, {_additivity_phrase(fn)}"
    if relationships:
        base += " Related tables: " + ", ".join(relationships) + "."
    return base


def _heuristic_synonyms(name: str) -> list[str]:
    """Drop the obvious snake_case → camelCase / Title Case variants."""
    out: list[str] = []
    if "_" in name:
        out.append(name.replace("_", " "))
        out.append(_humanise(name))
    return out


async def _refresh_source_statistics_background(
    source_ids: list[UUID],
    bearer: str,
    low_cardinality_threshold: int,
) -> None:
    """Trigger optimizer source-statistics refreshes before glossary generation."""
    if not source_ids or not bearer:
        return
    async with httpx.AsyncClient(timeout=600.0) as client:
        for source_id in source_ids:
            try:
                resp = await client.post(
                    f"{_settings.OPTIMIZER_URL}/api/v1/sources/{source_id}/statistics/refresh",
                    params={"low_cardinality_threshold": low_cardinality_threshold},
                    headers={"Authorization": f"Bearer {bearer}"},
                )
                if resp.status_code >= 400:
                    logger.warning(
                        "Glossary bootstrap source-statistics refresh failed for source %s: %s %s",
                        source_id, resp.status_code, resp.text[:300],
                    )
            except Exception:
                logger.warning(
                    "Glossary bootstrap source-statistics refresh errored for source %s",
                    source_id, exc_info=True,
                )


async def _run_glossary_bootstrap_job(
    job_id: UUID,
    tenant_id: str,
    user_id: str,
    email: str,
    project_id: UUID,
    model_id: UUID,
    source_ids: list[UUID],
    max_distinct: int,
) -> None:
    service_token = _mint_glossary_service_token(tenant_id)
    try:
        ok = await _update_bootstrap_job(
            tenant_id, job_id, project_id=project_id, model_id=model_id,
            status_value="refreshing_statistics",
            message="Refreshing source statistics before glossary generation.",
        )
        # Bug-6812: bail out if the watchdog already failed this job
        if not ok:
            logger.info("Glossary job %s pre-empted by watchdog; aborting", job_id)
            return
        await _refresh_source_statistics_background(
            source_ids=source_ids,
            bearer=service_token,
            low_cardinality_threshold=max_distinct,
        )

        ok = await _update_bootstrap_job(
            tenant_id, job_id, project_id=project_id, model_id=model_id,
            status_value="generating_glossary",
            message="Generating glossary definitions from refreshed statistics.",
        )
        if not ok:
            logger.info("Glossary job %s pre-empted by watchdog; aborting", job_id)
            return
        job_user = CurrentUser(
            user_id=user_id,
            tenant_id=tenant_id,
            email=email,
            role="modeler",
            raw_token=service_token,
        )
        setattr(job_user, "_glossary_run_now", True)
        result = await bootstrap(project_id, model_id, current_user=job_user)
        result.job_id = job_id
        result.job_status = "completed"
        result.message = "Glossary bootstrap completed."
        await _update_bootstrap_job(
            tenant_id, job_id, project_id=project_id, model_id=model_id,
            status_value="completed",
            message=result.message,
            result=result,
        )
    except Exception as exc:
        logger.exception("Glossary bootstrap job failed for model %s", model_id)
        await _update_bootstrap_job(
            tenant_id, job_id, project_id=project_id, model_id=model_id,
            status_value="failed",
            message=str(exc),
            result=GlossaryBootstrapResponse(
                proposed_count=0,
                job_id=job_id,
                job_status="failed",
                message=str(exc),
                llm_error=str(exc),
            ),
        )


async def _validate_attachment_target(
    db: Any, model_id: UUID, target_type: str, target_id: UUID | None,
    *, project_id: UUID,
) -> None:
    """Reject an attachment whose target does not belong to the path model.

    Bug-7253 (CF-018-Fable-F01802): without this guard a modeler authorized
    for project A could attach an entry to a dimension/measure UUID from
    project B and use ``proposed_is_hidden`` to hide or unhide a column in a
    model they have no rights to. ``concept``-type attachments carry no
    ``target_id`` and are always valid.
    """
    if target_type == "concept" or target_id is None:
        return
    if target_type == "dimension":
        dim = await load_scoped_record(db, Dimension, target_id, model_id=model_id)
        if dim is None:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Attachment target_id does not reference a dimension "
                    "in this model."
                ),
            )
    elif target_type == "measure":
        meas = await load_scoped_record(db, Measure, target_id, model_id=model_id)
        if meas is None:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Attachment target_id does not reference a measure "
                    "in this model."
                ),
            )
    elif target_type == "column":
        if await db.scalar(
            scoped_select(ModelColumn, model_id=model_id, project_id=project_id)
            .where(ModelColumn.id == target_id)
        ) is None:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Attachment target_id does not reference a column "
                    "in this model."
                ),
            )


async def _qualify_working_attachments(
    db, model_id: UUID, current_user: CurrentUser, attachments,
    *, persona_id: UUID | None, query_scope: dict | None,
) -> None:
    """Consume the existing current bind verdict; no glossary permission policy."""
    if persona_id is None and not query_scope:
        return
    scope = query_scope or {}
    model = await db.get(Model, model_id)
    recorded = scope.get("_field_surface")
    if model is None:
        raise HTTPException(status_code=404, detail="Model not found")
    version = str(model.deployed_version_id) if model.deployed_version_id else None
    if recorded and recorded["deployed_version_id"] != version:
        raise HTTPException(status_code=409, detail="Deployed model changed; reload its field surface")
    surface = require_target_surface(await bound_field_surface(
        str(model_id), current_user, persona_id=str(persona_id) if persona_id else None,
        fact_group_id=scope.get("fact_group_id"),
        model_personas=[f"{key}:{value}" for key, value in scope.get("model_personas", {}).items()],
        model_fact_groups=[f"{key}:{value}" for key, value in scope.get("model_fact_groups", {}).items()],
        expected_deployed_version_id=version, include_target_availability=True,
    ), model_id=str(model_id), version_id=version)
    verdicts = {(row["kind"], row["id"]): row["status"] for row in surface["targets"]}
    for attachment in attachments:
        if attachment.target_type == "concept":
            continue
        if verdicts.get((attachment.target_type, str(attachment.target_id))) != "available":
            raise HTTPException(status_code=422, detail="Glossary attachment unavailable in the current working scope")


async def _working_entry_attachments(db, entries):
    """Load complete declared attachments before any scoped write."""
    result = await db.execute(select(GlossaryAttachment).where(
        GlossaryAttachment.entry_id.in_([entry.id for entry in entries])))
    return result.scalars().all()


async def _cascade_hidden_to_columns(
    db: Any,
    attachments: list[GlossaryAttachment],
    hidden: bool,
    model_id: UUID,
    *, project_id: UUID,
) -> int:
    """Flip ``ModelColumn.is_hidden`` for every column an entry attaches to.

    The "Hide column" checkbox in the glossary curation panel persists its
    intent on ``GlossaryEntry.proposed_is_hidden``. The canonical visibility
    flag, however, lives on ``ModelColumn.is_hidden`` — the dimension/measure
    response builders and the gateway catalog both derive visibility from the
    source column (``dimensions.py``/``measures.py`` ``is_hidden = col.is_hidden``).

    Bootstrap only ever produces ``dimension`` and ``measure`` attachments
    (never ``column``), so the original cascade — which matched
    ``target_type == "column"`` only — was dead code. This helper resolves the
    underlying ``source_column_id`` for dimension and measure attachments (and
    still honours a direct ``column`` attachment from the manual-create path),
    then flips the column so hiding propagates everywhere the column surfaces.

    Only act on targets that belong
    to the specified model. Targets from other models are silently skipped so
    the cascade can never reach across project boundaries.

    Returns the number of columns whose visibility was changed.
    """
    column_ids: set[UUID] = set()
    for att in attachments:
        if att.target_id is None:
            continue
        if att.target_type == "column":
            column_ids.add(att.target_id)
        elif att.target_type == "dimension":
            dim = await load_scoped_record(db, Dimension, att.target_id, model_id=model_id)
            if dim is not None and dim.source_column_id is not None:
                column_ids.add(dim.source_column_id)
        elif att.target_type == "measure":
            meas = await load_scoped_record(db, Measure, att.target_id, model_id=model_id)
            if meas is not None and meas.source_column_id is not None:
                column_ids.add(meas.source_column_id)

    changed = 0
    for col_id in column_ids:
        col = await db.scalar(
            scoped_select(ModelColumn, model_id=model_id, project_id=project_id)
            .where(ModelColumn.id == col_id)
        )
        if col is not None and bool(col.is_hidden) != hidden:
            col.is_hidden = hidden
            changed += 1
    return changed


# ---------------------------------------------------------------------------
# Response builder
# ---------------------------------------------------------------------------

def _entry_to_response(
    entry: GlossaryEntry,
    target_names: dict[UUID, str] | None = None,
    *,
    sample_visible: bool = False,
) -> GlossaryEntryResponse:
    names = target_names or {}
    return GlossaryEntryResponse(
        id=entry.id,
        model_id=entry.model_id,
        term=entry.term,
        definition=entry.definition,
        context_notes=entry.context_notes,
        source=entry.source,
        status=entry.status,
        version=entry.version,
        superseded_by=entry.superseded_by,
        created_by=entry.created_by,
        proposed_is_hidden=entry.proposed_is_hidden,
        visibility=entry.visibility,
        confidence=entry.confidence,
        # Bug-7251: surface the heuristic fallback status so consumers can
        # tell at a glance which entries were generated without LLM input.
        is_heuristic_fallback=(entry.source == "heuristic"),
        sample_values=entry.sample_values if sample_visible else None,
        created_at=entry.created_at,
        updated_at=entry.updated_at,
        synonyms=[s.synonym for s in (entry.synonyms or [])],
        attachments=[
            GlossaryAttachmentResponse(
                id=a.id,
                entry_id=a.entry_id,
                target_type=a.target_type,
                target_id=a.target_id,
                target_name=names.get(a.target_id) if a.target_id else None,
            )
            for a in (entry.attachments or [])
        ],
    )


async def _resolve_attachment_target_names(
    db, entries: list[GlossaryEntry], model_id: UUID | None = None,
) -> dict[UUID, str]:
    """Map each attached dimension/measure target_id to its display name so the
    curation panel can show names instead of truncated UUIDs (F-018-21).

    Bug-7253: when ``model_id`` is supplied, only resolve names for targets
    that belong to this model.  This prevents cross-project name disclosure
    when a stale or malicious attachment references a foreign object.
    """
    dim_ids: set[UUID] = set()
    meas_ids: set[UUID] = set()
    for e in entries:
        for a in (e.attachments or []):
            if a.target_id is None:
                continue
            if a.target_type == "dimension":
                dim_ids.add(a.target_id)
            elif a.target_type == "measure":
                meas_ids.add(a.target_id)
    names: dict[UUID, str] = {}
    if dim_ids:
        dim_q = select(Dimension.id, Dimension.display_name, Dimension.name).where(
            Dimension.id.in_(dim_ids)
        )
        if model_id is not None:
            dim_q = dim_q.where(Dimension.model_id == model_id)
        rows = (await db.execute(dim_q)).all()
        for did, disp, nm in rows:
            names[did] = disp or nm
    if meas_ids:
        meas_q = select(Measure.id, Measure.display_name, Measure.name).where(
            Measure.id.in_(meas_ids)
        )
        if model_id is not None:
            meas_q = meas_q.where(Measure.model_id == model_id)
        rows = (await db.execute(meas_q)).all()
        for mid, disp, nm in rows:
            names[mid] = disp or nm
    return names


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

def _published_entries(
    catalogue: DeployedFamily,
    targets: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    return sorted(
        published_entries(catalogue.rows.values(), targets),
        key=lambda row: (row["term"], row["id"]),
    )


def _snapshot_attachment_fields(snapshot: dict) -> dict[tuple[str, str], dict]:
    return {
        (kind, field_id): row
        for kind in ("column", "dimension", "measure")
        for field_id, row in index_snapshot_rows(snapshot, f"{kind}s").items()
    }


async def _agent_sample_values(db, model_id, fields, targets) -> dict[tuple[str, str], set[str]]:
    # Stored examples carry an attachment ID, which can outlive its original
    # column. The current deployed, untagged column must attest to each value.
    if not targets or await row_restricted_model_ids(db, [model_id]):
        return {}
    tagged = {str(column_id) for column_id in await tagged_column_ids(db, [model_id])}
    columns_by_target = {}
    for target in targets & fields.keys():
        kind, field_id = target
        column_id = field_id if kind == "column" else str(fields[target].get("source_column_id"))
        if ("column", column_id) in fields and column_id not in tagged:
            columns_by_target[target] = UUID(column_id)
    if not columns_by_target:
        return {}
    rows = await db.execute(
        select(SourceColumnStatistics.model_column_id, SourceColumnStatistics.top_values)
        .where(
            SourceColumnStatistics.model_column_id.in_(set(columns_by_target.values())),
            SourceColumnStatistics.last_error.is_(None),
        )
    )
    profiled = {col: _profiled_sample_values(values) for col, values in rows.all()}
    return {target: profiled.get(col, set()) for target, col in columns_by_target.items()}


def _published_response(row, catalogue, fields, sample_targets, agent_samples) -> GlossaryEntryResponse:
    attachments = []
    for attachment in row.get("attachments", []):
        field = fields.get((attachment["target_type"], str(attachment.get("target_id"))), {})
        attachments.append(GlossaryAttachmentResponse.model_validate({
            **attachment,
            "target_name": field.get("display_name") or field.get("name") or field.get("column_name"),
        }))
    response = GlossaryEntryResponse.model_validate({
        **row,
        "created_at": catalogue.published_at,
        "updated_at": catalogue.published_at,
        "is_heuristic_fallback": row.get("source") == "heuristic",
        "synonyms": [item["synonym"] for item in row.get("synonyms", [])],
        "attachments": attachments,
        "sample_values": None,
    })
    if entry_samples_visible(response, sample_targets):
        values = row.get("sample_values")
        if agent_samples is not None:
            attachment = response.attachments[0]
            approved = agent_samples.get((attachment.target_type, str(attachment.target_id)), set())
            values = (
                [value for value in values if isinstance(value, str) and value in approved]
                if isinstance(values, list) else []
            ) or None
        response.sample_values = values
    return response


_require_glossary_viewer = require_role("viewer").dependency
_require_glossary_query_viewer = require_role("viewer", embed_capability="query").dependency
_require_glossary_chat = require_capability("chat")


async def _authorize_glossary_reader(
    request: Request,
    project_id: UUID,
    for_agent: bool = False,
    current_user: CurrentUser = Depends(get_current_user),
) -> None:
    if isinstance(current_user, CurrentEmbedUser) and for_agent:
        await _require_glossary_chat(current_user)
        if "explore" not in current_user.capabilities:
            await _require_glossary_query_viewer(request, project_id, current_user)
            return
    await _require_glossary_viewer(request, project_id, current_user)


@router.get(
    "",
    response_model=list[GlossaryEntryResponse],
    dependencies=[Depends(_authorize_glossary_reader)],
)
async def list_entries(
    project_id: UUID,
    model_id: UUID,
    # Bug-7248: only the three lifecycle states exist; an unknown value (for
    # example a typo such as ``pending``) is rejected with 422 instead of
    # silently returning an empty list.
    status_filter: Optional[Literal["pending_review", "approved", "rejected"]] = None,
    current_user: CurrentUser = Depends(get_current_user),
    draft: bool = False,
    for_agent: bool = False,
    persona_id: Annotated[UUID | None, Query()] = None,
    fact_group_id: Annotated[UUID | None, Query()] = None,
    model_persona: Annotated[list[str] | None, Query()] = None,
    model_fact_group: Annotated[list[str] | None, Query()] = None,
    expected_deployed_version_id: Annotated[UUID | None, Query()] = None,
) -> list[GlossaryEntryResponse]:
    if for_agent and draft:
        raise HTTPException(status_code=422, detail="Agent grounding requires the published glossary")
    # F-018-15: a project-binding check (viewer) is required, consistent with
    # the named-set list endpoint. Without it any authenticated tenant user
    # with no binding could read pending_review/rejected drafts for any model.
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        if not draft:
            if model.deployed_version_id is None or status_filter not in (None, "approved"):
                return []
            catalogue = await deployed_family(db, model_id=model_id, family="glossary_entries")
            version = catalogue.deployed_version_id
            if expected_deployed_version_id and str(expected_deployed_version_id) != version:
                raise HTTPException(status_code=409, detail="Deployed model changed; reload its glossary")
            if not catalogue.rows:
                return []
            surface = require_target_surface(await bound_field_surface(
                str(model_id), current_user,
                persona_id=str(persona_id) if persona_id else None,
                fact_group_id=str(fact_group_id) if fact_group_id else None,
                model_personas=model_persona, model_fact_groups=model_fact_group,
                expected_deployed_version_id=version, include_target_availability=True,
            ), model_id=str(model_id), version_id=version)
            fields = _snapshot_attachment_fields(catalogue.snapshot)
            targets = {(row["kind"], row["id"]) for row in surface["targets"]
                       if row["status"] == "available"}
            entries = _published_entries(catalogue, targets & fields.keys())
            sample_targets = set()
            agent_samples = {} if for_agent else None
            if any(row.get("sample_values") for row in entries):
                sample_targets = await visible_stored_sample_targets(db, model_id, current_user, surface=surface)
                if for_agent:
                    agent_samples = await _agent_sample_values(db, model_id, fields, sample_targets)
            return [_published_response(row, catalogue, fields, sample_targets, agent_samples) for row in entries]

        if not await caller_has_role(db, current_user, project_id, "modeler", model_id):
            raise HTTPException(status_code=403, detail="Draft glossary requires modeler access")
        from sqlalchemy.orm import selectinload

        stmt = (
            select(GlossaryEntry)
            .where(GlossaryEntry.model_id == model_id)
            .where(GlossaryEntry.superseded_by.is_(None))
            .options(
                selectinload(GlossaryEntry.synonyms),
                selectinload(GlossaryEntry.attachments),
            )
            .order_by(GlossaryEntry.term)
        )
        if status_filter:
            stmt = stmt.where(GlossaryEntry.status == status_filter)
        result = await db.execute(stmt)
        entries = result.scalars().all()
        target_names = await _resolve_attachment_target_names(
            db, entries, model_id=model_id,
        )
        targets = await visible_stored_sample_targets(db, model_id, current_user)
        return [_entry_to_response(
            e, target_names, sample_visible=entry_samples_visible(e, targets),
        ) for e in entries]


@router.post(
    "",
    response_model=GlossaryEntryResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_entry(
    project_id: UUID,
    model_id: UUID,
    body: GlossaryEntryCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
    persona_id: Annotated[UUID | None, Query()] = None,
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> GlossaryEntryResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (finding 7: after auth)
        # Bug-7253: reject attachment targets that do not belong to this
        # model, preventing cross-project hide-cascade and name disclosure.
        from types import SimpleNamespace
        declared = body.attachments if body.attachments is not None else [
            SimpleNamespace(target_type=body.target_type, target_id=body.target_id)]
        for target in declared:
            await _validate_attachment_target(db, model_id, target.target_type, target.target_id, project_id=project_id)
        await _qualify_working_attachments(db, model_id, current_user, declared,
            persona_id=persona_id, query_scope=query_scope)
        entry = GlossaryEntry(
            model_id=model_id,
            term=body.term,
            definition=body.definition,
            context_notes=body.context_notes,
            source="user",
            status="approved",
            version=1,
            proposed_is_hidden=body.proposed_is_hidden,
            # Bug-6261 (Codex R2): manual create produces status="approved"
            # so the visibility must follow the same publication rule as
            # approve/edit — "show" unless the modeller explicitly chose
            # "hide".  The old `or "show"` let callers pass "review" and
            # produce an approved-but-invisible entry.
            visibility="hide" if body.visibility == "hide" else "show",
            confidence=body.confidence or "high",
            created_by=_coerce_user_uuid(current_user.user_id),
        )
        db.add(entry)
        await db.flush()
        for syn in body.synonyms or []:
            db.add(GlossarySynonym(entry_id=entry.id, synonym=syn))
        attachments = [GlossaryAttachment(entry_id=entry.id,
            target_type=target.target_type, target_id=target.target_id) for target in declared]
        for attachment in attachments:
            db.add(attachment)
        # Bug-7962: manual create sets status="approved" directly — there is
        # no later approval transition that would trigger the hidden cascade.
        # Invoke the cascade here, mirroring the approve/edit paths, so
        # "Hide column" actually flips ModelColumn.is_hidden before commit.
        if entry.proposed_is_hidden is not None:
            await _cascade_hidden_to_columns(
                db, attachments, bool(entry.proposed_is_hidden),
                project_id=project_id, model_id=model_id,
            )
        await db.commit()
        await db.refresh(entry)
        return await _reload(db, model_id, entry.id, current_user)


@router.post(
    "/bootstrap",
    response_model=GlossaryBootstrapResponse,
    dependencies=[require_role("modeler")],
)
async def bootstrap(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> GlossaryBootstrapResponse:
    """Generate proposed glossary entries for every dimension and measure that
    does not yet have one.

    F-018-05: bootstrap walks the semantic catalogue only — dimensions then
    measures. It does NOT walk physical columns and does NOT set
    ``proposed_is_hidden`` (the hide-column cascade fires only on a human
    approve/edit that sets the flag, never on draft generate). Column-scoped
    glossary terms are authored manually, not by this endpoint.

    Calls the project's configured LLM to generate context-aware business
    definitions. Falls back to heuristic templates if the LLM is not
    configured or the call fails.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)

        model = await db.get(Model, model_id)
        if model is None:
            raise HTTPException(status_code=404, detail="Model not found")

        source_ids = list((await db.execute(
            select(ModelTable.source_id)
            .where(ModelTable.model_id == model_id)
            .distinct()
        )).scalars().all())
        if (
            source_ids
            and current_user.raw_token
            and not getattr(current_user, "_glossary_run_now", False)
        ):
            # Bug-6812: guard against concurrent bootstrap for the same model.
            # If a non-terminal job already exists, return it rather than
            # launching a duplicate that would compete for LLM quota and
            # produce interleaved glossary entries. Best-effort: a query
            # failure (e.g. table not yet migrated) falls through to the
            # normal create path so the bootstrap is never blocked by the
            # guard itself.
            try:
                existing_active = (
                    await db.execute(
                        select(GlossaryBootstrapJob).where(
                            GlossaryBootstrapJob.model_id == model_id,
                            GlossaryBootstrapJob.status.notin_(
                                list(_JOB_TERMINAL_STATES)
                            ),
                        ).order_by(GlossaryBootstrapJob.created_at.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if existing_active is not None:
                    # Check if the existing job is genuinely alive (not stale).
                    last_progress = (
                        existing_active.updated_at or existing_active.created_at
                    )
                    if isinstance(last_progress, datetime):
                        if last_progress.tzinfo is None:
                            last_progress = last_progress.replace(
                                tzinfo=timezone.utc
                            )
                        if (
                            datetime.now(timezone.utc) - last_progress
                            <= _JOB_STALE_TIMEOUT
                        ):
                            return _job_response(
                                existing_active.id,
                                existing_active.status or "queued",
                                "A glossary bootstrap is already running for "
                                "this model. Returning the existing job.",
                            )
            except Exception:  # noqa: BLE001 — guard must not block bootstrap
                logger.debug(
                    "Bug-6812 concurrent-bootstrap guard query failed for "
                    "model=%s; proceeding with new job", model_id,
                )

            job_id = _uuid.uuid4()
            max_distinct = model.glossary_max_distinct or 50
            queued_msg = "Queued source statistics refresh before glossary generation."
            # Persist the job durably so any replica can answer the poll and a
            # restart does not wedge the UI spinner (F-018-03).
            await _create_bootstrap_job(
                db, job_id, project_id, model_id, "queued", queued_msg,
            )
            # Hold a strong reference so the un-awaited task is not GC'd mid-run.
            task = asyncio.create_task(
                _run_glossary_bootstrap_job(
                    job_id=job_id,
                    tenant_id=current_user.tenant_id,
                    user_id=current_user.user_id,
                    email=current_user.email,
                    project_id=project_id,
                    model_id=model_id,
                    source_ids=source_ids,
                    max_distinct=max_distinct,
                )
            )
            _GLOSSARY_BOOTSTRAP_TASKS.add(task)
            task.add_done_callback(_GLOSSARY_BOOTSTRAP_TASKS.discard)
            return _job_response(job_id, "queued", queued_msg)

        # Bug-7982 R6 (reviewer round 2, BLOCKER): the create-vs-update decision
        # map (existing_entry_map) is the read side of this read-modify-write, so
        # it must be read UNDER the lock — NOT here, 200 lines and one up-to-600s
        # LLM call before the lock is acquired. Reading it pre-lock let a
        # concurrent delete/revert invalidate an entry id that is then
        # dereferenced under the lock (500), or create a duplicate entry for a
        # target the map wrongly reported as absent. It is (re-)built just after
        # ``acquire_model_definition_lock`` below.
        dim_result = await db.execute(
            select(Dimension).where(Dimension.model_id == model_id)
        )
        dims = list(dim_result.scalars().all())

        meas_result = await db.execute(
            select(Measure).where(Measure.model_id == model_id)
        )
        measures = list(meas_result.scalars().all())

        skipped = 0

        if not dims and not measures:
            return GlossaryBootstrapResponse(proposed_count=0)

        # The items go to the language model. Fields and joins can carry legacy
        # references into another project, so names and statistics are read only
        # for the columns and tables this model owns.
        source_column_ids = {
            field.source_column_id for field in (*dims, *measures) if field.source_column_id
        }
        col_to_table: dict[UUID, UUID] = {}
        if source_column_ids:
            columns = await db.execute(
                scoped_select(ModelColumn, model_id=model_id, project_id=project_id)
                .where(ModelColumn.id.in_(source_column_ids))
                .with_only_columns(ModelColumn.id, ModelColumn.model_table_id)
            )
            col_to_table = {row.id: row.model_table_id for row in columns.all()}
        tables = await db.execute(
            select(ModelTable.id, ModelTable.alias).where(ModelTable.model_id == model_id)
        )
        table_aliases: dict[UUID, str] = {row.id: row.alias for row in tables.all()}

        def _table_alias(source_column_id: UUID | None) -> str:
            return table_aliases.get(col_to_table.get(source_column_id), "")

        items = [{
            "id": str(dim.id), "kind": "dimension", "name": dim.name,
            "display_name": dim.display_name,
            "is_time_dim": bool(dim.is_time_dim),
            "table_name": _table_alias(dim.source_column_id),
        } for dim in dims] + [{
            "id": str(meas.id), "kind": "measure", "name": meas.name,
            "display_name": meas.display_name,
            "default_agg": meas.default_agg,
            "table_name": _table_alias(meas.source_column_id),
        } for meas in measures]

        # Build table-relationship map from joins for enriched glossary definitions
        joins_result = await db.execute(
            select(Join).where(Join.model_id == model_id)
        )
        table_relationships: dict[UUID, list[str]] = {}
        for j in joins_result.scalars().all():
            lt_alias = table_aliases.get(j.left_table_id)
            rt_alias = table_aliases.get(j.right_table_id)
            if lt_alias:
                table_relationships.setdefault(j.left_table_id, [])
                if rt_alias and rt_alias not in table_relationships[j.left_table_id]:
                    table_relationships[j.left_table_id].append(rt_alias)
            if rt_alias:
                table_relationships.setdefault(j.right_table_id, [])
                if lt_alias and lt_alias not in table_relationships[j.right_table_id]:
                    table_relationships[j.right_table_id].append(lt_alias)

        def _get_relationships_for_column_sync(source_column_id: UUID | None) -> list[str] | None:
            if source_column_id is None:
                return None
            table_id = col_to_table.get(source_column_id)
            if table_id is None:
                return None
            return table_relationships.get(table_id)

        # Attach source statistics to items for richer LLM context
        item_by_entity_id: dict[str, dict] = {it["id"]: it for it in items}
        withheld = await withheld_field_ids(db, [model_id])
        reveal_population = model_id not in await row_restricted_model_ids(db, [model_id])

        if col_to_table:
            stats_q = await db.execute(
                scoped_select(SourceColumnStatistics, model_id=model_id, project_id=project_id)
                .where(SourceColumnStatistics.model_column_id.in_(col_to_table))
            )
            stats_by_col: dict[UUID, SourceColumnStatistics] = {
                s.model_column_id: s for s in stats_q.scalars().all()
            }
            for dim in dims:
                s = stats_by_col.get(dim.source_column_id) if dim.source_column_id else None
                if s and str(dim.id) in item_by_entity_id:
                    _attach_stats(item_by_entity_id[str(dim.id)], s, reveal_values=dim.id not in withheld,
                                  reveal_population=reveal_population)
            for meas in measures:
                s = stats_by_col.get(meas.source_column_id) if meas.source_column_id else None
                if s and str(meas.id) in item_by_entity_id:
                    _attach_stats(item_by_entity_id[str(meas.id)], s, reveal_values=meas.id not in withheld,
                                  reveal_population=reveal_population)

        # Call the optimizer's LLM glossary endpoint
        llm_defs: dict[str, dict] = {}
        llm_provider = None
        llm_model_name = None
        llm_error = None
        try:
            async with httpx.AsyncClient(timeout=600.0) as client:
                resp = await client.post(
                    f"{_settings.OPTIMIZER_URL}/api/v1/optimize/glossary/generate",
                    json={
                        "model_id": str(model_id),
                        "model_slug": model.slug,
                        "model_display_name": model.display_name,
                        "model_description": model.description,
                        "items": items,
                    },
                    params={"tenant_id": current_user.tenant_id},
                    headers={"Authorization": f"Bearer {current_user.raw_token}"},
                )
            if resp.is_success:
                data = resp.json()
                llm_provider = data.get("llm_provider")
                llm_model_name = data.get("llm_model")
                llm_error = data.get("error")
                for d in data.get("definitions", []):
                    llm_defs[d["id"]] = {
                        "definition": d["definition"],
                        "synonyms": d.get("synonyms") or [],
                        "confidence": d.get("confidence"),
                    }
                if llm_error:
                    logger.warning(
                        "Glossary bootstrap LLM returned partial error for model %s: %s",
                        model_id, llm_error,
                    )
                else:
                    logger.info(
                        "Glossary bootstrap LLM returned %d definitions for model %s",
                        len(llm_defs), model_id,
                    )
            elif resp.status_code == 400:
                llm_error = resp.json().get("detail") or "Check the glossary provider configuration."
            else:
                llm_error = f"Optimizer returned {resp.status_code}: {resp.text[:300]}"
                logger.error(
                    "Glossary bootstrap optimizer call failed for model %s: %s",
                    model_id, llm_error,
                )
        except Exception as exc:
            llm_error = str(exc)
            logger.error(
                "Glossary bootstrap optimizer call exception for model %s: %s",
                model_id, llm_error, exc_info=True,
            )

        llm_total_failure = bool(llm_error and not llm_defs)

        author_uuid = _coerce_user_uuid(current_user.user_id)
        # Bug-7982 R6 (reviewer BLOCKER 2): the glossary bootstrap writes
        # GlossaryEntry / GlossarySynonym / GlossaryAttachment rows directly here
        # (both the endpoint and the _run_glossary_bootstrap_job background path
        # re-enter this function and fall through to these writes) — all three are
        # snapshot-owned (truncate-reinserted on revert). The write loop below must
        # therefore serialise with deploy/revert. The lock is acquired HERE, AFTER
        # the up-to-600s optimizer LLM call above, never across it (the calendar-
        # DDL-under-lock mistake), and before the first entry write. Auth
        # (ensure_model_in_project) already ran at the top of the handler.
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        # Bug-7982 R6 (round 2, BLOCKER): read the create-vs-update decision map
        # NOW, under the lock, so a concurrent delete/revert cannot invalidate it
        # between the read and the writes below (mirrors named_sets.refresh_named_list,
        # which re-reads its target under the lock after its slow source query).
        _existing = await db.execute(
            select(
                GlossaryAttachment.target_type,
                GlossaryAttachment.target_id,
                GlossaryAttachment.entry_id,
            )
            .join(GlossaryEntry, GlossaryEntry.id == GlossaryAttachment.entry_id)
            .where(GlossaryEntry.model_id == model_id)
            .where(GlossaryEntry.superseded_by.is_(None))
        )
        existing_entry_map: dict[tuple[str, UUID], UUID] = {
            (t, tid): eid for t, tid, eid in _existing.all()
        }
        proposed = 0
        updated = 0
        fallback_count = 0
        max_distinct = model.glossary_max_distinct or 50

        async def _replace_synonyms(entry_id: UUID, new_synonyms: list[str]) -> None:
            await db.execute(
                delete(GlossarySynonym).where(GlossarySynonym.entry_id == entry_id)
            )
            for syn in new_synonyms:
                db.add(GlossarySynonym(entry_id=entry_id, synonym=syn))

        for dim in dims:
            sample = None
            if not dim.is_time_dim:
                sample = _sample_values_from_item_stats(
                    item_by_entity_id.get(str(dim.id)),
                    max_distinct,
                )
            llm = llm_defs.get(str(dim.id))
            if llm:
                definition = llm["definition"]
                synonyms = llm["synonyms"] or _heuristic_synonyms(dim.name)
                vis = "show"
                conf = llm.get("confidence")
                item_source = "llm"
            else:
                rels = _get_relationships_for_column_sync(dim.source_column_id)
                definition = _heuristic_definition_for_dimension(dim, rels)
                synonyms = _heuristic_synonyms(dim.name)
                vis = "review"
                conf = "low"
                item_source = "heuristic"

            existing_eid = existing_entry_map.get(("dimension", dim.id))
            entry = await db.get(GlossaryEntry, existing_eid) if existing_eid else None
            if entry is not None:
                if dim.id in withheld:
                    entry.sample_values = None
                elif sample is not None:
                    entry.sample_values = sample
                if entry.status in ("approved", "rejected") or entry.source == "user":
                    skipped += 1
                    continue
                if llm_total_failure and entry.source != "heuristic":
                    skipped += 1
                    continue
                entry.term = dim.display_name or _humanise(dim.name)
                entry.definition = definition
                entry.source = item_source
                entry.status = "pending_review"
                entry.visibility = vis
                entry.confidence = conf
                await _replace_synonyms(entry.id, synonyms)
                updated += 1
                if item_source == "heuristic":
                    fallback_count += 1
            else:
                entry = GlossaryEntry(
                    model_id=model_id,
                    term=dim.display_name or _humanise(dim.name),
                    definition=definition,
                    source=item_source,
                    status="pending_review",
                    version=1,
                    created_by=author_uuid,
                    visibility=vis,
                    confidence=conf,
                )
                db.add(entry)
                await db.flush()
                for syn in synonyms:
                    db.add(GlossarySynonym(entry_id=entry.id, synonym=syn))
                db.add(GlossaryAttachment(
                    entry_id=entry.id, target_type="dimension", target_id=dim.id,
                ))
                if sample is not None:
                    entry.sample_values = sample
                proposed += 1
                if item_source == "heuristic":
                    fallback_count += 1
            # F-018-20: sample_values was assigned twice in this path (once for
            # the existing entry above, once again here). The existing-entry
            # refresh happens at the top of the `if existing_eid` branch so a
            # skipped (approved/user) entry still gets fresh samples; the new
            # entry is set inside the `else` branch. The trailing duplicate
            # assignment was removed.

        for meas in measures:
            llm = llm_defs.get(str(meas.id))
            if llm:
                definition = llm["definition"]
                synonyms = llm["synonyms"] or _heuristic_synonyms(meas.name)
                vis = "show"
                conf = llm.get("confidence")
                item_source = "llm"
            else:
                rels = _get_relationships_for_column_sync(meas.source_column_id)
                definition = _heuristic_definition_for_measure(meas, rels)
                synonyms = _heuristic_synonyms(meas.name)
                vis = "review"
                conf = "low"
                item_source = "heuristic"

            existing_eid = existing_entry_map.get(("measure", meas.id))
            entry = await db.get(GlossaryEntry, existing_eid) if existing_eid else None
            if entry is not None:
                if entry.status in ("approved", "rejected") or entry.source == "user":
                    skipped += 1
                    continue
                if llm_total_failure and entry.source != "heuristic":
                    skipped += 1
                    continue
                entry.term = meas.display_name or _humanise(meas.name)
                entry.definition = definition
                entry.source = item_source
                entry.status = "pending_review"
                entry.visibility = vis
                entry.confidence = conf
                await _replace_synonyms(entry.id, synonyms)
                updated += 1
                if item_source == "heuristic":
                    fallback_count += 1
            else:
                entry = GlossaryEntry(
                    model_id=model_id,
                    term=meas.display_name or _humanise(meas.name),
                    definition=definition,
                    source=item_source,
                    status="pending_review",
                    version=1,
                    created_by=author_uuid,
                    visibility=vis,
                    confidence=conf,
                )
                db.add(entry)
                await db.flush()
                for syn in synonyms:
                    db.add(GlossarySynonym(entry_id=entry.id, synonym=syn))
                db.add(GlossaryAttachment(
                    entry_id=entry.id, target_type="measure", target_id=meas.id,
                ))
                proposed += 1
                if item_source == "heuristic":
                    fallback_count += 1

        await db.commit()
        return GlossaryBootstrapResponse(
            proposed_count=proposed,
            updated_count=updated,
            skipped_count=skipped,
            llm_provider=llm_provider,
            llm_model=llm_model_name,
            llm_error=llm_error,
            used_llm=bool(llm_defs),
            fallback_count=fallback_count,
        )


@router.get(
    "/bootstrap/jobs/{job_id}",
    response_model=GlossaryBootstrapResponse,
    dependencies=[require_role("modeler")],
)
async def bootstrap_job_status(
    project_id: UUID,
    model_id: UUID,
    job_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> GlossaryBootstrapResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Read the durable job row. Any replica can answer because the status
        # lives in the per-tenant DB rather than a per-process dict (F-018-03).
        job = await load_scoped_record(db, GlossaryBootstrapJob, job_id, project_id=project_id, model_id=model_id)
        if job is None:
            raise HTTPException(
                status_code=404, detail="Glossary bootstrap job not found"
            )

        # Bug-6265: stale-job watchdog. If the row is still non-terminal but has
        # not advanced within the stale window, the background worker died
        # (restart / Cloud Run throttle). Fail it now so the panel stops polling
        # forever and the modeller can retry, rather than leaving a permanently
        # "running" job.
        current_status = job.status or "queued"
        if current_status not in _JOB_TERMINAL_STATES:
            last_progress = job.updated_at or job.created_at
            if last_progress is not None:
                if last_progress.tzinfo is None:
                    last_progress = last_progress.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - last_progress > _JOB_STALE_TIMEOUT:
                    job.status = "failed"
                    job.message = (
                        "Glossary bootstrap did not complete — the worker stopped "
                        "responding (a restart or resource throttle). Please retry."
                    )
                    await db.commit()
                    logger.warning(
                        "Glossary bootstrap job %s wedged in %r; marked failed by "
                        "stale-job watchdog (model=%s)",
                        job_id, current_status, model_id,
                    )
                    return _job_response(job_id, "failed", job.message)

        result = _deserialize_job_result(job.result)
        if result is not None:
            return result
        return _job_response(job_id, job.status or "queued", job.message)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post(
    "/{entry_id}/approve",
    response_model=GlossaryEntryResponse,
    dependencies=[require_role("modeler")],
)
async def approve_entry(
    project_id: UUID,
    model_id: UUID,
    entry_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    persona_id: Annotated[UUID | None, Query()] = None,
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> GlossaryEntryResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (finding 7: after auth)
        entry = await load_scoped_record(db, GlossaryEntry, entry_id, model_id=model_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="Glossary entry not found")
        if entry.superseded_by is not None:
            raise HTTPException(status_code=409, detail="Entry has been superseded; reload before review.")
        if persona_id is not None or query_scope:
            await _qualify_working_attachments(db, model_id, current_user,
                await _working_entry_attachments(db, [entry]),
                persona_id=persona_id, query_scope=query_scope)
        attachments: list[GlossaryAttachment] | None = None
        # Bootstrap attaches dimensions/measures, not raw columns, so we
        # resolve each attachment's source column (F-018-01). Only load the
        # attachments when a hidden cascade is actually requested.
        if entry.proposed_is_hidden is not None:
            from sqlalchemy.orm import selectinload

            full = await db.execute(
                select(GlossaryEntry)
                .where(GlossaryEntry.id == entry_id, GlossaryEntry.model_id == model_id)
                .options(selectinload(GlossaryEntry.attachments))
            )
            full_entry = full.scalar_one()
            attachments = list(full_entry.attachments)
        await _approve_loaded_entry(db, entry, current_user, project_id=project_id, attachments=attachments)
        await db.commit()
        return await _reload(db, model_id, entry_id, current_user)


async def _approve_loaded_entry(
    db: Any,
    entry: GlossaryEntry,
    current_user: CurrentUser,
    *,
    project_id: UUID,
    attachments: list[GlossaryAttachment] | None = None,
) -> None:
    """Apply approval state to a loaded entry and cascade hidden columns.

    Shared by the single-entry approve endpoint and the bulk-approve endpoint
    so both honour the same source-promotion and ``proposed_is_hidden``
    cascade (F-018-01). When ``proposed_is_hidden`` is set the caller must
    supply the entry's attachments (eager-loaded) so the cascade can resolve
    each attachment's underlying source column.
    """
    entry.status = "approved"
    if entry.source == "llm":
        entry.source = "llm_approved"
    # Bug-6261 (F-018-01): approval is the human publication decision.
    # Bootstrap sets visibility="review" as an LLM/heuristic recommendation,
    # but Bug-5926 consumers (_build_public_payload, glossary_text_for_target)
    # gate on visibility=="show".  Approval must promote visibility to "show"
    # unless the modeller explicitly chose "hide" (a deliberate decision to
    # suppress the column from the public glossary and gateway descriptions).
    if entry.visibility != "hide":
        entry.visibility = "show"
    # Capture the approver as the first human owner of record when the
    # original LLM proposal had no author.
    if entry.created_by is None:
        entry.created_by = _coerce_user_uuid(current_user.user_id)
    if entry.proposed_is_hidden is not None:
        # Bug-7253: scope cascade to this entry's model so a cross-project
        # attachment (if one somehow exists) cannot flip a foreign column.
        await _cascade_hidden_to_columns(
            db, attachments or [], bool(entry.proposed_is_hidden),
            project_id=project_id, model_id=entry.model_id,
        )


@router.post(
    "/approve-bulk",
    response_model=GlossaryBulkApproveResponse,
    dependencies=[require_role("modeler")],
)
async def approve_bulk(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    persona_id: Annotated[UUID | None, Query()] = None,
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
    entry_id: Annotated[list[UUID] | None, Query()] = None,
) -> GlossaryBulkApproveResponse:
    """Approve all current pending glossary proposals for the model.

    Replaces the client-side approve-one-at-a-time loop with a single
    transactional pass, fixing the avoidable N+1 of one round trip per
    pending entry (F-018-22).
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (finding 7: after auth)
        from sqlalchemy.orm import selectinload

        q = (
            select(GlossaryEntry)
            .where(GlossaryEntry.model_id == model_id)
            .where(GlossaryEntry.status == "pending_review")
            .where(GlossaryEntry.superseded_by.is_(None))
            .options(selectinload(GlossaryEntry.attachments))
        )
        if entry_id is not None:
            q = q.where(GlossaryEntry.id.in_(entry_id))
        elif persona_id is not None or query_scope:
            raise HTTPException(status_code=422, detail="Scoped bulk approval requires explicit entry IDs")
        entries = (await db.execute(q)).scalars().all()
        if entry_id is not None and {entry.id for entry in entries} != set(entry_id):
            raise HTTPException(status_code=409, detail="Selected glossary entries changed; reload before approval")
        await _qualify_working_attachments(db, model_id, current_user,
            [attachment for entry in entries for attachment in entry.attachments],
            persona_id=persona_id, query_scope=query_scope)
        for entry in entries:
            await _approve_loaded_entry(
                db, entry, current_user, project_id=project_id, attachments=list(entry.attachments)
            )
        await db.commit()
        return GlossaryBulkApproveResponse(approved_count=len(entries))
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.patch(
    "/{entry_id}",
    response_model=GlossaryEntryResponse,
    dependencies=[require_role("modeler")],
)
async def update_entry(
    project_id: UUID,
    model_id: UUID,
    entry_id: UUID,
    body: GlossaryEntryUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
    persona_id: Annotated[UUID | None, Query()] = None,
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> GlossaryEntryResponse:
    """Edit a glossary entry. Creates a new version row and marks the old
    one as `superseded_by` so the audit trail stays intact."""
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (finding 7: after auth)
        from sqlalchemy.orm import selectinload

        # Bug-7262: lock the row with FOR UPDATE to prevent concurrent edits
        # from forking the version chain (two version-2 rows both current).
        # The lock is held until the transaction commits.
        existing_q = await db.execute(
            select(GlossaryEntry)
            .where(GlossaryEntry.id == entry_id, GlossaryEntry.model_id == model_id)
            .options(
                selectinload(GlossaryEntry.synonyms),
                selectinload(GlossaryEntry.attachments),
            )
            .with_for_update()
        )
        existing = existing_q.scalar_one_or_none()
        if existing is None:
            raise HTTPException(status_code=404, detail="Glossary entry not found")
        if existing.superseded_by is not None:
            raise HTTPException(
                status_code=409,
                detail="Entry has already been superseded; edit the latest version.",
            )

        await _qualify_working_attachments(db, model_id, current_user, existing.attachments,
            persona_id=persona_id, query_scope=query_scope)

        new_entry = GlossaryEntry(
            model_id=model_id,
            term=body.term if body.term is not None else existing.term,
            definition=body.definition if body.definition is not None else existing.definition,
            context_notes=(
                body.context_notes if body.context_notes is not None else existing.context_notes
            ),
            source=existing.source,
            status=existing.status,
            version=existing.version + 1,
            proposed_is_hidden=(
                body.proposed_is_hidden
                if body.proposed_is_hidden is not None
                else existing.proposed_is_hidden
            ),
            visibility=body.visibility if body.visibility is not None else existing.visibility,
            confidence=(
                body.confidence if body.confidence is not None else existing.confidence
            ),
            created_by=_coerce_user_uuid(current_user.user_id),
        )
        db.add(new_entry)
        await db.flush()

        existing.superseded_by = new_entry.id

        # Re-attach synonyms (replace the whole list if the caller provided one)
        if body.synonyms is not None:
            for syn in body.synonyms:
                db.add(GlossarySynonym(entry_id=new_entry.id, synonym=syn))
        else:
            for syn in existing.synonyms:
                db.add(GlossarySynonym(entry_id=new_entry.id, synonym=syn.synonym))

        for att in existing.attachments:
            db.add(
                GlossaryAttachment(
                    entry_id=new_entry.id,
                    target_type=att.target_type,
                    target_id=att.target_id,
                )
            )

        # A translation follows the text it translates. Changed text needs a new one.
        unchanged = [field for field in ("term", "definition")
                     if getattr(new_entry, field) == getattr(existing, field)]
        of_previous = (EntityTranslation.model_id == model_id,
                       EntityTranslation.entity_type == "glossary_entry",
                       EntityTranslation.entity_id == existing.id)
        await db.execute(update(EntityTranslation).where(
            *of_previous, EntityTranslation.field_name.in_(unchanged),
        ).values(entity_id=new_entry.id))
        await db.execute(delete(EntityTranslation).where(*of_previous))

        # For entries still awaiting approval, keep the column setting as a
        # proposal. Approval applies it through the same cascade as before.
        if existing.status == "approved" and body.proposed_is_hidden is not None:
            await _cascade_hidden_to_columns(
                db, list(existing.attachments), body.proposed_is_hidden,
                project_id=project_id, model_id=model_id,
            )

        await db.commit()
        return await _reload(db, model_id, new_entry.id, current_user)


@router.post(
    "/{entry_id}/reject",
    response_model=GlossaryEntryResponse,
    dependencies=[require_role("modeler")],
)
async def reject_entry(
    project_id: UUID,
    model_id: UUID,
    entry_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    persona_id: Annotated[UUID | None, Query()] = None,
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> GlossaryEntryResponse:
    """Soft-delete a glossary entry by flipping status to 'rejected'.

    Phase 3 of the semantic-layer plan: the audit trail stays intact so
    rejected proposals can still be surfaced in history views. A rejected
    entry is excluded from the public payload and from gateway description
    lookups, but the row is kept for provenance.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (finding 7: after auth)
        entry = await load_scoped_record(db, GlossaryEntry, entry_id, model_id=model_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="Glossary entry not found")
        if entry.superseded_by is not None:
            raise HTTPException(status_code=409, detail="Entry has been superseded; reload before review.")
        if persona_id is not None or query_scope:
            await _qualify_working_attachments(db, model_id, current_user,
                await _working_entry_attachments(db, [entry]),
                persona_id=persona_id, query_scope=query_scope)
        entry.status = "rejected"
        await db.commit()
        return await _reload(db, model_id, entry_id, current_user)


@router.delete(
    "/{entry_id}",
    status_code=204,
    dependencies=[require_role("modeler")],
)
async def delete_entry(
    project_id: UUID,
    model_id: UUID,
    entry_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    persona_id: Annotated[UUID | None, Query()] = None,
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> Response:
    """Hard-delete a glossary entry and its full version chain.

    Only the latest version (superseded_by IS NULL) can be deleted.
    Removes the entry, all synonyms, all attachments, and every prior
    version linked through superseded_by.  ORM cascade handles child
    rows; we walk the version chain explicitly.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (finding 7: after auth)
        entry = await load_scoped_record(db, GlossaryEntry, entry_id, model_id=model_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="Glossary entry not found")
        if entry.superseded_by is not None:
            raise HTTPException(
                status_code=409,
                detail="Cannot delete a superseded entry; delete the latest version.",
            )

        ids_to_delete: list[UUID] = [entry.id]
        visited: set[UUID] = {entry.id}
        frontier = [entry.id]
        while frontier:
            result = await db.execute(
                select(GlossaryEntry.id)
                .where(GlossaryEntry.model_id == model_id)
                .where(GlossaryEntry.superseded_by.in_(frontier))
            )
            predecessors = [rid for (rid,) in result.all() if rid not in visited]
            ids_to_delete.extend(predecessors)
            visited.update(predecessors)
            frontier = predecessors

        if persona_id is not None or query_scope:
            rows = [await db.get(GlossaryEntry, eid) for eid in ids_to_delete]
            await _qualify_working_attachments(db, model_id, current_user,
                await _working_entry_attachments(db, [row for row in rows if row is not None]),
                persona_id=persona_id, query_scope=query_scope)
        for eid in ids_to_delete:
            e = await db.get(GlossaryEntry, eid)
            if e is not None:
                await db.delete(e)

        await db.commit()
        return Response(status_code=204)


@router.post(
    "/delete-bulk",
    response_model=GlossaryBulkDeleteResponse,
    dependencies=[require_role("modeler")],
)
async def delete_bulk(
    project_id: UUID,
    model_id: UUID,
    body: GlossaryBulkDeleteRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
    persona_id: Annotated[UUID | None, Query()] = None,
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> GlossaryBulkDeleteResponse:
    """Bulk-delete glossary entries by scope.

    scope:
      - all         every entry for the model.
      - heuristic   entries whose latest version source is "heuristic".
      - non_manual  machine-proposed entries NOT yet approved by a human.

    F-018-23: ``non_manual`` previously matched ``source != "user"``, which swept
    away ``llm_approved`` entries (an LLM proposal a human reviewed and approved)
    and approved ``heuristic`` entries — curated content the label "non-manual"
    does not warn about. The scope now deletes only machine-proposed entries
    that are still un-approved (status != "approved" and source != "user"), so a
    human-approved definition is never destroyed by the bulk action.

    Walks each matched entry's version chain (superseded_by) so prior
    versions are removed too, mirroring single-entry delete.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (finding 7: after auth)

        q = (
            select(GlossaryEntry)
            .where(GlossaryEntry.model_id == model_id)
            .where(GlossaryEntry.superseded_by.is_(None))
        )
        if body.scope == "heuristic":
            q = q.where(GlossaryEntry.source == "heuristic")
        elif body.scope == "non_manual":
            q = (
                q.where(GlossaryEntry.source != "user")
                .where(GlossaryEntry.status != "approved")
            )

        if body.entry_ids is not None:
            q = q.where(GlossaryEntry.id.in_(body.entry_ids))
        elif persona_id is not None or query_scope:
            raise HTTPException(status_code=422, detail="Scoped bulk deletion requires explicit entry IDs")
        latest_entries = (await db.execute(q)).scalars().all()
        if body.entry_ids is not None and {entry.id for entry in latest_entries} != set(body.entry_ids):
            raise HTTPException(status_code=409, detail="Selected glossary entries changed; reload before deletion")

        ids_to_delete: list[UUID] = []
        visited: set[UUID] = set()
        for entry in latest_entries:
            if entry.id in visited:
                continue
            visited.add(entry.id)
            ids_to_delete.append(entry.id)
            frontier = [entry.id]
            while frontier:
                result = await db.execute(
                    select(GlossaryEntry.id)
                    .where(GlossaryEntry.model_id == model_id)
                    .where(GlossaryEntry.superseded_by.in_(frontier))
                )
                preds = [rid for (rid,) in result.all() if rid not in visited]
                ids_to_delete.extend(preds)
                visited.update(preds)
                frontier = preds

        if persona_id is not None or query_scope:
            # Historical versions are removed too; qualify the entire affected set.
            rows = [await db.get(GlossaryEntry, eid) for eid in ids_to_delete]
            await _qualify_working_attachments(db, model_id, current_user,
                await _working_entry_attachments(db, [row for row in rows if row is not None]),
                persona_id=persona_id, query_scope=query_scope)
        deleted = 0
        for eid in ids_to_delete:
            e = await db.get(GlossaryEntry, eid)
            if e is not None:
                await db.delete(e)
                deleted += 1

        await db.commit()
        return GlossaryBulkDeleteResponse(deleted_count=deleted)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post(
    "/import",
    dependencies=[require_role("modeler")],
)
async def import_glossary_csv(
    project_id: UUID,
    model_id: UUID,
    payload: GlossaryCsvImportRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> dict[str, Any]:
    """Bulk-import glossary entries from a CSV blob.

    Body shape: `{"csv": "term,description\\nfoo,bar\\n..."}`.
    New terms create approved entries. A current term with the same
    trimmed, case-folded text is skipped, regardless of its review state.
    """
    raw = payload.csv
    if not raw.strip():
        raise HTTPException(status_code=400, detail="CSV is empty.")

    reader = csv.reader(io.StringIO(raw, newline=""), strict=True)
    parsed: list[tuple[str, str]] = []
    errors: list[dict[str, Any]] = []
    try:
        header = [cell.strip().lower() for cell in next(reader, [])]
        if header[:2] != ["term", "description"]:
            raise HTTPException(
                status_code=400,
                detail="First CSV row must be the header 'term,description'.",
            )
        for row_number, row in enumerate(reader, start=1):
            if row_number > 5000:
                raise HTTPException(status_code=413, detail="CSV imports allow at most 5,000 data rows.")
            if not any(cell.strip() for cell in row):
                continue
            if len(row) < 2:
                errors.append({"line": reader.line_num, "error": "Need at least 2 columns."})
                continue
            term, definition = (cell.strip() for cell in row[:2])
            if not term or not definition:
                errors.append({
                    "line": reader.line_num, "error": "term and description must be non-empty.",
                })
            elif len(term) > 255:
                errors.append({"line": reader.line_num, "error": "Term exceeds 255 characters."})
            elif "\x00" in term or "\x00" in definition:
                errors.append({"line": reader.line_num, "error": "Text cannot contain a NUL character."})
            else:
                parsed.append((term, definition))
    except csv.Error as exc:
        raise HTTPException(status_code=400, detail=f"Invalid CSV near line {reader.line_num}: {exc}") from exc

    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        current_terms = await db.scalars(
            select(GlossaryEntry.term).where(
                GlossaryEntry.model_id == model_id,
                GlossaryEntry.superseded_by.is_(None),
            )
        )
        seen = {term.strip().casefold() for term in current_terms}
        author_uuid = _coerce_user_uuid(current_user.user_id)
        created = 0
        for term, definition in parsed:
            key = term.casefold()
            if key in seen:
                continue
            db.add(GlossaryEntry(
                model_id=model_id,
                term=term,
                definition=definition,
                source="user",
                status="approved",
                version=1,
                visibility="show",
                confidence="high",
                created_by=author_uuid,
            ))
            seen.add(key)
            created += 1
        await db.commit()
        return {"created": created, "skipped": len(parsed) - created, "errors": errors}
    raise HTTPException(status_code=500, detail="DB session exhausted")


async def _reload(db, model_id: UUID, entry_id: UUID, current_user: CurrentUser) -> GlossaryEntryResponse:
    """Refetch an entry with synonyms and attachments eagerly loaded."""
    from sqlalchemy.orm import selectinload

    result = await db.execute(
        select(GlossaryEntry)
        .where(GlossaryEntry.id == entry_id, GlossaryEntry.model_id == model_id)
        .options(
            selectinload(GlossaryEntry.synonyms),
            selectinload(GlossaryEntry.attachments),
        )
    )
    entry = result.scalar_one()
    targets = await visible_stored_sample_targets(db, entry.model_id, current_user)
    return _entry_to_response(
        entry, sample_visible=entry_samples_visible(entry, targets),
    )


# ---------------------------------------------------------------------------
# Phase 4 — public glossary distribution
# ---------------------------------------------------------------------------


def _issue_public_token(
    tenant_id: str, model_id: UUID, jti: UUID
) -> str:
    """Sign a long-lived JWT carrying tenant_id, model_id and a unique
    `jti` claim that ties the token back to its row in
    `glossary_share_token`. Revocation flips `revoked_at` on that row and
    the decoder rejects tokens whose `jti` is either missing from the
    registry or marked revoked.
    """
    payload = {
        "purpose": _PUBLIC_TOKEN_PURPOSE,
        "tenant_id": tenant_id,
        "model_id": str(model_id),
        "jti": str(jti),
        "iat": datetime.now(timezone.utc),
        # Long expiry — modeller can revoke or regenerate if it leaks.
        "exp": datetime.now(timezone.utc) + timedelta(days=365),
    }
    return jwt.encode(payload, _settings.JWT_SECRET_KEY, algorithm=_settings.JWT_ALGORITHM)


def _decode_public_token(token: str) -> tuple[str, UUID, UUID]:
    try:
        decoded = jwt.decode(
            token, _settings.JWT_SECRET_KEY, algorithms=[_settings.JWT_ALGORITHM]
        )
    except JWTError as exc:
        raise HTTPException(status_code=404, detail="Invalid or expired token") from exc
    if decoded.get("purpose") != _PUBLIC_TOKEN_PURPOSE:
        raise HTTPException(status_code=404, detail="Token has wrong purpose")
    tenant_id = decoded.get("tenant_id")
    model_id = decoded.get("model_id")
    jti = decoded.get("jti")
    if not tenant_id or not model_id or not jti:
        raise HTTPException(status_code=404, detail="Token payload incomplete")
    try:
        return tenant_id, UUID(model_id), UUID(jti)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="Token payload malformed") from exc


class PublicGlossaryPolicy(BaseModel):
    persona_id: UUID | None
    standalone_clearances: dict[UUID, str]


class PublicGlossaryOption(BaseModel):
    id: UUID
    label: str


class PublicGlossaryStandaloneOption(PublicGlossaryOption):
    definition: str
    # Locale -> translated term and definition, published with the entry.
    translations: dict[str, dict[str, str]]
    clearance: str


class PublicGlossarySettings(PublicGlossaryPolicy):
    audiences: list[PublicGlossaryOption]
    standalone_entries: list[PublicGlossaryStandaloneOption]


def _is_standalone(row: dict) -> bool:
    return all(attachment["target_type"] == "concept" for attachment in row.get("attachments") or [])


def _public_entry_fields(row: dict) -> dict[str, Any]:
    return {
        "term": row["term"],
        "definition": row["definition"],
        "context_notes": row.get("context_notes"),
        "synonyms": [synonym["synonym"] for synonym in row.get("synonyms", [])],
        "version": row["version"],
    }


def _glossary_translations(snapshot: dict, entity_type: str) -> dict[str, dict[str, dict[str, str]]]:
    """Published translations of the deployed model: entity id -> locale -> field -> text."""
    out: dict[str, dict[str, dict[str, str]]] = {}
    for row in published_translations(snapshot.get("entity_translations") or ()):
        if row["entity_type"] == entity_type:
            fields = out.setdefault(str(row["entity_id"]), {}).setdefault(row["locale"], {})
            fields[row["field_name"]] = row["translated_text"]
    return out


def _standalone_clearance(row: dict, translations: dict[str, dict[str, str]] | None) -> str:
    # Imports can preserve an entry ID. Clearance applies to the actual text,
    # in every language that the public page can show.
    content = _public_entry_fields(row)
    content["synonyms"].sort()
    if translations:
        content["translations"] = translations
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


async def _public_glossary_settings(
    db, model: Model,
) -> tuple[PublicGlossarySettings, dict[UUID, str]]:
    personas = (await db.scalars(
        select(Persona).where(Persona.model_id == model.id).order_by(Persona.name),
    )).all()
    entries = []
    translations = {}
    if model.deployed_version_id:
        catalogue = await deployed_family(db, model_id=model.id, family="glossary_entries")
        entries = _published_entries(catalogue, set())
        translations = _glossary_translations(catalogue.snapshot, "glossary_entry")
    clearances = {UUID(row["id"]): _standalone_clearance(row, translations.get(row["id"])) for row in entries}
    stored_clearances = model.public_glossary_policy.get("standalone_clearances", {})
    settings = PublicGlossarySettings(
        persona_id=model.public_glossary_policy.get("persona_id"),
        standalone_clearances={entry_id: digest for entry_id, digest in clearances.items()
                               if stored_clearances.get(str(entry_id)) == digest},
        audiences=[PublicGlossaryOption(id=p.id, label=p.name) for p in personas if not widens_visibility(p)],
        standalone_entries=[
            PublicGlossaryStandaloneOption(
                id=row["id"], label=row["term"], definition=row["definition"],
                translations=translations.get(row["id"], {}),
                clearance=clearances[UUID(row["id"])],
            )
            for row in entries
        ],
    )
    return settings, clearances


@router.get("/share/policy", response_model=PublicGlossarySettings, dependencies=[require_role("admin")])
async def get_public_glossary_policy(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PublicGlossarySettings:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        settings, _ = await _public_glossary_settings(db, model)
        return settings


@router.put("/share/policy", response_model=PublicGlossaryPolicy, dependencies=[require_role("admin")])
async def set_public_glossary_policy(
    project_id: UUID,
    model_id: UUID,
    body: PublicGlossaryPolicy,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> PublicGlossaryPolicy:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        await db.refresh(model)
        settings, clearances = await _public_glossary_settings(db, model)
        if body.persona_id and body.persona_id not in {option.id for option in settings.audiences}:
            raise HTTPException(status_code=422, detail="Choose a business persona from this model")
        if any(clearances.get(entry_id) != digest for entry_id, digest in body.standalone_clearances.items()):
            raise HTTPException(status_code=422, detail="Reload the policy and choose from the current standalone definitions")
        policy = body.model_dump(mode="json")
        await audit_required(
            db, action="glossary.share_policy.update", severity="critical",
            actor_email=current_user.email, target_type="model", target_id=model_id,
            detail={"previous": model.public_glossary_policy, "policy": policy},
        )
        model.public_glossary_policy = policy
        await db.commit()
        return body


async def _issue_share_token_in_session(
    db: Any,
    *,
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser,
) -> UUID:
    """Register one share token without committing or emitting a webhook.

    The caller owns the transaction and must already hold the model lock. This
    session-owned primitive lets regeneration revoke and issue as one atomic
    state transition while standalone issue keeps its existing boundary.
    """
    jti = _uuid.uuid4()
    db.add(
        GlossaryShareToken(
            id=jti,
            model_id=model_id,
            created_by=_coerce_user_uuid(current_user.user_id),
        )
    )
    # F-022-01/F-022-02: minting a public share token creates a standalone
    # access credential for the glossary. Record it fail-closed so a leaked
    # or unexplained share link can always be traced to its issuer.
    await audit_required(
        db, action="glossary.share_token.issue", severity="critical",
        actor_email=current_user.email,
        target_type="model", target_id=model_id,
        detail={"token_id": str(jti), "project_id": str(project_id)},
    )
    return jti


async def _revoke_share_tokens_in_session(
    db: Any,
    *,
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser,
) -> int:
    """Revoke active share tokens without committing or emitting a webhook.

    The caller owns the transaction and must already hold the model lock. The
    ownership check remains in each public route, before the lock, so a caller
    cannot contend for another model's lock before authorization is established.
    """
    result = await db.execute(
        select(GlossaryShareToken)
        .where(GlossaryShareToken.model_id == model_id)
        .where(GlossaryShareToken.revoked_at.is_(None))
    )
    rows = result.scalars().all()
    now = datetime.now(timezone.utc)
    for row in rows:
        row.revoked_at = now
    # F-022-01/F-022-02: revoking share tokens changes who can reach the
    # public glossary. Record it fail-closed with the count revoked.
    await audit_required(
        db, action="glossary.share_token.revoke", severity="warn",
        actor_email=current_user.email,
        target_type="model", target_id=model_id,
        detail={
            "revoked_count": len(rows),
            "token_ids": [str(r.id) for r in rows],
            "project_id": str(project_id),
        },
    )
    return len(rows)


@router.post("/share", dependencies=[require_role("modeler")])
async def issue_share_token(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> dict[str, str]:
    """Issue a tokenized share link for the public glossary HTML page.

    The frontend route `/g/<token>` is what gets shared with non-technical
    co-workers; that page is served by the frontend nginx and fetches the
    JSON payload from `/api/v1/glossary/public/<token>`.

    Each issued token is registered in `glossary_share_token` so it can
    be revoked or regenerated later.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-9602: serialize share lifecycle per model
        jti = await _issue_share_token_in_session(
            db,
            project_id=project_id,
            model_id=model_id,
            current_user=current_user,
        )
        await db.commit()
        token = _issue_public_token(current_user.tenant_id, model_id, jti)
        await emit_webhook(current_user.tenant_id, "glossary.share_token.issue", {
            "model_id": str(model_id),
            "token_id": str(jti),
            "actor": current_user.email,
        })
        return {"token": token, "frontend_path": f"/g/{token}"}


@router.post("/share/revoke", dependencies=[require_role("modeler")])
async def revoke_share_tokens(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> dict[str, int]:
    """Revoke every active share token for this model.

    Phase 4 of the semantic-layer plan — the token is the only auth, so
    a clean revocation path is mandatory. The caller flips `revoked_at`
    on every live row; any `/g/<token>` request bound to those rows
    starts returning 404 immediately.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-9602: serialize share lifecycle per model
        revoked_count = await _revoke_share_tokens_in_session(
            db,
            project_id=project_id,
            model_id=model_id,
            current_user=current_user,
        )
        await db.commit()
        await emit_webhook(current_user.tenant_id, "glossary.share_token.revoke", {
            "model_id": str(model_id),
            "revoked_count": revoked_count,
            "actor": current_user.email,
        })
        return {"revoked_count": revoked_count}


@router.post("/share/regenerate", dependencies=[require_role("modeler")])
async def regenerate_share_token(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> dict[str, str]:
    """Revoke every outstanding token and issue a fresh one in a single
    call. Phase 4 of the semantic-layer plan — the "regenerate" button
    on the glossary panel maps to this endpoint.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-9602: revoke + issue are one locked transaction
        revoked_count = await _revoke_share_tokens_in_session(
            db,
            project_id=project_id,
            model_id=model_id,
            current_user=current_user,
        )
        jti = await _issue_share_token_in_session(
            db,
            project_id=project_id,
            model_id=model_id,
            current_user=current_user,
        )
        await db.commit()
        token = _issue_public_token(current_user.tenant_id, model_id, jti)
        # Both events are emitted only after the combined state transition is
        # durable. Preserve the existing revoke-then-issue event order.
        await emit_webhook(current_user.tenant_id, "glossary.share_token.revoke", {
            "model_id": str(model_id),
            "revoked_count": revoked_count,
            "actor": current_user.email,
        })
        await emit_webhook(current_user.tenant_id, "glossary.share_token.issue", {
            "model_id": str(model_id),
            "token_id": str(jti),
            "actor": current_user.email,
        })
        return {"token": token, "frontend_path": f"/g/{token}"}


def _public_glossary_rate_limit(request: Request) -> None:
    """Bug-7249: cap unauthenticated share-link reads per client address.

    The public routes carry no user identity (the share token is the only
    credential), and model-service attaches its platform limiter in login-only
    mode, so without this a caller could hammer the tenant database through a
    share link. Keyed on the real client address (``client_address`` resolves
    it behind the trusted proxy), counted in the bounded shared action-quota
    store. Config-driven; 0 disables the cap.
    """
    per_min = int(system_snapshot_get("rate_limit.public_glossary_per_minute"))
    if per_min > 0 and not consume_action_quota(
        "glossary.public", client_address(request), limit=f"{per_min}/minute",
    ):
        retry_after = str(int(system_snapshot_get("rate_limit.retry_after_seconds")))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests for this shared glossary. Try again shortly.",
            headers={"Retry-After": retry_after},
        )


# A second router with a different prefix for the public, no-auth endpoints.
public_router = APIRouter(
    prefix="/glossary/public",
    tags=["glossary-public"],
    dependencies=[Depends(_public_glossary_rate_limit)],
)


async def _build_public_payload(token: str, locale: str | None = None) -> dict[str, Any]:
    """Use one governed audience and clearance policy for every public format.

    Text without a published translation in ``locale`` stays in the original language.
    """
    tenant_id, model_id, jti = _decode_public_token(token)
    async for db in get_tenant_db(tenant_id):
        active_share = await db.scalar(select(GlossaryShareToken.id).where(
            GlossaryShareToken.id == jti,
            GlossaryShareToken.model_id == model_id,
            GlossaryShareToken.revoked_at.is_(None),
        ))
        if active_share is None:
            raise HTTPException(status_code=404, detail="Invalid or revoked token")
        model = await db.get(Model, model_id)
        if model is None or model.deployed_version_id is None:
            raise HTTPException(status_code=404, detail="Model not found")

        catalogue = await deployed_family(db, model_id=model_id, family="glossary_entries")
        persona_id = model.public_glossary_policy.get("persona_id")
        clearances = model.public_glossary_policy.get("standalone_clearances", {})
        targets = set()
        if persona_id and catalogue.rows:
            surface = await public_glossary_field_surface(
                model_id, tenant_id, UUID(persona_id), catalogue.deployed_version_id,
            )
            targets = {
                (row["kind"], row["id"]) for row in surface["targets"] if row["status"] == "available"
            } & _snapshot_attachment_fields(catalogue.snapshot).keys()
        translations = _glossary_translations(catalogue.snapshot, "glossary_entry")
        entries = [
            row for row in _published_entries(catalogue, targets)
            if not _is_standalone(row)
            or clearances.get(row["id"]) == _standalone_clearance(row, translations.get(row["id"]))
        ]
        published_model = {
            **(catalogue.snapshot.get("model") or {}),
            **_glossary_translations(catalogue.snapshot, "model").get(str(model_id), {}).get(locale, {}),
        }

        # Bug-7957: the public payload is served to unauthenticated
        # share-link holders. Return ONLY what the public page renders:
        # model display context (display_name, slug, description), the
        # languages the shown entries are translated into and
        # approved glossary text (term, definition, context, synonyms,
        # version, timestamp and AI-assisted provenance). Internal object
        # IDs have no business meaning on this surface.
        return {
            "model": {
                "display_name": published_model.get("display_name") or "",
                "slug": published_model.get("slug") or "",
                "description": published_model.get("description"),
            },
            "locales": sorted({code for e in entries for code in translations.get(e["id"], {})}),
            "entries": [
                {
                    **_public_entry_fields(e),
                    **translations.get(e["id"], {}).get(locale, {}),
                    "updated_at": catalogue.published_at.isoformat(),
                    "ai_assisted": e.get("source") in ("llm", "llm_approved"),
                }
                for e in entries
            ],
        }


@public_router.get("/{token}")
async def public_glossary_json(token: str, response: Response, locale: str | None = None) -> dict[str, Any]:
    response.headers.update(_PUBLIC_CACHE_HEADERS)
    return await _build_public_payload(token, locale)


_AI_GLOSSARY_PROVENANCE = "AI-assisted draft, approved by a person"


@public_router.get("/{token}/download.csv")
async def public_glossary_csv(token: str, locale: str | None = None) -> Response:
    payload = await _build_public_payload(token, locale)
    buf = io.StringIO()
    buf.write("\ufeff")  # Without this mark Excel misreads accented text.
    writer = csv.writer(buf)
    writer.writerow(["term", "definition", "synonyms", "context_notes", "version", "updated_at", "provenance"])
    for e in payload["entries"]:
        writer.writerow(
            [
                _formula_guard(e["term"]),
                _formula_guard(e["definition"]),
                _formula_guard("; ".join(e["synonyms"])),
                _formula_guard(e["context_notes"] or ""),
                e["version"],
                e["updated_at"],
                _AI_GLOSSARY_PROVENANCE if e["ai_assisted"] else "",
            ]
        )
    filename = f"{payload['model']['slug']}-glossary.csv"
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={**_PUBLIC_CACHE_HEADERS, "Content-Disposition": f'attachment; filename="{filename}"'},
    )


@public_router.get("/{token}/download.xlsx")
async def public_glossary_xlsx(token: str, locale: str | None = None) -> StreamingResponse:
    payload = await _build_public_payload(token, locale)
    try:
        from openpyxl import Workbook
    except ImportError as exc:
        # Bug-7246 (CF-018-DS-F018H2): openpyxl is an optional dependency.
        # Return 503 (service unavailable) instead of 500 so the caller
        # gets a clear feature-unavailable signal, not a crash.
        logger.warning("XLSX export unavailable: openpyxl not installed")
        raise HTTPException(
            status_code=503,
            detail="XLSX export is not available in this deployment (openpyxl not installed).",
        ) from exc

    wb = Workbook()
    ws = wb.active
    ws.title = "Glossary"
    ws.append(["Term", "Definition", "Synonyms", "Context", "Version", "Updated", "Provenance"])
    for e in payload["entries"]:
        ws.append(
            [
                _formula_guard(e["term"]),
                _formula_guard(e["definition"]),
                _formula_guard("; ".join(e["synonyms"])),
                _formula_guard(e["context_notes"] or ""),
                e["version"],
                e["updated_at"],
                _AI_GLOSSARY_PROVENANCE if e["ai_assisted"] else "",
            ]
        )
    for col_letter, width in (("A", 24), ("B", 60), ("C", 30), ("D", 40), ("E", 8), ("F", 24), ("G", 42)):
        ws.column_dimensions[col_letter].width = width

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"{payload['model']['slug']}-glossary.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={**_PUBLIC_CACHE_HEADERS, "Content-Disposition": f'attachment; filename="{filename}"'},
    )


@public_router.get("/{token}/download.pdf")
async def public_glossary_pdf(token: str, locale: str | None = None) -> StreamingResponse:
    """Printable A4 glossary with the layout of the HTML page."""
    payload = await _build_public_payload(token, locale)

    try:
        document = await asyncio.to_thread(build_glossary_pdf, payload, ai_note=_AI_GLOSSARY_PROVENANCE)
    except ImportError as exc:
        # Bug-7246 (CF-018-DS-F018H2): reportlab is an optional dependency.
        # Return 503 (service unavailable) instead of 500.
        logger.warning("PDF export unavailable: reportlab not installed")
        raise HTTPException(
            status_code=503,
            detail="PDF export is not available in this deployment (reportlab not installed).",
        ) from exc

    filename = f"{payload['model']['slug']}-glossary.pdf"
    return StreamingResponse(
        io.BytesIO(document),
        media_type="application/pdf",
        headers={**_PUBLIC_CACHE_HEADERS, "Content-Disposition": f'attachment; filename="{filename}"'},
    )
