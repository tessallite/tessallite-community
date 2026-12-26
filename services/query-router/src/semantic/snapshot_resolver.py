"""Deployed-snapshot resolution layer (B15 / F-013-01, gate G1 Option A).

When a model is deployed, the semantic binder must resolve the model's
*semantic shape* — measures, dimensions, hidden-column flags, physical
column names, and hierarchy-level virtual dimensions — from the deployed
version's immutable ``snapshot_json``, NOT from the live editable tables.
This pins what BI tools see to the deployed contract: draft edits to a
deployed model do not leak to BI clients until the next Deploy.

What is always-live (resolved from live tables elsewhere, NOT here):
row security rules, personas, data-tag column security, aggregates and
pockets. See docs/architecture/architecture_deployed-snapshot-pinning.md.

The deployed snapshot is loaded once per
``(model_id, deployed_version_id, deploy_epoch)`` and cached in-process.
A Deploy moves the pointer and bumps the epoch, which changes the cache
key, so the next query naturally rehydrates — no explicit invalidation hook
is required. The epoch ensures that undeploy (pointer to NULL then back)
and revert-to-same-version (pointer unchanged, content changed) also
invalidate deterministically across replicas. A short TTL bounds staleness
from any out-of-band change.
"""
from __future__ import annotations

from shared.deploy_resolver_core import (
    SnapshotSchemaError,
    SnapshotValueError,
    SnapshotVersionError,
    coerce_snapshot_column,
    coerce_snapshot_field,
    malformed_snapshot_families,
    snapshot_connection_types,
    snapshot_has_shape,
    validate_snapshot_version,
)

from shared.type_family import source_table_connectors

from shared.semantic.graph_order import is_fact_table as is_fact_table

import logging

import contextvars
import enum
import time
import types
import uuid
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from shared.config.settings import get_settings
from shared.db.models import (
    Dimension,
    HierarchyDefinition,
    HierarchyLevel,
    Measure,
    Model,
    ModelColumn,
    ModelVersion,
    UserDefinedAttribute,
)
from shared.semantic.calculated_expression import (
    ExpressionValidationError,
    parse_expression,
)
from src.ir.logical_query import (
    DeployedSnapshotUnavailableError,
    LogicalQuery,
    ModelNotDeployedError,
    UnsupportedComposedQueryError as UnsupportedComposedQueryError,
)
from src.semantic.fact_group_membership import (
    _assert_expected_deployment as _assert_expected_deployment,
    _binding_model_key as _binding_model_key,
    _canonical_program_uuid as _canonical_program_uuid,
    _canonical_snapshot_uuid as _canonical_snapshot_uuid,
    _composed_refusal as _composed_refusal,
    _expected_deployment_map as _expected_deployment_map,
    _snapshot_measure_ids as _snapshot_measure_ids,
    _validate_fact_group_membership as _validate_fact_group_membership,
    measure_belongs_to_fact_group as measure_belongs_to_fact_group,
)
from src.semantic.conformed_binding import (
    ResolvedConformedBinding as ResolvedConformedBinding,
    resolve_conformed_binding as resolve_conformed_binding,
)
from src.semantic.semantic_program_snapshot import (
    _validate_row_aligned_coverage as _validate_row_aligned_coverage,
    _validate_row_aligned_snapshot_bindings as _validate_row_aligned_snapshot_bindings,
    _validate_scalar_composite_shape as _validate_scalar_composite_shape,
    _validate_semantic_program_snapshot_scope as _validate_semantic_program_snapshot_scope,
    resolve_selected_semantic_program as resolve_selected_semantic_program,
)
from src.semantic.ordinary_programs import (
    _INTEGER_AGGREGATIONS as _INTEGER_AGGREGATIONS,
    _binding_for_group_identity as _binding_for_group_identity,
    _composite_definition as _composite_definition,
    _conformed_identity_by_name as _conformed_identity_by_name,
    _is_composite_measure as _is_composite_measure,
    _measure_row_by_name as _measure_row_by_name,
    _operand_shape as _operand_shape,
    _ordinary_composite_measure_program as _ordinary_composite_measure_program,
    _ordinary_measure_operand_id as _ordinary_measure_operand_id,
    _ordinary_name_list as _ordinary_name_list,
    _ordinary_output_data_type as _ordinary_output_data_type,
    _ordinary_program_matches as _ordinary_program_matches,
    _sole_fact_group_for_measure as _sole_fact_group_for_measure,
    build_ordinary_separate_group_program as build_ordinary_separate_group_program,
    output_type_of_aggregation as output_type_of_aggregation,
    resolve_ordinary_composite_measure_program as resolve_ordinary_composite_measure_program,
    resolve_ordinary_semantic_program_id as resolve_ordinary_semantic_program_id,
    resolve_ordinary_separate_group_composition as resolve_ordinary_separate_group_composition,
    scalar_total_has_composite as scalar_total_has_composite,
)
from src.semantic.fact_group_selection import (
    _alignment_names as _alignment_names,
    _canonical_table_family as _canonical_table_family,
    _choose_fact_group as _choose_fact_group,
    _column_family as _column_family,
    _dimension_families as _dimension_families,
    _fact_group_candidates_for_bound_query as _fact_group_candidates_for_bound_query,
    _fact_group_families as _fact_group_families,
    _lookup_named_dependency as _lookup_named_dependency,
    _requested_fields as _requested_fields,
    _shape_row_value as _shape_row_value,
    ensure_fact_group_execution_supported,
    row_security_binding_scope as row_security_binding_scope,
    select_fact_group_for_bound_query as select_fact_group_for_bound_query,
    select_governed_fact_group_for_bound_query as select_governed_fact_group_for_bound_query,
    validate_requested_fact_group as validate_requested_fact_group,
)


logger = logging.getLogger(__name__)

