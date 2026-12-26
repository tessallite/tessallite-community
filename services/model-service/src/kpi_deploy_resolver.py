"""Deployed-snapshot authority for KPI serving (F-017-01 / F-013-04).

The deployed model snapshot is the SINGLE serving authority for a KPI's
DEFINITION. A KPI definition edit is only live to BI/scorecard consumers after
a model Save + Deploy — never on the strength of the per-KPI ``is_deployed``
publication flag alone. ``KPI.is_deployed`` remains a governance/visibility flag
layered ON TOP of the deployed snapshot; it never sources definition fields.

This module resolves the *served* KPI: definition fields come from the deployed
snapshot's pinned KPI (matched by id), governance/lifecycle fields are overlaid
from the live ORM row. It mirrors the semantic-shape authority A1 established for
measures/dimensions (``snapshot_resolver.resolve_snapshot_authority``) and the
KPI-governance split the rehydrator already codifies (``_KPI_GOVERNANCE_FIELDS``).

Fail-closed contract for a DEPLOYED model (Bug-7987 / Bug-7978, aligned with
F-013-05):
- deployed pointer set but the version row / snapshot is missing/empty/malformed
  → ``SnapshotInvalid`` — serving surfaces raise a stable error, never fall back
  to live/draft definitions.
- snapshot present but the KPI id is absent → ``Withheld`` — the KPI is not part
  of the deployed version, so it is withheld from every gateway/BI consumer.
- deployed and the KPI is pinned → ``ResolvedKpi`` carrying a detached KPI ORM
  instance built from the snapshot definition + live governance overlay, plus the
  ``(deployed_version_id, deploy_epoch)`` identity used for cache keying.

An UNDEPLOYED model has no serving authority: builder-only surfaces continue to
show the live draft (never reachable through the gateway). ``resolve_served_kpi``
returns ``Undeployed`` for that case so the caller can decide (the model builder
serves the live draft; a gateway/BI producer must not).

Bug-8384: the family-agnostic half of this contract (loading + validating the
deployed snapshot, indexing it by id, and building the detached
definition+governance instance) now lives in ``deploy_resolver_core`` and is
shared with ``shared.named_set_publication``. This module keeps only what is
KPI-specific: the governance field list and the KPI-typed public API.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import (
    CalendarTable, DataSource, KPI, Dimension, HierarchyDefinition, Measure, Model, ModelColumn, ModelTable,
)
from shared.deploy_resolver_core import (
    SnapshotValueError,
    build_served_row,
    index_snapshot_rows,
    load_deployed_snapshot,
    snapshot_definition_value,
)
from shared.model_snapshot.governance_fields import KPI_GOVERNANCE_FIELDS
from shared.semantic.calendar_types import normalize_calendar_type
from shared.semantic.kpi_targets import KPI_TARGET_FIELDS, normalize_saved_kpi_target
from shared.semantic.variant_date import hierarchy_built_on
from shared.semantic.variant_eligibility import load_date_joins
from src.deployed_metadata import snapshot_orm_rows

_SNAPSHOT_FAMILY = "kpis"
_SERVED_CACHE_MAX = 64
_SNAPSHOT_CACHE: dict[tuple[str, str, int], dict[str, Any]] = {}
_SEMANTIC_ROWS_CACHE: dict[tuple[str, str, int], "ServedSemanticRows"] = {}


def _served_cache_key(model: Model) -> tuple[str, str, int]:
    return (str(model.id), str(getattr(model, "deployed_version_id", None)),
            int(getattr(model, "deploy_epoch", 0) or 0))


def _remember(cache: dict, key: tuple[str, str, int], value: Any) -> None:
    if len(cache) >= _SERVED_CACHE_MAX:
        cache.pop(next(iter(cache)))
    cache[key] = value

# Shared live governance plus response audit metadata. Authorship and
# timestamps have their own restore behavior and are explicit here.
_LIVE_GOVERNANCE_FIELDS: tuple[str, ...] = KPI_GOVERNANCE_FIELDS + (
    "created_at",
    "updated_at",
    "created_by",
)

# Identity columns that must always come from the live row (a snapshot KPI dict
# carries the same id/model_id, but we anchor on the live row so a re-keyed
# import can never mis-bind).
_IDENTITY_FIELDS: tuple[str, ...] = ("id", "model_id")


class KpiSnapshotInvalidError(Exception):
    """Raised when a DEPLOYED model's snapshot cannot authorise KPI serving.

    Distinguishes DEPLOYED_SNAPSHOT_INVALID from UNDEPLOYED (F-013-05): a
    serving surface must fail closed rather than fall back to live drafts.
    """

    error_code = "DEPLOYED_SNAPSHOT_INVALID"


@dataclass(frozen=True)
class ResolvedKpi:
    """A KPI resolved from the deployed snapshot for serving."""

    kpi: KPI                      # detached ORM instance: snapshot def + live governance
    deployed_version_id: UUID
    deploy_epoch: int


@dataclass(frozen=True)
class Withheld:
    """The model is deployed but this KPI id is absent from the snapshot."""

    reason: str = "kpi_not_in_deployed_snapshot"


@dataclass(frozen=True)
class Undeployed:
    """The model has no deploy pointer — no serving authority exists."""


def build_served_kpi(snapshot_kpi: dict[str, Any], live_kpi: KPI) -> KPI:
    """Build a detached KPI ORM instance: snapshot definition + live governance.

    Definition fields are taken from ``snapshot_kpi`` (the deployed authority);
    governance/lifecycle + identity fields are taken from ``live_kpi``.
    """
    served = build_served_row(
        KPI,
        snapshot_kpi,
        live_kpi,
        governance_fields=_LIVE_GOVERNANCE_FIELDS,
        identity_fields=_IDENTITY_FIELDS,
    )
    fields = {
        field: getattr(served, field)
        for field in (*KPI_TARGET_FIELDS, "business_definition")
    }
    normalize_saved_kpi_target(fields)
    for field, value in fields.items():
        setattr(served, field, value)
    return served


def _build_deployed_kpi(snapshot_kpi: dict[str, Any], live_kpi: KPI) -> KPI:
    try:
        return build_served_kpi(snapshot_kpi, live_kpi)
    except SnapshotValueError as exc:
        raise KpiSnapshotInvalidError(str(exc)) from exc


async def _load_deployed_snapshot(
    db: AsyncSession, model: Model
) -> Optional[dict[str, Any]]:
    """Return the deployed snapshot dict, or None if the model is undeployed.

    Raises ``KpiSnapshotInvalidError`` when a DEPLOYED model's version row or
    snapshot is missing / empty / malformed (fail closed, never live fallback).
    """
    key = _served_cache_key(model)
    if getattr(model, "deployed_version_id", None) is not None and key in _SNAPSHOT_CACHE:
        return _SNAPSHOT_CACHE[key]
    snapshot = await load_deployed_snapshot(
        db, model, family=_SNAPSHOT_FAMILY, error_cls=KpiSnapshotInvalidError,
    )
    if snapshot is not None:
        _remember(_SNAPSHOT_CACHE, key, snapshot)
    return snapshot


def _index_snapshot_kpis(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return index_snapshot_rows(snapshot, _SNAPSHOT_FAMILY)


async def resolve_served_kpi(
    db: AsyncSession, model: Model, live_kpi: KPI
) -> ResolvedKpi | Withheld | Undeployed:
    """Resolve the served definition for one KPI against the deployed snapshot.

    Raises ``KpiSnapshotInvalidError`` for a deployed model whose snapshot is
    invalid. Returns ``Undeployed`` when the model has no deploy pointer,
    ``Withheld`` when the KPI id is absent from the deployed snapshot, or a
    ``ResolvedKpi`` with the snapshot-pinned definition.
    """
    snapshot = await _load_deployed_snapshot(db, model)
    if snapshot is None:
        return Undeployed()
    indexed = _index_snapshot_kpis(snapshot)
    snap_kpi = indexed.get(str(live_kpi.id))
    if snap_kpi is None:
        return Withheld()
    served = _build_deployed_kpi(snap_kpi, live_kpi)
    return ResolvedKpi(
        kpi=served,
        deployed_version_id=model.deployed_version_id,
        deploy_epoch=int(getattr(model, "deploy_epoch", 0) or 0),
    )


async def resolve_served_kpis(
    db: AsyncSession, model: Model, live_kpis: list[KPI]
) -> tuple[list[ResolvedKpi], list[UUID]]:
    """Resolve a batch of KPIs against the deployed snapshot.

    Returns (resolved, withheld_ids). For an undeployed model, ``resolved`` is
    empty and every KPI id is withheld from serving surfaces (the caller decides
    whether to serve the live draft — only the model builder may). Raises
    ``KpiSnapshotInvalidError`` for a deployed-but-invalid snapshot.
    """
    snapshot = await _load_deployed_snapshot(db, model)
    if snapshot is None:
        return [], [k.id for k in live_kpis]
    indexed = _index_snapshot_kpis(snapshot)
    version_id = model.deployed_version_id
    epoch = int(getattr(model, "deploy_epoch", 0) or 0)
    resolved: list[ResolvedKpi] = []
    withheld: list[UUID] = []
    for live in live_kpis:
        snap_kpi = indexed.get(str(live.id))
        if snap_kpi is None:
            withheld.append(live.id)
            continue
        resolved.append(
            ResolvedKpi(
                kpi=_build_deployed_kpi(snap_kpi, live),
                deployed_version_id=version_id,
                deploy_epoch=epoch,
            )
        )
    return resolved, withheld


async def deployed_kpi_parent_graph(
    db: AsyncSession, model: Model,
) -> dict[str, str | None]:
    """Return the parent edge for each KPI identity in the deployed snapshot.

    Live drafts cannot add dependencies to a deployed version, and a child
    missing from live rows remains visible here so its parent can fail closed.
    """
    snapshot = await _load_deployed_snapshot(db, model)
    if snapshot is None:
        return {}
    return {
        str(row["id"]): (
            str(row["parent_kpi_id"]) if row.get("parent_kpi_id") else None
        )
        for row in _index_snapshot_kpis(snapshot).values()
    }


async def deployed_kpi_ids_by_name(db: AsyncSession, model: Model, name: str) -> set[UUID]:
    """Preserve every candidate so an ambiguous term cannot select an arbitrary KPI."""
    snapshot = await _load_deployed_snapshot(db, model)
    if snapshot is None:
        return set()
    columns = KPI.__table__.columns
    try:
        return {
            snapshot_definition_value(row, columns.id)
            for row in _index_snapshot_kpis(snapshot).values()
            if snapshot_definition_value(row, columns.name) == name
        }
    except SnapshotValueError as exc:
        raise KpiSnapshotInvalidError(str(exc)) from exc


@dataclass(frozen=True)
class ServedSemanticRows:
    """Deployed measures and dimensions as detached ORM rows."""
    measures: list[Measure]
    dimensions: list[Dimension]


async def resolve_served_semantic_rows(
    db: AsyncSession, model: Model,
) -> ServedSemanticRows | None:
    """Return the deployed measures and dimensions a served KPI refers to.

    A served KPI expression names measures and dimensions as they were when
    the model was deployed. Resolving those names against the live draft hid
    an authorized KPI from the catalogue (DR-04, Bug-10263) and broke its
    evaluation (Bug-10266) as soon as a referenced field was renamed or deleted
    in the draft. Persona restrictions stay keyed by stable id, which is the
    same in both. ``None`` means the model is undeployed and the live draft
    remains the authority.
    """
    key = _served_cache_key(model)
    if getattr(model, "deployed_version_id", None) is not None and key in _SEMANTIC_ROWS_CACHE:
        return _SEMANTIC_ROWS_CACHE[key]
    snapshot = await _load_deployed_snapshot(db, model)
    if snapshot is None:
        return None
    families: dict[str, dict[str, dict[str, Any]]] = {}
    for family in ("measures", "dimensions"):
        # An absent family is an empty one (a snapshot of a model without
        # it); a present family that is not a list is malformed.
        rows = snapshot.get(family, [])
        if not isinstance(rows, list):
            raise KpiSnapshotInvalidError(f"The deployed {family} snapshot is malformed.")
        indexed: dict[str, dict[str, Any]] = {}
        for row in rows:
            if not isinstance(row, dict) or not row.get("id") or not row.get("name"):
                raise KpiSnapshotInvalidError(
                    f"The deployed {family} snapshot contains an invalid row."
                )
            try:
                UUID(str(row["id"]))
            except ValueError as exc:
                raise KpiSnapshotInvalidError(
                    f"The deployed {family} snapshot contains an invalid id."
                ) from exc
            indexed[str(row["id"])] = row
        families[family] = indexed
    served = ServedSemanticRows(
        measures=snapshot_orm_rows(Measure, families["measures"]),
        dimensions=snapshot_orm_rows(Dimension, families["dimensions"]),
    )
    _remember(_SEMANTIC_ROWS_CACHE, key, served)
    return served


async def resolve_served_filter_metadata(
    db: AsyncSession, model: Model,
) -> tuple[dict[str, str], dict[str, str]] | None:
    """Return deployed dimension names and source types for request filters.

    Request slicers are part of the served definition, so a deployed model
    must resolve their ids from the same immutable snapshot as its KPIs.  The
    live ``dimensions`` rows are deliberately not consulted in this branch:
    an edited draft must not silently rename a deployed filter or turn an
    unknown id into an unsliced query.  ``None`` means the model is
    undeployed, in which case the builder-owned live draft remains the
    authority.
    """
    snapshot = await _load_deployed_snapshot(db, model)
    if snapshot is None:
        return None

    dimensions = snapshot.get("dimensions")
    if not isinstance(dimensions, list):
        raise KpiSnapshotInvalidError("The deployed dimension snapshot is malformed.")
    columns = snapshot.get("columns") or []
    if not isinstance(columns, list) or any(not isinstance(row, dict) for row in columns):
        raise KpiSnapshotInvalidError("The deployed column snapshot is malformed.")
    column_types = {
        str(row.get("id")): str(row.get("data_type") or "").lower()
        for row in columns
        if row.get("id") is not None
    }
    names: dict[str, str] = {}
    types: dict[str, str] = {}
    for row in dimensions:
        if not isinstance(row, dict) or not row.get("id") or not row.get("name"):
            raise KpiSnapshotInvalidError(
                "The deployed dimension snapshot contains an invalid row."
            )
        dimension_id = str(row["id"])
        names[dimension_id] = str(row["name"])
        source_column_id = row.get("source_column_id")
        if source_column_id is not None:
            types[dimension_id] = column_types.get(str(source_column_id), "")
    return names, types


async def resolve_kpi_model_fiscal_month(
    db: AsyncSession, model: Model, *, draft_preview: bool,
) -> int | None:
    """Read the fiscal default from the same model version as the KPI."""
    snapshot = None if draft_preview else await _load_deployed_snapshot(db, model)
    if snapshot is None:
        return getattr(model, "fiscal_year_start_month", None)
    return (snapshot.get("model") or {}).get("fiscal_year_start_month")


async def _calendar_for_date_key(db, model_id, column_id, snapshot):
    """Find the registration of the dimension's own date key."""
    if snapshot is None:
        return (await db.execute(
            select(CalendarTable.calendar_type, CalendarTable.fiscal_year_start_month)
            .select_from(ModelColumn)
            .join(ModelTable, ModelTable.id == ModelColumn.model_table_id)
            .join(CalendarTable, CalendarTable.id == ModelTable.calendar_table_id)
            .join(DataSource, DataSource.id == CalendarTable.data_source_id)
            .where(
                ModelTable.model_id == model_id,
                DataSource.model_id == model_id,
                ModelColumn.id == column_id,
                ModelColumn.column_name == CalendarTable.date_column,
            )
        )).mappings().one_or_none()

    column = next(
        (row for row in snapshot.get("columns") or [] if str(row.get("id")) == str(column_id)),
        None,
    )
    if column is None or not (column_name := column.get("column_name")):
        return None
    table_id = column.get("model_table_id")
    table = next(
        (row for row in snapshot.get("tables") or [] if str(row.get("id")) == str(table_id)),
        None,
    )
    if table is None or not (calendar_id := table.get("calendar_table_id")):
        return None
    return next((
        row for row in snapshot.get("calendar_tables") or []
        if str(row.get("id")) == str(calendar_id) and row.get("date_column") == column_name
    ), None)


