"""Queries that reference a Named Query: row windows, stored results and live execution (Bug-10470: split out of ``routes``)."""
from __future__ import annotations

import time
import uuid
from datetime import datetime
from datetime import timezone
from types import SimpleNamespace
from typing import Any
from typing import Optional

from fastapi import HTTPException
from fastapi import status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.project_access import load_scoped_record
from shared.artifact_version_gate import serving_pair
from shared.artifact_target_binding import freeze_target_execution_connection
from shared.connection_scope import CrossProjectConnectionError
from shared.error_sanitizer import client_status_code
from shared.named_query.population_contract import NQ_CANONICAL_DIALECT
from shared.named_query.population_contract import NQ_CANONICAL_FORCE_ROUTE
from shared.named_query.population_contract import NQ_CANONICAL_INCLUDE_HIDDEN
from shared.named_query.population_contract import NQ_CANONICAL_PROTOCOL
from shared.named_query.population_contract import named_query_population_fingerprint
from shared.named_query.population_contract import named_query_population_manifest_matches
from shared.named_query.result_order import named_query_order_is_required
from shared.named_query.result_order import stored_result_order
from shared.named_query.star_expansion import expand_named_query_star_definition
from shared.named_query.star_expansion import is_expandable_star_definition
from shared.named_set_publication import NamedSetSnapshotInvalidError
from shared.security.predicate_compiler import RowSecurityCompileError
from shared.source_executor import QueryTimeoutError
from shared.source_updates import (
    SOURCE_UPDATE_REASON, SourceInvalidation, source_update_previous_refresh_time,
)
from src.api._sql_disclosure import source_error_detail
from src.api.query_contracts import DeployedSnapshotConflict, ExecuteResponse, ExplainResponse
from src.api.result_column_roles import execute_column_roles_and_period_types
from src.ir.logical_query import BoundQuery
from src.ir.logical_query import DeployedSnapshotUnavailableError
from src.ir.logical_query import LogicalQuery
from src.ir.logical_query import ModelNotDeployedError
from src.ir.logical_query import ResultTooLargeError
from src.ir.logical_query import RouteDecision
from src.ir.logical_query import raw_query_statement
from src.routing.artifact_generation_guard import ArtifactGenerationChangedError
from src.routing.named_query_resolver import NamedQueryUnknownReference
from src.routing.named_query_resolver import NamedQueryUnsupportedShape
from src.routing.named_query_resolver import NamedQueryWrongType
from src.routing.named_query_resolver import named_query_reference
from src.routing.router import _inject_security_where
from src.routing.router import _without_security_owners
from src.semantic.output_measures import bound_output_measures
from src.semantic.output_measures import measures_for_result


async def _load_named_query_artifact(db: AsyncSession, named_query_id: str) -> Any | None:
    """Read the live artifact used by serving and catalogue metadata."""
    from shared.db.models import NamedQueryArtifact

    try:
        identity = uuid.UUID(str(named_query_id))
    except (TypeError, ValueError):
        return None
    return (
        await db.execute(select(NamedQueryArtifact).where(
            NamedQueryArtifact.named_query_id == identity,
        ).execution_options(populate_existing=True))
    ).scalar_one_or_none()


def _source_invalidation(artifact: Any) -> SourceInvalidation | None:
    invalidated_at = getattr(artifact, "source_invalidated_at", None)
    if (
        isinstance(invalidated_at, datetime)
        and getattr(artifact, "source_update_was_servable", None) is True
        and getattr(artifact, "retired_at", None) is None
    ):
        return SourceInvalidation(invalidated_at, source_update_previous_refresh_time(
            getattr(artifact, "source_update_previous_manifest", None), artifact.last_refresh_at,
        ))
    return None


async def _remember_historical_order(
    db: AsyncSession, artifact_id: uuid.UUID, named_query_id: uuid.UUID,
    previous: dict, collations: dict[str, str],
) -> None:
    """Record catalogue proof against the same historical generation."""
    from shared.db.models import NamedQueryArtifact

    try:
        await db.execute(
            update(NamedQueryArtifact)
            .where(
                NamedQueryArtifact.id == artifact_id,
                NamedQueryArtifact.named_query_id == named_query_id,
                NamedQueryArtifact.source_update_epoch.is_not(None),
                NamedQueryArtifact.source_update_previous_manifest == previous,
            )
            .values(source_update_previous_manifest={**previous, "verified_order_collations": collations})
            .execution_options(synchronize_session=False)
        )
        await db.commit()
    except Exception:
        await db.rollback()
        _owner_api_query_failure_log.logger.warning(
            "Could not preserve historical ordering proof for Named Query artifact %s",
            artifact_id, exc_info=True,
        )


async def _deployed_named_query_snapshot(db: AsyncSession, model: Any) -> dict:
    """Load the deployed Named Query family; raises ``DeployedSnapshotUnavailableError``
    (a ``ValueError``) when unavailable."""
    return await _owner_routing_named_query_resolver.load_deployed_named_query_snapshot(db, model)


def _build_fingerprint(artifact, model_id, named_query_id, expanded_sql: str) -> str:
    """After deployment admission, verify today's projection against the original build."""
    return named_query_population_fingerprint(
        model_id=model_id, named_query_id=named_query_id,
        deployed_version_id=artifact.built_for_version_id,
        deploy_epoch=artifact.built_for_epoch, definition_sql=expanded_sql,
    )


async def _current_named_query_artifact_types(
    db: AsyncSession, model: Any, nq: Any, deployed_snapshot: dict,
) -> tuple[dict[str, str], str | None]:
    """Return output types and the generation proved for the deployed build."""
    from shared.artifact_version_gate import artifact_built_for_current

    artifact = await _load_named_query_artifact(db, nq.id)
    if artifact is None or artifact.status != "fresh" or not artifact_built_for_current(
        *serving_pair(artifact),
        model.deployed_version_id, model.deploy_epoch,
    ):
        return {}, None
    try:
        expanded = expand_named_query_star_definition(nq.definition_sql, deployed_snapshot)
    except ValueError:
        return {}, None
    fingerprint = _build_fingerprint(artifact, model.id, nq.id, expanded)
    manifest = artifact.row_manifest
    if not named_query_population_manifest_matches(
        manifest=manifest, active_refresh_run_id=artifact.active_refresh_run_id,
        expected_fingerprint=fingerprint,
    ):
        return {}, None
    columns = manifest.get("columns")
    if not isinstance(columns, list):
        return {}, None
    names = [entry.get("logical_name") for entry in columns if isinstance(entry, dict)]
    return {
        entry["logical_name"]: entry["output_type"]
        for entry in columns
        if isinstance(entry, dict)
        and isinstance(entry.get("logical_name"), str)
        and isinstance(entry.get("output_type"), str)
        and names.count(entry["logical_name"]) == 1
    }, str(artifact.active_refresh_run_id)