class SnapshotAuthority(enum.Enum):
    """Authoritative classification of a model's serving semantic source.

    F-013-05 / F-003-03 / F-001-02 (Bug-7979): the deployed snapshot is the sole
    runtime semantic authority. A serving consumer must distinguish three cases
    and NEVER conflate the last two (the historic fail-open bug):

    * ``UNDEPLOYED`` — the model has no ``deployed_version_id``. Live/draft
      metadata is the legitimate authority (authoring / undeployed execution).
      Binder/gateway normally reject serving these anyway (409 not-deployed).
    * ``DEPLOYED`` — the model has a deploy pointer AND a usable snapshot. The
      pinned ``DeployedShape`` is the authority.
    * ``DEPLOYED_SNAPSHOT_INVALID`` — the model has a deploy pointer but its
      snapshot is missing / non-dict / empty-shape. This MUST fail closed with a
      typed unavailable/corrupt-deployment error; live/draft metadata must never
      be served here (that leaks undeployed fields to BI clients).
    """

    UNDEPLOYED = "undeployed"
    DEPLOYED = "deployed"
    DEPLOYED_SNAPSHOT_INVALID = "deployed_snapshot_invalid"

@dataclass
class DeployedShape:
    """The pinned semantic shape resolved from a deployed snapshot."""

    measures: list[Any]
    dimensions: list[Any]
    hidden_column_ids: set[uuid.UUID]
    physical_columns_all: set[str]  # lowercase
    physical_columns_visible: set[str]  # lowercase, is_hidden=False
    hierarchy_rows: list[dict[str, Any]] = field(default_factory=list)
    # Published model captions and drill curation travel on the same pin.
    model_row: dict[str, Any] = field(default_factory=dict)
    drill_through_set_rows: list[dict[str, Any]] = field(default_factory=list)
    # Legacy diagnostic surface, empty on deployed shapes. Stable raw-column
    # lineage uses the FROM-scoped qualified table/column indexes below.
    physical_column_ids: dict[str, str] = field(default_factory=dict)
    # --- Stable-id snapshot surface (spec §2.3) -------------------------------
    # All pinned from the same immutable snapshot, so the resolver never queries
    # source data or reads editable draft declarations.
    #
    # Stable-id indices (id stringified to match the manifest id vocabulary).
    dimensions_by_id: dict[str, Any] = field(default_factory=dict)
    columns_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    tables_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    data_source_rows: list[dict[str, Any]] = field(default_factory=list)
    # Project conformed-dimension declarations pinned into this model snapshot.
    # Composition resolves bindings by these stable ids and then follows the
    # pinned key_column_id into columns_by_id; captions and names are never used
    # to match children.
    conformed_dimensions: list[dict[str, Any]] = field(default_factory=list)
    conformed_bindings_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Raw physical-graph families retained with the same cached snapshot
    # authority as measures/dimensions. ``table_resolution._load_model_graph``
    # consumes these so an in-flight request cannot bind against one deployed
    # version, then independently re-fetch a version row that a concurrent
    # backward revert has deleted and fall through to post-revert live rows
    # (Bug-7981).
    join_rows: list[dict[str, Any]] = field(default_factory=list)
    user_defined_attribute_rows: list[dict[str, Any]] = field(default_factory=list)
    # Bug-9490: the UDA COLUMN REFERENCES, not just the UDA definitions. The
    # CLS closure decides whether a UDA-backed object reaches a restricted
    # column by walking these refs; reading them live while the query is
    # compiled from this snapshot split the authority. The snapshot already
    # carries them (``serialiser`` writes ``uda_column_refs``), so this only
    # exposes what was already pinned.
    uda_column_ref_rows: list[dict[str, Any]] = field(default_factory=list)
    # Bug-9490 (review F1): the deployed KPI DEFINITIONS. The $KPIs scorecard
    # serves a value evaluated under the deployed definition, so the security
    # lineage walk that authorises it must read the same definition. Reading
    # live KPI rows let a draft edit change what a deployed value was checked
    # against. The snapshot already carries them; only the shape did not.
    kpi_rows: list[dict[str, Any]] = field(default_factory=list)
    glossary_metadata: dict[str, Any] = field(default_factory=dict)
    # Qualified column index: (table_id, casefold physical column name) -> column
    # id. The ONLY safe way to resolve a qualified leaf — an unqualified name may
    # be ambiguous across tables, but (table_id, name) is unique.
    qualified_column_ids: dict[tuple[str, str], str] = field(default_factory=dict)
    # Table-name index: casefold alias / full physical_name / terminal identifier
    # -> table_id. Ambiguous names (>1 table_id) are POISONED (omitted) rather
    # than assigned an arbitrary winner. ``display_name`` is NEVER table identity.
    table_name_ids: dict[str, str] = field(default_factory=dict)
    # --- Calendar serving surface (F-013-01 / F-016-02 / F-101-03) ------------
    # Raw ``calendar_tables`` snapshot rows and a stable-id index. Period-aware
    # measures pin ``resolved_calendar_id``, but the calendar ROW (type,
    # fiscal_year_start_month, physical column map, physical table name) used to
    # be read LIVE at serve time, so a draft fiscal-start / column-remap edit
    # moved deployed YTD/QTD numbers before the next Deploy. These are pinned
    # from the same immutable snapshot so ``calendar_support`` resolves the
    # calendar identity from here, not from ``db.get(CalendarTable, ...)``.
    calendar_tables: list[dict[str, Any]] = field(default_factory=list)
    calendar_tables_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    # --- Parameter serving surface (F-029-01 / Bug-9397) ----------------------
    # The deployed ``model_parameters`` rows and the set of declared ``@name``s
    # they define. BOTH the parameter VALUES that get bound into the SQL and the
    # query-time ``@``-namespace collision check must read this ONE pinned copy.
    # They used to disagree: the values came from the snapshot while the
    # collision check ran ``select(ModelParameter)`` against the LIVE ORM, so a
    # draft parameter that collided with a deployed named list 400'd production
    # queries that should have expanded the deployed list. Pinning both here
    # makes the disagreement unrepresentable inside one request.
    model_parameters: list[dict[str, Any]] = field(default_factory=list)
    model_parameter_names: set[str] = field(default_factory=set)
    # Phase 1 fact-group declarations.  The raw rows stay pinned to the same
    # immutable snapshot as the semantic fields; query composition is a later
    # phase, so the serving guard can refuse a multi-group request before the
    # legacy one-fact path starts routing it.
    fact_groups: list[Any] = field(default_factory=list)
    # Typed shared-calculation declarations are pinned publication content.
    # The composed planner will consume them; query-router ordinary
    # model fields do not select these project recipe rows.
    semantic_programs: list[Any] = field(default_factory=list)


