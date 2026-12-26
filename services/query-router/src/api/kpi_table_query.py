"""Governed cached/live KPI scorecard values and original statement execution."""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from typing import Optional

from fastapi import HTTPException
from fastapi import status
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlglot import exp

from shared.config.bootstrap import system_snapshot_get
from shared.config.resolver import get_setting
from shared.db.models import Model
from shared.db.transaction_release import release_read_only_transaction
from shared.query_log_client_kinds import KPI_METADATA_ROUTE
from shared.security.execute_contract import (
    ROW_SECURITY_DENY_ALL_RULE_ID,
    row_security_denied_all,
    security_rules_from_execute_response,
)
from shared.semantic.kpi_dependency import build_graph, connected_kpi_names
from shared.semantic.kpi_freshness import KPI_EVALUATION_TTL_SECONDS
from shared.semantic.kpi_formatter import CURRENCY_FORMAT_TOKENS
from shared.semantic.kpi_formatter import format_value as format_kpi_value
from shared.semantic.kpi_targets import saved_target_expression
from shared.semantic.sql_nodes import render
from src.api.query_contracts import DeployedSnapshotConflict, ExecuteResponse
from src.ir.logical_query import BoundQuery
from src.ir.logical_query import LogicalQuery
from src.ir.logical_query import RouteDecision
from src.security import RowSecurityCompileError
from src.semantic.snapshot_resolver import SnapshotAuthority


def _detect_kpi_table(logical_query: LogicalQuery) -> bool:
    """Return True if the query references a $KPIs virtual table.

    F-001-04: PostgreSQL folds unquoted identifiers to lowercase, so a client
    issuing ``modelx$KPIs`` unquoted sends ``modelx$kpis``. Match the suffix
    case-insensitively so the scorecard table is reachable either way.
    """
    for table in logical_query.from_tables:
        if table.lower().endswith("$kpis"):
            return True
    return False


def _kpi_owner_error(http_status: int = 503, *, reason: str | None = None) -> HTTPException:
    """Preserve the owner's refusal, or report an unavailable live scorecard."""
    status_code = http_status if 400 <= http_status < 500 else 503
    detail = {"message": "Governed KPI evaluation unavailable", "error_type": "kpi_evaluation_unavailable"}
    if isinstance(reason, str) and reason:
        detail["message"] = f"{detail['message']}: {reason}"
    if status_code >= 500:
        detail["sqlstate"] = "58000"
    return HTTPException(status_code=status_code, detail=detail)