def _named_query_row_window(reference: Any) -> tuple[int, Optional[int], bool]:
    """The reference's ``(offset, limit, has_window)``.

    ONE predicate for "does this reference carry a row window", shared by the
    two places that must agree about it: the function that APPLIES the window
    and the live helper that must recompose ``truncated`` when it does. When
    those were two separate expressions they could drift into applying a window
    without recomputing the truncation marker, which is L2-F1 in a new costume.
    """
    if reference is None:
        return 0, None, False
    offset = getattr(reference, "offset", None) or 0
    limit = getattr(reference, "limit", None)
    return offset, limit, bool(offset) or limit is not None


def _apply_named_query_row_window(rows: list, reference: Any) -> list:
    """Apply a Named Query reference's trailing OFFSET/LIMIT to ``rows``.

    Bug-9398. Both are the CALLER's explicit intent, so neither sets the
    ``truncated`` marker — that marker means "the SERVER capped you", which is
    a different fact and one a BI client renders differently.

    OFFSET is applied before LIMIT, matching SQL. Accepting an OFFSET without
    applying it would silently return the WRONG ROWS, which is why the
    recogniser refuses any tail shape this cannot honour rather than parsing
    optimistically.

    Returns ``rows`` UNCHANGED (the same object) when there is no window, so
    the caller can tell "no window applied" from "window produced the same
    rows" without recomputing.
    """
    offset, limit, has_window = _named_query_row_window(reference)
    if not has_window:
        return rows
    out = rows[offset:] if offset else list(rows)
    if limit is not None:
        out = out[:limit]
    return out


async def resolve_named_query_definition(
    db, body, ref_name, *, persona=None, principal=None, bearer: str = "", implicit_match=False,
    named_query_aliases: dict[str, str] | None = None,
):
    """Find the deployed definition for a governed Named Query reference."""
    # --- Resolve the definition from the deployed snapshot (invariant 7) ---
    try:
        definitions, withdrawn = await _owner_routing_named_query_resolver.load_named_query_availability(
            body.model_id, db,
        )
    except DeployedSnapshotUnavailableError as exc:
        if implicit_match:
            # An optional acceleration candidate; the ordinary path answers.
            return None
        raise DeployedSnapshotConflict(exc) from exc
    relation_name = ref_name.lower()
    _key = relation_name if relation_name.startswith("@") else f"@{relation_name}"
    if implicit_match:
        # The matcher chose a deployed key. Caller aliases cannot redirect it.
        return definitions.get(_key)

    # An older gateway may still send generated names. Refuse those mappings
    # even if the spelling now belongs to a different deployed definition.
    aliases = {name.lower(): target for name, target in (named_query_aliases or {}).items()}
    target = aliases.get(relation_name)
    if (target is None or target.lower() == relation_name) and _key not in withdrawn:
        nq = definitions.get(_key)
        if nq is not None:
            return nq
        # A wrong-type diagnostic may only name a list the caller can discover.
        try:
            named_lists = await _owner_params_named_list_resolver.load_named_lists(body.model_id, db)
        except (DeployedSnapshotUnavailableError, NamedSetSnapshotInvalidError) as exc:
            raise DeployedSnapshotConflict(exc) from exc
        if named_lists:
            from shared.db.models import Model
            from src.api.named_list_binding import bind_referenced_named_lists

            _, shape = await _owner_api_query_parameters._resolve_parameter_authority(body.model_id, db)
            if shape is not None:
                admitted = await bind_referenced_named_lists(
                    {_key}, deployed_lists=named_lists, model=await db.get(Model, body.model_id),
                    shape=shape, db=db, persona=persona, principal=principal,
                    query_scope=body, bearer=bearer,
                )
                if _key in admitted:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=NamedQueryWrongType(ref_name, "named list").message,
                    )
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=NamedQueryUnknownReference(ref_name).message,
    )