async def deployed_table_connectors(
    db: AsyncSession, project_id: uuid.UUID, shape: DeployedShape,
) -> dict[str, str | None]:
    """Resolve the connector for each table in the pinned deployed shape."""
    graph = {"data_sources": shape.data_source_rows, "tables": shape.tables_by_id.values()}
    return source_table_connectors(graph, await snapshot_connection_types(db, project_id, graph))


@dataclass(frozen=True)
class SelectedSemanticProgram:
    """One semantic program selected from a request-pinned deployment.

    The wrapper and program are returned together so the execute boundary can
    carry the immutable declaration into the next composed-execution stage.
    This object is deliberately not an ORM recipe: a deployed snapshot is the
    only serving authority for a selected program.
    """

    model: Any
    shape: DeployedShape
    declaration: dict[str, Any]
    semantic_program: dict[str, Any]


# key -> (expires_at, DeployedShape)
# Key is (model_id, deployed_version_id, deploy_epoch).
_CACHE: dict[tuple[str, str, int], tuple[float, DeployedShape]] = {}


# ---------------------------------------------------------------------------
# Request-scoped deployment pin (Bug-7981)
# ---------------------------------------------------------------------------
#
# STRUCTURAL CONTRACT — read before adding any new consumer of a DeployedShape.
#
# A ``DeployedShape`` is an AMBIENT property of a request ("the deployment this
# request was bound against"), not a per-call argument. Many independent serving
# consumers resolve it: the binder, the aggregate matcher (3 sites), the pocket
# matcher (2 sites), the router, ``rewrite/table_resolution``,
# ``rewrite/snapshot_graph_resolvers``, ``resolve_calc_dependency_measures``
# (reached from both the source and raw rewrite paths) and the headless
# catalogue. Every one of them calls ``resolve_deployed_shape(model, db)``.
#
# Those independent calls used to be able to DISAGREE inside a single request:
#
#   * ``DELETE /cache/models/{id}`` (issued by model-service immediately BEFORE
#     a deploy/revert commit) clears ``_CACHE`` mid-request;
#   * the process-cache TTL can lapse mid-request;
#   * a backward revert DELETES the newer ``ModelVersion`` rows at commit.
#
# So a second call for the SAME ``(model_id, version_id, epoch)`` could return
# ``None`` where the first returned a shape. A ``None`` there is exactly what
# let consumers fall through to live/draft ORM rows and mix an old semantic
# shape with a post-revert physical graph — the Bug-7981 wrong-numbers path.
#
# Threading the binder's shape through each consumer (rounds 1-3 of Bug-7981)
# cannot close this class: it is O(number of call sites), it is invisible when a
# new consumer forgets it, and each review round simply found the next site.
# Instead the RESOLVER is made idempotent within a request. The first resolution
# of a deployment identity is pinned in a ``contextvars``-scoped registry, and
# every later call in the same request returns that identical object. There is
# no bypass: a consumer cannot obtain a shape except through this function.
#
# Lifetime and isolation: ``contextvars`` are copied per asyncio Task and
# Starlette runs each HTTP request in its own Task, so the registry is
# per-request by construction and dies with the request's context. Even a reused
# context is safe: a pin is keyed by the FULL deployment identity and
# ``ModelVersion.snapshot_json`` is immutable, so a reused pin can only return
# the same immutable snapshot — a new deployment always has a new key and can
# never hit an old pin. The request-pin setting bounds the registry regardless
# (Bug-8503 retention discipline). ``reset_request_pins()`` is the explicit
# boundary hook for tests and for any caller that reuses one context across
# logical requests.
_REQUEST_PINS: contextvars.ContextVar[
    "dict[tuple[str, str, int], DeployedShape] | None"
] = contextvars.ContextVar("tessallite_deployed_shape_pins", default=None)


def reset_request_pins() -> None:
    """Drop this context's deployment pins (request boundary / test hook)."""
    _REQUEST_PINS.set(None)


@contextmanager
def workload_binding_snapshot(model: Model, snapshot: dict, version_id: uuid.UUID, epoch: int):
    """Pin an uncommitted publication for an internal, nonexecuting bind.

    Publication owns the supplied definition. Reuse the normal hydrator and
    resolver without filling the serving cache or writing the ORM pointer.
    The caller's tenant session owns the model; live security is read normally.
    Both the session identity and ambient pins are restored even on refusal.
    """
    if not _snapshot_has_shape(snapshot):
        raise DeployedSnapshotUnavailableError("Selected workload binding snapshot is unavailable")
    try:
        validate_snapshot_version(snapshot, allow_unversioned=True)
        shape = _build_shape(model.id, snapshot)
    except (SnapshotSchemaError, SnapshotVersionError, SnapshotValueError) as exc:
        raise DeployedSnapshotUnavailableError(str(exc)) from exc
    previous = model.deployed_version_id, model.deploy_epoch
    key = (str(model.id), str(version_id), epoch)
    token = _REQUEST_PINS.set({key: shape})
    set_committed_value(model, "deployed_version_id", version_id)
    set_committed_value(model, "deploy_epoch", epoch)
    try:
        yield
    finally:
        set_committed_value(model, "deployed_version_id", previous[0])
        set_committed_value(model, "deploy_epoch", previous[1])
        _REQUEST_PINS.reset(token)


def _pinned_shape(
    key: tuple[str, str, int],
) -> Optional[DeployedShape]:
    """Return the shape already resolved for ``key`` in this request, if any."""
    pins = _REQUEST_PINS.get()
    if not pins:
        return None
    return pins.get(key)