async def resolve_kpi_reduction_calendar(
    db: AsyncSession, model: Model, dimension: Dimension, *, draft_preview: bool,
) -> tuple[str, int | None] | None:
    """Resolve calendar rules declared for this time field."""
    column_id = getattr(dimension, "source_column_id", None)
    uda_id = getattr(dimension, "user_defined_attribute_id", None)
    if column_id is None and uda_id is None:
        return None
    reference = ("column", column_id) if column_id else ("uda", uda_id)

    snapshot = None if draft_preview else await _load_deployed_snapshot(db, model)
    if column_id is not None:
        registered = await _calendar_for_date_key(db, model.id, column_id, snapshot)
        if registered and (calendar := normalize_calendar_type(registered.get("calendar_type"))):
            return calendar, registered.get("fiscal_year_start_month") if calendar == "fiscal" else None

    if snapshot is not None:
        hierarchies = snapshot.get("hierarchies") or []
    else:
        hierarchies = (await db.execute(
            select(
                HierarchyDefinition.date_config,
                HierarchyDefinition.calendar_type,
                HierarchyDefinition.fiscal_year_start_month,
                HierarchyDefinition.is_default_time,
            ).where(HierarchyDefinition.model_id == model.id)
        )).mappings().all()

    joins = await load_date_joins(db, model.id, snapshot=snapshot) if column_id and hierarchies else ()
    rules = set()
    default_rules = set()
    for hierarchy in hierarchies:
        calendar = normalize_calendar_type(hierarchy.get("calendar_type"))
        if calendar is None:
            continue
        config = hierarchy.get("date_config") or {}
        if (
            str(dimension.id) in (config.get("generated_dimension_ids") or [])
            or hierarchy_built_on(hierarchy, reference, joins)
        ):
            rule = (calendar, hierarchy.get("fiscal_year_start_month") if calendar == "fiscal" else None)
            rules.add(rule)
            if hierarchy.get("is_default_time") is True:
                default_rules.add(rule)
    # The default can settle a conflict only when it declares this very date.
    rules = default_rules or rules
    if len(rules) > 1:
        return "ambiguous", None
    return next(iter(rules), None)