async def _handle_named_query_reference(
    db: AsyncSession,
    body: _owner_api_query_contracts.ExecuteRequest,
    logical_query: LogicalQuery,
    *,
    ref_name: str,
    reference: Any | None = None,
    persona: Any | None = None,
    principal: Any | None = None,
    bearer: str = "",
    user_identity: str = "",
    tenant_id: str = "",
    client_kind: Optional[str] = None,
    server_row_cap: Optional[int] = None,
    force_route: Optional[str] = None,
    row_limit: Optional[int] = None,
    implicit_match: bool = False,
    named_query_aliases: dict[str, str] | None = None,
    retry_source_invalidation: bool = True,
) -> ExecuteResponse | None:
    """Serve a Named Query reference (``SELECT * FROM @name``).

    Materialised-first, source-fallback (invariant 10): the materialised
    result table serves when it is fresh, version-bound to the
    deployed model, and the shape's EXISTING security proof holds for this
    principal; otherwise the stored semantic definition is dispatched through
    the ordinary pipeline (live), where bind/route/security decisions are
    byte-identical to a hand-issued query.

    Security is consumed, never authored (invariant 4): the projection-shape
    proof reuses the pocket §5.1 rules verbatim (row-preserving ``SELECT *``
    definition, every security column materialised in the manifest,
    case-sensitive, no ``user_mapping`` rule) and injects the SAME compiled
    predicate the source route would use; an aggregated shape under active row
    security falls back to live execution. A persona is served the stored
    result only when binding the definition over its model gives the plan the
    build used (``_persona_leaves_named_query_unchanged``); otherwise live.
    """
    import src.api.query_result_freshness as query_result_freshness
    import src.api.query_success_log as query_success_log
    import src.api.result_column_roles as result_column_roles

    from sqlalchemy.orm import selectinload

    from shared.artifact_version_gate import artifact_built_for_current
    from sqlglot import exp

    from shared.connector_qualify import table_node
    from shared.db.models import (
        DataTarget,
        Model,
        NamedQueryRefreshPolicy,
        NamedQueryRefreshRun,
    )
    from shared.schemas.connection_type import normalize_connection_type
    from src.rewrite.dialects import _dialect_from_connection_type
    from src.routing.artifact_generation_guard import generation_from
    from src.routing.named_query_generation_guard import (
        NamedQueryGenerationChangedError,
        assert_named_query_bindings_admissible,
        assert_named_query_generation_unchanged,
        assert_named_query_route_admissible,
        read_named_query_generation,
    )

    start_ms = time.monotonic()

    # Bug-9398: the recogniser's verdict is computed ONCE at the step-1.6 seam
    # and threaded here, so the shape that dispatched and the shape that is
    # served can never be two different answers to the same question. The
    # fallback re-derivation keeps the direct-call test surface working.
    if reference is None:
        reference = named_query_reference(
            body.raw_query, _owner_api_query_parameters._input_dialect(body),
            relation_aliases=named_query_aliases,
        )
    exact_reference = reference is not None

    # --- An undeployed model has no deployed snapshot: no Named Queries are
    # defined, and any query against it fails with the same 409 the binder
    # raises for every other query shape. ---
    model = await db.get(Model, body.model_id)
    if model is None or getattr(model, "deployed_version_id", None) is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(ModelNotDeployedError(
                f"Model {body.model_id} is not deployed; deploy it before "
                f"querying named objects."
            )),
        )

    # The definition comes from the deployed snapshot; an unusable one is a
    # 409 deployment fault there, never an unknown Named Query (constitution 7.12).
    nq = await resolve_named_query_definition(
        db, body, ref_name, persona=persona, principal=principal, bearer=bearer,
        implicit_match=implicit_match,
        named_query_aliases=named_query_aliases,
    )
    if nq is None:
        # The implicit acceleration candidate disappeared. The caller still has its original SQL.
        return None
    # The installed snapshot supplies the same population fingerprint as the
    # artifact build and governed live dispatch, through the loader the
    # definition was resolved with.
    try:
        _deployed_snapshot = await _deployed_named_query_snapshot(db, model)
    except DeployedSnapshotUnavailableError as exc:
        if implicit_match:
            return None
        raise DeployedSnapshotConflict(exc) from exc
    if not exact_reference:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=NamedQueryUnsupportedShape(ref_name).message,
        )

    # --- Live operational state (freshness/manifest/pointer are mutable; the
    # DEFINITION above is snapshot-pinned). The artifact's build binding must
    # match the model's deployed pointer (version gate) or it cannot serve. ---
    artifact = None
    policy = None
    try:
        _nq_id = uuid.UUID(str(nq.id))
    except (TypeError, ValueError):
        _nq_id = None
    if _nq_id is not None:
        artifact = await _load_named_query_artifact(db, nq.id)
        policy = (
            await db.execute(
                select(NamedQueryRefreshPolicy).where(
                    NamedQueryRefreshPolicy.named_query_id == _nq_id
                )
            )
        ).scalar_one_or_none()

    # The Named Query handler can fail before the ordinary bound-query
    # observation exists. Keep a small, eager observation model for those failures so
    # the QueryLog row still carries the model and Named Query identities.
    # ``model.project`` is deliberately not touched here: the model was loaded
    # without relationship eager-loading and an async lazy load would turn a
    # clean 4xx into a MissingGreenlet error while recording telemetry.
    _nq_log_model = SimpleNamespace(
        id=model.id,
        display_name=getattr(model, "display_name", ""),
        project_id=getattr(model, "project_id", None),
        project=SimpleNamespace(display_name=""),
    )
    _nq_failure_bound = BoundQuery(
        logical_query=logical_query,
        model=_nq_log_model,
        resolved_measures=[],
        resolved_dimensions=[],
        resolved_filters=[],
    )

    # --- Expand a row-preserving ``SELECT *`` definition ONCE, unnarrowed. ---
    # Bug-9899 / audit row A13: this used to build a SECOND, NQ-local copy of
    # the persona allow-list and column-level-security star narrowing, over
    # snapshot rows, and expand only the permitted subset. It existed for one
    # reason: expanding a star erases ``select_star``, the flag both gates read
    # to choose NARROW-mode over DENY-mode, so the expanded projection would
    # hit their deny branches and 403 a restricted reader. The expansion is
    # now marked as what it is (``star_expanded``, threaded to ``_parse``'s
    # output by ``_handle_execute``) and BOTH gates narrow it themselves. One
    # implementation of the narrowing, in the gates that own it, so the serve
    # path cannot drift from the gate it was mirroring. One expansion also
    # means the live dispatch body and the population-contract definition are
    # the same string again -- the build never narrowed, and now neither does
    # the live compile's input.
    admitted_definition = (
        logical_query
        if implicit_match and logical_query.raw_query == nq.definition_sql
        and logical_query.input_dialect == NQ_CANONICAL_DIALECT
        else None
    )
    definition_statement = raw_query_statement(admitted_definition) if admitted_definition is not None else None
    try:
        _expanded_definition = expand_named_query_star_definition(
            nq.definition_sql, _deployed_snapshot, statement=definition_statement,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc),
        )
    star_expanded = _expanded_definition != nq.definition_sql
    admitted_expanded_definition = None if star_expanded else admitted_definition
    expanded_statement = None if star_expanded else definition_statement

    async def execute_live(*, skip_reason: str, source_invalidation: SourceInvalidation | None = None):
        return await _execute_named_query_live(
            db, body, nq, _expanded_definition,
            persona=persona, principal=principal, user_identity=user_identity, tenant_id=tenant_id,
            reference=reference, server_row_cap=server_row_cap, requested_freshness=body.requested_freshness,
            star_expanded=star_expanded, admitted_query=admitted_expanded_definition,
            skip_reason=skip_reason, source_invalidation=source_invalidation,
        )

    if body.fact_group_id is not None or body.model_fact_groups or body.model_personas:
        # No shared materialization records this requested population. Rebind
        # the deployed definition through the existing live owner instead.
        return await execute_live(skip_reason="requested_group_live")
    # --- Materialised-vs-live decision ---
    # NQ-2/Bug-9161 ordering: fresh -> version/epoch -> population contract ->
    # requested freshness -> security -> materialised. The population-contract gate (the
    # manifest's version + live-build binding + row_definition_fingerprint,
    # compared against the fingerprint derived from the DEPLOYED snapshot
    # above) admits only artifacts built by the current canonical compiler;
    # legacy raw-built artifacts (no manifest / no fingerprint) and artifacts
    # from a superseded contract fall back to live until rebuilt — no unsafe
    # grandfathering.
    serve_materialised = False
    _compiled_rls = None
    _stored_rls = None
    _rls_active = False
    # Bug-9166: distinguish "no artifact row at all" from "the artifact exists
    # but is not fresh yet" (building / failed / refreshing). Both serve live
    # and neither is a wrong number, but the caller-facing reason string read
    # ``served live (no_artifact)`` for BOTH — telling an operator watching a
    # first refresh that nothing was ever built. Only the freshness branch
    # below re-laboured the label, so a present-but-unfresh artifact kept the
    # initial value forever.
    # L2-F8: two arms, not three. The old third arm ("fresh" -> "no_artifact")
    # was unreachable dressed as a default — the fresh branch below overwrites
    # ``_skip_reason`` on its first line.
    _skip_reason = (
        "no_artifact" if artifact is None else "artifact_not_fresh"
    )
    source_update = _source_invalidation(artifact)
    manifest = getattr(artifact, "row_manifest", None)
    manifest_run_id = getattr(artifact, "active_refresh_run_id", None)
    previous = getattr(artifact, "source_update_previous_manifest", None)
    refreshed_at = getattr(artifact, "last_refresh_at", None)
    if source_update is not None:
        refreshed_at = source_update.last_refreshed_at
        if isinstance(previous, dict):
            manifest = previous.get("manifest")
            manifest_run_id = previous.get("run_id")
    if artifact is not None and (artifact.status == "fresh" or source_update is not None):
        _skip_reason = "version_gate"
        deployed_vid = getattr(model, "deployed_version_id", None)
        if deployed_vid is not None and artifact_built_for_current(
            *serving_pair(artifact),
            deployed_vid,
            getattr(model, "deploy_epoch", 0),
        ):
            _expected_population_fingerprint = _build_fingerprint(
                artifact, body.model_id, nq.id, _expanded_definition,
            )
            _skip_reason = "population_contract_mismatch"
            if named_query_population_manifest_matches(
                manifest=manifest,
                active_refresh_run_id=manifest_run_id,
                expected_fingerprint=_expected_population_fingerprint,
            ):
                _nq_now = datetime.now(timezone.utc)
                from shared.saved_result_legality import (
                    LegalityReason as _NQLegalityReason,
                    evaluate_identity_legality as _nq_eval_identity,
                    evaluate_requested_freshness as _nq_eval_fresh,
                    parse_requested_freshness as _nq_parse_fresh,
                )
                from shared.saved_result_as_of import read_proven_as_of_watermark
                try:
                    _nq_req_fresh = _nq_parse_fresh(
                        None
                        if body.requested_freshness is None
                        else body.requested_freshness.model_dump(mode="json")
                    )
                except ValueError as _fresh_err:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=str(_fresh_err),
                    ) from _fresh_err
                _nq_phys = _nq_eval_identity(
                    physical_table_name=getattr(
                        artifact, "physical_table_name", None
                    ),
                    target_id=getattr(artifact, "target_id", None),
                )
                if not _nq_phys.ok:
                    _skip_reason = (
                        _nq_phys.reason
                        or "physical_identity_missing"
                    )
                else:
                    _nq_fresh = _nq_eval_fresh(
                        requested=_nq_req_fresh,
                        last_refreshed_at=refreshed_at,
                        now=_nq_now,
                        is_stale=False,
                        status_servable=True,
                        proven_as_of_watermark=(
                            previous.get("proven_as_of_watermark")
                            if source_update is not None and isinstance(previous, dict)
                            else read_proven_as_of_watermark(artifact)
                        ),
                    )
                    if not _nq_fresh.ok:
                        _skip_reason = (
                            "artifact_not_fresh" if _nq_fresh.reason == _NQLegalityReason.FRESHNESS
                            else _nq_fresh.reason
                        )
                    else:
                        _skip_reason = "security"
                        plan = await _explain_named_query_definition(
                            body.model_id, db, persona, _expanded_definition,
                            principal=principal, star_expanded=star_expanded,
                            admitted_query=admitted_expanded_definition,
                        )
                        preparation = plan._named_query_preparation if plan is not None else None
                        if preparation is not None:
                            # Explain admitted the definition for explicit
                            # references, too. Downstream requests reuse only
                            # the syntax, with their own binding and parameters.
                            admitted_expanded_definition = getattr(
                                preparation, "logical_query", admitted_expanded_definition,
                            )
                            if (
                                expanded_statement is None and admitted_expanded_definition is not None
                                and admitted_expanded_definition.raw_query == _expanded_definition
                            ):
                                expanded_statement = raw_query_statement(admitted_expanded_definition)
                                if not star_expanded:
                                    definition_statement = expanded_statement
                        if preparation is not None and not getattr(persona, "bypass_row_security", False):
                            _compiled_rls = preparation.compiled_rls
                            _rls_active = _owner_src_security.has_active_rules(_compiled_rls)
                        if preparation is None:
                            # Only live execution can resolve an unproven plan
                            # or report a scoped governance failure.
                            _skip_reason = "governed_binding_unproven"
                        elif _rls_active and nq.shape != "projection":
                            # A stored total cannot be filtered and re-aggregated.
                            if nq.shape == "aggregated":
                                _skip_reason = "rls_aggregated_live"
                        elif not await _persona_leaves_named_query_unchanged(
                            body.model_id, db, persona, _expanded_definition,
                            admitted_query=admitted_expanded_definition,
                        ):
                            # The persona's binding (field list, column security,
                            # default filter) changes this query, so the result
                            # built under no persona is not its answer.
                            _skip_reason = "persona_changes_query_live"
                        elif _rls_active and nq.shape == "projection":
                            # The security proof consumes the ORIGINAL deployed
                            # definition (the row-preserving star shape), not the
                            # expanded compile definition.
                            if _owner_routing_named_query_resolver.projection_security_proof_holds(
                                definition_sql=nq.definition_sql,
                                manifest=manifest,
                                active_refresh_run_id=manifest_run_id,
                                compiled=_compiled_rls,
                                definition_statement=definition_statement,
                            ):
                                from src.routing.cross_connection_parity import same_connection_as_source
                                from src.routing.named_query_generation_guard import _row_with_model

                                artifact_with_model = _row_with_model(
                                    artifact, SimpleNamespace(
                                        model_id=uuid.UUID(str(body.model_id)),
                                        definition_sql=nq.definition_sql,
                                    ),
                                )
                                if await same_connection_as_source(artifact_with_model, db):
                                    # Strip the proven source owner only from
                                    # the stored scan's injection predicate.
                                    try:
                                        _stored_rls = _without_security_owners(_compiled_rls)
                                    except RowSecurityCompileError:
                                        _skip_reason = "security"
                                    else:
                                        serve_materialised = True
                                        _skip_reason = None
                                else:
                                    _skip_reason = "rls_cross_connection_live"
                        else:
                            serve_materialised = True
                            _skip_reason = None

    if not serve_materialised:
        # LIVE: dispatch the EXPANDED deployed definition over its canonical
        # SEMANTIC relation closure -- the SAME ``force_route="source"`` route
        # the refresh build materialises (NQ-2/Bug-9161), through the ONE
        # central live helper that builds a FRESH canonical ExecuteRequest.
        # The population is a function of the DEPLOYED DEFINITION alone; the
        # outer ``@name`` reference's shape, its gateway raw/source
        # classification, the caller's include_hidden/protocol/dialect, and
        # any caller force_route never influence it (Bug-9173/NQ2R1-F6). The
        # re-dispatch skips implicit matching because this definition already
        # failed the stored-result checks.
        # See docs/questions/questions_named-query-population.md.
        return await execute_live(skip_reason=_skip_reason)

    # --- MATERIALISED: rewrite + serve the physical result table ---
    target = await load_scoped_record(db, DataTarget, artifact.target_id, model_id=model.id)
    if target is None:
        return await execute_live(skip_reason="target_missing")
    try:
        conn = await _owner_shared_connection_scope.resolve_endpoint_connection(
            db, target, expected_project_id=model.project_id
        )
    except (CrossProjectConnectionError, ValueError):
        return await execute_live(skip_reason="cross_project_connection")

    conn = freeze_target_execution_connection(conn)
    connector = normalize_connection_type(conn.connection_type)
    target_dialect = _dialect_from_connection_type(connector)
    schema = (artifact.target_schema or "").strip()
    table = (artifact.physical_table_name or "").strip()
    if source_update is not None:
        try:
            await assert_named_query_bindings_admissible(
                db, SimpleNamespace(id=artifact.id, model_id=model.id, row_manifest=manifest), target, conn,
            )
        except NamedQueryGenerationChangedError:
            return await execute_live(skip_reason="generation_changed")
    verified_collations: dict[str, str] = {}
    _stored_order = await stored_result_order(
        manifest, connection=conn, schema=schema, table=table, tenant_session=db,
        historical=source_update is not None,
        previous_collations=previous.get("verified_order_collations") if isinstance(previous, dict) else None,
        verified_collations=verified_collations if source_update is not None else None,
    )
    if _stored_order is None and named_query_order_is_required(
        _expanded_definition, statement=expanded_statement,
    ):
        return await execute_live(skip_reason="definition_order_unproven")
    if source_update is not None:
        if _stored_order is not None and verified_collations and isinstance(previous, dict):
            await _remember_historical_order(db, artifact.id, _nq_id, previous, verified_collations)
        return await execute_live(
            skip_reason=SOURCE_UPDATE_REASON,
            source_invalidation=source_update,
        )

    _stored_select = exp.select(exp.Star()).from_(table_node(f"{schema}.{table}" if schema else table))
    if _stored_order is not None:
        _stored_select.set("order", _stored_order)

    # Order, OFFSET and LIMIT belong to the same scan so the database pages
    # the sorted, security-filtered rows and returns only the requested page.
    _window_offset, _window_limit, _window_in_statement = _named_query_row_window(reference)
    _page_rows = _window_limit if _window_limit is not None else (
        server_row_cap + 1 if server_row_cap is not None else None
    )
    if _page_rows is None and _window_offset:
        # Some databases (BigQuery, MySQL) accept OFFSET only after LIMIT. The
        # executor's hard row budget bounds the read anyway; one row past it
        # keeps an oversized page a 413 rather than a silently short one.
        _page_rows = await _owner_execution_dispatcher.routed_row_limit(db, model.id) + 1
    if _page_rows is not None:
        # LIMIT 0 reads one row and lets the result window discard it.
        _stored_select = _stored_select.limit(max(_page_rows, 1))
    if _window_offset:
        _stored_select = _stored_select.offset(_window_offset)
    _rewritten = _stored_select.sql(dialect=target_dialect)
    if _stored_rls is not None:
        _rewritten = _inject_security_where(
            _rewritten, _stored_rls,
            dialect=target_dialect,
            force_route=force_route,
        )

    _security_meta = list(_compiled_rls.applied_rules) if _compiled_rls else None
    decision = RouteDecision(
        route_type="named_query",
        rewritten_query=_rewritten,
        reason=(
            f"Named Query @{nq.name} served materialised "
            f"(status={artifact.status})"
        ),
        security_rules_applied=_security_meta,
        target_dialect=target_dialect,
        source_dialect=target_dialect,
        security_compiled=_compiled_rls if _rls_active else None,
        admitted_generation=generation_from(artifact),
    )

    try:
        _generation = await assert_named_query_route_admissible(
            db,
            named_query_id=_nq_id,
            artifact_id=artifact.id,
            decision=decision,
            model=model,
            target=target,
            conn=conn,
            admitted_definition_sql=nq.definition_sql,
            admitted_definition_statement=definition_statement,
            security_compiled=_compiled_rls if _rls_active else None,
            expected_population_fingerprint=_expected_population_fingerprint,
        )
        rows, bytes_processed, columns = await _owner_execution_dispatcher.execute_on_connection(
            _rewritten, conn, db, model_id=model.id,
        )
        await assert_named_query_generation_unchanged(
            _generation,
            await read_named_query_generation(db, artifact.id),
            artifact_id=artifact.id,
        )
    except (ArtifactGenerationChangedError, NamedQueryGenerationChangedError) as exc:
        # The artifact moved underneath us — discard the rows and fall back to
        # live under the consumer's security context (never a wrong number).
        _owner_api_query_failure_log.logger.warning(
            "Named Query @%s materialised serving refused at execution time "
            "(model=%s): %s", nq.name, getattr(model, "slug", None), exc,
        )
        if retry_source_invalidation and _source_invalidation(await _load_named_query_artifact(db, nq.id)):
            # An event raced the scan. Reapply all admission tests to the
            # diagnostic generation and bound this to one retry.
            return await _handle_named_query_reference(
                db, body, logical_query, ref_name=ref_name, reference=reference,
                persona=persona, principal=principal, user_identity=user_identity,
                tenant_id=tenant_id, client_kind=client_kind, server_row_cap=server_row_cap,
                force_route=force_route, row_limit=row_limit, implicit_match=implicit_match,
                named_query_aliases=named_query_aliases, retry_source_invalidation=False,
            )
        return await execute_live(skip_reason="generation_changed")
    except Exception as exc:
        if _owner_api_source_error_classification._is_missing_relation_error(exc):
            return await execute_live(skip_reason="missing_table")
        # A materialised target failure is still a Named Query observation.
        # Preserve the normal error mapping while writing exactly one
        # attributed QueryLog row; the outer /execute wrapper sees the marker
        # and therefore does not add a second, un-attributed row.
        if isinstance(exc, ResultTooLargeError):
            _error_type = "result_too_large"
            _status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
        elif isinstance(exc, QueryTimeoutError):
            _error_type = "timeout"
            _status_code = status.HTTP_408_REQUEST_TIMEOUT
        elif isinstance(exc, HTTPException):
            _error_type = _owner_api_query_failure_log._preexec_error_type(exc)
            await _owner_api_query_failure_log._log_query_failure(
                db,
                user_identity,
                tenant_id,
                _nq_failure_bound,
                decision,
                start_ms,
                _error_type,
                str(exc.detail),
                persona_id=persona.id if persona is not None else None,
                client_kind=client_kind,
                named_query_id=_nq_id,
                named_query_fallback_reason=None,
            )
            exc._tessallite_failure_logged = True  # type: ignore[attr-defined]
            raise
        else:
            _error_type = _owner_api_query_failure_log._source_failure_type(exc)
            _status_code = client_status_code(exc)
        await _owner_api_query_failure_log._log_query_failure(
            db,
            user_identity,
            tenant_id,
            _nq_failure_bound,
            decision,
            start_ms,
            _error_type,
            str(exc),
            persona_id=persona.id if persona is not None else None,
            client_kind=client_kind,
            named_query_id=_nq_id,
            named_query_fallback_reason=None,
        )
        _mapped = HTTPException(
            status_code=_status_code,
            detail=(
                _owner_api_query_contracts._result_too_large_detail(exc)
                if _status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
                else str(exc)
                if _status_code == status.HTTP_408_REQUEST_TIMEOUT
                else source_error_detail(exc, model_id=getattr(_nq_failure_bound.model, "id", None))
            ),
        )
        _mapped._tessallite_failure_logged = True  # type: ignore[attr-defined]
        raise _mapped

    # Bug-9398: the reference's own trailing OFFSET/LIMIT is the caller's
    # explicit intent, applied BEFORE the server cap (an OFFSET applied after a
    # cap would skip rows the cap already removed). The statement above applied
    # it; only a LIMIT 0 window is left to apply here.
    if _window_in_statement and _window_limit == 0:
        rows = []

    # Honour the caller's row cap with honest truncation (same N+1 contract as
    # $KPIs and the ordinary route).
    _truncated = False
    if server_row_cap is not None:
        _truncated = len(rows) > server_row_cap
        if _truncated:
            rows = rows[:server_row_cap]

    elapsed_ms = int((time.monotonic() - start_ms) * 1000)

    # Observation: QueryLog + metrics + audit, exactly like $KPIs does for its
    # virtual table (a minimal BoundQuery + a tagged RouteDecision).
    model_result = await db.execute(
        select(Model)
        .where(Model.id == body.model_id)
        .options(selectinload(Model.project))
    )
    obs_model = model_result.scalar_one_or_none()
    if obs_model is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Model {body.model_id} not found.",
        )
    bound = BoundQuery(
        logical_query=logical_query,
        model=obs_model,
        resolved_measures=[],
        resolved_dimensions=[],
        resolved_filters=[],
    )
    await query_success_log.record_query_success(
        db,
        bound=bound,
        decision=decision,
        elapsed_ms=elapsed_ms,
        rows_returned=len(rows),
        bytes_processed=bytes_processed,
        user_identity=user_identity,
        tenant_id=tenant_id,
        persona=persona,
        client_kind=client_kind,
        log_miss=False,
        named_query_id=_nq_id,
        named_query_fallback_reason=None,
        columns=columns,
        # The materialised Named Query answer was read from its declared
        # DataTarget, not from the source connector.  Preserve that actual
        # observation in the receipt so this successful path is not recorded
        # as a source-less answer.
        chosen_source=target,
    )

    bound_source_columns = None
    column_roles = {}
    column_types = {}
    output_measures = None
    if body.protocol == "mcp" or body.client_kind == "agent":
        # Disclosure lineage, chart roles and measure formats come from the
        # deployed definition bound on this caller's surface, independent of stored types.
        try:
            lineage_body = _owner_api_query_contracts.ExecuteRequest(
                model_id=body.model_id,
                raw_query=_expanded_definition,
                protocol=NQ_CANONICAL_PROTOCOL,
                dialect=NQ_CANONICAL_DIALECT,
                include_hidden=NQ_CANONICAL_INCLUDE_HIDDEN,
                force_route=NQ_CANONICAL_FORCE_ROUTE,
            )
            lineage_persona_id = str(persona.id) if persona is not None else None
            if body.client_kind == "agent":
                await _owner_api_query_parameters._bind_query_parameters(
                    lineage_body, db, lineage_persona_id, persona=persona, principal=principal,
                    user_identity=user_identity, tenant_id=tenant_id,
                    allow_live_named_list_evaluation=False,
                )
            lineage_query = _owner_api_query_parameters._parse(
                lineage_body, admitted_query=admitted_expanded_definition,
            )
            lineage_query.star_expanded = star_expanded
            if body.client_kind == "agent" and lineage_query.has_complex_sql:
                # Derived outputs receive measure evidence from the governed source rewrite.
                preparation = await _owner_api_governed_query._prepare_governed_query(
                    lineage_query, lineage_body, db, principal=principal,
                    persona_id=lineage_persona_id, persona=persona, read_only=True,
                    user_identity=user_identity, tenant_id=tenant_id,
                )
                await _owner_api_governed_query._route_prepared_query(
                    preparation, lineage_body, db, principal=principal, read_only=True,
                    user_identity=user_identity, tenant_id=tenant_id,
                )
                lineage_bound = preparation.bound
            else:
                lineage_bound = await _owner_security_persona_gate.bind_query_with_persona_surface(
                    lineage_query, db, persona=persona, persona_id=lineage_persona_id,
                    defer_fact_group_selection=True,
                )
            if body.protocol == "mcp":
                bound_source_columns = _owner_api_field_surface._ai_bound_source_columns(lineage_bound)
            if body.client_kind == "agent":
                column_roles, period_types = execute_column_roles_and_period_types(lineage_bound, columns)
                output_measures = measures_for_result(bound_output_measures(lineage_bound), columns)
                column_types = (
                    await result_column_roles._execute_dimension_types(lineage_bound, columns, db)
                ) | period_types
        except Exception:
            _owner_api_query_failure_log.logger.exception(
                "Could not bind Named Query result metadata for model %s", body.model_id,
            )

    latest_refresh_failed = None
    try:
        async with db.begin_nested():
            latest_refresh_status = await db.scalar(
                query_result_freshness._latest_refresh_status(
                    NamedQueryRefreshRun, NamedQueryRefreshRun.named_query_id == _nq_id,
                )
            )
        latest_refresh_failed = query_result_freshness._refresh_failure_verdict(latest_refresh_status)
    except Exception:
        _owner_api_query_failure_log.logger.warning(
            "Could not read refresh history for Named Query %s", _nq_id, exc_info=True,
        )

    response = ExecuteResponse(
        rows=rows,
        columns=columns,
        column_roles=column_roles,
        column_types=column_types,
        output_measures=output_measures,
        bound_source_columns=bound_source_columns,
        truncated=_truncated,
        row_limit=server_row_cap,
        route_type="named_query",
        reason=decision.reason,
        aggregate_id=None,
        pocket_id=None,
        execution_ms=elapsed_ms,
        bytes_processed=bytes_processed,
        rows_returned=len(rows),
        routed_sql=_rewritten,
        security_rules_applied=_owner_api_query_contracts._security_rule_ids(decision),
        receipt_id=decision.receipt_id,
        freshness=_owner_api_query_contracts.ResultFreshness(
            is_live=False,
            is_stale=query_result_freshness._artifact_schedule_overdue(
                "named_query",
                policy.cron_expression if policy is not None and policy.is_enabled else None,
                refreshed_at,
            ),
            last_refreshed_at=refreshed_at,
            latest_refresh_failed=latest_refresh_failed,
        ),
        **_owner_api_query_contracts._deployment_identity(model),
    )
    if body.client_kind == "maintenance":
        response._row_security_binding = _owner_api_query_contracts.row_security_binding(
            decision.security_compiled,
        )
    return response