def _pin_shape(key: tuple[str, str, int], shape: DeployedShape) -> None:
    """Pin ``shape`` as this request's authority for ``key`` (first writer wins).

    First-writer-wins matters: re-pinning would let a later resolution of the
    same identity replace the object earlier consumers already used, which is
    the divergence this registry exists to prevent.
    """
    pins = _REQUEST_PINS.get()
    if pins is None:
        pins = {}
        _REQUEST_PINS.set(pins)
    if key in pins:
        return
    if len(pins) >= get_settings().QUERY_ROUTER_SNAPSHOT_MAX_REQUEST_PINS:
        # A request touches a handful of models at most; exceeding the bound
        # means a context is being reused across logical requests. Drop the
        # oldest pin rather than grow without limit.
        pins.pop(next(iter(pins)), None)
    pins[key] = shape


def invalidate(model_id: object | None = None) -> None:
    """Drop cached shapes. With no argument, clears everything (test hook).

    This clears the PROCESS cache only. It deliberately does NOT clear the
    request-scoped pins: model-service issues this eviction immediately before
    a deploy/revert commit, and an already-bound in-flight request must keep
    finishing against the deployment it bound to (Bug-7981). Pins are keyed by
    the full deployment identity, so they can never satisfy a request that
    observes the new deployment.
    """
    if model_id is None:
        _CACHE.clear()
        return
    mid = str(model_id)
    for key in [k for k in _CACHE if k[0] == mid]:
        _CACHE.pop(key, None)


def _hydrate(model_cls: type, row: dict[str, Any], model_id: uuid.UUID) -> Any:
    """Build a transient (un-persisted) ORM instance from a snapshot row.

    Only keys that map to real ORM columns are passed, so a snapshot that
    carries an extra serialised key (e.g. a dropped column on an older
    snapshot) does not blow up construction. ``model_id`` is re-stamped so
    every object is anchored to the live model even though it is detached.
    """
    columns = model_cls.__table__.columns
    kwargs: dict[str, Any] = {}
    for k, v in row.items():
        if k not in columns:
            continue
        # The column's declared type decides, so a name or description that
        # looks like a UUID or a timestamp stays text.
        kwargs[k] = coerce_snapshot_column(v, columns[k])
    kwargs["model_id"] = model_id
    return model_cls(**kwargs)



def _build_shape(model_id: uuid.UUID, snapshot: dict[str, Any]) -> DeployedShape:
    from shared.semantic.conformed_binding import index_conformed_bindings
    from shared.semantic.model_table_alias import normalize_legacy_alias_column_ids
    snapshot = normalize_legacy_alias_column_ids(snapshot)
    measures = [_hydrate(Measure, m, model_id) for m in snapshot.get("measures", []) or []]
    dimensions = [_hydrate(Dimension, d, model_id) for d in snapshot.get("dimensions", []) or []]

    # Model columns are not anchored to model_id directly (they hang off
    # model_table_id), so hydrate them without re-stamping model_id.
    hidden_ids: set[uuid.UUID] = set()
    all_phys: set[str] = set()
    visible_phys: set[str] = set()
    # Stage-4 relabel snapshot surface (spec §2.3 / §3.2).
    columns_by_id: dict[str, dict[str, Any]] = {}
    _qids_by_key: dict[tuple[str, str], set[str]] = {}
    for c in snapshot.get("columns", []) or []:
        cid = coerce_snapshot_field(c.get("id"), ModelColumn)
        name = (coerce_snapshot_field(c.get("column_name"), ModelColumn, "column_name") or "").lower()
        is_hidden = bool(c.get("is_hidden"))
        raw_id = c.get("id")
        if name:
            all_phys.add(name)
            if not is_hidden:
                visible_phys.add(name)
            # Stable snapshot column id for the derived-expression leaf binding
            # (§7.1). The raw snapshot value is preserved as ``str`` so it matches
            # the manifest's ``input_column_ids`` id vocabulary byte-for-byte.
            # Recorded for ALL columns (hidden included) so the vocabulary matches
            # the manifest's full-column lineage; hidden ACCESS is enforced by CLS,
            # not by this id map.
        if raw_id:
            columns_by_id[str(raw_id)] = c
            # Qualified index: (table_id, casefold name). The ORM
            # UniqueConstraint(model_table_id, column_name) is CASE-SENSITIVE, so a
            # table CAN hold ``"Col"`` and ``"col"`` as distinct columns that fold to
            # one key here. POISON such a collision (omit) rather than last-writer-
            # wins, matching the other index maps (spec §6 "poison ambiguous names").
            tbl_id = c.get("model_table_id")
            if tbl_id and name:
                _qk = (str(tbl_id), name)
                _qids_by_key.setdefault(_qk, set()).add(str(raw_id))
        if is_hidden and isinstance(cid, uuid.UUID):
            hidden_ids.add(cid)
    # A model-wide unique bare name is not qualified lineage. The legacy map
    # remains empty for older binder consumers; FROM-scoped binding owns ids.
    phys_ids: dict[str, str] = {}
    # Qualified index: keep only (table_id, casefold name) keys that resolve to
    # EXACTLY ONE column id — a case-collision within one table is poisoned.
    qualified_column_ids: dict[tuple[str, str], str] = {
        k: next(iter(ids)) for k, ids in _qids_by_key.items() if len(ids) == 1
    }

    # Table-name index (spec §2.3): casefold alias / full physical_name /
    # terminal identifier -> table_id. Ambiguous names are POISONED. display_name
    # is never table identity.
    tables_by_id: dict[str, dict[str, Any]] = {}
    _table_name_candidates: dict[str, set[str]] = {}
    for t in snapshot.get("tables", []) or []:
        raw_id = t.get("id")
        if not raw_id:
            continue
        tid = str(raw_id)
        tables_by_id[tid] = t
        for token in (t.get("alias"), t.get("physical_name")):
            if not token:
                continue
            tok = str(token).lower()
            _table_name_candidates.setdefault(tok, set()).add(tid)
            terminal = tok.split(".")[-1]
            if terminal and terminal != tok:
                _table_name_candidates.setdefault(terminal, set()).add(tid)
    table_name_ids: dict[str, str] = {
        n: next(iter(ids)) for n, ids in _table_name_candidates.items() if len(ids) == 1
    }

    dimensions_by_id: dict[str, Any] = {
        str(getattr(d, "id", "")): d for d in dimensions if getattr(d, "id", None)
    }

    # Calendar family (F-013-01 / F-016-02): raw rows + stable-id index. Keyed by
    # str(id) so calendar_support can look a CalendarTable up by its pinned
    # ``resolved_calendar_id`` without any live DB read.
    calendar_tables = list(snapshot.get("calendar_tables", []) or [])
    calendar_tables_by_id: dict[str, dict[str, Any]] = {}
    for cal in calendar_tables:
        raw_id = cal.get("id")
        if raw_id:
            calendar_tables_by_id[str(raw_id)] = cal

    # Parameter family (F-029-01 / Bug-9397). Non-dict rows are dropped rather
    # than allowed to reach the resolver as an untyped value.
    model_parameters = [
        p for p in (snapshot.get("model_parameters", []) or [])
        if isinstance(p, dict)
    ]
    model_parameter_names = {
        str(p["name"]) for p in model_parameters if p.get("name")
    }
    raw_fact_groups = snapshot.get("fact_groups")
    if raw_fact_groups is None:
        fact_groups: list[Any] = []
    elif isinstance(raw_fact_groups, list):
        fact_groups = list(raw_fact_groups)
    else:
        # Preserve malformed content for the serving guard instead of silently
        # turning a hand-edited declaration into the old one-fact shape.
        fact_groups = [raw_fact_groups]
    raw_semantic_programs = snapshot.get("semantic_programs")
    if raw_semantic_programs is None:
        semantic_programs: list[Any] = []
    elif isinstance(raw_semantic_programs, list):
        semantic_programs = list(raw_semantic_programs)
    else:
        semantic_programs = [raw_semantic_programs]
    conformed_dimensions = list(snapshot.get("conformed_dimensions") or [])
    conformed_bindings_by_id = index_conformed_bindings(conformed_dimensions)
    return DeployedShape(
        measures=measures,
        dimensions=dimensions,
        hidden_column_ids=hidden_ids,
        physical_columns_all=all_phys,
        physical_columns_visible=visible_phys,
        hierarchy_rows=snapshot.get("hierarchies", []) or [],
        model_row=snapshot.get("model") or {},
        drill_through_set_rows=snapshot.get("drill_through_sets") or [],
        physical_column_ids=phys_ids,
        dimensions_by_id=dimensions_by_id,
        columns_by_id=columns_by_id,
        tables_by_id=tables_by_id,
        data_source_rows=snapshot.get("data_sources") or [],
        conformed_dimensions=conformed_dimensions,
        conformed_bindings_by_id=conformed_bindings_by_id,
        join_rows=snapshot.get("joins", []) or [],
        user_defined_attribute_rows=(
            snapshot.get("user_defined_attributes", []) or []
        ),
        uda_column_ref_rows=snapshot.get("uda_column_refs", []) or [],
        kpi_rows=snapshot.get("kpis", []) or [],
        glossary_metadata={
            family: snapshot[family] for family in ("glossary_entries", "dimensions", "measures")
            if family in snapshot
        },
        qualified_column_ids=qualified_column_ids,
        table_name_ids=table_name_ids,
        calendar_tables=calendar_tables,
        calendar_tables_by_id=calendar_tables_by_id,
        model_parameters=model_parameters,
        model_parameter_names=model_parameter_names,
        fact_groups=fact_groups,
        semantic_programs=semantic_programs,
    )


