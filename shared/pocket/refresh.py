"""Shared refresh/drop helpers for pocket tables."""
from __future__ import annotations

from collections.abc import Awaitable, Callable

import html
import logging
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import httpx

from shared.artifact_version_gate import serving_pair
from shared.saved_result_as_of import apply_proven_as_of_watermark
from shared.source_snapshot import SourceMoment, prove_historical_read_tables, read_source_clock
from shared.artifact_table_name import new_artifact_table_name
from shared.auth.service_principal import (
    BUILD_SERVICE_ROLE, SCOPE_POCKET_REFRESH, create_service_access_token,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import ObjectDeletedError

from shared.aggregate_connection import is_same_database, resolve_source_connection
from shared.aggregate_round_trip import RoundTripCheck, check_cross_database_build
from shared.artifact_build_binding import apply_build_binding, capture_build_binding
from shared.artifact_location import (
    quoted_artifact_table as _quoted_table_ref,
    stored_target_location,
    stored_target_schema,
)
from shared.artifact_incremental_gate import full_rebuild_required
from shared.artifact_target_binding import (
    ArtifactTargetBuildBinding,
    apply_target_build_binding,
    capture_source_build_binding,
    capture_target_build_binding,
    has_current_function_semantics,
    record_current_function_semantics,
    freeze_source_execution_connection,
    freeze_target_execution_connection,
    prove_target_cleanup_connection,
)
from shared.connection_scope import (
    CrossProjectConnectionError,
    resolve_endpoint_connection_for_model,
)
from shared.config.resolver import get_setting
from shared.config.settings import get_settings
from shared.db.session import SystemSessionLocal
from shared.db.session import isolated_tenant_session as _isolated_tenant_session
from shared.config.source_db import (
    resolve_aggregate_target_defaults,
    resolve_target_schema,
)
from shared.connector_qualify import quote_identifier, quote_table_ref
from shared.db.models import DataTarget, Model, PhysicalCleanupTask, PocketDefinition, PocketRefreshRun, ProjectConnection
from shared.db.model_lock import acquire_model_definition_lock
from shared.physical_cleanup import (
    REFRESH_CANDIDATE, REFRESH_SUPERSEDED, refresh_table_cleanup_location, schedule_table_physical_cleanup,
)
from shared.model_refresh_epoch import bump_data_epoch
from shared.source_updates import (
    assert_source_update_current,
    register_source_update_build,
    complete_source_update,
    physical_source_tables,
)
from shared.pocket_refresh_lock import (
    PocketRefreshInFlightError,
    pocket_refresh_lock,
)
from shared.pocket.budget import (
    POCKET_USAGE_UNKNOWN_REASON,
    PocketBudgetExceededError,
    PocketBudgetUsageUnknownError,
    current_pocket_usage,
    require_measured_usage,
    resolve_effective_budget,
)
from shared.pocket.incremental import (
    POCKET_RUN_STATUS_COMPLETED,
    build_identity_delete_sql,
    build_insert_from_delta_sql,
    build_key_count_sql,
    build_key_integrity_probe_sql,
    build_key_scan_sql,
    build_orphan_delete_sql,
    build_unreconciled_key_probe_sql,
    build_window_expression,
    resolve_incremental_watermark_coverage,
    resolve_incremental_window_start,
    resolve_row_identity_candidates,
    usable_identity_columns,
    window_elapsed_seconds,
)
from shared.pocket.refresh_guard import (
    POCKET_STATUS_FRESH,
    POCKET_STATUS_INVALIDATING,
    POCKET_STATUS_STALE,
    read_committed_pocket_status,
    read_pocket_finalization_state,
    resolve_pocket_serving_refusal,
)
from shared.semantic.build_join_keys import BuildJoinKeys
from shared.pocket.row_manifest import (
    clear_pocket_row_manifest,
    write_pocket_row_manifest,
)
from shared.pocket.structure import (
    collect_pocket_structure_violations,
    unsupported_pocket_combo_reason,
    POCKET_TARGET_CONNECTORS as _POCKET_TARGET_CONNECTORS,
)
from shared.staging_types import batches_with_declared_types, infer_col_types as _infer_col_types
from shared.governed_router import explain_source_query
from shared.schemas.connection_type import normalize_connection_type
from shared.semantic.materialization_plan import (
    execute_materialization_statements,
    render_materialization_ctas,
    render_materialization_statement,
    supports,
    translates_canonical_sql,
)
from shared.source_executor import (
    ensure_target_schema,
    execute_source_ddl,
    execute_source_sql_scalar,
    open_source_connection,
    resolve_connector_type,
    stream_to_staging_table,
    table_storage_bytes,
)

logger = logging.getLogger(__name__)


class RouterUnavailableError(RuntimeError):
    """Pocket validation has no verdict because the router could not answer."""

# ``POCKET_STATUS_FRESH`` (the one status the pocket matcher serves) and
# ``POCKET_STATUS_STALE`` are imported from ``shared.pocket.refresh_guard``, which
# owns the finalisation decision that writes them (Bug-8807). They are used
# throughout this module; no other module imports them from here — every
# consumer takes them from ``refresh_guard``.

# Refresh modes that MAY take the incremental delta path. Every other mode
# ("full", "manual", "create") always re-materialises the whole table.
_INCREMENTAL_REFRESH_MODES = frozenset({"incremental", "scheduled"})

_settings = get_settings()


@dataclass(frozen=True)
class PocketBuildState:
    """Immutable snapshot of the inputs the incremental-vs-full decision needs.

    Bug-8431: captured inside the refresh lock BEFORE ``refresh_pocket_definition``
    overwrites ``pocket.status`` with ``"invalidating"``. Reading ``pocket.status``
    at the point the branch is actually taken would always observe
    ``"invalidating"`` and make the staleness limb of the guard meaningless — it
    would either fire on every run or (if inverted) never fire at all. Plain
    scalars, not the ORM row, so no later mutation, commit, or session expiry can
    change what the decision was based on.
    """

    entry_status: str | None
    built_for_version_id: Any | None
    built_for_epoch: Any | None
    deployed_version_id: Any | None
    deploy_epoch: Any | None


def should_refresh_incrementally(
    *,
    incremental_column: str | None,
    refresh_mode: str,
    table_exists: bool,
    build_state: PocketBuildState,
    window_start: datetime | None,
    watermark_coverage_proven: bool = False,
) -> bool:
    """The CONTROL-PLANE decision point for pocket incremental vs full rebuild.

    Returns True only when a partial DELETE/INSERT over the delta window is
    a SOUND way to bring the cached table up to date:

    * the pocket declares a watermark column, and
    * the caller asked for a mode that permits an incremental leg, and
    * a physical table already exists to patch, and
    * the pocket entered this build in the only status the matcher serves, and
    * the runtime matcher does not currently refuse the artifact, and
    * the delta window can be anchored to this pocket's own last COMPLETED
      refresh run (Bug-8700).
    * the configured watermark covers every model table in the captured
      deployed snapshot that contributes to the pocket (Bug-8745). The current
      single-column metadata proves this only for a one-table snapshot; all
      joined snapshots fail closed to FULL.

    Everything decidable from control-plane state lives here. Two further
    preconditions are decidable only against the TARGET DATABASE and are
    evaluated by ``_refresh_same_db`` immediately before the leg runs: the
    cached table must expose a usable row-identity key (Bug-8699,
    ``shared.pocket.incremental.usable_identity_columns``) and that key must
    actually be unique and non-NULL in the rows on disk. Both degrade to a full
    rebuild, so "this returned True" means "no control-plane reason to refuse",
    never "the leg will definitely run".

    ``window_start`` of None is Bug-8700's fail-closed case: with no completed
    run to anchor to there is no window that provably covers everything changed
    since the cache was last correct, and the old ``NOW() - lookback`` fallback
    is exactly the wall-clock window that silently dropped rows.

    The last two conditions are Bug-8431. ``services/scheduler/src/jobs/pocket_refresh.py``
    dispatches EVERY swept pocket — including ``stale``, ``failed`` and recovered
    ``invalidating`` ones — as ``refresh_mode="scheduled"``, so without it a pocket
    that a deploy staled (measure semantics changed, shape unchanged) was patched
    over only the last N hours, stamped with the NEW deployed pointer, and flipped
    back to ``fresh``. ``artifact_built_for_current`` then accepted it and the
    matcher served a table mixing old-definition and new-definition rows.

    The refusal predicate is the SAME one the aggregate incremental path uses
    (``shared.artifact_incremental_gate``), so the two families cannot drift.

    The standalone ``entry_status`` check ahead of it is a pocket-specific
    TIGHTENING layered on top of that shared rule, not a competing encoding of
    it. ``full_rebuild_required`` short-circuits when the model is undeployed —
    the aggregate guard's exact semantics, preserved deliberately — which would
    otherwise let a ``stale``/``failed``/``invalidating`` pocket of an undeployed
    model be patched, leaving a physically mixed table on disk labelled
    ``fresh``. That is not a wrong number (the binder 409s every query against an
    undeployed model, and the build stamps a NULL binding the version gate
    refuses the moment the model IS deployed), but ``failed`` in particular can
    mean a previous run left the table half-mutated, and a cache the operator is
    shown as ``fresh`` should not silently be one. One line removes the only
    fail-open shape in the predicate; the aggregate side is untouched because it
    has no equivalent reachable path.
    """
    if not incremental_column:
        return False
    if refresh_mode not in _INCREMENTAL_REFRESH_MODES:
        return False
    if not table_exists:
        return False
    if window_start is None:
        return False
    if not watermark_coverage_proven:
        return False
    if build_state.entry_status != POCKET_STATUS_FRESH:
        return False
    # ``artifact_is_stale`` below is REDUNDANT BY CONSTRUCTION — the line above
    # has already returned for every non-fresh pocket, so it is always False
    # here. It is passed anyway, deliberately: if the standalone check is ever
    # moved or narrowed, the shared predicate still evaluates the staleness limb
    # rather than silently losing it. Do NOT "simplify" by deleting the
    # standalone check because this argument looks like it covers the case — it
    # does not, because ``full_rebuild_required`` short-circuits on an undeployed
    # model (round-2 review finding 2; two tests pin this).
    if full_rebuild_required(
        artifact_is_stale=(build_state.entry_status != POCKET_STATUS_FRESH),
        built_for_version_id=build_state.built_for_version_id,
        built_for_epoch=build_state.built_for_epoch,
        deployed_version_id=build_state.deployed_version_id,
        deploy_epoch=build_state.deploy_epoch,
    ):
        return False
    return True


class PocketCreatorAccessRevokedError(ValueError):
    """The router refused a pocket column on the creator's current persona."""


class PocketMaxRowsExceededError(ValueError):
    """Raised when a pocket's ACTUAL materialised row count exceeds the
    ``pocket.max_rows`` ceiling.

    Bug-6110: the optimizer candidate analyzer only screens the *estimated*
    average rows of the recurring query. A build can still exceed the ceiling
    (data skew/growth, a wider predicate slice than the sampled misses), so the
    ceiling must also be enforced against the real cached cardinality at
    admission. The oversized table is evicted and the pocket marked failed so it
    never enters the matcher pool.
    """


def _mint_service_token(tenant_id: str, creator_id: object | None = None) -> str:
    """Mint a signed build context; the router resolves the live creator."""
    return create_service_access_token(
        principal="pocket-refresh",
        tenant_id=tenant_id,
        role=BUILD_SERVICE_ROLE,
        ttl_minutes=5,
        scopes=[SCOPE_POCKET_REFRESH],
        pocket_creator_context=True,
        pocket_creator_id=creator_id,
    )


async def _get_rewritten_sql(
    model_id: object, defining_sql: str, bearer_token: str, *,
    fact_group_id: object | None = None,
    population_sink: dict | None = None,
    column_identity_sink: list[dict[str, str]] | None = None,
    compile_evidence: dict | None = None,
    historical_read_as_of: SourceMoment | None = None,
    historical_read_sink: dict | None = None,
) -> str:
    """Compile a pocket through the governed source route."""
    body = {
        "model_id": str(model_id), "raw_query": defining_sql,
        "protocol": "jdbc", "dialect": "postgres",
        "client_kind": "maintenance", "force_route": "source",
    }
    if fact_group_id is not None:
        body["fact_group_id"] = str(fact_group_id)
    if historical_read_as_of is not None:
        body.update(historical_read_as_of.compile_fields())
    result = await explain_source_query(
        body, bearer_token, router_url=_settings.QUERY_ROUTER_URL,
        route_error=lambda route: ValueError(
            "Pocket refresh requires a source route; the query router "
            "returned a saved-result route or did not prove its route."
        ),
        security_error=None,
        return_data=True,
    )
    population = result.get("pocket_population")
    if not isinstance(population, dict) or not isinstance(population.get("proven"), bool) or not isinstance(population.get("predicates"), list):
        raise ValueError("Query router did not report the pocket's effective population")
    if population_sink is not None:
        population_sink.update(population)
    if column_identity_sink is not None:
        column_identity_sink.extend(result.get("pocket_output_source_columns") or [])
    if compile_evidence is not None:
        compile_evidence["function_semantics_version"] = result.get("pocket_function_semantics_version")
        compile_evidence["keys"] = BuildJoinKeys(result.get("materialization_key_checks") or [])
    if historical_read_sink is not None:
        historical_read_sink["applied"] = bool(result.get("historical_read_applied"))
        historical_read_sink["tables"] = result.get("historical_read_tables")
    return result["rewritten_query"]



async def creator_population(
    model_id: object, defining_sql: str, *, tenant_id: str,
    fact_group_id: object | None = None, creator_id: object | None = None,
) -> dict:
    """The population filters a build of ``defining_sql`` would add for its
    creator (default filters and row security), from the same governed
    compile a refresh uses. Nothing is executed. Returns the router's
    ``{"proven": bool, "predicates": [...]}`` record."""
    if not tenant_id:
        raise ValueError("The pocket creator population requires the owning tenant context")
    population: dict = {}
    await _get_rewritten_sql(
        model_id, defining_sql, _mint_service_token(tenant_id, creator_id),
        population_sink=population,
        **({"fact_group_id": fact_group_id} if fact_group_id is not None else {}),
    )
    return population


def _resolve_target_schema(pocket: PocketDefinition, target: DataTarget) -> str:
    return stored_target_schema(pocket.target_schema, target.config)


def _resolve_target_location(pocket: PocketDefinition, target: DataTarget) -> tuple[str, str]:
    return stored_target_location(
        pocket.target_schema, pocket.physical_table_name, target.config,
    )


def _quote_ident(name: str, connector: str = "postgresql") -> str:
    ident = (name or "").strip()
    if not ident:
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    return quote_identifier(connector, ident)


def router_validation_body(data: object) -> dict:
    """Return a ``/validate`` body whose consumed fields have the expected shape.

    Bug-11483: a 200 whose JSON is not an object, or whose ``errors`` /
    ``from_tables`` are not lists of strings, carries no verdict. Raising a
    bare ``AttributeError``/``TypeError`` would escape the caller's
    ``RouterUnavailableError`` handler and leave a queued run unsettled.

    Bug-11570/Bug-11675/Bug-11749: the pocket LIMIT, OFFSET and DISTINCT
    refusals trust the parser's ``limit``, ``offset`` and ``has_distinct``
    values. A router that predates a field omits it, which must not read as
    "absent" during a mixed-version rollout; it is "unknown, retry".
    """
    if not isinstance(data, dict):
        raise RouterUnavailableError(
            f"router returned a non-object validation body ({type(data).__name__})"
        )
    error_type = data.get("error_type")
    if error_type is not None and not isinstance(error_type, str):
        raise RouterUnavailableError("router returned a malformed validation error type")
    for field in ("errors", "from_tables"):
        value = data.get(field)
        if value is not None and not (
            isinstance(value, list) and all(isinstance(v, str) for v in value)
        ):
            raise RouterUnavailableError(
                f"router returned a malformed validation field {field!r}"
            )
    if data.get("ok"):
        missing = [f for f in ("limit", "offset", "has_distinct") if f not in data]
        if missing:
            raise RouterUnavailableError(
                "query router did not report the parsed LIMIT, OFFSET or DISTINCT "
                f"fields ({', '.join(missing)}); upgrade the query router"
            )
    return data


async def _validate_pocket_via_router(
    model_id: object,
    defining_sql: str,
    bearer_token: str,
    model_slug: str = "",
    *, fact_group_id: object | None = None,
) -> str | None:
    """Call the query-router /validate endpoint to check pocket SQL.

    Returns None if valid, or a human-readable reason string.

    F-005-03: this is the single chokepoint every non-API writer goes through
    (optimizer auto-create + scheduled refresh). It enforces the FULL pocket
    model-subset grammar via ``shared.pocket.structure`` — not just the
    unresolvable-WHERE / complex-SQL legs — so an aggregate, a projection, or a
    multi-table-join pocket can never be materialised by the optimizer path,
    closing the gap where the model-subset grammar lived only in the
    model-service API.
    """
    url = f"{_settings.QUERY_ROUTER_URL}/api/v1/validate"
    headers = {"Authorization": f"Bearer {bearer_token}"}
    body = {
        "model_id": str(model_id),
        "raw_query": defining_sql,
        "protocol": "jdbc",
        "dialect": "postgres",
    }
    if fact_group_id is not None:
        body["fact_group_id"] = str(fact_group_id)
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(url, json=body, headers=headers)
            if not 200 <= resp.status_code < 300:
                raise RouterUnavailableError(f"router returned HTTP {resp.status_code}")
            data = router_validation_body(resp.json())
            if not isinstance(data.get("ok"), bool):
                raise RouterUnavailableError("router did not return a validation verdict")
            if not data["ok"]:
                if data.get("error_type") == "deployed_snapshot_unavailable":
                    raise RouterUnavailableError("router could not validate the pocket against the model")
                errors = data.get("errors") or []
                if data.get("error_type") == "pocket_creator_access_revoked":
                    raise PocketCreatorAccessRevokedError(
                        "; ".join(errors) if errors else "Pocket creator lost access to a column"
                    )
                return "; ".join(errors) if errors else "Pocket SQL validation failed"
            violations = collect_pocket_structure_violations(data, model_slug)
            if violations:
                # Fail closed: the cached table would not be the model row-subset
                # the matcher assumes, so the only safe outcome is to refuse
                # materialisation (the caller marks the pocket failed /
                # non-routable rather than serving shape-wrong rows).
                return "; ".join(v.message for v in violations)
            return None
    except PocketCreatorAccessRevokedError:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise RouterUnavailableError(f"{type(exc).__name__}: {exc}") from exc


async def _table_columns_via(sc, schema: str, table: str) -> list[tuple[str, str]]:
    """``(name, data_type)`` for the cached table's columns, in ORDINAL order.

    Bug-8699: the only branch-independent record of what a pocket table exposes
    (the same reasoning ``shared/pocket/row_manifest.py`` documents). The
    identity key the incremental DELETE matches on must be present here
    verbatim, never assumed from model metadata.

    Ordered, not a set, because the write-back also needs it: an explicit
    by-name column list is what stops a positional ``SELECT *`` INSERT from
    silently shifting every value one column across.

    The DATA TYPE is read in the same round trip because the delta's window
    expression depends on the watermark column's type (a DATE has no time part,
    so the window has to be truncated to a day boundary or it excludes rows on
    the boundary day). The cache is a CTAS of the same SELECT the delta is
    derived from, so the cached column's type IS the source expression's type.
    """
    rows = await sc.fetch(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = $1 AND table_name = $2 "
        "ORDER BY ordinal_position",
        schema, table,
    )
    return [
        (str(r["column_name"]), str(r.get("data_type") or ""))
        for r in (rows or [])
        if isinstance(r, dict) and r.get("column_name")
    ]


async def _table_exists_via(sc, schema: str, table: str) -> bool:
    row = await sc.fetch_one(
        "SELECT EXISTS ("
        "  SELECT 1 FROM information_schema.tables"
        "  WHERE table_schema = $1 AND table_name = $2"
        ") AS exists",
        schema, table,
    )
    return bool(row and row.get("exists"))



async def _notify_pocket_refresh_failure(
    tenant_id: str | None, pocket: PocketDefinition, error_text: str,
) -> None:
    """Bug-8114: mirror the aggregate refresh failure alerting contract
    (``scheduler/src/jobs/full_refresh.py``, the ``except Exception as exc:``
    block around its ``record_alert``/``dispatch_alert`` calls) for a pocket
    refresh failure — the in-app ``ModelAlert`` (Model Health tab) AND the
    outbound notification-channel dispatch.

    Called from EVERY failure-exit point of ``refresh_pocket_definition``
    (query-validation, connector-combo mismatch, credential/build-binding
    capture, and the terminal materialisation except) so an operator sees
    the same signal regardless of which stage failed.

    B-02 (transactional safety): the caller has ALREADY committed the
    authoritative ``run``/``pocket`` failure state before invoking this, and
    both halves below run on their OWN isolated short-lived tenant session (see
    ``_isolated_tenant_session``), never the shared refresh session. Alerting
    therefore can never fail, roll back, prematurely commit, or otherwise alter
    the refresh outcome, and can never leave the shared sweep session unusable
    for the next pocket — even though ``dispatch_alert`` swallows its own DB
    failures. The two halves are independent best-effort units, mirroring the
    aggregate contract.
    """
    if not tenant_id:
        # No tenant identity to open an isolated session — skip rather than
        # borrow the shared refresh session (which the whole design avoids).
        # Production callers always pass tenant_id; this is a defensive guard.
        logger.warning(
            "Pocket %s: no tenant_id available; skipping best-effort refresh-"
            "failure alert", getattr(pocket, "id", None),
        )
        return

    # Half 1 — in-app ModelAlert (Model Health tab) on an isolated session.
    try:
        from shared.semantic.model_alerts import (
            CATEGORY_REFRESH_FAILURE,
            OBJECT_POCKET,
            SEVERITY_ERROR,
            record_alert,
        )

        async with _isolated_tenant_session(tenant_id) as alert_db:
            await record_alert(
                alert_db,
                model_id=pocket.model_id,
                severity=SEVERITY_ERROR,
                category=CATEGORY_REFRESH_FAILURE,
                title=f"Pocket refresh failed: {pocket.physical_table_name}",
                detail=error_text[:1000],
                related_object_type=OBJECT_POCKET,
                related_object_id=pocket.id,
            )
            await alert_db.commit()
    except Exception as alert_exc:  # pragma: no cover - defensive
        logger.warning(
            "Alert recording failed for pocket %s: %s", pocket.id, alert_exc,
        )

    # Half 2 — outbound notification dispatch on its OWN isolated session.
    try:
        from shared.alerting.dispatcher import dispatch_alert
        from sqlalchemy import select as _select

        async with _isolated_tenant_session(tenant_id) as dispatch_db:
            project_id = (
                await dispatch_db.execute(
                    _select(Model.project_id).where(Model.id == pocket.model_id)
                )
            ).scalar_one_or_none()
            await dispatch_alert(
                dispatch_db,
                event_type="pocket_refresh_failure",
                project_id=project_id,
                # F-022-03: distinct pocket failures are distinct incidents.
                incident_key=f"pocket_refresh_failure:{pocket.id}",
                subject=f"Refresh failed: {pocket.physical_table_name}",
                body_html=(
                    f"<h2>Pocket Refresh Failed</h2>"
                    f"<p><strong>Table:</strong> {html.escape(pocket.physical_table_name)}</p>"
                    f"<p><strong>Error:</strong> {html.escape(error_text[:500])}</p>"
                ),
                body_text=(
                    f"Pocket refresh failed for {pocket.physical_table_name}: "
                    f"{error_text[:500]}"
                ),
            )
    except Exception as notify_exc:
        logger.warning(
            "Alert notification failed for pocket %s: %s", pocket.id, notify_exc,
        )


async def _resolve_pocket_refresh_alert(
    tenant_id: str | None, pocket: PocketDefinition,
) -> None:
    """Bug-8114: mirror ``full_refresh.py``'s ``resolve_alert`` call
    (lines ~1184-1195) — a genuinely-successful refresh clears the pocket's
    open refresh-failure ``ModelAlert`` (if any), the same way a successful
    aggregate refresh does for ``OBJECT_AGGREGATE``.

    B-01: called ONLY when the refresh genuinely succeeded and the pocket ends
    ``fresh`` — never on a serving-refusal or superseded completion, which
    leave the pocket non-serving and MUST keep the operator's open failure
    alert until a later rebuild returns it to service.

    B-02(c): the caller has ALREADY committed the fresh pocket state before
    invoking this, and the resolve runs on its OWN isolated short-lived tenant
    session (never the shared refresh session), so resolution can never fail or
    alter a refresh that already physically succeeded, nor poison the shared
    sweep session.
    """
    if not tenant_id:
        logger.warning(
            "Pocket %s: no tenant_id available; skipping refresh-alert resolve",
            getattr(pocket, "id", None),
        )
        return

    try:
        from shared.semantic.model_alerts import (
            CATEGORY_REFRESH_FAILURE,
            OBJECT_POCKET,
            resolve_alert,
        )

        async with _isolated_tenant_session(tenant_id) as alert_db:
            await resolve_alert(
                alert_db,
                model_id=pocket.model_id,
                category=CATEGORY_REFRESH_FAILURE,
                related_object_type=OBJECT_POCKET,
                related_object_id=pocket.id,
            )
            await alert_db.commit()
    except Exception as alert_exc:  # pragma: no cover - defensive
        logger.warning(
            "Alert resolve failed for pocket %s: %s", pocket.id, alert_exc,
        )


def stamp_pocket_refresh_failure(
    pocket: PocketDefinition | None, run: PocketRefreshRun, reason: str,
) -> None:
    """Record an unsuccessful build while preserving a serving generation."""
    run.status = "failed"
    run.completed_at = datetime.now(timezone.utc)
    run.error_message = reason[:1000]
    if pocket is not None and pocket.status == POCKET_STATUS_INVALIDATING:
        if pocket.source_update_epoch is not None:
            pocket.status = POCKET_STATUS_STALE
        else:
            pocket.status = "failed"
            pocket.failure_reason = run.error_message
            clear_pocket_row_manifest(pocket)


async def refresh_pocket_definition(
    pocket_id: object,
    db: AsyncSession,
    *,
    triggered_by: str = "scheduler",
    refresh_mode: str = "full",
    bearer_token: str | None = None,
    tenant_id: str | None = None,
    existing_run_id: object | None = None,
) -> PocketRefreshRun:
    """Refresh a pocket's materialised table.

    F-005-23: ``existing_run_id`` lets the async manual-refresh path pre-create
    a ``queued`` :class:`PocketRefreshRun` synchronously (so the API can return
    202 with a run id to poll) and have THIS function adopt that same row when
    it later executes in the background — rather than minting a second run. When
    ``None`` (scheduler/optimizer/sync paths) a run row is created here as
    before. A build writes a replacement table and keeps the published
    generation while it verifies the replacement.
    """
    pocket = await db.get(PocketDefinition, pocket_id)
    if pocket is None:
        raise ValueError(f"PocketDefinition {pocket_id} not found")

    # Bug-8114 (B-02): the tenant identity best-effort alerting uses to open its
    # OWN isolated session (never the shared refresh session). Production callers
    # always pass ``tenant_id``; fall back to the refresh session's own tenant
    # info (set by ``get_tenant_db``) when they don't.
    _alert_tenant_id = tenant_id
    if not _alert_tenant_id and isinstance(getattr(db, "info", None), dict):
        _alert_tenant_id = db.info.get("tenant_id")

    # F-005-23: adopt a pre-created queued run (async manual path) when supplied.
    existing_run: PocketRefreshRun | None = None
    if existing_run_id is not None:
        existing_run = await db.get(PocketRefreshRun, existing_run_id)
        if existing_run is None or existing_run.pocket_definition_id != pocket.id:
            raise ValueError(
                f"PocketRefreshRun {existing_run_id} not found for pocket {pocket_id}"
            )

    try:
        async with pocket_refresh_lock(db, pocket.id):
            if existing_run is not None:
                # The queued request may have been reaped before its in-process
                # task finally took this lock. Never restart a terminal run.
                await db.refresh(existing_run)
                if existing_run.status != "queued":
                    return existing_run
            # Scheduler sessions are reused with expire_on_commit=False. Refresh
            # the root so defining_sql, target location, refresh policy, status
            # and build binding cannot come from a prior identity-map load when
            # this physical build starts.
            #
            # Bug-8431: taken INSIDE the lock, not before it. The status and the
            # recorded build binding read here are the inputs to the
            # incremental-vs-full decision below, so they must describe the
            # pocket as it stands once this build has exclusive ownership of it —
            # not as it stood before a concurrent refresh or a deploy's staling
            # pass committed.
            #
            # Guarded for the same reason as the ``db.refresh(model)`` below
            # (CLAUDE.md shared-primitive discipline: the two call sites in this
            # function have the identical exposure and must be enumerated
            # together). The sweep loads pocket ids, then takes the lock one at
            # a time, so a pocket retired or cascade-deleted in between makes
            # this raise. Turn it into the same explicit error the not-found
            # branch above raises, rather than an opaque ORM exception escaping
            # with no run row recorded.
            try:
                await db.refresh(pocket)
            except ObjectDeletedError as exc:
                raise ValueError(
                    f"PocketDefinition {pocket_id} was deleted while its "
                    f"refresh was starting"
                ) from exc
            service_token = _mint_service_token(
                tenant_id or (db.info.get("tenant_id") if isinstance(getattr(db, "info", None), dict) else None) or "system",
                getattr(pocket, "created_by", None),
            )

            # A prior evicted generation still owns storage until its detached
            # DROP is confirmed. Rebuilding while that task is retryable would
            # also let its delayed DROP race the next generation.
            from sqlalchemy import exists, select

            cleanup_pending = await db.scalar(select(exists().where(
                PhysicalCleanupTask.artifact_kind == "pocket",
                PhysicalCleanupTask.artifact_id == pocket.id,
                PhysicalCleanupTask.requested_by.in_((
                    "pocket_max_rows_eviction", "pocket_budget_eviction",
                    REFRESH_CANDIDATE, REFRESH_SUPERSEDED,
                )),
                PhysicalCleanupTask.status != "succeeded",
            )))
            if cleanup_pending:
                raise PocketBudgetUsageUnknownError(
                    "Pocket storage cleanup is pending; refresh after the prior table drop is confirmed."
                )

            _entry_status = getattr(pocket, "status", None)

            # F-005-03: resolve the model slug so the shared subset grammar can
            # pin the FROM clause to this model (the optimizer/scheduled paths
            # reach this chokepoint without a model_slug otherwise).
            #
            # Loaded INSIDE the lock (Bug-8412 / Fable R1 finding 5): the same row
            # supplies the build-start deployed pointer captured below, and a read
            # taken while another refresh still held the lock would not describe
            # this build's starting state.
            model_slug = ""
            model = await db.get(Model, pocket.model_id)
            if model is not None:
                # Bug-8479 symmetry (DeepSeek gate note on Bug-8431): ``db.get``
                # can return an identity-map copy loaded earlier in the same
                # sweep session (``expire_on_commit=False``, one session across
                # every pocket). Force committed state, so the slug this build
                # validates its FROM clause against is the model's real current
                # slug and not a pre-rename copy that would fail validation and
                # park the pocket in ``failed``.
                #
                # A Model deleted after the identity map cached it makes
                # ``db.refresh`` raise where the previous ORM-attribute read
                # silently used the stale copy. That escapes this function with
                # no run row recorded, so it is caught and treated as
                # "undeployed": the build then stamps a NULL binding the version
                # gate refuses, which is the same fail-closed outcome the delete
                # would have produced anyway (the pocket is cascade-deleted with
                # its model).
                try:
                    await db.refresh(model)
                except ObjectDeletedError:
                    logger.warning(
                        "Pocket %s: model %s was deleted while this refresh was "
                        "starting; continuing with a NULL build binding, which "
                        "the version gate refuses.",
                        pocket.id, pocket.model_id,
                    )
                    model = None
            if model is not None:
                model_slug = (getattr(model, "slug", "") or "").lower()
                if await resolve_effective_budget(model, db) is not None:
                    require_measured_usage(await current_pocket_usage(pocket.model_id, db))

            validate_token = service_token
            validation_unavailable = False
            creator_access_revoked = False
            try:
                invalid_reason = await _validate_pocket_via_router(
                    pocket.model_id, pocket.defining_sql, validate_token, model_slug,
                    **({"fact_group_id": pocket.fact_group_id} if getattr(pocket, "fact_group_id", None) is not None else {}),
                )
            except PocketCreatorAccessRevokedError as exc:
                creator_access_revoked = True
                invalid_reason = str(exc)
            except RouterUnavailableError as exc:
                validation_unavailable = True
                invalid_reason = f"Pocket SQL validation unavailable; retry when the router is available: {exc}"
            if invalid_reason is not None:
                now = datetime.now(timezone.utc)
                if existing_run is not None:
                    failed_run = existing_run
                    failed_run.status = "failed"
                    failed_run.error_message = invalid_reason[:1000]
                    failed_run.completed_at = now
                else:
                    failed_run = PocketRefreshRun(
                        pocket_definition_id=pocket.id,
                        refresh_mode=refresh_mode,
                        status="failed",
                        triggered_by=triggered_by,
                        error_message=invalid_reason[:1000],
                        completed_at=now,
                    )
                    db.add(failed_run)
                if not validation_unavailable or pocket.status != POCKET_STATUS_FRESH:
                    pocket.status = POCKET_STATUS_STALE if validation_unavailable else "failed"
                    pocket.failure_reason = invalid_reason[:1000]
                if creator_access_revoked:
                    from shared.physical_cleanup import schedule_model_physical_cleanup

                    await schedule_model_physical_cleanup(
                        db, model_id=pocket.model_id,
                        aggregate_definitions=[], pocket_definitions=[pocket],
                        requested_by="pocket_creator_access_revoked",
                    )
                    pocket.retired_at = now
                    clear_pocket_row_manifest(pocket)
                # B-02(a): commit the authoritative failure state FIRST, then
                # alert best-effort. Alerting can never roll back or alter an
                # outcome that is already durable.
                await db.commit()
                await db.refresh(failed_run)
                if creator_access_revoked:
                    from shared.physical_cleanup import attempt_scheduled_physical_cleanup

                    await attempt_scheduled_physical_cleanup(db)
                # Bug-8114: query-validation is a genuine refresh-failure exit
                # (the pocket stops refreshing), so it must alert exactly like
                # every other failure exit in this function.
                await _notify_pocket_refresh_failure(_alert_tenant_id, pocket, invalid_reason)
                return failed_run
            # NOTE: the ``failed -> stale`` entry rewrite used to sit HERE. It
            # was moved to just after the Bug-8827 committed-status read below,
            # because it dirties the pocket row and the very next ``db.execute``
            # (``capture_build_binding``, autoflush ON) writes it — so the
            # committed read would observe THIS session's own uncommitted
            # ``stale`` instead of committed truth, log a "written by another
            # party" warning on every retry of a failed pocket, and weaken its
            # ``FOR UPDATE`` to a self-lock. Do not move it back.

            # Bug-8412: freeze the deployed pointer this materialisation will
            # be built FOR into plain scalars. The stamp on success uses THIS
            # value, never a read taken at write time — a write-time read would
            # record the epoch of a deploy/revert that landed mid-build and let
            # rows built from the superseded definition pass the version gate.
            #
            # Captured HERE, not before the lock (Fable R1 finding 5): a build
            # that waited on the pocket lock or was rejected by validation never
            # materialises anything, and a pointer captured before that wait
            # would look superseded on completion and trigger a needless rebuild.
            # This point is inside the lock, after validation, and before the
            # first physical change.
            #
            # Bug-8479 symmetry: taken with the canonical
            # ``capture_build_binding`` (a direct two-column SELECT), NOT
            # ``binding_from_model(model)``. The aggregate writers were moved off
            # the ORM-object read for exactly this reason, and DeepSeek's
            # external gate on Bug-8431 flagged the pocket path as the remaining
            # asymmetry. The ORM read was only correct while nothing had loaded
            # this Model earlier on the shared sweep session; when something had,
            # the captured pointer could pre-date a deploy, the incremental gate
            # would compare a stale pointer against a stale binding and see a
            # match, and the leg would patch a superseded pocket. That was
            # fail-closed downstream (``apply_build_binding``'s supersession
            # probe re-stales it, so the matcher refuses and the next sweep
            # rebuilds in full), but it burned a build and left a physically
            # mixed table on disk. A direct read removes the action-at-a-distance
            # precondition entirely.
            _build_binding = await capture_build_binding(db, pocket.model_id)

            # Bug-8431: the complete, immutable input set for the
            # incremental-vs-full decision, snapshotted here — before
            # ``pocket.status`` is flipped to ``invalidating`` and before any
            # physical change. The live pointer is the SAME captured value that
            # will be stamped on success, which is what keeps the decision and
            # the stamp self-consistent: if this capture is older than committed
            # truth, the guard may allow an incremental slice, but the stamp then
            # records that same older pointer and ``apply_build_binding``'s FRESH
            # supersession probe re-stales the pocket, so the matcher refuses it
            # (a wasted cycle, never a wrong number). See
            # ``shared.artifact_incremental_gate``.
            _build_state = PocketBuildState(
                entry_status=_entry_status,
                built_for_version_id=serving_pair(pocket)[0],
                built_for_epoch=serving_pair(pocket)[1],
                deployed_version_id=_build_binding.version_id,
                deploy_epoch=_build_binding.epoch,
            )

            target = await db.get(DataTarget, pocket.target_id)
            if target is None:
                raise ValueError(f"DataTarget {pocket.target_id} not found")

            # Bug-5500 fail-closed: a legacy/imported DataTarget can carry a
            # project_connection_id pointing at a ProjectConnection in a DIFFERENT
            # project than the model that owns the pocket. Resolve the target
            # connection through the shared scope guard (the owning model's project is
            # the project the connection must belong to) so pocket materialisation
            # DDL/streaming never targets another project's database. Mirrors the
            # gateway pocket-target execution path.
            target_conn = await resolve_endpoint_connection_for_model(
                db, target, model_id=pocket.model_id
            )

            source_conn = await resolve_source_connection(pocket.model_id, db)
            cross_db = not is_same_database(source_conn, target_conn)

            # Bug-5475: validate the source/target connector combination BEFORE any
            # state transition or remote work, and fail fast with a surfaced error.
            # Previously only postgresql/redshift targets were allowed; a BigQuery
            # target was rejected outright, and a cross-connector combo (e.g. BigQuery
            # source -> PostgreSQL target) was never reached here but, when it was,
            # hung indefinitely in the cross-DB streaming path with no error_message.
            target_connector = normalize_connection_type(target_conn.connection_type)
            source_connector = await resolve_connector_type(source_conn)
            combo_error = unsupported_pocket_combo_reason(
                source_connector, target_connector, cross_db
            )
            if combo_error is not None:
                now = datetime.now(timezone.utc)
                if existing_run is not None:
                    failed_run = existing_run
                    failed_run.status = "failed"
                    failed_run.error_message = combo_error[:1000]
                    failed_run.completed_at = now
                else:
                    failed_run = PocketRefreshRun(
                        pocket_definition_id=pocket.id,
                        refresh_mode=refresh_mode,
                        status="failed",
                        triggered_by=triggered_by,
                        error_message=combo_error[:1000],
                        completed_at=now,
                    )
                    db.add(failed_run)
                if pocket.status != POCKET_STATUS_FRESH:
                    pocket.status = "failed"
                    pocket.failure_reason = combo_error[:1000]
                # B-02(a): commit the authoritative failure state FIRST, then
                # alert best-effort.
                await db.commit()
                await db.refresh(failed_run)
                # Bug-8114: a rejected connector combo is a genuine
                # refresh-failure exit — alert exactly like every other one.
                await _notify_pocket_refresh_failure(_alert_tenant_id, pocket, combo_error)
                return failed_run

            # Bug-8822: create (or adopt) the run row BEFORE anything that can
            # fail with a credential/capture error. ``capture_target_build_binding``
            # and ``capture_source_build_binding`` decrypt and resolve connection
            # credentials; an undecryptable or unresolvable endpoint there escapes
            # with no run row to record the failure, leaving a pre-created queued
            # run stuck forever and silent. Creating the run first means the except
            # handler below can always stamp it failed.
            await acquire_model_definition_lock(db, pocket.model_id)
            await db.refresh(pocket)
            storage_was_absent = await pocket_storage_is_absent(pocket, db)
            if existing_run is not None:
                run = existing_run
                run.status = "running"
                run.refresh_mode = refresh_mode
            else:
                run = PocketRefreshRun(
                    pocket_definition_id=pocket.id,
                    refresh_mode=refresh_mode,
                    status="running",
                    triggered_by=triggered_by,
                )
                db.add(run)

            entry_status = await read_committed_pocket_status(db, pocket.id, lock_for_finalization=True)
            # Read the previous generation under the same model lock as
            # source invalidation. An event can land while validation runs.
            previous_manifest = None
            previous_run_id = None
            if entry_status == POCKET_STATUS_FRESH:
                previous_manifest = getattr(pocket, "row_manifest", None)
                previous_run_id = getattr(pocket, "active_refresh_run_id", None)
            elif (
                getattr(pocket, "source_update_epoch", None) is not None
                and getattr(pocket, "source_update_was_servable", None) is True
            ):
                previous_generation = getattr(pocket, "source_update_previous_manifest", None)
                if isinstance(previous_generation, dict):
                    manifest = previous_generation.get("manifest")
                    if (
                        isinstance(manifest, dict)
                        and _build_binding.version_id is not None
                        and manifest.get("deployed_version_id") == str(pocket.built_for_version_id)
                    ):
                        previous_manifest = manifest
                        previous_run_id = previous_generation.get("run_id")
            previous_version = serving_pair(pocket)
            own_status = POCKET_STATUS_FRESH if entry_status == POCKET_STATUS_FRESH else POCKET_STATUS_INVALIDATING
            pocket.status = own_status
            if storage_was_absent:
                # The allocated name has never been written. Failed candidates
                # are tracked by the outbox, independently of this pointer.
                pocket.built_for_storage_binding = {}
            await db.flush()
            run_id = run.id
            model_id = pocket.model_id
            source_update_epoch = await register_source_update_build(
                db, pocket, model_id, run_id, source_conn.id, None,
            )

            # Bug-8740: ``refresh_mode`` is an outcome, not merely the trigger
            # requested by the scheduler. Cross-DB and BigQuery builds are
            # always full; the same-DB branch overrides this only when the
            # incremental patch actually completes.
            _applied_refresh_mode = "full"
            build_population: dict = {}
            build_column_identities: list[dict[str, str]] = []
            compile_evidence: dict = {}
            source_tables = None
            proven_as_of = None
            build_sql = None
            materialisation_error = None

            async def compile_source_select() -> str:
                """Compile through the governed router with pre-render historical reads."""
                nonlocal source_tables, proven_as_of, build_sql
                fact_group_kw = (
                    {"fact_group_id": pocket.fact_group_id}
                    if getattr(pocket, "fact_group_id", None) is not None else {}
                )
                requested_as_of = await read_source_clock(
                    connection=_build_source_conn,
                    connector=source_connector,
                    tenant_session=db,
                    purpose="pocket_refresh",
                )
                if requested_as_of is not None:
                    historical_sink: dict[str, Any] = {}
                    sql = await _get_rewritten_sql(
                        pocket.model_id, pocket.defining_sql, token,
                        population_sink=build_population,
                        column_identity_sink=build_column_identities,
                        compile_evidence=compile_evidence,
                        historical_read_as_of=SourceMoment(requested_as_of),
                        historical_read_sink=historical_sink,
                        **fact_group_kw,
                    )
                    pinned_tables = historical_sink.get("tables")
                    if historical_sink.get("applied") and pinned_tables:
                        moment = await prove_historical_read_tables(
                            pinned_tables,
                            instant=requested_as_of,
                            connection=_build_source_conn,
                            connector=source_connector,
                            tenant_session=db,
                            purpose="pocket_refresh",
                        )
                        if moment != SourceMoment(requested_as_of):
                            # Unproven, or proven with other read times than compiled.
                            build_population.clear()
                            build_column_identities.clear()
                            compile_evidence.clear()
                            sql = await _get_rewritten_sql(
                                pocket.model_id, pocket.defining_sql, token,
                                population_sink=build_population,
                                column_identity_sink=build_column_identities,
                                compile_evidence=compile_evidence,
                                historical_read_as_of=moment,
                                historical_read_sink=historical_sink,
                                **fact_group_kw,
                            )
                        if moment is not None and historical_sink["applied"]:
                            proven_as_of = moment.instant
                            compile_evidence.setdefault("keys", BuildJoinKeys()).read_as_of = moment
                else:
                    sql = await _get_rewritten_sql(
                        pocket.model_id, pocket.defining_sql, token,
                        population_sink=build_population,
                        column_identity_sink=build_column_identities,
                        compile_evidence=compile_evidence,
                        **fact_group_kw,
                    )
                # Recorded for reuse after a later publication. A reused
                # artifact keeps the read moment proven below.
                build_sql = sql
                source_tables = physical_source_tables(sql, source_connector)
                await register_source_update_build(
                    db, pocket, pocket.model_id, run.id, _build_source_conn.id, source_tables,
                    started_epoch=source_update_epoch,
                )
                return sql

            try:
                _target_build_binding = await capture_target_build_binding(
                    target, target_conn, tenant_session=db,
                )
                previous_storage = getattr(pocket, "built_for_storage_binding", None)
                current_baseline = has_current_function_semantics(previous_storage)
                previous_storage_matches = (
                    isinstance(previous_storage, dict)
                    and ArtifactTargetBuildBinding.from_dict(previous_storage).matches(_target_build_binding)
                )
                previous_location = (
                    None if storage_was_absent else await resolve_pocket_physical_table(pocket, db)
                )
                if not storage_was_absent and previous_location is None:
                    raise ValueError(
                        "Pocket storage endpoint changed or is unconfirmed; reconcile "
                        "the original table's storage binding or confirm its cleanup "
                        "before rebuilding."
                    )
                _source_build_binding = await capture_source_build_binding(
                    pocket.model_id, source_conn, tenant_session=db,
                )
                # Bug-9427: all physical work below uses detached copies of the
                # endpoints resolved at build start. A same-ID repoint can
                # otherwise mutate the ORM object/identity map and redirect a
                # DROP, CTAS, stream, count or manifest read to the replacement
                # database. Finalisation re-proves the captured bindings and
                # keeps the artifact non-serving when the live route changed.
                _build_target_conn = freeze_target_execution_connection(
                    target_conn, resolved_endpoint=_target_build_binding.resolved_endpoint,
                )
                _build_source_conn = freeze_source_execution_connection(source_conn)
                # Bug-8700 / Bug-8699 / Bug-8745: the incremental preconditions
                # that need control-plane state, resolved as plain values so the
                # materialisation driver makes no policy decision of its own.
                #
                # Placed HERE deliberately: inside the lock, after the connector
                # combo gate (a build that fails it does no remote work and must not
                # pay for these queries either), and AFTER this build's own run row
                # exists (Bug-8822). ``resolve_incremental_window_start`` queries
                # only completed runs, so this new running row cannot anchor to
                # itself — the same invariant the previous ordering provided.
                _window_start: datetime | None = None
                _key_candidates: tuple[str, ...] = ()
                _watermark_coverage_proven = False
                if pocket.incremental_column and refresh_mode in _INCREMENTAL_REFRESH_MODES:
                    _window_start = await resolve_incremental_window_start(
                        db,
                        pocket_id=pocket.id,
                        lookback_hours=pocket.incremental_lookback_hours,
                    )
                    _key_candidates = await resolve_row_identity_candidates(
                        db, model_id=pocket.model_id
                    )
                    _watermark_coverage_proven = await resolve_incremental_watermark_coverage(
                        db,
                        model_id=pocket.model_id,
                        version_id=_build_binding.version_id,
                        incremental_column=pocket.incremental_column,
                    )

                _build_state = replace(_build_state, entry_status=entry_status)

                target_schema, previous_table = _resolve_target_location(pocket, target)
                target_table = new_artifact_table_name("pocket", None)
                table_ref = _quoted_table_ref(target_schema, target_table)
                candidate = await refresh_table_cleanup_location(
                    db, _build_target_conn, target_connector, target, target_schema, target_table,
                    schema_override=pocket.target_schema,
                )
                for table_name in (
                    (candidate[3], f"{candidate[3]}__staging") if cross_db else (candidate[3],)
                ):
                    await schedule_table_physical_cleanup(
                        db, artifact_kind="pocket", artifact_id=pocket.id, model_id=model_id,
                        resolved=(*candidate[:3], table_name), requested_by=REFRESH_CANDIDATE,
                    )
                await db.commit()
                # The signed service context makes the router bind the creator's
                # current persona and row policy on every materialisation path.
                token = service_token

                if cross_db:
                    row_count, storage_bytes = await _refresh_cross_db(
                        pocket, _build_target_conn, target_schema, target_table,
                        table_ref, token, db, source_conn=_build_source_conn,
                        population_sink=build_population,
                        column_identity_sink=build_column_identities,
                        compile_evidence=compile_evidence,
                        compile_source_select=compile_source_select,
                    )
                elif supports(target_connector, "supports_create_or_replace"):
                    # The BigQuery dataset is resolved via the shared target resolver
                    # (config.dataset priority), which can differ from the value
                    # _resolve_target_location derived. Re-bind target_schema to the
                    # dataset the table was ACTUALLY created in so the stamp below (and
                    # therefore the pocket matcher's table reference) points at the
                    # right dataset.
                    target_schema, row_count, storage_bytes = await _refresh_same_db_bigquery(
                        pocket, _build_target_conn, target, target_schema, target_table,
                        token, db, population_sink=build_population,
                        column_identity_sink=build_column_identities,
                        compile_evidence=compile_evidence,
                        compile_source_select=compile_source_select,
                    )
                else:
                    effective_mode = (
                        "full" if (
                            not previous_storage_matches
                            or getattr(pocket, "source_update_epoch", None) is not None
                        ) else refresh_mode
                    )
                    if translates_canonical_sql(source_connector) and not current_baseline:
                        effective_mode = "full"
                    row_count, storage_bytes, _applied_refresh_mode = await _refresh_same_db(
                        pocket, _build_target_conn, target_schema, target_table, table_ref,
                        token, effective_mode, db,
                        target_connector=target_connector,
                        previous_table=previous_table,
                        build_state=_build_state,
                        window_start=_window_start,
                        key_candidates=_key_candidates,
                        watermark_coverage_proven=_watermark_coverage_proven,
                        population_sink=build_population,
                        column_identity_sink=build_column_identities,
                        compile_evidence=compile_evidence,
                        compile_source_select=compile_source_select,
                    )
                run.refresh_mode = _applied_refresh_mode

                # Bug-6110: enforce the pocket.max_rows ceiling against the
                # ACTUAL materialised cardinality, not the pre-build estimate.
                # The optimizer candidate analyzer screens only the estimated
                # average rows of the recurring query; a build can still exceed
                # the ceiling (skew, growth, a wider predicate slice than the
                # sampled misses). An oversized pocket must never enter the
                # matcher pool (it substitutes for a full-table scan and is
                # served to every reader), so evict the freshly built table and
                # fail the run — fail closed.
                # Bug-6600: resolve the ceiling with a system_session so an
                # admin-set SYSTEM-level pocket.max_rows is honoured when no
                # per-model override exists. Both this admission gate AND the
                # optimizer candidate analyzer now pass system_session, keeping
                # the two sides consistent (no build/evict churn).
                async with SystemSessionLocal() as sys_db:
                    max_rows = int(
                        await get_setting(
                            "pocket.max_rows",
                            system_session=sys_db,
                            tenant_session=db,
                            model_id=pocket.model_id,
                        )
                    )
                # Bug-6840: fail-CLOSED when row_count is unknown (None).
                # An unknown cardinality means the materialisation driver could
                # not determine how many rows landed — treat that as exceeding
                # the ceiling rather than silently admitting an unbounded cache.
                # max_rows <= 0 means "no ceiling" (disabled).
                if max_rows > 0 and (row_count is None or row_count > max_rows):
                    # Bug-6840: distinct messages for unknown vs exceeded.
                    if row_count is None:
                        reason = (
                            f"Pocket materialised an unknown number of rows "
                            f"(row count unavailable); with pocket.max_rows="
                            f"{max_rows} the admission gate fails closed. The "
                            f"replacement was scheduled for cleanup."
                        )
                    else:
                        reason = (
                            f"Pocket materialised {row_count} rows, exceeding "
                            f"the pocket.max_rows ceiling of {max_rows}; the "
                            f"replacement was scheduled for cleanup. "
                            f"Narrow the pocket's defining query or raise "
                            f"pocket.max_rows."
                        )
                    raise PocketMaxRowsExceededError(reason)

                # Bug-8807: the finalisation protocol the three aggregate
                # writers already run, applied to the pocket writer — the one
                # artifact finalisation path that never had it.
                #
                # THIS CALL MUST STAY AHEAD OF EVERY ``run``/``pocket``
                # MUTATION BELOW. It takes the control-plane row locks
                # (connections, target, the model's sources) in the one fixed
                # order every control-plane writer agrees with, and each of
                # those writers locks its own row and then UPDATEs the artifacts
                # hanging off it. Dirtying the pocket first and asking for those
                # rows afterwards closes a deadlock cycle with all of them; the
                # aggregate side reproduced exactly that live, twice.
                #
                # What it buys, and why one leg is not enough:
                #
                # * the committed-status re-read (under ``FOR UPDATE``) makes an
                #   invalidation that landed mid-build DURABLE. Without it this
                #   function wrote ``fresh`` unconditionally and silently undid
                #   every one of the seven independent stalers — routing
                #   invalidation, deploy/version staling, schema drift, a
                #   definition edit, a snapshot revert, the TTL/event sweep, and
                #   the query-time missing-table flag. A non-locking read would
                #   not do: the invalidator's UPDATE can be issued and
                #   uncommitted while the read still sees ``invalidating``, and
                #   the write below would then queue behind its row lock and
                #   overwrite ``stale`` with ``fresh``.
                # * the two binding re-proofs cover the window the status leg
                #   structurally cannot: a re-point that lands BEFORE this
                #   refresh committed ``invalidating`` is clobbered by that
                #   commit, and the build can still have dialled a pre-repoint
                #   copy of the connection out of the session identity map.
                _finalization = await read_pocket_finalization_state(
                    db,
                    pocket_id=pocket.id,
                    target_binding=_target_build_binding,
                    source_binding=_source_build_binding,
                    connection_ids=(_build_target_conn.id, _build_source_conn.id),
                    target_id=pocket.target_id,
                    model_id=pocket.model_id,
                )
                refusal = resolve_pocket_serving_refusal(_finalization, own_status=own_status)
                if refusal is not None:
                    raise ValueError(refusal)

                # Bug-8112: a refresh is held to the model's pocket storage
                # budget like a create (Bug-7005): the other live pockets plus
                # this build must fit. Checked under the finalisation locks,
                # which include the model's advisory lock, so two refreshes of
                # the same model decide one after the other on published sizes.
                # Over budget, the build is evicted and the run fails, as for
                # pocket.max_rows. Finite budgets require measured sizes;
                # unlimited budgets keep accepting targets without size data.
                _budget = (
                    await resolve_effective_budget(model, db)
                    if model is not None else None
                )
                if _budget is not None:
                    _others = await current_pocket_usage(
                        pocket.model_id, db, exclude_pocket_id=pocket.id,
                    )
                    _budget_reason = None
                    if _others is None or storage_bytes is None:
                        _budget_reason = POCKET_USAGE_UNKNOWN_REASON
                    elif _others + int(storage_bytes) > _budget:
                        _budget_reason = (
                            f"Pocket refresh produced {int(storage_bytes)} bytes; with "
                            f"the model's other pockets ({_others} bytes) that "
                            f"exceeds the pocket storage budget of {_budget} bytes. "
                        )
                    if _budget_reason is not None:
                        raise PocketBudgetExceededError(
                            _budget_reason.rstrip() + " The replacement was scheduled for cleanup. "
                            "Narrow the pocket's defining query, retire another pocket, or raise the budget."
                        )

                pending_source_update = await assert_source_update_current(
                    db, PocketDefinition, pocket.id, pocket.model_id, source_update_epoch,
                    full=_applied_refresh_mode == "full",
                )

                if await apply_build_binding(db, pocket, _build_binding):
                    raise ValueError("Model deployment changed during pocket refresh; rebuild required.")

                now = datetime.now(timezone.utc)
                pocket.publication_rebuild = False
                pocket.build_select_sql = build_sql
                pocket.population_predicates = dict(build_population)
                pocket.status = POCKET_STATUS_FRESH
                pocket.failure_reason = None
                pocket.invalidation_reason = None
                # The moment a full build's source reads were pinned to, or
                # None. An incremental patch keeps rows read at earlier moments,
                # so it clears the prior generation's proof.
                apply_proven_as_of_watermark(
                    pocket, proven_as_of if _applied_refresh_mode == "full" else None,
                )
                pocket.target_schema = target_schema
                pocket.physical_table_name = target_table
                pocket.row_count = row_count
                pocket.storage_bytes = storage_bytes
                pocket.last_refresh_at = now
                pocket.built_from_source_tables = source_tables
                pocket.built_from_source_connection_id = _build_source_conn.id
                apply_target_build_binding(pocket, _target_build_binding, built_schema=target_schema)
                if (
                    (run.refresh_mode != "incremental" or current_baseline)
                    and has_current_function_semantics(compile_evidence)
                ):
                    record_current_function_semantics(pocket)
                # Bug-8393: record what this build ACTUALLY materialised — one
                # descriptor per output column of the built table, read back from
                # the target catalogue — plus the liveness pointer, in THIS
                # transaction. This is what activates RLS-safe pocket serving
                # (Bug-8018) and what makes ``(status, active_refresh_run_id)`` a
                # sound generation stamp for the query-router's TOCTOU guard
                # (Bug-8392). Fail-closed inside: a manifest it cannot prove is
                # cleared, never approximated.
                has_manifest = await write_pocket_row_manifest(
                    pocket=pocket,
                    run_id=run.id,
                    target_conn=_build_target_conn,
                    target_schema=target_schema,
                    target_table=target_table,
                    # Bug-8473: pin WHICH database these columns describe. A
                    # later target/connection re-point must not let the pocket
                    # serve a same-named table on another database.
                    target=target,
                    # Bug-8412: the BUILD-START capture, never a write-time read
                    # of ``model``. ``apply_build_binding`` above re-reads the
                    # model's pointer with a separate two-column SELECT purely to
                    # DETECT supersession — it never mutates the ORM object and
                    # never stamps the newer value — so a write-time read here
                    # would record the version of a deploy/revert that landed
                    # mid-build.
                    deployed_version_id=_build_binding.version_id,
                    tenant_session=db,
                    # Bug-8816: pass the ALREADY-CAPTURED target binding so the
                    # manifest records the value the build PROVED, not whatever
                    # live state re-derives at write time.
                    target_binding_dict=_target_build_binding.to_dict(),
                    # Bug-8780: pass the captured SOURCE binding so the
                    # serve-time guard can detect a source re-point.
                    source_binding_dict=compile_evidence.get("keys", BuildJoinKeys()).stamp(
                        _source_build_binding.to_dict(), run.id, physical=not cross_db,
                    ),
                    output_source_columns=build_column_identities,
                )
                if (
                    getattr(pocket, "created_by", None) is not None
                    and isinstance(previous_manifest, dict)
                    and isinstance(previous_manifest.get("columns"), list)
                    and previous_run_id
                    and str(previous_manifest.get("build_refresh_run_id") or "") == str(previous_run_id)
                    and previous_version == (_build_binding.version_id, _build_binding.epoch)
                    and has_manifest and isinstance(pocket.row_manifest, dict)
                ):
                    previous_columns = {
                        str(item.get("logical_name") or item.get("physical_column"))
                        for item in previous_manifest["columns"]
                        if isinstance(item, dict) and (item.get("logical_name") or item.get("physical_column"))
                    }
                    current_columns = {
                        str(item.get("logical_name") or item.get("physical_column"))
                        for item in pocket.row_manifest.get("columns", [])
                        if isinstance(item, dict) and (item.get("logical_name") or item.get("physical_column"))
                    }
                    lost_columns = previous_columns - current_columns
                    if lost_columns:
                        raise PocketCreatorAccessRevokedError(
                            "Pocket creator lost access to column " + ", ".join(sorted(lost_columns))
                        )
                if not has_manifest:
                    raise ValueError("Pocket replacement lacks the required population proof.")
                if previous_location is not None:
                    await schedule_table_physical_cleanup(
                        db, artifact_kind="pocket", artifact_id=pocket.id, model_id=model_id,
                        resolved=previous_location, requested_by=REFRESH_SUPERSEDED,
                    )
                if pending_source_update:
                    await complete_source_update(db, pocket)
                else:
                    pocket.source_update_previous_manifest = None
                await bump_data_epoch(db, model_id)
                run.status = POCKET_RUN_STATUS_COMPLETED
                run.completed_at = now
                run.rows_written = row_count
                run.bytes_processed = storage_bytes
                await db.commit()
            except Exception as exc:
                materialisation_error = str(exc)
                await db.rollback()
                await acquire_model_definition_lock(db, model_id)
                run = await db.get(PocketRefreshRun, run_id)
                pocket = await db.get(PocketDefinition, pocket_id)
                if run is None or pocket is None:
                    await db.rollback()
                    raise
                if run.status == POCKET_RUN_STATUS_COMPLETED:
                    return run
                stamp_pocket_refresh_failure(pocket, run, materialisation_error)
                if isinstance(exc, PocketCreatorAccessRevokedError):
                    from shared.physical_cleanup import schedule_model_physical_cleanup

                    await schedule_model_physical_cleanup(
                        db, model_id=pocket.model_id,
                        aggregate_definitions=[], pocket_definitions=[pocket],
                        requested_by="pocket_creator_access_revoked",
                    )
                    pocket.retired_at = run.completed_at
                    pocket.status = "failed"
                    pocket.failure_reason = run.error_message
                    clear_pocket_row_manifest(pocket)
                await db.commit()
            from shared.physical_cleanup import attempt_scheduled_physical_cleanup

            if materialisation_error is not None:
                await _notify_pocket_refresh_failure(_alert_tenant_id, pocket, materialisation_error)
            else:
                await _resolve_pocket_refresh_alert(_alert_tenant_id, pocket)
            await attempt_scheduled_physical_cleanup(db)
            await db.refresh(run)
            return run

    except (PocketRefreshInFlightError, PocketBudgetUsageUnknownError) as exc:
        if existing_run is not None:
            await db.refresh(existing_run, with_for_update=True)
            if existing_run.status == "queued":
                stamp_pocket_refresh_failure(None, existing_run, str(exc))
            await db.commit()
            await db.refresh(existing_run)
            return existing_run
        raise


async def _refresh_same_db_bigquery(
    pocket: PocketDefinition,
    target_conn: ProjectConnection,
    target: DataTarget,
    target_schema: str,
    target_table: str,
    token: str,
    db: AsyncSession,
    *, population_sink: dict | None = None,
    column_identity_sink: list[dict[str, str]] | None = None,
    compile_evidence: dict | None = None,
    compile_source_select: Callable[[], Awaitable[str]] | None = None,
) -> tuple[str, int | None, int | None]:
    """Materialise a pocket into a BigQuery target via atomic CREATE OR REPLACE.

    Bug-5475: mirrors the aggregate BigQuery CTAS path. Source and target are
    the same BigQuery connection (gated by ``unsupported_pocket_combo_reason``), so
    the router-rewritten SELECT is already BigQuery dialect and executes
    in-place — no buffering of the full result in model-service, no streaming.
    ``CREATE OR REPLACE TABLE`` is atomic, so there is no destructive DROP gap.

    Returns ``(resolved_schema, row_count, storage_bytes)``. The resolved schema
    is the BigQuery dataset the table was actually created in (via the shared
    target resolver), which the caller stamps onto ``pocket.target_schema`` so
    the matcher's table reference points at the same dataset.
    """
    if compile_source_select is not None:
        select_sql = await compile_source_select()
    else:
        select_sql = await _get_rewritten_sql(pocket.model_id, pocket.defining_sql, token,
            population_sink=population_sink, column_identity_sink=column_identity_sink, compile_evidence=compile_evidence,
            **({"fact_group_id": pocket.fact_group_id} if getattr(pocket, "fact_group_id", None) is not None else {}))

    defaults = await resolve_aggregate_target_defaults(
        tenant_session=db, project_id=target_conn.project_id,
    )
    # NOTE on resolution priority (BigQuery): inside resolve_target_schema the
    # BigQuery branch is config-dataset-first, so when target.config carries a
    # "dataset" it WINS over this ``schema_override``. In other words, on a
    # configured BigQuery target ``pocket.target_schema`` has no effect on which
    # dataset the table lands in — it is NOT a routing knob here. The override
    # only takes effect when the target config has no dataset (then it falls
    # back through schema_override -> config.schema -> default dataset). The
    # resolved dataset is returned to the caller and stamped back onto
    # pocket.target_schema so the matcher points at the dataset actually written.
    from shared.config.source_db import resolve_connection_bq_project

    tgt_ref = resolve_target_schema(
        "bigquery", target.config or {}, defaults,
        schema_override=pocket.target_schema,
        connection_bq_project=resolve_connection_bq_project(target_conn),
    )
    schema = tgt_ref.schema or target_schema
    dotted = tgt_ref.qualified_table(target_table)
    table_ref = quote_table_ref("postgresql", dotted)
    connector = normalize_connection_type(target_conn.connection_type)
    keys = (compile_evidence or {}).get("keys", BuildJoinKeys())
    plan = render_materialization_ctas(table_ref, keys.select(select_sql, connector), target_connector=connector)

    await ensure_target_schema(target_conn, schema, tenant_session=db)
    await execute_materialization_statements(
        plan.statements, connection=target_conn, execute_ddl=execute_source_ddl,
        tenant_session=db,
    )

    await keys.read_ctas(target_conn, dotted, connector, db)
    count_row = await execute_source_sql_scalar(
        target_conn,
        render_materialization_statement(
            f"SELECT COUNT(*) AS c FROM {table_ref}", target_connector=connector,
        ),
        tenant_session=db,
    )
    row_count = int(count_row) if count_row is not None else None

    storage_bytes = await table_storage_bytes(
        target_conn, schema, target_table,
        bq_project=tgt_ref.bq_project or None,
        tenant_session=db,
    )
    return schema, row_count, storage_bytes


async def _run_incremental_leg(
    sc,
    *,
    pocket: PocketDefinition,
    select_sql: str,
    table_ref: str,
    target_schema: str,
    target_table: str,
    target_connector: str,
    window_start: datetime,
    key_candidates: tuple[str, ...],
) -> bool:
    """Run the complete incremental decision and patch on one stable snapshot.

    Bug-8741: the key scan and delta scan previously ran as separate
    READ COMMITTED statements. A concurrent delete could then make the older
    key set preserve a row absent from the newer delta until another refresh.
    Keep every source read and write in one REPEATABLE READ transaction.
    """
    async with sc.transaction(isolation="repeatable_read"):
        return await _run_incremental_leg_in_snapshot(
            sc,
            pocket=pocket,
            select_sql=select_sql,
            table_ref=table_ref,
            target_schema=target_schema,
            target_table=target_table,
            target_connector=target_connector,
            window_start=window_start,
            key_candidates=key_candidates,
        )


async def _run_incremental_leg_in_snapshot(
    sc,
    *,
    pocket: PocketDefinition,
    select_sql: str,
    table_ref: str,
    target_schema: str,
    target_table: str,
    target_connector: str,
    window_start: datetime,
    key_candidates: tuple[str, ...],
) -> bool:
    """Patch the cached table over the delta window; return False to force FULL.

    Returns False — leaving the cached table BYTE-FOR-BYTE untouched — for every
    condition under which a windowed patch would be unsound, so the caller can
    fall through to the ordinary full rebuild. See
    ``shared.pocket.incremental`` for why each condition is disqualifying.
    """
    def render(sql: str) -> str:
        return render_materialization_statement(sql, target_connector=target_connector)

    incremental_column = str(pocket.incremental_column)
    destination = await _table_columns_via(sc, target_schema, target_table)
    destination_columns = [name for name, _ in destination]
    destination_types = dict(destination)
    key_columns = usable_identity_columns(
        candidates=key_candidates,
        destination_columns=destination_columns,
        incremental_column=incremental_column,
        incremental_column_data_type=destination_types.get(incremental_column, ""),
    )
    if not key_columns:
        logger.info(
            "Pocket %s is being rebuilt in FULL: no row-identity key is usable "
            "for an incremental patch (model fact primary key %s, cached table "
            "%s.%s exposes %d columns, watermark %r). Matching the DELETE on the "
            "watermark VALUE instead would leave the superseded copy of every "
            "edited row in the cache (Bug-8699).",
            pocket.id, list(key_candidates) or "not declared/ambiguous",
            target_schema, target_table, len(destination_columns),
            incremental_column,
        )
        return False

    quoted_keys = tuple(_quote_ident(k) for k in key_columns)
    quoted_inc = _quote_ident(incremental_column)
    quoted_destination_columns = tuple(
        _quote_ident(c) for c in destination_columns
    )

    # The cached rows must really be keyed by this column set before it can be
    # used to delete them. A model join that fans the fact grain out, or a cache
    # already duplicated by the historical Bug-8699 behaviour, fails here and is
    # repaired by the full rebuild.
    integrity = await sc.fetch_one(render(
        build_key_integrity_probe_sql(table_ref, quoted_keys)
    ))
    if (
        integrity is None
        or int(integrity.get("duplicate_keys") or 0) > 0
        or int(integrity.get("null_keys") or 0) > 0
    ):
        logger.warning(
            "Pocket %s is being rebuilt in FULL: its cached rows are not "
            "uniquely identified by %s (probe=%s), so an identity DELETE would "
            "remove the wrong rows (Bug-8699).",
            pocket.id, list(key_columns), integrity,
        )
        return False

    suffix = str(pocket.id).replace("-", "")[:16]
    delta_ref = _quote_ident(f"_tmp_{suffix}")
    keys_ref = _quote_ident(f"_tmpk_{suffix}")

    # Names of the temp tables this call ACTUALLY created. The cleanup below
    # drops only these, and never speculatively: an unqualified
    # ``DROP TABLE IF EXISTS "_tmpk_..."`` for a name that was never created as
    # a temp table would resolve through the search path and could hit a
    # PERMANENT table of that name in the target schema. Once the temp exists it
    # shadows any permanent namesake (``pg_temp`` sorts first), so dropping a
    # name we just created is always safe. There is deliberately no
    # pre-emptive DROP before the CREATEs either: the source pool issues
    # ``DISCARD TEMP`` on every hand-out (``shared/source_pool._reset_session``),
    # so the temp namespace is already clean, and a surprise collision should
    # fail the build loudly rather than silently drop something.
    created_temps: list[str] = []

    try:
        # Bug-8741: the outer REPEATABLE READ transaction gives the key set and
        # delta one snapshot. Keep key-set first as the stable documented shape,
        # but concurrent inserts/deletes can no longer appear in only one scan.
        key_plan = render_materialization_ctas(
            keys_ref, build_key_scan_sql(select_sql, quoted_keys, quoted_inc),
            target_connector=target_connector, temporary=True,
        )
        await sc.execute(key_plan.statements[0])
        created_temps.append(keys_ref)

        # The SOURCE's CURRENT population must be keyed by the declared identity
        # too — not just the cache and the delta. Reviewer round 3 reproduced the
        # gap live: when a join starts fanning the fact grain out AFTER the cache
        # was built, and the fanned row's own watermark never moves, the extra
        # copy is in the key set, absent from the delta, and its key IS already
        # cached. The orphan anti-join is a semi-join and the reconciliation
        # probe asks EXISTS, so neither can see MULTIPLICITY: the leg patched
        # happily
        # and the pocket under-reported permanently. This is the third and last
        # set the key has to identify, and it is load-bearing, not conservatism.
        key_set_integrity = await sc.fetch_one(render(
            build_key_integrity_probe_sql(keys_ref, quoted_keys)
        ))
        if (
            key_set_integrity is None
            or int(key_set_integrity.get("duplicate_keys") or 0) > 0
            or int(key_set_integrity.get("null_keys") or 0) > 0
        ):
            logger.warning(
                "Pocket %s is being rebuilt in FULL: the source's CURRENT "
                "population is not uniquely identified by %s (probe=%s), so a "
                "row the source now produces more than once could never reach "
                "the cache (Bug-8699).",
                pocket.id, list(key_columns), key_set_integrity,
            )
            return False

        # Computed HERE, immediately before the delta statement, and NOT at the
        # top of the leg. The source clock expression is evaluated when this
        # statement runs, so any work between the measurement and statement
        # slides the window's START forward by that much — the unsafe direction,
        # and silent, because an updated row's key is already cached and no
        # probe fires on it. The key scan above is a full source scan, so that
        # gap is not small.
        elapsed = window_elapsed_seconds(window_start)
        if elapsed is None:
            logger.warning(
                "Pocket %s is being rebuilt in FULL: the delta window anchor "
                "(%s) is not in the past, so the clock that stamped the last "
                "completed run and the clock reading it disagree by more than "
                "the whole lookback. A clamped one-second window would leave "
                "every changed row stale and silent.",
                pocket.id, window_start,
            )
            return False
        # The window is evaluated on the SOURCE's clock, in the watermark
        # column's own type — never as a UTC literal, which is silently wrong
        # against a naive ``timestamp`` column and truncates a ``date`` one.
        window_expression = build_window_expression(
            elapsed, destination_types.get(incremental_column, "")
        )
        delta_plan = render_materialization_ctas(
            delta_ref, select_sql,
            target_connector=target_connector, temporary=True,
            canonical_where=f"{quoted_inc} >= {window_expression}",
        )
        await sc.execute(delta_plan.statements[0])
        created_temps.append(delta_ref)
        delta_integrity = await sc.fetch_one(render(
            build_key_integrity_probe_sql(delta_ref, quoted_keys)
        ))
        if (
            delta_integrity is None
            or int(delta_integrity.get("duplicate_keys") or 0) > 0
            or int(delta_integrity.get("null_keys") or 0) > 0
        ):
            logger.warning(
                "Pocket %s is being rebuilt in FULL: the delta the source "
                "produced is not uniquely identified by %s (probe=%s), so the "
                "declared key does not identify a row of this pocket "
                "(Bug-8699).",
                pocket.id, list(key_columns), delta_integrity,
            )
            return False

        # A source presenting an EMPTY population is almost always a
        # TRUNCATE-and-reload caught mid-flight, not a real mass deletion. The
        # orphan anti-join would evict the entire cache and the INSERT would
        # restore only the delta window. Refuse unless the cache AND the delta
        # agree the population really is empty; the full rebuild reaches the
        # same answer safely, including for a genuine emptying. A non-empty
        # delta beside an empty key set is direct evidence the two snapshots
        # disagree (reviewer round 2).
        #
        # Every ``None`` here is treated as REFUSE, not as zero: an unreadable
        # probe is exactly the state in which permitting an anti-join against an
        # unknown key set is most dangerous. (A ``COUNT(*)`` always returns a
        # row, so this is defence in depth, but the other probes in this
        # function fail closed on None and this one must not be the exception.)
        source_keys_row = await sc.fetch_one(render(build_key_count_sql(keys_ref)))
        if source_keys_row is None:
            logger.warning(
                "Pocket %s is being rebuilt in FULL: the source key-set count "
                "could not be read, so the orphan anti-join's blast radius is "
                "unknown.", pocket.id,
            )
            return False
        if int(source_keys_row.get("source_keys") or 0) == 0:
            cached_row = await sc.fetch_one(render(f"SELECT COUNT(*) AS c FROM {table_ref}"))
            delta_row = await sc.fetch_one(render(f"SELECT COUNT(*) AS c FROM {delta_ref}"))
            if (
                cached_row is None
                or delta_row is None
                or int(cached_row.get("c") or 0) > 0
                or int(delta_row.get("c") or 0) > 0
            ):
                logger.warning(
                    "Pocket %s is being rebuilt in FULL: the source produced an "
                    "EMPTY key set while the cache (%s) or the delta (%s) still "
                    "holds rows. An orphan anti-join against an empty population "
                    "would evict the whole cache; a source caught mid "
                    "TRUNCATE-and-reload looks exactly like this.",
                    pocket.id, cached_row, delta_row,
                )
                return False

        # THE invariant the leg rests on: every key the source currently
        # produces is either cached at that exact watermark or carried by the
        # delta. This replaced a growing enumeration of unsound shapes that
        # three consecutive review rounds each extended by one live-reproduced
        # member. See ``build_unreconciled_key_probe_sql``.
        unreconciled_row = await sc.fetch_one(render(
            build_unreconciled_key_probe_sql(
                table_ref, delta_ref, keys_ref, quoted_keys, quoted_inc
            )
        ))
        if (
            unreconciled_row is None
            or int(unreconciled_row.get("unreconciled_keys") or 0) > 0
        ):
            logger.warning(
                "Pocket %s is being rebuilt in FULL: the source produces rows "
                "the patch cannot account for (probe=%s) — a key that is not "
                "cached at all, or one cached at a DIFFERENT watermark than the "
                "source now reports while sitting outside the delta window. No "
                "windowed patch can reach either, so the cache would under-report "
                "or serve a stale value indefinitely.",
                pocket.id, unreconciled_row,
            )
            return False

        # All-or-nothing: the outer Bug-8741 REPEATABLE READ transaction keeps
        # the stable source snapshot and also prevents observation between the
        # delete and insert.
        await sc.execute(render(
            build_orphan_delete_sql(table_ref, keys_ref, quoted_keys)
        ))
        await sc.execute(render(
            build_identity_delete_sql(table_ref, delta_ref, quoted_keys)
        ))
        await sc.execute(render(
            build_insert_from_delta_sql(
                table_ref, delta_ref, quoted_destination_columns
            )
        ))
        # The refusals above all log; the success path must say so too, or an
        # operator has no way to tell a pocket that is quietly full-rebuilding
        # every run (the normal outcome — see Bug-8719) from one that is really
        # being patched. ``PocketRefreshRun.refresh_mode`` now records the
        # applied outcome, so the same fact is also visible in run history
        # (Bug-8740).
        logger.info(
            "Pocket %s was patched incrementally on key %s over the window "
            "starting %s (no full rebuild)",
            pocket.id, list(key_columns), window_start,
        )
    finally:
        # Best-effort: a failure to clean up must never mask the real error
        # being propagated.
        for _tmp in created_temps:
            try:
                await sc.execute(render(f"DROP TABLE IF EXISTS {_tmp}"))
            except Exception:  # noqa: BLE001 - cleanup only
                logger.debug(
                    "Pocket %s: could not drop temp table %s", pocket.id, _tmp,
                    exc_info=True,
                )
    return True


async def _refresh_same_db(
    pocket: PocketDefinition,
    target_conn: ProjectConnection,
    target_schema: str,
    target_table: str,
    table_ref: str,
    token: str,
    refresh_mode: str,
    db: AsyncSession,
    *,
    build_state: PocketBuildState,
    window_start: datetime | None = None,
    key_candidates: tuple[str, ...] = (),
    watermark_coverage_proven: bool = False,
    target_connector: str = "postgresql",
    population_sink: dict | None = None,
    column_identity_sink: list[dict[str, str]] | None = None,
    compile_evidence: dict | None = None,
    previous_table: str | None = None,
    compile_source_select: Callable[[], Awaitable[str]] | None = None,
) -> tuple[int | None, int | None, str]:
    if compile_source_select is not None:
        select_sql = await compile_source_select()
    else:
        select_sql = await _get_rewritten_sql(pocket.model_id, pocket.defining_sql, token,
            population_sink=population_sink, column_identity_sink=column_identity_sink, compile_evidence=compile_evidence,
            **({"fact_group_id": pocket.fact_group_id} if getattr(pocket, "fact_group_id", None) is not None else {}))
    keys = (compile_evidence or {}).get("keys", BuildJoinKeys())
    if keys.checks or (population_sink and getattr(pocket, "population_predicates", None) != population_sink):
        refresh_mode = "full"

    live_table = previous_table or target_table
    async with open_source_connection(target_conn, purpose="pocket_refresh", tenant_session=db) as sc:
        table_exists = await _table_exists_via(sc, target_schema, live_table)

    use_incremental = supports(target_connector, "incremental_delete_insert") and should_refresh_incrementally(
        incremental_column=pocket.incremental_column,
        refresh_mode=refresh_mode,
        table_exists=table_exists,
        build_state=build_state,
        window_start=window_start,
        watermark_coverage_proven=watermark_coverage_proven,
    )
    if not use_incremental and pocket.incremental_column and table_exists:
        logger.info(
            "Pocket %s has an incremental column but is being rebuilt in "
            "FULL (mode=%s entry_status=%s built_for=%s/%s deployed=%s/%s "
            "window_start=%s watermark_coverage_proven=%s): a partial rebuild "
            "of a matcher-refused or joined pocket "
            "would leave superseded rows in place and then stamp the table "
            "as current (Bug-8431); an unanchored window would silently drop "
            "every row that changed since the last successful run "
            "(Bug-8700); Bug-8745 refuses an unproven joined-table watermark "
            "coverage set",
            pocket.id, refresh_mode, build_state.entry_status,
            build_state.built_for_version_id, build_state.built_for_epoch,
            build_state.deployed_version_id, build_state.deploy_epoch,
            window_start, watermark_coverage_proven,
        )

    patched = False
    if use_incremental and window_start is not None:
        # This is the one pocket-refresh exception to operation-scoped checkout:
        # its temp tables are session-local and its three writes are explicitly
        # transactional. Retaining one checkout is therefore required, not an
        # incidental multi-statement convenience.
        async with open_source_connection(
            target_conn, purpose="pocket_refresh", tenant_session=db, transactional=True,
        ) as sc:
            if live_table != target_table:
                live_ref = _quoted_table_ref(target_schema, live_table)
                await sc.execute(render_materialization_statement(
                    f"CREATE TABLE {table_ref} AS SELECT * FROM {live_ref}",
                    target_connector=target_connector,
                ))
            patched = await _run_incremental_leg(
                sc,
                pocket=pocket,
                select_sql=select_sql,
                table_ref=table_ref,
                target_schema=target_schema,
                target_table=target_table,
                target_connector=target_connector,
                window_start=window_start,
                key_candidates=key_candidates,
            )

    if not patched:
        plan = render_materialization_ctas(
            table_ref, keys.select(select_sql, target_connector), target_connector=target_connector,
        )
        async with open_source_connection(target_conn, purpose="pocket_refresh", tenant_session=db) as sc:
            for statement in plan.statements:
                await sc.execute(statement)
        await keys.read_ctas(target_conn, f"{target_schema}.{target_table}", target_connector, db)

    async with open_source_connection(target_conn, purpose="pocket_refresh", tenant_session=db) as sc:
        row = await sc.fetch_one(render_materialization_statement(
            f"SELECT COUNT(*) AS c FROM {table_ref}", target_connector=target_connector,
        ))
        row_count = int(row["c"]) if row and row.get("c") is not None else None

        storage_bytes = await table_storage_bytes(
            target_conn, target_schema, target_table, source_connection=sc, tenant_session=db,
        )

    return row_count, storage_bytes, ("incremental" if patched else "full")


async def _refresh_cross_db(
    pocket: PocketDefinition,
    target_conn: ProjectConnection,
    target_schema: str,
    target_table: str,
    table_ref: str,
    token: str,
    db: AsyncSession,
    *,
    source_conn: ProjectConnection | None = None,
    population_sink: dict | None = None,
    column_identity_sink: list[dict[str, str]] | None = None,
    compile_evidence: dict | None = None,
    compile_source_select: Callable[[], Awaitable[str]] | None = None,
) -> tuple[int | None, int | None]:
    """Materialise a pocket across databases by streaming into staging.

    Takes no ``refresh_mode``: this path is ALWAYS a full replace.
    ``stream_to_staging_table`` builds a fresh staging table and atomically swaps
    it in, so there is no delta leg here and no incremental-vs-full decision to
    make (which is also why the Bug-8431 guard applies only to
    ``_refresh_same_db``). It used to accept ``refresh_mode`` and ignore it,
    which read as though the mode were honoured — the same false-premise shape
    that let Bug-8431's pocket leg ship unguarded (round-2 review finding 5).
    """
    if compile_source_select is not None:
        rewritten_sql = await compile_source_select()
    else:
        rewritten_sql = await _get_rewritten_sql(pocket.model_id, pocket.defining_sql, token,
            population_sink=population_sink, column_identity_sink=column_identity_sink, compile_evidence=compile_evidence,
            **({"fact_group_id": pocket.fact_group_id} if getattr(pocket, "fact_group_id", None) is not None else {}))
    source_conn = source_conn or await resolve_source_connection(pocket.model_id, db)

    await ensure_target_schema(target_conn, target_schema, tenant_session=db)

    declared_types: dict[str, str] = {}
    source_types: dict[str, str] = {}
    target_connector = normalize_connection_type(target_conn.connection_type)
    round_trip: RoundTripCheck | None = None

    keys = (compile_evidence or {}).get("keys", BuildJoinKeys())
    source_sql = keys.select(rewritten_sql, normalize_connection_type(source_conn.connection_type))

    async def _streaming_batches():
        nonlocal round_trip
        async with open_source_connection(source_conn, purpose="pocket_refresh", tenant_session=db) as sc:
            async with aclosing(batches_with_declared_types(
                keys.batches(sc.fetch_batched(source_sql, batch_size=20_000, column_types=source_types), source_types),
                source_types, declared_types,
                source_dialect=normalize_connection_type(source_conn.connection_type),
                target_connector=target_connector,
                artifact="Pocket",
            )) as batches:
                async for batch in batches:
                    if batch:
                        if round_trip is None:
                            round_trip = RoundTripCheck(
                                [(name, None) for name in batch[0]], target_connector, artifact_kind="Pocket",
                            )
                        round_trip.observe(batch)
                    yield batch

    async def _verify_staging(staging_table: str) -> None:
        check = round_trip or RoundTripCheck(
            [(name, None) for name in declared_types], target_connector, artifact_kind="Pocket",
        )
        await check_cross_database_build(
            target_conn, check, target_schema, staging_table,
            aggregate=target_table, tenant_session=db,
        )

    # Pocket targets are gated to postgresql/redshift above, so the staging
    # target never needs a BigQuery project qualifier (F-005-17: the old
    # `target_project` plumbing was dead — `bq_project` was always "").
    row_count = await stream_to_staging_table(
        target_conn, target_schema, target_table,
        _streaming_batches(),
        batch_size=20_000,
        infer_types_fn=lambda rows, columns, declared, prior: _infer_col_types(
            rows, columns, declared, prior, target_connector=target_connector,
        ),
        declared_types=declared_types,
        tenant_session=db,
        validate_staging=_verify_staging,
    )

    async with open_source_connection(target_conn, purpose="pocket_refresh", tenant_session=db) as sc:
        storage_bytes = await table_storage_bytes(
            target_conn, target_schema, target_table, source_connection=sc, tenant_session=db,
        )

    return row_count, storage_bytes


async def pocket_storage_is_absent(pocket: PocketDefinition, db: AsyncSession) -> bool:
    """A confirmed drop or a never-attempted build has no outstanding table."""
    from sqlalchemy import exists, select

    if getattr(pocket, "built_for_storage_binding", None) == {}:
        return True
    if any(getattr(pocket, field, None) is not None for field in (
        "built_for_storage_binding", "target_schema", "row_count", "storage_bytes",
        "last_refresh_at", "row_manifest",
    )):
        return False
    return not await db.scalar(select(exists().where(
        PocketRefreshRun.pocket_definition_id == pocket.id,
        PocketRefreshRun.status != "queued",
    )))


async def resolve_pocket_physical_table(
    pocket: PocketDefinition,
    db: AsyncSession,
) -> tuple[Any, str, str, str] | None:
    """Resolve a validated pocket target to detached cleanup identity.

    Returns ``(connection, connector, schema, qualified_table_name)`` and
    performs the same cross-project and connector checks as the ordinary drop
    path.  Bug-8140's post-commit cleanup outbox snapshots this result before
    the owning model/target/connection metadata can be deleted.
    """
    target = await db.get(DataTarget, pocket.target_id)
    if target is None:
        return None

    # Bug-5500 fail-closed: never issue DROP TABLE against a target connection
    # in a different project than the pocket's owning model. A cross-project
    # row here would drop a table on another project's database. Resolve through
    # the shared scope guard and refuse (skip the drop) on mismatch rather than
    # execute destructive DDL elsewhere. Missing connection/model also leaves
    # the physical identity unresolved; the drop caller must not claim cleanup.
    try:
        conn = await resolve_endpoint_connection_for_model(
            db, target, model_id=pocket.model_id
        )
    except CrossProjectConnectionError:
        logger.error(
            "resolve_pocket_physical_table: refusing pocket %s storage — its "
            "target connection is not in the project of model %s "
            "(rejected fail-closed)",
            pocket.id, pocket.model_id,
        )
        return None
    except ValueError:
        return None

    connector = normalize_connection_type(conn.connection_type)
    if connector not in _POCKET_TARGET_CONNECTORS:
        return None

    # A successful DROP on a repointed connection says nothing about the table
    # left by the build. Compare against the detached endpoint we will actually
    # dial, so an ORM refresh cannot redirect DDL after the identity proof.
    recorded = getattr(pocket, "built_for_storage_binding", None)
    if not isinstance(recorded, dict):
        return None
    try:
        conn, _ = await prove_target_cleanup_connection(
            target, conn, ArtifactTargetBuildBinding.from_dict(recorded), tenant_session=db,
        )
    except Exception:
        logger.warning("Could not confirm pocket %s cleanup identity", pocket.id, exc_info=True)
        return None
    if conn is None:
        return None

    target_schema, target_table = _resolve_target_location(pocket, target)

    if connector == "bigquery":
        # Bug-5475: BigQuery targets qualify the dataset/project via the shared
        # target resolver, then quote with backticks (never double quotes).
        defaults = await resolve_aggregate_target_defaults(
            tenant_session=db, project_id=conn.project_id,
        )
        from shared.config.source_db import resolve_connection_bq_project

        tgt_ref = resolve_target_schema(
            "bigquery", target.config or {}, defaults,
            schema_override=pocket.target_schema,
            connection_bq_project=resolve_connection_bq_project(conn),
        )
        dotted = tgt_ref.qualified_table(target_table)
        target_schema = tgt_ref.schema
    else:
        dotted = f"{target_schema}.{target_table}" if target_schema else target_table

    if "physical_table_name" in recorded and (
        recorded["physical_table_name"] != target_table or recorded.get("target_schema") != target_schema
    ):
        return None
    return conn, connector, target_schema, dotted


async def drop_pocket_storage(
    pocket: PocketDefinition,
    db: AsyncSession,
    *,
    target_conn_override: Any = None,
) -> None:
    """Return only after physical cleanup; unresolved storage raises.

    Callers may release capacity or delete metadata after this returns, so
    failure to locate storage must preserve its ownership and size markers.
    """
    identity = await _pocket_drop_identity(pocket, db, target_conn_override=target_conn_override)
    if identity is None:
        return
    conn, connector, _schema, dotted = identity
    table_ref = quote_table_ref("postgresql", dotted)

    await execute_source_ddl(
        conn, render_materialization_statement(
            f"DROP TABLE IF EXISTS {table_ref}", target_connector=connector,
        ), tenant_session=db,
    )
    forget_pocket_storage(pocket)


async def schedule_pocket_storage_drop(
    pocket: PocketDefinition,
    db: AsyncSession,
    *,
    target_conn_override: Any = None,
    requested_by: str,
) -> UUID | None:
    """Record the drop of the pocket's storage in the caller's transaction.

    Bug-13236: for a caller holding locks (refresh finalisation), the DROP is
    owned by the physical-cleanup outbox and runs after the commit with no
    lock held; ``attempt_scheduled_physical_cleanup`` drains it at once. The
    outbox retains the old physical name. The next build gets a fresh name,
    and the pocket's storage remains accounted until cleanup confirms the DROP.
    """
    from shared.physical_cleanup import schedule_table_physical_cleanup

    identity = await _pocket_drop_identity(pocket, db, target_conn_override=target_conn_override)
    if identity is not None:
        task_id = await schedule_table_physical_cleanup(
            db, artifact_kind="pocket", artifact_id=pocket.id, model_id=pocket.model_id,
            resolved=identity, requested_by=requested_by,
        )
        # The queued task may be retried after a later successful build. Never
        # give the next generation the same physical identity as that task.
        pocket.physical_table_name = new_artifact_table_name("pocket", None)
        return task_id
    return None


def forget_pocket_storage(pocket: PocketDefinition) -> None:
    pocket.target_schema = None
    pocket.storage_bytes = None
    pocket.row_count = None
    # An empty binding means the pocket no longer owns a physical table.
    pocket.built_for_storage_binding = {}


async def _pocket_drop_identity(
    pocket: PocketDefinition,
    db: AsyncSession,
    *,
    target_conn_override: Any = None,
) -> tuple[Any, str, str, str] | None:
    """``(connection, connector, schema, dotted_table)`` of the pocket's storage.

    ``None`` means the storage is already absent; an unresolvable location
    raises. ``target_conn_override`` pins the build's own connection, so a
    target re-pointed during the build is never the one dropped.
    """
    if target_conn_override is None:
        if getattr(pocket, "built_for_storage_binding", None) == {}:
            return None
        resolved = await resolve_pocket_physical_table(pocket, db)
        if resolved is None:
            if await pocket_storage_is_absent(pocket, db):
                return None
            raise ValueError("Pocket storage location could not be resolved; cleanup is unconfirmed.")
        return resolved
    else:
        # Refresh admission/eviction passes the detached build-start endpoint
        # (Bug-9427). A same-ID repoint must not redirect the destructive drop
        # to the replacement connection. Administrative/delete callers omit
        # this override and retain the scoped resolver's fail-closed checks.
        target = await db.get(DataTarget, pocket.target_id)
        if target is None:
            raise ValueError("Pocket storage target is missing; cleanup is unconfirmed.")
        conn = target_conn_override
        connector = normalize_connection_type(conn.connection_type)
        if connector not in _POCKET_TARGET_CONNECTORS:
            raise ValueError("Pocket storage connector is unsupported; cleanup is unconfirmed.")
        _schema, _table = _resolve_target_location(pocket, target)
        # The build-start location: schema and table, qualified, so the drop
        # does not depend on the connection's search path.
        dotted = f"{_schema}.{_table}" if _schema else _table
        if connector == "bigquery":
            defaults = await resolve_aggregate_target_defaults(
                tenant_session=db, project_id=conn.project_id,
            )
            from shared.config.source_db import resolve_connection_bq_project

            tgt_ref = resolve_target_schema(
                "bigquery", target.config or {}, defaults,
                schema_override=pocket.target_schema,
                connection_bq_project=resolve_connection_bq_project(conn),
            )
            _schema = tgt_ref.schema
            dotted = tgt_ref.qualified_table(_resolve_target_location(pocket, target)[1])
    return conn, connector, _schema, dotted