def _named_query_live_fetch_bound(
    *,
    offset: int,
    limit: Optional[int],
    server_row_cap: Optional[int],
) -> Optional[int]:
    """How many rows the LIVE dispatch must fetch to answer a windowed
    reference exactly as the materialised leg would.

    L2-F1. The materialised leg composes ``window THEN cap``: it reads the
    stored rows under this same bound, applies the reference's OFFSET/LIMIT,
    and only then honours the caller's row cap. The live leg's inner dispatch composes ``cap THEN
    rows``, so handing it the caller's cap directly applied the window to
    ALREADY-CAPPED rows — an OFFSET past the cap silently returned fewer rows,
    or none at all.

    The bound is therefore derived from what the WINDOW needs, not from the
    caller's cap:

    * a bounded window needs ``offset + limit`` rows and never more — the window
      itself discards everything past that;
    * an OFFSET-only window needs ``offset + cap + 1``: the cap bounds what the
      caller may RECEIVE, and the extra row is the same N+1 truncation probe the
      rest of the pipeline uses to tell "exactly the cap" from "more than it";
    * with neither a LIMIT nor a cap there is nothing to bound — the same
      unbounded read the materialised leg already performs.

    This can exceed ``server_row_cap``, and must: the cap governs how many rows
    the CALLER receives (re-applied after the window, exactly as the
    materialised leg does), not how many the server may read to compute them.
    Returns ``None`` for "no bound".
    """
    if limit is not None:
        # ``LIMIT 0`` is a legal window (zero rows); ``row_limit`` is ``ge=1``,
        # so fetch one row and let the window discard it.
        return max(offset + limit, 1)
    if server_row_cap is not None:
        return offset + server_row_cap + 1
    return None