def _snapshot_has_shape(snapshot: dict[str, Any]) -> bool:
    """Check the containers used by the pinned shape before reading their rows."""
    return (
        snapshot_has_shape(snapshot, family=None)
        and (snapshot.get("model") is None or isinstance(snapshot["model"], dict))
        and not malformed_snapshot_families(snapshot, (
            "measures", "dimensions", "tables", "columns", "joins", "hierarchies",
            "user_defined_attributes", "uda_column_refs", "drill_through_sets",
            "calendar_tables", "model_parameters", "data_sources", "kpis",
            "conformed_dimensions", "glossary_entries",
        ))
    )


async def resolve_deployed_shape(
    model: Any, db: AsyncSession
) -> Optional[DeployedShape]:
    """Return the pinned shape for a deployed model, or None if not deployable.

    Returns None when the model has no deploy pointer (the binder's 409 gate
    handles that case) OR when the deployed version row / its snapshot is
    missing/empty.

    IMPORTANT (F-013-05 / Bug-7979): a ``None`` here does NOT authorise serving
    live/draft metadata for a DEPLOYED model. Serving consumers (binder, params,
    gateway catalogue) must call ``resolve_snapshot_authority`` to distinguish
    UNDEPLOYED (live OK) from DEPLOYED_SNAPSHOT_INVALID (fail closed). This
    function is kept ``Optional`` because non-serving / already-fail-closed-on-None
    consumers (aggregate/pocket matchers, calc-dependency loader) correctly treat
    ``None`` as "no pinned shape -> route to source / leave unresolved".
    """
    deployed_version_id = getattr(model, "deployed_version_id", None)
    if deployed_version_id is None:
        return None

    epoch = getattr(model, "deploy_epoch", 0) or 0
    key = (str(model.id), str(deployed_version_id), epoch)

    # Bug-7981: a deployment identity already resolved in THIS request is
    # pinned and immune to process-cache eviction, TTL lapse, and a concurrent
    # backward revert deleting the version row. See the contract above.
    pinned = _pinned_shape(key)
    if pinned is not None:
        return pinned

    now = time.monotonic()
    cached = _CACHE.get(key)
    if cached is not None and cached[0] > now:
        _pin_shape(key, cached[1])
        return cached[1]

    version = await db.get(ModelVersion, deployed_version_id)
    if version is None or not isinstance(version.snapshot_json, dict):
        return None
    snapshot = version.snapshot_json
    if not _snapshot_has_shape(snapshot):
        # Empty/placeholder snapshot — no pinned shape to return.
        return None

    try:
        validate_snapshot_version(snapshot, allow_unversioned=True)
        shape = _build_shape(model.id, snapshot)
    except (SnapshotSchemaError, SnapshotVersionError, SnapshotValueError) as exc:
        logger.warning("Invalid deployed snapshot for model %s: %s", model.id, exc)
        return None

    # Evict the oldest entry if the cache is full (simple bound).
    settings = get_settings()
    if len(_CACHE) >= settings.QUERY_ROUTER_SNAPSHOT_CACHE_MAX_ENTRIES:
        oldest_key = min(_CACHE, key=lambda k: _CACHE[k][0])
        _CACHE.pop(oldest_key, None)
    _CACHE[key] = (now + settings.QUERY_ROUTER_SNAPSHOT_CACHE_TTL_SECONDS, shape)
    _pin_shape(key, shape)
    return shape