async def _handle_kpi_table_query(
    db: AsyncSession,
    model_id: str,
    logical_query: LogicalQuery,
    *,
    persona: Any | None = None,
    principal: Any | None = None,
    user_identity: str = "",
    tenant_id: str = "",
    client_kind: Optional[str] = None,
    server_row_cap: Optional[int] = None,
    bearer: str = "",
    query_scope: _owner_api_query_contracts.ExecuteRequest | None = None,
) -> ExecuteResponse:
    """Handle a query against the $KPIs virtual table.

    Uses a current kpi_latest row where admissible and obtains missing values
    through the governed model-service evaluator.

    Bug-3613 — gate + observe. Which KPIs a persona may see is decided by the
    model service, which owns KPI visibility: the handler asks it for the
    persona's deployed KPIs (``GET .../kpis?deployed_only=true&persona_id=``)
    and withholds every other row. That listing proves each KPI's evaluation
    against the persona surface, so allow-list and column-security
    restrictions (Bug-6139) are applied there, not re-derived here. An
    unavailable listing withholds every row (fail-closed). The response is
    then routed through ``record_query_success`` so $KPIs traffic produces a
    QueryLog / metrics / audit row like every other query, and the caller's
    ``row_limit`` (already folded into ``logical_query.limit`` at the clamp in
    step 1.2) is honoured.

    Run a grouped scorecard through the model-service batch owner, which
    binds each KPI and its dependencies in their governed fact groups. For a
    legacy model without fact groups, the global artifact is available only
    to callers without active row policy or persona default filters. A
    pre-aggregated total cannot be filtered at serve time.

    The model-service visibility listing stays a per-KPI withhold below. It
    decides WHICH KPIs a persona may see, not which rows the value is computed
    over, so the global value remains honest for every KPI that survives it.
    """
    import src.api.query_success_log as query_success_log

    from shared.db.models import KPI, KPILatest

    if query_scope is not None and query_scope.session_vars:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "$KPIs cannot be queried through JDBC in a session-variable "
                "context, because cached KPI rows cannot apply a SET app.* filter "
                "at read time. RESET the session variable, or query the "
                "underlying measure instead."
            ),
        )

    start_ms = time.monotonic()

    # Consolidation (review 1B/1C): ONE deployment authority for the whole
    # request, captured before anything reads deployment state.
    #
    # This handler used to decide deployment three separate times — the value
    # query joined live ``Model.deploy_epoch``, the security shape was resolved
    # only when a persona existed, and the display names came from an
    # independent ``ModelVersion`` reload. Nothing tied them to one moment, so a
    # deploy landing mid-request could pair a value evaluated under the NEW
    # definition with lineage and metadata from the OLD one, and a request with
    # no persona never validated the snapshot at all.
    #
    # Load the model once, capture its deployment identity, and resolve the
    # shape from THAT object. Everything below reads the captured values. An
    # in-flight request may finish against the older deployment after a newer
    # one lands; it simply stays on that one end to end.
    from sqlalchemy.orm import selectinload

    _kpi_model = (
        await db.execute(
            select(Model)
            .where(Model.id == uuid.UUID(model_id))
            .options(selectinload(Model.project))
        )
    ).scalar_one_or_none()
    if _kpi_model is None:
        # Bug-5413: a since-deleted model fails closed rather than silently
        # skipping observation.
        _owner_api_query_failure_log.logger.warning(
            "$KPIs query for deleted model %s by user=%s — returning 404",
            model_id, user_identity,
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Model {model_id} not found.",
        )
    _captured_version_id = getattr(_kpi_model, "deployed_version_id", None)
    _captured_epoch = getattr(_kpi_model, "deploy_epoch", None)

    # Resolved for EVERY row-serving caller, not only when a persona is
    # bound: "the snapshot cannot be read" is not "the model is undeployed",
    # and a scorecard must not be served from an unreadable deployment even
    # when the result would otherwise be empty.
    _kpi_authority, _kpi_authority_shape = await _owner_semantic_snapshot_resolver.resolve_snapshot_authority(
        _kpi_model, db,
    )
    if _kpi_authority is SnapshotAuthority.DEPLOYED_SNAPSHOT_INVALID:
        raise DeployedSnapshotConflict()

    # A scorecard does not have one bound population: its KPIs and their
    # dependencies can bind to different groups. Let the live batch use the
    # ordinary governed query path for each KPI, including an implicit group.
    grouped_evaluation = query_scope is not None or bool(
        getattr(_kpi_authority_shape, "fact_groups", None)
    )
    _kpi_artifact_skip_reason: str | None = None
    if not grouped_evaluation:
        if principal is not None:
            try:
                compiled = await _owner_src_security.compile_row_security(model_id, principal, db)
            except RowSecurityCompileError:
                _kpi_artifact_skip_reason = "rls_live"
            else:
                if (_owner_src_security.has_active_rules(compiled)
                        and not getattr(persona, "bypass_row_security", False)):
                    _kpi_artifact_skip_reason = "rls_live"
        if _kpi_artifact_skip_reason is None and getattr(persona, "default_filters", None):
            _kpi_artifact_skip_reason = "default_filters_live"
    _kpi_artifact_withheld = grouped_evaluation or _kpi_artifact_skip_reason is not None

    cached_values = {}
    if not _kpi_artifact_withheld and _captured_version_id is not None and _captured_epoch is not None:
        result = await db.execute(
            select(KPILatest, KPI.id)
            .select_from(KPI)
            .join(KPILatest, and_(
                KPILatest.kpi_id == KPI.id,
                KPILatest.model_id == KPI.model_id,
                KPILatest.evaluated_for_version_id == _captured_version_id,
                KPILatest.evaluated_for_epoch == _captured_epoch,
                KPILatest.evaluated_for_data_epoch == _kpi_model.data_epoch,
                KPILatest.evaluation_failed.is_(False),
                KPILatest.eval_started_at >= (
                    func.clock_timestamp() - timedelta(seconds=KPI_EVALUATION_TTL_SECONDS)
                ),
            ))
            .where(KPI.model_id == _kpi_model.id, KPI.is_deployed.is_(True))
        )
        cached_values = {str(latest.kpi_id): latest for latest, _ in result.all() if latest is not None}

    # Bug-9490 (review F1): deployed KPI definitions keyed by id, used to
    # authorise each served row against the definition its value came from.
    _deployed_kpis_by_id: dict[str, Any] = {}
    # Bug-9490 (review 1A): the deployed KPI graph is built whenever a shape
    # exists, INDEPENDENT of whether a lineage gate runs. Building it only
    # under the gate while the row loop below demanded an entry from it meant
    # an unrestricted persona — an empty allow-list is unrestricted, and a
    # dimension-only or RLS-bypass persona is too — matched no entry and had
    # EVERY row discarded. The expensive part is the lineage walk, not this
    # index, so gating the index bought nothing and blanked scorecards.
    deployed_rows = getattr(_kpi_authority_shape, "kpi_rows", None) or []
    for _row in deployed_rows:
        _kid = _row.get("id")
        if _kid is not None:
            _deployed_kpis_by_id[str(_kid)] = SimpleNamespace(**_row)

    # Use the same owner admission for cached and live scorecards, including
    # publication and persona visibility of every dependency.
    owner_params = [("deployed_only", "true")]
    if persona is not None:
        owner_params.append(("persona_id", str(persona.id)))
    if query_scope is not None:
        if query_scope.fact_group_id is not None:
            owner_params.append(("fact_group_id", query_scope.fact_group_id))
        owner_params.extend(("model_fact_group", f"{mid}:{gid}") for mid, gid in (query_scope.model_fact_groups or {}).items())
        owner_params.extend(("model_persona", f"{mid}:{pid}") for mid, pid in (query_scope.model_personas or {}).items())

    async def load_inventory() -> tuple[set[str], dict[str, datetime | None]]:
        visible_kpi_ids: set[str] = set()
        cache_valid_after: dict[str, datetime | None] = {}
        try:
            import httpx

            inventory_params = owner_params
            if _captured_epoch is not None:
                inventory_params = [*owner_params, ("expected_deploy_epoch", str(_captured_epoch))]
            url = (
                f"{_owner_config_settings.get_settings().MODEL_SERVICE_URL}/api/v1/projects/"
                f"{_kpi_model.project_id}/models/{model_id}/kpis"
            )
            await release_read_only_transaction(db)
            async with httpx.AsyncClient(timeout=system_snapshot_get("query.kpi_inventory_timeout_seconds")) as client:
                response = await client.get(
                    url, headers={"Authorization": f"Bearer {bearer}"}, params=inventory_params,
                )
            if not 200 <= response.status_code < 300:
                raise _kpi_owner_error(response.status_code)
            inventory = response.json()
            if not isinstance(inventory, list):
                raise ValueError("Invalid governed KPI inventory")
            for row in inventory:
                if not isinstance(row, dict) or not row.get("id"):
                    raise ValueError("Invalid governed KPI inventory entry")
                kpi_id = str(row["id"])
                visible_kpi_ids.add(kpi_id)
                if "evaluation_valid_after" in row:
                    stamp = row["evaluation_valid_after"]
                    valid_after = datetime.fromisoformat(stamp) if stamp is not None else None
                    if valid_after is not None and valid_after.tzinfo is None:
                        raise ValueError("Invalid KPI publication timestamp")
                    cache_valid_after[kpi_id] = valid_after
        except HTTPException:
            raise
        except Exception as exc:
            raise _kpi_owner_error() from exc
        return visible_kpi_ids, cache_valid_after

    async def evaluate_live(
        definitions: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str | None, HTTPException], dict[str, set[str]]]:
        policies: dict[str, set[str]] = {}
        live_rows: list[dict[str, Any]] = []
        failures: dict[str | None, HTTPException] = {}
        # The existing evaluator owns every KPI dependency and governed leg.
        # A scoped batch is live-only and never publishes global latest values.
        import httpx
        params = owner_params
        if _kpi_artifact_withheld:
            params = [*owner_params, ("expected_deployed_version_id", str(_captured_version_id))]
            if _captured_epoch is not None:
                params.append(("expected_deploy_epoch", str(_captured_epoch)))
        url = f"{_owner_config_settings.get_settings().MODEL_SERVICE_URL}/api/v1/projects/{_kpi_model.project_id}/models/{model_id}/kpis/evaluate-batch"
        try:
            await release_read_only_transaction(db)
            async with httpx.AsyncClient(timeout=system_snapshot_get("query.kpi_batch_timeout_seconds")) as client:
                response = await client.post(url, headers={"Authorization": f"Bearer {bearer}"},
                    params=params, json={"kpi_ids": list(definitions), "session_vars": query_scope.session_vars if query_scope is not None else {}})
            if response.status_code >= 400:
                raise _kpi_owner_error(response.status_code)
            results = response.json()["results"]
            if not isinstance(results, list):
                raise ValueError("Invalid KPI batch")
            for result in results:
                definition = definitions.get(str(result.get("kpi_id")))
                if definition is None or result.get("withheld") is not False:
                    continue
                failed = result.get("evaluation_failed")
                if failed is not False:
                    reason = None
                    if failed is True:
                        reason = result.get("evaluation_failure_reason") or result.get("status_label")
                    name = getattr(definition, "name", None)
                    failures.setdefault(name if isinstance(name, str) else None, _kpi_owner_error(reason=reason))
                    continue
                rules = security_rules_from_execute_response(result)
                if result.get("row_security_restricted") is True:
                    rules.add(ROW_SECURITY_DENY_ALL_RULE_ID)
                policies[definition.name] = rules
                if result.get("composite_status") == "restricted":
                    continue
                live_rows.append({"kpi_name": definition.name,
                    "value": result.get("value_str") if result.get("value_str") is not None else result.get("value"),
                    **{key: result.get(key) for key in ("target", "status", "status_label", "trend_pct", "formatted_value")},
                    "evaluated_at": result.get("evaluated_at")})
        except HTTPException:
            raise
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise _kpi_owner_error() from exc
        return live_rows, failures, policies

    if _kpi_artifact_withheld and _captured_version_id is None:
        raise HTTPException(status_code=409, detail="Model is not deployed")
    owner_inventory = (
        await load_inventory()
        if _deployed_kpis_by_id and (_kpi_artifact_withheld or _captured_epoch is not None)
        else (set(), {})
    )
    evaluated_live = False
    failures: dict[str | None, HTTPException] = {}
    live_policies: dict[str, set[str]] = {}
    for attempt in range(2):
        visible_kpi_ids, cache_valid_after = owner_inventory
        cached_ids: set[str] = set()
        for kpi_id, latest in cached_values.items():
            if kpi_id not in _deployed_kpis_by_id or kpi_id not in cache_valid_after:
                continue
            valid_after = cache_valid_after[kpi_id]
            if valid_after is None or (latest.eval_started_at is not None and latest.eval_started_at >= valid_after):
                cached_ids.add(kpi_id)
        live_ids = (visible_kpi_ids & _deployed_kpis_by_id.keys()) - cached_ids
        if cached_ids:
            # Related values must come from one evaluation. A recently
            # refreshed child can still disagree with its stored parent.
            graph = build_graph([
                {
                    **row,
                    "target_expression": saved_target_expression(row.get("target_type"), row.get("target_expression")),
                }
                for row in deployed_rows
                if str(row.get("id")) in visible_kpi_ids and row.get("name")
            ])
            markers = {}
            refresh_names = set()
            for name, node in graph.items():
                kpi_id = str(node.kpi_id)
                if kpi_id in live_ids:
                    refresh_names.add(name)
                if kpi_id in cached_ids:
                    latest = cached_values[kpi_id]
                    if latest.eval_generation is not None:
                        # A degraded writer can retain a previous generation
                        # while writing a new value and start timestamp.
                        markers[name] = (latest.eval_generation, latest.eval_started_at)
            for name, node in graph.items():
                marker = markers.get(name)
                if any(
                    marker is None or markers.get(dep) != marker
                    for dep in node.depends_on if dep in graph
                ):
                    refresh_names.add(name)
            if refresh_names:
                live_ids.update(
                    str(graph[name].kpi_id)
                    for name in connected_kpi_names(graph, refresh_names)
                )
        admitted_cache = [latest for kpi_id, latest in cached_values.items()
                          if kpi_id in cached_ids and kpi_id not in live_ids]
        live_kpi_definitions = {
            kpi_id: definition for kpi_id, definition in _deployed_kpis_by_id.items()
            if kpi_id in live_ids
        }

        if not live_kpi_definitions:
            live_rows = []
            failures = {}
            live_policies = {}
            break
        live_rows, failures, live_policies = await evaluate_live(live_kpi_definitions)
        evaluated_live = True
        if cached_ids or attempt:
            # A publication change can withhold a live dependency after its
            # cached parent was admitted. Recheck with the owner before mixing
            # the two, and rebuild the rowset once from the current admission.
            current_inventory = await load_inventory()
            if current_inventory != owner_inventory:
                if attempt:
                    raise HTTPException(status_code=409, detail="KPI publication changed during evaluation")
                owner_inventory = current_inventory
                continue
        break

    if evaluated_live and not _kpi_artifact_withheld:
        # Stored and live rows must describe the same model state.
        current = (await db.execute(
            select(Model.deployed_version_id, Model.deploy_epoch, Model.data_epoch)
            .where(Model.id == _kpi_model.id)
        )).one_or_none()
        if current != (_captured_version_id, _captured_epoch, _kpi_model.data_epoch):
            raise HTTPException(status_code=409, detail="Model changed during KPI evaluation")

    # Bug-8305: $KPIs presentational metadata (the served kpi_name) must be
    # DEPLOYED-SNAPSHOT-AUTHORITATIVE, mirroring the deploy-pinning contract the
    # value already follows. ``kpi_latest.kpi_name`` is upserted from the LIVE
    # KPI row (kpi.name) on every evaluation — including draft evaluations opened
    # in the scorecard — so an undeployed KPI RENAME would surface in $KPIs before
    # redeploy. Source the name from the model's deployed version snapshot
    # (``snapshot_json["kpis"]``, frozen at deploy) keyed by kpi_id; fall back to
    # the live/latest name only when the snapshot has no entry for that KPI (e.g.
    # a legacy snapshot predating KPI serialisation). Bug-8369: the
    # ``formatted_value`` is likewise re-formatted from the deployed
    # definition with the shared KPI formatter (shared/semantic/kpi_formatter).
    # Bug-8305: the served ``kpi_name`` must be DEPLOYED-SNAPSHOT-AUTHORITATIVE,
    # mirroring the deploy-pinning the value already follows. ``kpi_latest``
    # upserts the name from the LIVE KPI row on every evaluation — including
    # draft evaluations opened in the scorecard — so an undeployed rename would
    # otherwise surface in $KPIs before redeploy.
    #
    # Consolidation: taken from the SAME captured shape that authorises the row,
    # not from an independent ModelVersion reload. The reload was a third
    # deployment read in one request and could disagree with the other two. The
    # name is now read directly off the deployed definition selected in the loop
    # below, so the name and the authorisation cannot come from different
    # versions even in principle.

    rows: list[dict[str, Any]] = []
    # Bug-10665: money KPIs show the model's currency (locale.currency,
    # resolved model -> project -> default), read once and only when a served
    # KPI is formatted as money.
    _kpi_currency: str | None = None
    if any(
        getattr(_deployed_kpis_by_id.get(str(_kl.kpi_id)), "format_token", None)
        in CURRENCY_FORMAT_TOKENS
        for _kl in admitted_cache
    ):
        _kpi_currency = await get_setting(
            "locale.currency", tenant_session=db,
            model_id=_kpi_model.id, project_id=_kpi_model.project_id,
        )
    for kpi_latest in admitted_cache:
        # Bug-9490 (review F1): authorise the DEPLOYED definition, which is the
        # one the served value was evaluated under. A row whose KPI is absent
        # from the deployment cannot be checked against anything authoritative,
        # so it is WITHHELD. This is unconditional: there is no live-definition
        # fallback and no exemption for a deployment whose snapshot carries no
        # KPI section at all. Such a deployment serves an empty scorecard until
        # it is redeployed, which is the behaviour operations expects — an
        # unauthorisable value is never served on the strength of its age.
        _kpi_definition = _deployed_kpis_by_id.get(str(kpi_latest.kpi_id))
        if _kpi_definition is None:
            continue
        # The name comes off the very definition that authorised this row, so
        # an undeployed rename cannot surface. ``kpi_latest.kpi_name`` remains
        # only for a deployed entry that carries no name at all.
        _authoritative_kpi_name = (
            getattr(_kpi_definition, "name", None) or kpi_latest.kpi_name
        )
        rows.append({
            "kpi_name": _authoritative_kpi_name,
            # Bug-11652: stored NUMERIC values stay exact through the statement;
            # they are typed for the wire once, after it.
            "value": kpi_latest.value,
            "target": kpi_latest.target,
            "status": kpi_latest.status,
            "status_label": kpi_latest.status_label,
            "trend_pct": kpi_latest.trend_pct,
            # Bug-8369: formatted from the deployed definition's format
            # fields, the same formatter and arguments the evaluator uses, so
            # an undeployed format edit cannot surface before redeploy.
            "formatted_value": format_kpi_value(
                kpi_latest.value,
                format_token=getattr(_kpi_definition, "format_token", None),
                format_custom=getattr(_kpi_definition, "format_custom", None),
                null_display_value=getattr(_kpi_definition, "null_display_value", None),
                unit_label=getattr(_kpi_definition, "unit_label", None),
                currency=_kpi_currency,
            ).display,
            "evaluated_at": kpi_latest.evaluated_at.isoformat() if kpi_latest.evaluated_at else None,
        })

    rows.extend(live_rows)

    columns = [
        "kpi_name", "value", "target", "status",
        "status_label", "trend_pct", "formatted_value", "evaluated_at",
    ]
    # An unsuitable artifact never becomes a fabricated empty aggregate.
    # Evaluate the original statement over legal cached or governed live rows,
    # once, before applying the server cap.
    from shared.result_column_names import _disambiguate_columns
    from shared.semantic.kpi_rowset import evaluate_kpi_query, kpi_query_error_sqlstate, required_kpi_names

    # Query-level denial means every relevant KPI was denied. A mixed result
    # keeps the allowed rows usable and reports any rules that narrowed them.
    policies = {row["kpi_name"]: set() for row in rows}
    policies.update(live_policies)
    required = required_kpi_names(
        logical_query.raw_query, set(policies), input_dialect=logical_query.input_dialect,
    )
    applicable = [policies[name] for name in required]
    applied_rule_ids = {rule for policy in applicable for rule in policy}
    if any(not row_security_denied_all(policy) for policy in applicable):
        applied_rule_ids.discard(ROW_SECURITY_DENY_ALL_RULE_ID)
    kpi_security_rule_ids = sorted(applied_rule_ids)

    if failures:
        # Only disregard an owner refusal when the statement definitively
        # excludes that row. Failed values cannot stand in for SQL NULLs.
        required_names = required_kpi_names(
            logical_query.raw_query, {name for name in failures if name is not None},
            input_dialect=logical_query.input_dialect,
        )
        for name, failure in failures.items():
            if name is None or name in required_names:
                raise failure

    # Without a deployed KPI definition there was no live evaluation. Keep the
    # withheld acknowledgement instead of deriving an aggregate from an
    # unavailable artifact. Grouped scorecards and successful live batches
    # retain normal SQL semantics over an empty rowset.
    if not _kpi_artifact_withheld or _deployed_kpis_by_id or grouped_evaluation:
        shaped_columns, shaped_rows, statement_error = evaluate_kpi_query(
            logical_query.raw_query, columns, rows, input_dialect=logical_query.input_dialect,
        )
        if statement_error is not None:
            raise HTTPException(status_code=422, detail={"message": statement_error, "error_type": "kpi_statement_error", "sqlstate": kpi_query_error_sqlstate(statement_error)})
        columns = [str(column) for column in shaped_columns]
        # Exact KPI decimals leave as Decimal, which this response carries as
        # exact text like every other /execute result and JDBC encoding.
        rows, columns = _disambiguate_columns(
            [dict(zip(columns, row)) for row in shaped_rows], columns,
            raw_records=shaped_rows,
        )

    # Bug-3613 + Bug-7998 / F-027-02: honour the caller's row_limit with
    # honest truncation reporting. When a server_row_cap is active,
    # logical_query.limit is the probe value (cap+1) — trim to the REAL cap
    # and report truncation so the caller never presents a capped $KPIs
    # extract as complete (same N+1 contract as the normal route).
    _kpi_truncated = False
    if server_row_cap is not None:
        _kpi_truncated = len(rows) > server_row_cap
        if _kpi_truncated:
            rows = rows[:server_row_cap]
    elif logical_query.limit is not None and len(rows) > logical_query.limit:
        rows = rows[: logical_query.limit]

    elapsed_ms = int((time.monotonic() - start_ms) * 1000)

    # Bug-3613: observe $KPIs like every other query. record_query_success
    # writes the QueryLog row, emits the Prometheus counters, the query-audit
    # log line and the ``query.execute`` platform audit record. We build a
    # minimal BoundQuery (the real Model + the parsed LogicalQuery; no
    # resolved measures/dimensions — $KPIs is a virtual metadata table) and a
    # RouteDecision tagged ``kpi_metadata``. log_miss=False: $KPIs never runs
    # a source query, so it is not an optimizer miss.
    # Bug-9894: when the artifact was refused, nothing was read from
    # ``kpi_latest`` -- the audit row and the caller-facing reason must say so
    # rather than print a read that never happened.
    if grouped_evaluation:
        routed_sql = "-- live governed KPI batch; no global kpi_latest read"
        _kpi_reason = "$KPIs virtual table — live evaluation within the governed scope"
    elif _kpi_artifact_withheld:
        routed_sql = (
            "-- no read: the pre-aggregated $KPIs artifact does not carry this "
            f"persona's filters ({_kpi_artifact_skip_reason})"
        )
        _kpi_reason = (
            "$KPIs virtual table — pre-aggregated artifact withheld "
            f"({_kpi_artifact_skip_reason}); recompute live on the persona path"
        )
    elif live_kpi_definitions:
        routed_sql = "-- current kpi_latest and governed KPI batch for missing values"
        _kpi_reason = "$KPIs virtual table — evaluated missing or stale KPI values live"
    else:
        routed_sql = render(exp.select(exp.Star()).from_("kpi_latest").where(
            exp.EQ(this=exp.column("model_id"), expression=exp.Literal.string(model_id))))
        _kpi_reason = "$KPIs virtual table — reading from kpi_latest"
    # Eager-load project: record_query_success reads model.project.display_name
    # for the per-model metrics labels, and a lazy relationship access outside
    # the load scope raises MissingGreenlet under async SQLAlchemy.
    # Consolidation: the model was loaded ONCE at the top of this handler, with
    # the same eager-loaded project this tail needs, and the deleted-model 404
    # (Bug-5413) was raised there. Re-querying it here was a second read of the
    # same row that could observe a different moment.
    model = _kpi_model
    bound = BoundQuery(
        logical_query=logical_query,
        model=model,
        resolved_measures=[],
        resolved_dimensions=[],
        resolved_filters=[],
    )
    # No aggregate or pocket: this decision never reaches a cache scan, so it
    # carries no admitted generation (Bug-8455 stamp guard).
    decision = RouteDecision(
        route_type=KPI_METADATA_ROUTE,
        rewritten_query=routed_sql,
        reason=_kpi_reason,
        aggregate_id=None,
        pocket_id=None,
    )
    # Carry the same live RLS evidence into the durable receipt that is
    # surfaced on the response. Admission of the global artifact and the
    # policy applied by a live evaluation are separate decisions.
    if kpi_security_rule_ids:
        decision.security_rules_applied = [
            {"rule_id": rule_id} for rule_id in kpi_security_rule_ids
        ]
    await query_success_log.record_query_success(
        db,
        bound=bound,
        decision=decision,
        elapsed_ms=elapsed_ms,
        rows_returned=len(rows),
        bytes_processed=0,
        user_identity=user_identity,
        tenant_id=tenant_id,
        persona=persona,
        client_kind=client_kind,
        log_miss=False,
        columns=columns,
    )

    return ExecuteResponse(
        rows=rows,
        columns=columns,
        route_type=KPI_METADATA_ROUTE,
        reason=_kpi_reason,
        aggregate_id=None,
        pocket_id=None,
        execution_ms=elapsed_ms,
        bytes_processed=0,
        rows_returned=len(rows),
        truncated=_kpi_truncated,
        row_limit=server_row_cap,
        routed_sql=routed_sql,
        security_rules_applied=kpi_security_rule_ids,
        kpi_artifact_skip_reason=_kpi_artifact_skip_reason,
        receipt_id=decision.receipt_id,
        **_owner_api_query_contracts._deployment_identity(model),
    )


import shared.config.settings as _owner_config_settings
import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_failure_log as _owner_api_query_failure_log
import src.security as _owner_src_security
import src.semantic.snapshot_resolver as _owner_semantic_snapshot_resolver