async def _execute_named_query_live(
    db: AsyncSession,
    body: _owner_api_query_contracts.ExecuteRequest,
    nq,
    expanded_definition: str,
    *,
    persona: Any | None,
    principal: Any | None,
    user_identity: str,
    tenant_id: str,
    skip_reason: str,
    reference: Any,
    server_row_cap: Optional[int],
    requested_freshness: Any = None,
    source_invalidation: SourceInvalidation | None = None,
    star_expanded: bool | None = None,
    admitted_query: LogicalQuery | None = None,
) -> ExecuteResponse:
    """The ONE live path: re-dispatch the EXPANDED deployed definition through
    the ordinary pipeline over its canonical SEMANTIC closure.

    NQ-2/Bug-9161: the body is built FRESH from the canonical population
    contract (``shared/named_query/population_contract``) —
    protocol="jdbc", dialect="postgres",
    include_hidden=False, no session vars, no caption dimensions — NEVER a
    ``model_copy`` of the outer ``@name`` request, so the caller's
    include_hidden/protocol/dialect/session_vars/caption_dimensions can never
    change the compiled population (Bug-9173/NQ2R1-F6) and the compiled input
    is the refresh build's /explain body. Only model_id, persona_id,
    client_kind and row_limit carry over from the caller. It is routed as any
    query received through the gateway: an aggregate or a pocket serves it
    when its own proofs hold, otherwise the source does.

    ``reference`` and ``server_row_cap`` (Bug-9398 / L2-F1) are REQUIRED, not
    defaulted: a call site that forgot either would silently drop the caller's
    trailing LIMIT/OFFSET or its row cap and return the wrong number of rows,
    and there are five live-dispatch sites in this handler. The window is
    applied to the RETURNED ROWS after dispatch — never folded into
    ``_live_body``'s SQL, whose compiled population must stay a function of the
    deployed definition alone.

    ``row_limit`` is the ONE field the window touches, and only to widen the
    inner fetch to what the window needs (see ``_named_query_live_fetch_bound``)
    — it is already one of the four caller fields the canonical population
    contract permits to carry over, so it cannot move the compiled population.
    ``raw_query`` stays byte-identical to the expanded deployed definition.
    """
    import src.api.query_execution as query_execution

    _window_offset, _window_limit, _has_window = _named_query_row_window(
        reference
    )
    _live_row_limit = body.row_limit
    if _has_window:
        _live_row_limit = _named_query_live_fetch_bound(
            offset=_window_offset,
            limit=_window_limit,
            server_row_cap=server_row_cap,
        )
    _live_body = _owner_api_query_contracts.ExecuteRequest(
        model_id=body.model_id,
        raw_query=expanded_definition,
        protocol=NQ_CANONICAL_PROTOCOL,
        dialect=NQ_CANONICAL_DIALECT,
        include_hidden=NQ_CANONICAL_INCLUDE_HIDDEN,
        # Routed as any gateway query: an aggregate or a pocket may serve it.
        force_route="source" if source_invalidation else None,
        persona_id=body.persona_id,
        client_kind=body.client_kind,
        row_limit=_live_row_limit,
        session_vars=None,
        caption_dimensions=None,
        requested_freshness=requested_freshness,
        fact_group_id=body.fact_group_id,
        model_fact_groups=body.model_fact_groups,
        model_personas=body.model_personas,
    )
    try:
        _live_named_query_id = uuid.UUID(str(nq.id))
    except (TypeError, ValueError, AttributeError):
        # Deployed Named Query definitions are UUID-backed. Keep the existing
        # query response available if a malformed legacy snapshot reaches this
        # seam, but never write an invalid value into the UUID QueryLog column.
        _live_named_query_id = None
    _live_start_ms = time.monotonic()
    try:
        _response = await query_execution._handle_execute(
            _live_body,
            db,
            user_identity,
            principal=principal,
            persona_id=persona.id if persona is not None else None,
            persona=persona,
            tenant_id=tenant_id,
            named_query_id=_live_named_query_id,
            named_query_fallback_reason=skip_reason,
            # Bug-9899: a row-preserving ``SELECT * FROM model`` definition was
            # expanded to its explicit exposed-field projection before this
            # dispatch. Nobody NAMED those fields, so the persona allow-list
            # gate and the column-level-security gate must narrow the
            # projection rather than deny it -- the same choice they make for a
            # literal star. This one flag replaces the NQ-local copy of both
            # gates' narrowing that used to pre-trim the expansion.
            star_expanded_projection=(
                is_expandable_star_definition(nq.definition_sql)
                if star_expanded is None else star_expanded
            ),
            **({"admitted_query": admitted_query} if admitted_query is not None else {}),
        )
    except HTTPException as exc:
        # The outer /execute wrapper cannot see the Named Query context when a
        # canonical live dispatch fails before its BoundQuery exists. Persist
        # that pre-execution failure here, while preserving the shared marker
        # so the outer request does not write a duplicate un-attributed row.
        if not getattr(exc, "_tessallite_failure_logged", False):
            await _owner_api_query_failure_log._log_preexec_failure(
                db,
                user_identity,
                tenant_id,
                _live_body.raw_query,
                _live_body.protocol,
                exc,
                _live_start_ms,
                persona_id=persona.id if persona is not None else None,
                client_kind=_live_body.client_kind,
                named_query_id=_live_named_query_id,
                named_query_fallback_reason=skip_reason,
            )
            exc._tessallite_failure_logged = True  # type: ignore[attr-defined]
        raise
    if source_invalidation is not None:
        _response.freshness = _owner_api_query_contracts.ResultFreshness(
            is_live=True, is_stale=False,
            last_refreshed_at=source_invalidation.last_refreshed_at,
            source_invalidated_at=source_invalidation.invalidated_at,
        )
    _response.reason = (
        f"Named Query @{nq.name} served live ({skip_reason})" + (
            f": {_response.reason}" if getattr(_response, "reason", "") else ""
        )
    )
    if not _has_window:
        # No window: the inner dispatch already applied the caller's cap and
        # its own honest truncation marker. Nothing to recompose.
        return _response

    # Bug-9398: apply the reference's trailing OFFSET/LIMIT to the rows the
    # canonical dispatch returned. Doing it here (not in ``_live_body``'s SQL)
    # is what keeps the two legs honest: the LIVE population stays byte-identical
    # to what the refresh build materialises, so a windowed reference and an
    # unwindowed one still agree about which rows EXIST — they differ only in
    # how many of them the caller asked to see.
    #
    # L2-F1: window THEN cap, the SAME order as the materialised leg. The inner
    # response's ``truncated``/``row_limit`` describe the WIDENED fetch bound
    # this helper chose, not the caller's cap, so both are recomputed here
    # against ``server_row_cap`` — otherwise a fetch bound that happened to bite
    # would be reported to a BI client as "the server cut your result short"
    # when the caller's own LIMIT is what bounded it.
    _windowed = _apply_named_query_row_window(_response.rows, reference)
    _truncated = False
    if server_row_cap is not None:
        _truncated = len(_windowed) > server_row_cap
        if _truncated:
            _windowed = _windowed[:server_row_cap]
    _response.rows = _windowed
    _response.rows_returned = len(_windowed)
    _response.truncated = _truncated
    _response.row_limit = server_row_cap
    return _response