async def ensure_deployed_query_execution_supported(
    model_id: Any,
    db: AsyncSession,
    *,
    logical_query: LogicalQuery | None = None,
    allow_exact_source: bool = False,
    allow_unselected: bool = False,
) -> None:
    """Apply the composed-query guard to execute branches that bypass binding.

    Resolve the same request-pinned shape as the ordinary binder. Scorecards
    allow unselected structural validation because the KPI evaluator binds
    and governs each dependency separately.
    """
    model = await db.get(Model, model_id)
    if model is None or getattr(model, "deployed_version_id", None) is None:
        return
    shape = await resolve_deployed_shape(model, db)
    if shape is None:
        raise DeployedSnapshotUnavailableError(
            f'Model "{getattr(model, "display_name", None) or model_id}" is '
            "deployed but its deployed snapshot is unavailable or corrupt."
        )
    ensure_fact_group_execution_supported(
        shape,
        model_label=getattr(model, "display_name", None) or model_id,
        logical_query=logical_query,
        allow_unselected=allow_unselected,
        allow_exact_source=allow_exact_source,
    )


async def resolve_snapshot_authority(
    model: Any, db: AsyncSession
) -> tuple[SnapshotAuthority, Optional[DeployedShape]]:
    """Classify a model's serving semantic authority, fail-closed (Bug-7979).

    Returns ``(SnapshotAuthority, shape)`` where ``shape`` is the pinned
    ``DeployedShape`` only for the ``DEPLOYED`` case (None otherwise). Serving
    consumers use the enum to decide:

    * ``UNDEPLOYED``            -> live/draft metadata is the authority.
    * ``DEPLOYED``             -> use ``shape`` (never live).
    * ``DEPLOYED_SNAPSHOT_INVALID`` -> refuse with a typed conflict; never read live.

    The distinction the historic bug missed: a DEPLOYED model whose snapshot is
    missing/empty/corrupt is NOT "undeployed" — serving its live draft would leak
    unpublished edits. Reuses ``resolve_deployed_shape`` (and its cache) so a
    ``DEPLOYED`` result shares one code path with the rest of the binder.
    """
    deployed_version_id = getattr(model, "deployed_version_id", None)
    if deployed_version_id is None:
        return SnapshotAuthority.UNDEPLOYED, None

    shape = await resolve_deployed_shape(model, db)
    if shape is not None:
        return SnapshotAuthority.DEPLOYED, shape
    # Deploy pointer present but no usable pinned shape -> corrupt/unavailable
    # deployment. Fail closed; do NOT let the caller fall back to live metadata.
    return SnapshotAuthority.DEPLOYED_SNAPSHOT_INVALID, None


async def require_deployed_shape(model: Any, db: AsyncSession) -> DeployedShape:
    """Resolve the published shape for a consumer that cannot read drafts."""
    if model.deployed_version_id is None:
        raise ModelNotDeployedError(
            "Model is not deployed; click Deploy in the "
            "Model Builder to make it available to BI tools."
        )
    shape = await resolve_deployed_shape(model, db)
    if shape is None:
        raise DeployedSnapshotUnavailableError(
            "Model is deployed but the deployed snapshot could not be resolved. "
            "Redeploy the model to regenerate its snapshot."
        )
    return shape


async def resolve_serving_authority(
    model_id: Any, db: AsyncSession
) -> tuple[SnapshotAuthority, Optional[DeployedShape]]:
    """Classify a model's serving semantic authority *by id*, fail-closed.

    The by-id sibling of ``resolve_snapshot_authority`` for the serving
    consumers that hold a ``model_id`` rather than a loaded ``Model`` (the
    calendar rewrite consumers, the pre-parse parameter binder, the deployed
    named-object catalogue). It loads the ``Model`` and delegates, so every
    caller shares the SAME request-pinned ``DeployedShape`` the binder resolved
    — one authority per request, no second snapshot rebuild, no divergence.

    A missing ``model_id``, or a model row that does not exist, is
    ``UNDEPLOYED``: there is no deploy pointer to pin against. A DB failure
    PROPAGATES rather than being coerced to ``UNDEPLOYED`` — "we could not
    read the model" is not "the model is undeployed", and conflating the two
    is precisely the fail-open this classification exists to prevent.
    """
    if model_id is None:
        return SnapshotAuthority.UNDEPLOYED, None
    from shared.db.models import Model

    model = await db.get(Model, model_id)
    if model is None:
        return SnapshotAuthority.UNDEPLOYED, None
    return await resolve_snapshot_authority(model, db)


async def resolve_calendar_serving_shape(
    model_id: Any, db: AsyncSession
) -> tuple[SnapshotAuthority, Optional[DeployedShape]]:
    """Classify calendar serving authority for a model *by id* (F-013-01).

    The calendar rewrite consumers (``calendar_support._resolve_calendar_binding``
    / ``_resolve_hierarchy_calendar_rules``) only hold ``db`` and a ``model_id``
    (or period-aware measures that carry ``model_id``). They must pin the calendar
    ROW — type, ``fiscal_year_start_month``, physical column map, physical table
    name — and the hierarchy calendar rules from the deployed snapshot, not from
    live ORM rows.

    Loads the ``Model`` and reuses ``resolve_snapshot_authority`` so this shares
    the SAME request-pinned ``DeployedShape`` the binder already resolved (no
    second snapshot rebuild, no divergence):

    * ``UNDEPLOYED``               -> refuse calendar serving for the model.
    * ``DEPLOYED``                -> use the pinned shape's ``calendar_tables`` /
      ``hierarchy_rows``; the caller fails closed if the pinned id is absent.
    * ``DEPLOYED_SNAPSHOT_INVALID`` -> fail closed; the caller must NOT read live.

    A missing ``model_id`` or a model row that does not exist is treated as
    ``UNDEPLOYED`` (no deploy pointer to pin against). Thin alias of
    ``resolve_serving_authority`` — kept as the calendar consumers' named entry
    point (and as the marker the calendar serving-surface enumeration guard
    looks for in ``calendar_support.py``).
    """
    return await resolve_serving_authority(model_id, db)