async def _persona_leaves_named_query_unchanged(
    model_id: str, db: _owner_ext_asyncio.AsyncSession, persona: _owner_typing.Any, definition_sql: str,
    *, admitted_query: LogicalQuery | None = None,
) -> bool:
    """Does the caller's persona plan *definition_sql* as the build did?

    The stored result of a Named Query was built under no persona. It is safe
    for a persona only when binding the definition over that persona's model
    (field lists, column security, default filters) gives the same source plan.
    Row security is not planned here; the pocket rule decides it. A refusal or
    a different plan is not a match, and the call is answered live, where the
    persona's own binding decides what it sees.
    """
    if persona is None:
        return True

    built = await _explain_named_query_definition(model_id, db, None, definition_sql, admitted_query=admitted_query)
    scoped = await _explain_named_query_definition(model_id, db, persona, definition_sql, admitted_query=admitted_query)
    return (
        built is not None and built.rewritten_query is not None
        and scoped is not None and built.rewritten_query == scoped.rewritten_query
    )


async def _explain_named_query_definition(
    model_id: str, db: AsyncSession, persona: Any, definition_sql: str, *,
    principal: Any = None, star_expanded: bool = False,
    admitted_query: LogicalQuery | None = None,
) -> ExplainResponse | None:
    import src.api.query_explain as query_explain
    import src.api.routed_execution as routed_execution

    probe = _owner_api_query_contracts.ExecuteRequest(
        model_id=model_id,
        raw_query=definition_sql,
        protocol=NQ_CANONICAL_PROTOCOL,
        dialect=NQ_CANONICAL_DIALECT,
        include_hidden=NQ_CANONICAL_INCLUDE_HIDDEN,
        force_route=NQ_CANONICAL_FORCE_ROUTE,
        persona_id=str(persona.id) if persona is not None else None,
    )
    try:
        plan = await query_explain._handle_explain(
            probe, db, principal=principal,
            persona_id=probe.persona_id, persona=persona, include_trace=False,
            **({"star_expanded_projection": True} if star_expanded else {}),
            **({"admitted_query": admitted_query} if admitted_query is not None else {}),
        )
        preparation = plan._named_query_preparation
        if principal is not None and preparation is not None:
            # Explain may render with its default dialect when a connection
            # is missing. Require the selected source for a stored result.
            from shared.schemas.connection_type import is_allowed_canonical
            from shared.source_executor import resolve_connector_type
            from src.rewrite.dialects import _dialect_from_connection_type

            bound = preparation.bound
            compiled = preparation.compiled_rls
            source = await routed_execution._resolve_query_source(
                model_id, db, bound=bound,
                security_column_owners=_owner_api_governed_query._effective_security_column_owners(
                    compiled, persona,
                ),
            )
            conn = await _owner_shared_connection_scope.resolve_endpoint_connection(
                db, source, expected_project_id=bound.model.project_id,
            )
            connector = await resolve_connector_type(conn)
            if not is_allowed_canonical(connector) or (
                compiled is not None and compiled.source_dialect is not None
                and compiled.source_dialect != _dialect_from_connection_type(connector)
            ):
                return None
        return plan
    except (HTTPException, ValueError):
        return None


import shared.connection_scope as _owner_shared_connection_scope
import sqlalchemy.ext.asyncio as _owner_ext_asyncio
import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_parameters as _owner_api_query_parameters
import src.api.field_surface as _owner_api_field_surface
import src.api.governed_query as _owner_api_governed_query
import src.api.query_failure_log as _owner_api_query_failure_log
import src.api.source_error_classification as _owner_api_source_error_classification
import src.execution.dispatcher as _owner_execution_dispatcher
import src.params.named_list_resolver as _owner_params_named_list_resolver
import src.routing.named_query_resolver as _owner_routing_named_query_resolver
import src.security as _owner_src_security
import src.security.persona_gate as _owner_security_persona_gate
import typing as _owner_typing