async def resolve_calculated_measure_inputs(
    model: Any,
    db: AsyncSession,
    measures: Sequence[Any],
    *,
    deployed_shape: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The parsed calculations and deployed inputs their renderers use.

    Source discovery and source/raw rendering share this dependency walk. A
    calculated measure may reference another calculated measure; every
    calculation in the closure is parsed and every referenced measure is
    loaded from the same deployed snapshot. Backing inputs identify data, not
    calculated-field visibility or CLS.
    """
    from shared.schemas.measure_kinds import is_calculated
    from src.ir.logical_query import SemanticBindingError

    by_name = {measure.name: measure for measure in measures}
    referenced: set[str] = set()
    parsed: dict[str, Any] = {}
    pending_calc = {
        measure.name: measure for measure in by_name.values()
        if is_calculated(measure)
    }
    while pending_calc:
        name, measure = pending_calc.popitem()
        if name in parsed:
            continue
        try:
            expression = parse_expression(getattr(measure, "expression", None) or "")
        except ExpressionValidationError as exc:
            raise SemanticBindingError(
                f"Calculated measure {measure.name!r} has an invalid expression: {exc}"
            ) from exc
        parsed[name] = expression
        references = {
            ref.name for ref in expression.references
            if ref.name != "__row_count"
        }
        referenced.update(references)
        missing = {ref for ref in references if ref not in by_name}
        if missing:
            if deployed_shape is None:
                found = await resolve_calc_dependency_measures(model, db, missing)
            else:
                found = await resolve_calc_dependency_measures(
                    model, db, missing, deployed_shape=deployed_shape,
                )
            by_name.update(found)
            unresolved = missing.difference(found)
            if unresolved:
                raise SemanticBindingError(
                    f"Calculated measure references unknown measure {min(unresolved)!r}."
                )
        for ref_name in references:
            ref_measure = by_name.get(ref_name)
            if ref_measure is not None and is_calculated(ref_measure) and ref_name not in parsed:
                pending_calc[ref_name] = ref_measure

    # Renderers need selected leaves and every dependency, including intermediate calculations.
    inputs = {
        name: measure for name, measure in by_name.items()
        if name in referenced or not is_calculated(measure)
    }
    return parsed, inputs


async def resolve_calc_dependency_measures(
    model: Any,
    db: AsyncSession,
    ref_names: "set[str] | list[str]",
    *,
    deployed_shape: Any = None,
) -> dict[str, Any]:
    """Resolve calc-measure DEPENDENCY base measures by name, deploy-pinned.

    A calculated measure's expression may reference base measures that are NOT
    themselves selected (so the binder never resolved them). The rewriter loads
    those referenced measures to drive join planning and physical-stat rendering.

    Bug-7803 / Bug-7784: the binder pins a SELECTED calculated measure to the
    immutable DEPLOYED SNAPSHOT, but the dependency load historically read LIVE
    draft ``Measure`` rows by ``(model_id, name)``. That split the semantic
    authority — after deploy, editing a REFERENCED base measure in the draft
    (its ``source_column_id`` / UDA / variant / ``default_agg``) changed the
    calc's emitted SQL before redeployment (wrong numbers under an active draft
    edit). This resolves the SAME deployed snapshot the binder uses, matched by
    name, so the calc measure and its dependencies share one authority.

    FAIL-CLOSED authority (mirrors the Bug-7784 aggregate_matcher precedent):

    * Model WITH a deploy pointer: the deployed snapshot is authority, full stop.
      Resolve dependencies from ``resolve_deployed_shape(model, db).measures``.
      If the snapshot cannot be resolved (transient DB error, cache eviction,
      empty/placeholder snapshot), DO NOT fall back to the live draft ORM —
      that recreates the bug. Leave the missing names unresolved; the caller
      then renders them fail-closed (typed NULL / route to source) under the
      deployed contract rather than silently using draft state.
    * Model WITHOUT a deploy pointer (undeployed): the live tables ARE the
      authority — load live ``Measure`` rows, mirroring the binder's own
      undeployed-fallback discipline.

    Returns ``{name: measure_object}`` for every name that resolved. Names that
    could not be resolved under the pinned authority are simply absent (the
    caller treats an absent dependency as fail-closed).
    """
    names = {n for n in ref_names if n}
    out: dict[str, Any] = {}
    if not names:
        return out

    has_deploy_pointer = getattr(model, "deployed_version_id", None) is not None

    if deployed_shape is not None or has_deploy_pointer:
        try:
            # Bug-7981: this resolves the SAME request-pinned shape the binder
            # used (see the request-scoped deployment pin contract above), so a
            # calc measure's dependencies cannot silently disappear part-way
            # through a request because a concurrent backward revert deleted the
            # version row or the eviction endpoint cleared the process cache.
            shape = deployed_shape if deployed_shape is not None else await resolve_deployed_shape(model, db)
        except Exception:
            # Bug-7803: any snapshot failure fails closed (names stay
            # unresolved, never the live draft); the cause is logged.
            logger.warning(
                "Deployed snapshot of model %s unavailable for calculated-measure inputs",
                getattr(model, "id", None), exc_info=True,
            )
            shape = None
        if shape is not None:
            snapshot_by_name = {
                getattr(m, "name", None): m for m in shape.measures
            }
            for name in names:
                m = snapshot_by_name.get(name)
                if m is not None:
                    out[name] = m
        # else: deployed model whose snapshot could not be resolved -> fail
        # closed (leave names unresolved; NEVER read live draft here).
        return out

    # Undeployed model: live tables are the authority.
    try:
        result = await db.execute(
            select(Measure).where(
                Measure.model_id == model.id,
                Measure.name.in_(list(names)),
            )
        )
        for m in result.scalars().all():
            out[m.name] = m
    except Exception:
        # DB failure -> no resolution (caller fails closed).
        logger.warning(
            "Could not read measures %s of model %s; leaving them unresolved",
            sorted(names), getattr(model, "id", None), exc_info=True,
        )
    return out


async def invalid_user_defined_attributes(
    db: AsyncSession,
    uda_ids: set[Any],
    shape: DeployedShape | None,
) -> dict[str, tuple[str, str]]:
    """User-defined attributes a query must refuse: ``{id: (name, reason)}``.

    The persisted ``validated`` flag (set by authoring and by schema drift)
    describes the live definition. A deployed query serves the deployed
    definition, so the live flag applies only while the live expression and
    table are the deployed ones; after an undeployed edit, the deployed
    snapshot's own validation state decides (Bug-13112). Without a deployed
    shape the live definition is the one served.
    """
    uda_ids = {uda_id for uda_id in uda_ids if uda_id is not None}
    wanted = {str(uda_id) for uda_id in uda_ids}
    if not wanted:
        return {}
    result = await db.execute(
        select(UserDefinedAttribute).where(UserDefinedAttribute.id.in_(uda_ids))
    )
    live = {str(uda.id): uda for uda in result.scalars().all()}
    rows = getattr(shape, "user_defined_attribute_rows", None)
    deployed = None
    if rows is not None:
        deployed = {
            str(row.get("id")): row
            for row in rows
            if isinstance(row, dict) and str(row.get("id")) in wanted
        }

    invalid: dict[str, tuple[str, str]] = {}
    for uda_id in wanted:
        row = live.get(uda_id)
        if deployed is not None:
            pinned = deployed.get(uda_id)
            if pinned is None:
                continue
            if row is None or (
                row.expression != pinned.get("expression")
                or str(row.table_id) != str(pinned.get("table_id"))
            ):
                if pinned.get("validated") is False:
                    invalid[uda_id] = (
                        str(pinned.get("name")),
                        pinned.get("validation_error") or "validation failed",
                    )
                continue
        if row is not None and row.validated is False:
            invalid[uda_id] = (row.name, row.validation_error or "validation failed")
    return invalid


def hierarchy_level_dimensions_from_snapshot(
    shape: DeployedShape,
) -> list[types.SimpleNamespace]:
    """Build hierarchy-level virtual dimensions from the pinned snapshot.

    Mirrors ``shared.semantic.hierarchy_resolver.load_hierarchy_level_dimensions``
    but reads the snapshot's nested ``hierarchies`` rows instead of querying
    HierarchyDefinition/HierarchyLevel live, so a draft change to a hierarchy
    level does not leak to deployed BI.
    """
    raw: list[types.SimpleNamespace] = []
    bare_count: dict[str, int] = {}
    for hierarchy in sorted(
        shape.hierarchy_rows, key=lambda h: str(h.get("name") or "")
    ):
        hname = (hierarchy.get("name") or "").strip()
        if not hname:
            continue
        dimension_kind = hierarchy.get("dimension_kind")
        levels = sorted(
            hierarchy.get("levels", []) or [],
            key=lambda lvl: int(lvl.get("ordinal", 0)),
        )
        for level in levels:
            level_name = (level.get("name") or "").strip()
            if not level_name:
                continue
            source = (level.get("key_attribute_source") or "").strip()
            if source == "physical_column":
                source_column_id = coerce_snapshot_field(level.get("key_attribute_id"), ModelColumn)
                uda_id = None
            elif source == "user_defined_attribute":
                source_column_id = None
                uda_id = coerce_snapshot_field(level.get("key_attribute_id"), UserDefinedAttribute)
            else:
                continue
            qualified = f"{hname}.{level_name}"
            raw.append(
                types.SimpleNamespace(
                    id=f"hlevel-{level.get('id')}",
                    name=qualified,
                    bare_name=level_name,
                    source_column_id=source_column_id,
                    user_defined_attribute_id=uda_id,
                    hierarchy_id=coerce_snapshot_field(hierarchy.get("id"), HierarchyDefinition),
                    hierarchy_name=hname,
                    hierarchy_level_id=coerce_snapshot_field(level.get("id"), HierarchyLevel),
                    hierarchy_level_ordinal=level.get("ordinal"),
                    # The level's own declared time unit (year ... hour).
                    time_unit=level.get("time_unit"),
                    is_hierarchy_level=True,
                    dimension_kind=dimension_kind,
                    is_time_dim=(dimension_kind == "time"),
                )
            )
            bare_count[level_name] = bare_count.get(level_name, 0) + 1

    out: list[types.SimpleNamespace] = []
    seen_qualified: set[str] = set()
    for dim in raw:
        if dim.name in seen_qualified:
            continue
        seen_qualified.add(dim.name)
        out.append(dim)
        if bare_count.get(dim.bare_name, 0) == 1 and dim.bare_name not in seen_qualified:
            alias = types.SimpleNamespace(**vars(dim))
            alias.name = dim.bare_name
            out.append(alias)
            seen_qualified.add(dim.bare_name)
    return out


__all__ = [
    "DeployedShape",
    "measure_belongs_to_fact_group",
    "select_fact_group_for_bound_query",
    "select_governed_fact_group_for_bound_query",
    "resolve_deployed_shape",
    "require_deployed_shape",
    "hierarchy_level_dimensions_from_snapshot",
    "invalidate",
    "reset_request_pins",
    "SnapshotAuthority",
    "resolve_snapshot_authority",
    "resolve_serving_authority",
    "invalid_user_defined_attributes",
    "resolve_calendar_serving_shape",
    "ResolvedConformedBinding",
    "resolve_conformed_binding",
]
