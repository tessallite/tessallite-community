"""Calendar table provisioning routes (Phase RA-1+, dimension aliases).

Calendars are no longer "bound" at the source level. Instead each
physical calendar table is registered as a ``CalendarTable`` row owned
by the source, and a companion ``ModelTable`` alias is created so the
calendar can participate in joins and queries like any other dimension.

The modeller chooses Generate or Bind, names the calendar in the model,
then explicitly chooses its date associations or hierarchy setup. Both kinds
support direct aliases. Time variants follow a hierarchy built on their
base measure's Default date dimension.

Endpoints (rooted under a source the modeller already owns):

  GET    .../calendars                       → list calendars on this source
  POST   .../calendars/script                → DDL string for the chosen dialect
  POST   .../calendars/auto-create           → execute DDL + register + alias
  POST   .../calendars/bind                  → register existing table + alias
  POST   .../calendars/{calendar_id}/associate → join a source date to its calendar
  PUT    .../calendars/{calendar_id}         → update column meanings
  DELETE .../calendars/{calendar_id}         → unregister an unused calendar

The dialect for a calendar must match the dialect of the source's
project_connection (postgresql / bigquery / hadoop_spark). The
auto-create path is only available when the source has write access;
the script path always works and lets the modeller run the DDL
themselves and then call /bind.
"""
from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Annotated, Literal, Optional
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import delete, func, or_, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlglot.errors import SqlglotError

from src.auth.forwarding import forward_token as _extract_bearer, forward_user_token
from shared.auth.project_access import load_scoped_record
from shared.type_family import resolve_source_scalar_type
from shared.aggregate_type_mapping import numeric_column_shape
from shared.auth import authority_fence
from shared.auth.roles import PROJECT_MODELER_ROLE
from shared.config.resolver import get_setting
from shared.connector_qualify import (
    check_registrable_name,
    coerce_join_types, identifier_node, is_date_anchor_type, is_integer_type, quote_identifier, quote_table_ref, safe_ident, transpile_preview_sql,
)
from shared.db.models import (
    AggregateDefinition,
    CalendarTable,
    CalendarHistoryProvenance,
    DataSource,
    Dimension,
    Measure,
    Model,
    ModelVersion,
    ModelColumn,
    ModelTable,
    HierarchyLevel,
    HierarchyLevelAttribute,
    HierarchyDefinition,
    Join,
    ProjectConnection,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
)
from shared.db.session import calendar_storage_guard_db, get_tenant_db
from shared.model_snapshot.importer import remap_connections
from shared.model_snapshot.serialiser import row_to_snapshot_dict
from shared.model_dependency.graph import build_graph
from shared.model_dependency.types import NodeKey, ObjectType
from shared.schema_drift.remediation import calendar_companion_spine, canonical_alias_column
from shared.semantic.model_table_alias import ModelTableAliasError
from shared.schemas.connection_type import normalize_connection_type
from shared.schemas.pydantic_models import CalendarTableResponse, DimensionCreate, DimensionUpdate, JoinCreate, ModelTableCreate
from shared.semantic.calendar_dialects import (
    CALENDAR_COLUMN_SETS,
    CALENDAR_DIALECTS,
    EXPRESSION_CAPABLE_CALENDAR_TYPES,
    FISCAL_PERIOD_COLUMN,
    STANDARD_COLUMNS,
    emit_calendar_ddl,
)
from shared.semantic.calendar_types import (
    CALENDAR_TYPES,
    DEFAULT_RETAIL_WEEK_PATTERN,
    RETAIL_WEEK_PATTERNS,
    calendar_type_unavailability,
    normalize_calendar_type,
    validate_retail_week_pattern,
)
from shared.semantic.fiscal_year_labels import (
    DEFAULT_FISCAL_YEAR_LABEL_FORMAT,
    FISCAL_YEAR_LABEL_FORMATS,
    FISCAL_YEAR_LABEL_SETTING,
    extract_fiscal_year_label_format,
    render_fiscal_year_label,
)
from shared.semantic.hierarchy_resolver import load_dimensions_with_hierarchy_levels
from shared.semantic.model_validator import withdraw_aggregates
from shared.artifact_target_binding import freeze_source_execution_connection, physical_table_storage_key
from shared.semantic.calendar_build import emit_calendar_build, emit_calendar_extension
from shared.source_executor import DDL_CAPABLE_CONNECTORS, execute_source_sql
from shared.source_introspection import discover_columns
from shared.source_table_probe import (
    SourceProbeUnavailableError,
    SourceTableNotFoundError,
    verify_source_table_exists,
)
from src.api._column_helpers import JoinColumnProof, lock_discovery_connections
from src.api._model_lock import acquire_model_definition_lock
from src.api.calendar_physical import (
    CalendarBuildRequired,
    CalendarPlan,
    CalendarWriteCommitted,
    refuse_changed_plan,
    run_with_calendar_build,
)
from src.api.calendar_storage import calendar_answers, verify_calendar_period_storage
from src.api._scope import (
    ensure_calendar_table_in_model,
    ensure_model_in_project,
    ensure_ref_in_model,
    referenced_outside_model,
    resolve_source_connection,
    scoped_select,
)
from src.api._table_qualify import qualify_physical_name
from src.api.dimensions import assert_dimensions_deletable, set_dimension_backing
from src.api.hierarchies import (
    _delete_unreferenced_generated_udas,
    _generated_calendar_hierarchies,
    _introspect_batch_via_router,
    calendar_dependent_hierarchy_names,
    eligible_calendar_join_endpoints,
    find_joined_calendar_columns,
    prune_generated_calendar_levels,
    reconcile_generated_calendar_captions,
    retarget_calendar_period_columns,
    retarget_calendar_year_captions,
    verify_fiscal_calendar_mappings,
)
from src.api.joins import create_model_join, delete_model_join, discover_join_keys
from src.api.tables import _assert_no_alias_dependents, _finish_table_type_change, create_model_table
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role
from src.dependencies.loader import ModelDependencyLoader

import logging

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/sources/{source_id}/calendars",
    tags=["calendar"],
)


_ALIAS_RE = re.compile(r"^[a-z][a-z0-9_]*$")
# Bug-7206: strict identifier pattern for calendar table names. Each dotted
# segment must be a valid SQL identifier (alphanumeric, underscores, hyphens).
# Semicolons, quotes, comments, and other SQL metacharacters are rejected at the
# API boundary before they can reach the DDL emitter.
_TABLE_NAME_SEGMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_\-]*$")
_DEFAULT_ALIAS_BASE = "calendar"
_CALENDAR_COLUMN_TYPES: dict[str, str] = {
    "date_column": "date",
    "year_column": "integer",
    "half_column": "integer",
    "quarter_column": "integer",
    "month_column": "integer",
    "week_column": "integer",
    "day_column": "integer",
}
_CALENDAR_COLUMN_FIELDS = tuple(_CALENDAR_COLUMN_TYPES.keys())
_CALENDAR_DEFINITION_FIELDS = (
    "dialect", "calendar_type", *_CALENDAR_COLUMN_FIELDS,
    "year_caption_column", "autocreated", "fiscal_year_start_month", "retail_week_pattern",
)
_CALENDAR_YEAR_LABEL_COLUMN = "year_label"
_CALENDAR_YEAR_LABEL_TYPES = frozenset({"standard", "fiscal", "retail_445"})
# Only fiscal and NRF calendars need a distinct BI caption. A January-start
# standard calendar's integer key is already its complete member caption.
_CALENDAR_CAPTION_TYPES = frozenset({"fiscal", "retail_445"})


def _retail_pattern(calendar_type: str, requested: str | None) -> str | None:
    try:
        return validate_retail_week_pattern(calendar_type, requested)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _validate_year_caption_mapping(
    calendar_type: str,
    caption_column: str | None,
    column_mappings: dict[str, str | None],
) -> None:
    if caption_column is None:
        return
    if calendar_type not in _CALENDAR_CAPTION_TYPES:
        raise HTTPException(status_code=400, detail=(
            "A year caption column applies only to fiscal and retail "
            "calendars; a standard calendar's year number is its caption."
        ))
    if caption_column in column_mappings.values():
        raise HTTPException(status_code=400, detail=(
            "The year caption column must be a separate column from "
            "the calendar's date and period columns."
        ))


def _declared_year_caption(cal) -> str | None:
    """The caption column a registration declares: the modeller's choice, else
    the generated ``year_label`` of a fiscal/retail calendar Tessallite built."""
    if cal.year_caption_column:
        return cal.year_caption_column
    if cal.autocreated and cal.calendar_type in _CALENDAR_CAPTION_TYPES:
        return _CALENDAR_YEAR_LABEL_COLUMN
    return None


def _detect_calendar_columns(
    columns: list["ModelColumn"], connector: str | None = None,
) -> dict[str, str | None]:
    """Initial slot mapping for a table the modeller classified as a calendar.

    Bug-10644 (owner rule 2026-10-01: never decide what a column is from its
    name): only the declared data type is used. The date slot is filled when
    the table has exactly one date/timestamp column; every other slot (year,
    half, quarter, month, week, day) is an integer that no type can tell apart,
    so it is left unset for the modeller to map in the calendar dialog. An
    unset period slot on a standard calendar is safe: period math is derived
    from the date column by expression.
    """
    result: dict[str, str | None] = {s: None for s in _CALENDAR_COLUMN_TYPES}
    date_cols = [
        column for column in columns
        if is_date_anchor_type(resolve_source_scalar_type(column.data_type, connector))
    ]
    if len(date_cols) == 1:
        result["date_column"] = date_cols[0].column_name
    return result


def _validate_table_name(table_name: str) -> None:
    """Bug-7206: reject table names with SQL metacharacters at the API boundary.

    Accepts dotted names (schema.table, project.dataset.table) where each
    segment is a valid SQL identifier. Raises HTTPException 422 on invalid
    names.
    """
    if not table_name or not table_name.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="table_name must not be empty",
        )
    segments = table_name.split(".")
    for segment in segments:
        if not segment or not _TABLE_NAME_SEGMENT_RE.match(segment):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Invalid table name segment: {segment!r}. Each part of "
                    "the table name must start with a letter or underscore "
                    "and contain only letters, digits, underscores, or hyphens."
                ),
            )


async def auto_register_calendar_from_classification(
    db,
    table: "ModelTable",
) -> "CalendarTable | None":
    """Create a CalendarTable when a ModelTable is classified as calendar.

    Called by ``tables.update_table`` when ``table_type`` changes to
    ``"calendar"``.  Auto-detects column mappings from the table's
    ModelColumns.  Idempotent — reuses an existing CalendarTable if one
    exists for the same (source, physical_name).
    """
    source = await db.get(DataSource, table.source_id)
    if source is None:
        return None
    # Bug-5325: resolve the connection fail-closed — a legacy/imported source
    # whose connection points at another project must NOT be used to classify
    # a calendar against the wrong project's dialect. Derive the source's
    # owning project from the table's model.
    model = await db.get(Model, table.model_id)
    if model is None:
        return None
    connection = await resolve_source_connection(
        db, source, expected_project_id=model.project_id
    )

    conn_type = (connection.connection_type or "").lower()
    if conn_type in CALENDAR_DIALECTS:
        dialect = conn_type
    elif conn_type == "jdbc":
        dialect = "hadoop_spark"
    else:
        dialect = "postgresql"

    qualified_name = qualify_physical_name(table.physical_name, connection, source)
    existing = (
        await db.execute(
            select(CalendarTable).where(
                CalendarTable.data_source_id == source.id,
                CalendarTable.table_name.in_(
                    _calendar_name_variants(qualified_name, connection, source)
                ),
            )
        )
    ).scalar_one_or_none()

    if existing is not None:
        table.calendar_table_id = existing.id
        await db.flush()
        return existing

    cols = (
        await db.execute(
            select(ModelColumn).where(ModelColumn.model_table_id == table.id)
        )
    ).scalars().all()

    col_map = _detect_calendar_columns(cols, conn_type)

    cal = CalendarTable(
        data_source_id=source.id,
        table_name=qualified_name,
        dialect=dialect,
        autocreated=False,
        **col_map,
    )
    db.add(cal)
    await db.flush()

    table.calendar_table_id = cal.id
    await db.flush()
    return cal


# ---------------------------------------------------------------------------
# Request / response shapes specific to this router
# ---------------------------------------------------------------------------


# Bug-7216: maximum allowed date span for calendar generation (~100 years).
_MAX_CALENDAR_SPAN_DAYS = 36525


class CalendarScriptRequest(BaseModel):
    table_name: str = Field(max_length=512)
    start_date: date
    end_date: date
    calendar_type: str = Field(default="standard")
    retail_week_pattern: str | None = None
    fiscal_year_start_month: int = Field(default=1, ge=1, le=12)

    @model_validator(mode="after")
    def _check_date_span(self):
        if self.end_date <= self.start_date:
            raise ValueError("end_date must be after start_date")
        span = (self.end_date - self.start_date).days
        if span > _MAX_CALENDAR_SPAN_DAYS:
            raise ValueError(
                f"Calendar date span of {span} days exceeds the maximum "
                f"of {_MAX_CALENDAR_SPAN_DAYS} days (~100 years). "
                "Reduce the date range."
            )
        return self


class CalendarScriptResponse(BaseModel):
    dialect: str
    table_name: str
    ddl: str
    standard_columns: dict[str, str]


class CalendarAutoCreateRequest(BaseModel):
    table_name: str = Field(max_length=512)
    start_date: date = Field(default_factory=lambda: date(2020, 1, 1))
    end_date: date = Field(default_factory=lambda: date.today() + timedelta(days=365 * 3))
    alias: Optional[str] = Field(
        default=None,
        max_length=255,
        description="Alias for the ModelTable created alongside the calendar. Auto-sequenced from 'calendar' when omitted. Must match ^[a-z][a-z0-9_]*$.",
    )
    display_name: Optional[str] = Field(default=None, max_length=255)
    fiscal_year_start_month: int = Field(default=1, ge=1, le=12)
    calendar_type: str = Field(default="standard")
    confirm_rebuild: bool = Field(default=False, strict=True)
    retail_week_pattern: str | None = None
    extend_existing: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def _check_date_span(self):
        if self.end_date < self.start_date or (self.end_date == self.start_date and not self.extend_existing):
            raise ValueError("end_date must be on or after start_date" if self.extend_existing
                             else "end_date must be after start_date")
        span = (self.end_date - self.start_date).days
        if span > _MAX_CALENDAR_SPAN_DAYS:
            raise ValueError(
                f"Calendar date span of {span} days exceeds the maximum "
                f"of {_MAX_CALENDAR_SPAN_DAYS} days (~100 years). "
                "Reduce the date range."
            )
        return self


class CalendarAssociationRequest(BaseModel):
    source_column_id: UUID
    create_alias: bool = False
    alias: str | None = Field(default=None, max_length=255)


class CalendarAssociationChanges(BaseModel):
    join_id: UUID | None = None
    created_alias_id: UUID | None = None
    removed_legacy_marker: bool = False


class CalendarBindRequest(BaseModel):
    table_name: str = Field(max_length=512)
    dialect: Optional[str] = Field(default=None, description="Defaults to the source's connection dialect when omitted")
    date_column: Optional[str] = None
    year_column: Optional[str] = None
    half_column: Optional[str] = None
    quarter_column: Optional[str] = None
    month_column: Optional[str] = None
    week_column: Optional[str] = None
    day_column: Optional[str] = None
    alias: Optional[str] = Field(default=None, max_length=255)
    display_name: Optional[str] = Field(default=None, max_length=255)
    fiscal_year_start_month: int = Field(default=1, ge=1, le=12)
    retail_week_pattern: str | None = None
    calendar_type: str = Field(default="standard")
    confirm_rebuild: bool = Field(default=False, strict=True)
    # Bug-10629 (owner, 2026-10-02, "7.a"): the year caption column of a bound
    # fiscal/retail calendar (for example "FY2025-26") is the modeller's
    # explicit choice; no column is adopted because of its name. It becomes
    # the display attribute of the generated hierarchies' year level.
    year_caption_column: Optional[str] = Field(default=None, max_length=255)
    # Only server-issued auto-create history tokens may populate this field.
    # Manual binds must leave it absent.
    history_provenance: Optional[str] = Field(default=None, max_length=64)


class CalendarUpdateRequest(BaseModel):
    date_column: Optional[str] = None
    year_column: Optional[str] = None
    half_column: Optional[str] = None
    quarter_column: Optional[str] = None
    month_column: Optional[str] = None
    week_column: Optional[str] = None
    day_column: Optional[str] = None
    year_caption_column: Optional[str] = Field(default=None, max_length=255)
    fiscal_year_start_month: Optional[int] = Field(default=None, ge=1, le=12)
    calendar_type: Optional[str] = None
    confirm_rebuild: bool = Field(default=False, strict=True)


class CalendarUndoRequest(BaseModel):
    history_provenance: str = Field(min_length=1, max_length=64)


class CalendarRecovery(BaseModel):
    recovery_token: UUID


class CalendarCoverageResponse(BaseModel):
    """F-016-23: result of comparing a fact date range against the calendar's
    date range. ``covered`` is False for a proven gap and None when the check
    could not establish coverage. A warning gives the reason in either case.

    Bug-7197: ``interior_gap`` is True when the calendar covers the outer
    boundaries but is missing dates within the range (interior gaps).
    ``calendar_date_count`` and ``expected_date_count`` expose the
    underlying numbers so the UI can show the gap magnitude."""

    covered: bool | None
    calendar_min: Optional[str] = None
    calendar_max: Optional[str] = None
    fact_min: Optional[str] = None
    fact_max: Optional[str] = None
    # "below" (facts predate the calendar), "above" (facts run past it),
    # "both", "interior", or a combined boundary + interior gap.
    gap: Optional[str] = None
    warning: Optional[str] = None
    # Bug-7197: interior gap detection
    interior_gap: Optional[bool] = None
    calendar_date_count: Optional[int] = None
    expected_date_count: Optional[int] = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _load_source_with_connection(
    db, source_id: UUID, model_id: UUID, *, project_id: UUID
) -> tuple[DataSource, ProjectConnection]:
    source = await load_scoped_record(db, DataSource, source_id, model_id=model_id)
    if source is None:
        raise HTTPException(status_code=404, detail="DataSource not found")
    # Bug-5325: fail closed when the source's connection belongs to another
    # project (legacy/imported malformed row). project_id is the source's
    # owning project — every caller runs ensure_model_in_project first.
    connection = await resolve_source_connection(
        db, source, expected_project_id=project_id
    )
    return source, connection


def _normalise_dialect(connection_type: str) -> str:
    if connection_type in CALENDAR_DIALECTS:
        return connection_type
    if connection_type == "jdbc":
        return "hadoop_spark"
    raise HTTPException(
        status_code=400,
        detail=f"Connection type {connection_type!r} has no calendar dialect",
    )


async def _execute_ddl(connection: ProjectConnection, ddl: str, db, *, plan: CalendarPlan, tenant_id: str) -> None:
    from shared.source_executor import TRANSACTIONAL_CONNECTORS, execute_source_ddl, open_source_connection
    if _normalise_dialect(connection.connection_type) in TRANSACTIONAL_CONNECTORS:
        committed = False

        async def verify_location(source):
            storage = await physical_table_storage_key(
                connection, plan.qualified_name, tenant_session=db, tenant_id=tenant_id,
                source_connection=source, allow_missing=plan.extension is None,
            )
            if storage != plan.carried["storage_key"]:
                raise ValueError("The source location changed during Generate.")

        try:
            async with open_source_connection(
                connection, tenant_session=db, tenant_slug=tenant_id, purpose="calendar_ddl", transactional=True,
            ) as source:
                await source.execute_ddl_script(ddl, before_write=verify_location)
                committed = True
        except Exception as exc:
            if committed:
                # Pool release can report a driver error after the write committed.
                raise CalendarWriteCommitted from exc
            raise
    else:
        await execute_source_ddl(connection, ddl, tenant_session=db, tenant_slug=tenant_id, purpose="calendar_ddl")


def _calendar_unchanged_text(prebuilt) -> str:
    """What a failed Generate left behind, by phase (Bug-13236)."""
    if prebuilt is None:
        return "no changes were made to the source or model."
    return (
        "the model was not changed. The calendar table was built and Generate "
        "reuses it when run again."
    )


def _calendar_script_runner(tenant_id):
    """Run each calendar build script in its own short tenant session (Bug-13236).

    The session only resolves the connection's endpoint; the executor ends
    its read-only transaction before the source wait to keep model edits free.
    """
    def for_build(needed):
        async def run(script: str) -> None:
            async for db in get_tenant_db(tenant_id):
                await _execute_ddl(needed.connection, script, db, plan=needed.plan, tenant_id=tenant_id)
        return run
    return for_build


@asynccontextmanager
async def _guard_calendar_build(tenant_id, needed: CalendarBuildRequired):
    async with calendar_storage_guard_db() as fence:
        await authority_fence.lock_calendar_storage(fence, tenant_id=tenant_id)
        async with _calendar_generation_session(tenant_id, None) as db:
            revision = needed.plan.carried.get("extension_revision")
            updated_tables: dict[UUID, set[str]] = {}
            published_readers: dict[UUID, set[UUID]] = {}
            if revision is not None:
                current = await db.get(CalendarTable, revision[0])
                if current is None or current.updated_at != revision[1]:
                    raise HTTPException(status_code=409, detail="The calendar changed before extension. Retry Generate.")
                source = await db.get(DataSource, current.data_source_id)
                if source is None:
                    raise HTTPException(status_code=409, detail="The calendar source was removed.")
                connection = await resolve_source_connection(
                    db, source, expected_project_id=needed.connection.project_id,
                )
                name = qualify_physical_name(current.table_name, connection, source)
                if (
                    connection.id != needed.connection.id
                    or not (connection.config or {}).get("write_access")
                    or await _require_calendar_storage_key(db, connection, name, tenant_id=tenant_id)
                    != needed.plan.carried["storage_key"]
                ):
                    raise HTTPException(status_code=409, detail="The calendar source changed before extension. Retry Generate.")
                storage = needed.plan.carried["storage_key"]
                updated_tables[connection.id] = {needed.plan.qualified_name}
                async for model_id, connection_id, relation in _published_calendar_relations(
                    db, storage=storage, tenant_id=tenant_id,
                ):
                    updated_tables.setdefault(connection_id, set()).add(relation)
                    published_readers.setdefault(connection_id, set()).add(model_id)
            else:
                await _refuse_published_calendar_rebuild(
                    db, storage=needed.plan.carried["storage_key"], qualified_name=needed.plan.qualified_name,
                    tenant_id=tenant_id,
                )
        try:
            yield
        finally:
            if updated_tables:
                # Record an update even when a source confirms only some writes.
                from shared.source_updates import record_source_update

                try:
                    for connection_id, names in sorted(updated_tables.items()):
                        async with _calendar_generation_session(tenant_id, None) as db:
                            await record_source_update(
                                db, connection_id, sorted(names),
                                published_readers=published_readers.get(connection_id, set()),
                            )
                            await db.commit()
                except Exception as exc:
                    raise HTTPException(status_code=502, detail=(
                        "The source calendar may have been extended, but affected reports "
                        "could not be scheduled for refresh. Retry the same date range."
                    )) from exc


async def _invalidate_time_grained_aggregates(
    db, *, model_id: UUID, calendar_table_id: UUID,
) -> int:
    """Withdraw aggregates whose grain depends on this calendar.

    A regenerated calendar shifts period boundaries, so every aggregate grouped
    at a calendar-derived time grain now holds stale rows, whatever its status.
    A servable ("fresh") one is first flipped to non-servable ("pending") with
    its prior status durably preserved in ``refresh_prior_status`` (the same
    contract the refresh guard uses). Every dependent then goes through the one
    withdrawal path (``withdraw_aggregates``): it is marked stale, takes its
    validity verdict, and any refresh that started before this change, even one
    already running, is refused, so it cannot restore "fresh" over rows built
    from the old calendar. Runs in the caller's transaction, under its model
    definition lock, so invalidation commits atomically with the calendar change.

    Returns the number of aggregates invalidated.
    """
    calendar_tables = select(ModelTable.id).where(
        ModelTable.model_id == model_id,
        ModelTable.calendar_table_id == calendar_table_id,
    )
    column_ids = set((await db.execute(select(ModelColumn.id).where(
        ModelColumn.model_table_id.in_(calendar_tables),
    ))).scalars().all())
    # UDA validation persists the full physical dependency closure, including
    # sibling UDA expansion. Reuse it rather than parsing expressions here.
    uda_ids = set((await db.execute(select(UserDefinedAttribute.id).where(
        UserDefinedAttribute.model_id == model_id,
        UserDefinedAttribute.table_id.in_(calendar_tables)
        | UserDefinedAttribute.id.in_(select(UserDefinedAttributeColumnRef.attribute_id).where(
            UserDefinedAttributeColumnRef.column_id.in_(column_ids),
        )),
    ))).scalars().all())
    generated = await _generated_calendar_hierarchies(
        db, model_id=model_id, calendar_table_id=calendar_table_id,
    )
    if generated:
        # Expression-backed calendar hierarchies live on the fact table. Their
        # explicit calendar marker, rather than that table, is the dependency.
        for key_id, source in (await db.execute(select(
            HierarchyLevel.key_attribute_id, HierarchyLevel.key_attribute_source,
        ).where(HierarchyLevel.hierarchy_id.in_([h.id for h in generated])))).all():
            if source == "physical_column":
                column_ids.add(key_id)
            elif source == "user_defined_attribute":
                uda_ids.add(key_id)
    if not column_ids and not uda_ids:
        return 0
    dimensions = (await db.execute(select(Dimension).where(
        Dimension.model_id == model_id,
    ))).scalars().all()
    dimensions = await load_dimensions_with_hierarchy_levels(model_id, db, dimensions)
    dependent_names = {
        dimension.name.lower() for dimension in dimensions
        if dimension.source_column_id in column_ids
        or dimension.user_defined_attribute_id in uda_ids
    }
    if not dependent_names:
        return 0

    agg_rows = await db.execute(
        select(AggregateDefinition).where(
            AggregateDefinition.model_id == model_id,
            AggregateDefinition.status != "retired",
            AggregateDefinition.retired_at.is_(None),
        )
    )
    dependents = []
    for agg in agg_rows.scalars().all():
        grain = {str(g).lower() for g in (agg.grain or [])}
        if not (grain & dependent_names):
            continue
        if agg.status == "fresh":
            # Preserve the durable prior status only if not already mid-flight.
            if getattr(agg, "refresh_prior_status", None) is None:
                agg.refresh_prior_status = agg.status
            agg.status = "pending"
        dependents.append(agg)
    await withdraw_aggregates(model_id, db, dependents)
    if dependents:
        await db.flush()
    return len(dependents)


def _calendar_period_math_changed(cal, updates: dict) -> bool:
    """F-016-03: True when an ``update_calendar`` payload changes a calendar's
    period math — its ``calendar_type``, ``fiscal_year_start_month``, or any
    period-column map — to a value different from what is stored.

    These are the changes that shift period boundaries, so time-grained
    aggregates built on the old grain must be invalidated. Editing an unrelated
    field (e.g. a label) or re-sending the same value returns False, so an
    aggregate is not needlessly flipped to pending.
    """
    for field in ("calendar_type", "fiscal_year_start_month", *_CALENDAR_COLUMN_FIELDS):
        if field in updates and updates[field] != getattr(cal, field, None):
            return True
    return False


async def _verify_table_exists(
    qualified_name: str,
    connection: ProjectConnection,
    *,
    model_id: UUID,
    source_id: UUID,
    bearer: str,
) -> None:
    """Raise 404 only for a confirmed missing table, otherwise 503."""
    try:
        await verify_source_table_exists(
            qualified_name,
            connection,
            model_id=model_id,
            source_id=source_id,
            bearer=bearer,
        )
    except SourceTableNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=str(exc),
        ) from exc
    except SourceProbeUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail=(
                "source_table_probe_unavailable: the source table could not be "
                f"verified; retry shortly ({exc})."
            ),
        ) from exc


async def _verify_calendar_columns(
    qualified_name: str,
    connection: ProjectConnection,
    *,
    model_id: UUID,
    source_id: UUID,
    bearer: str,
    column_mappings: dict[str, str | None],
) -> dict[str, dict]:
    """Resolve physical types through the existing router discovery owner."""
    metadata = await _discover_calendar_columns(qualified_name, connection, bearer)
    _validate_period_source_types(column_mappings, metadata, connection.connection_type)
    return metadata


async def _discover_calendar_columns(qualified_name: str, connection: ProjectConnection, bearer: str) -> dict:
    from src.api.connections import _connection_introspect_via_router

    schema, _, table = qualified_name.rpartition(".")
    discovered = await _connection_introspect_via_router(
        "discover-columns", {
            "connection_id": str(connection.id), "project_id": str(connection.project_id),
            "schema": schema, "table": table,
        }, bearer,
    )
    return {row["column_name"]: row for row in discovered}


def _validate_period_source_types(mappings: dict, metadata: dict, connection_type: str) -> None:
    for slot, name in mappings.items():
        if not name:
            continue
        kind = metadata.get(name, {}).get("data_type")
        valid = bool(kind)
        if slot in {"date_column", "day_column"}:
            date_key = valid and is_date_anchor_type(resolve_source_scalar_type(kind, connection_type))
        if slot == "date_column":
            valid = date_key
        elif slot != "year_caption_column":
            valid = is_integer_type(kind) or (slot == "day_column" and date_key)
            if not valid and kind:
                shape = numeric_column_shape(kind, connection_type)
                valid = shape is not None and shape.kind == "exact" and shape.scale == 0
        if not valid:
            raise HTTPException(status_code=400, detail=(
                f"Calendar mapping {slot} -> '{name}' has incompatible or unknown "
                f"source type {kind!r}. Period keys require integer columns (Day may be a date) and "
                "the date key requires a date or timestamp column."
            ))


async def _calendar_column_metadata(db, *, model_table_id, column_name, source_metadata=None):
    """Resolve type/nullability from the source and visibility from its canonical row."""
    table = await db.get(ModelTable, model_table_id)
    # Only the registration owns source columns. A semantic companion
    # has its own hierarchy, but inherits columns from the same spine as a
    # join-only alias. Reconcile the spine first, including newly mapped roles.
    canonical = None
    companion = table.table_type == "dim_detail" and table.calendar_table_id is not None
    try:
        if table.alias_of_table_id:
            _, canonical = await canonical_alias_column(db, table, column_name)
        elif companion or table.table_type == "calendar":
            parent = await calendar_companion_spine(db, table, require_link=False) if companion else table
            if parent is not None:
                canonical = (await db.execute(select(ModelColumn).where(
                    ModelColumn.model_table_id == parent.id, ModelColumn.column_name == column_name,
                ))).scalar_one_or_none()
    except ModelTableAliasError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if (table.alias_of_table_id or companion) and canonical is None:
        raise HTTPException(status_code=409, detail=(
            f"Calendar column '{column_name}' needs one original column. Rebind the calendar."
        ))
    physical = (source_metadata or {}).get(column_name)
    if physical is None and canonical is None:
        raise HTTPException(status_code=400, detail=(
            f"Source metadata for calendar column '{column_name}' is unavailable. "
            "Discover the source columns and bind the calendar again."
        ))
    return {
        **({"alias_of_column_id": canonical.id} if canonical and canonical.model_table_id != table.id else {}),
        "data_type": physical["data_type"] if physical else canonical.data_type,
        "is_nullable": physical.get("is_nullable", True) if physical else canonical.is_nullable,
        "is_hidden": canonical.is_hidden if canonical else False,
        "hidden_reason": canonical.hidden_reason if canonical else None,
    }


def _validate_calendar_type(calendar_type: str | None) -> str | None:
    """Normalise and validate a calendar_type against the canonical 6-type set.

    F-016-11: ``bind`` / ``update`` previously persisted any string (e.g.
    ``"banana"``), which downstream ``CALENDAR_COLUMN_SETS.get(...)`` /
    expression-capability checks then silently coerced toward standard-ish
    behaviour. Returns the normalised type; raises 400 on an unknown value.

    Bug-5920: a canonical type whose runtime dependency is not installed in
    this deployment (currently ``hijri``) is rejected here with a clear,
    user-facing "not available in this deployment" message instead of
    being accepted and failing later inside the DDL emitter with a
    developer-oriented "pip install ..." error.
    """
    normalized = normalize_calendar_type(calendar_type)
    if normalized is None:
        return normalized
    if normalized not in CALENDAR_TYPES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"calendar_type {calendar_type!r} is invalid. "
                f"Must be one of {sorted(CALENDAR_TYPES)}."
            ),
        )
    if reason := calendar_type_unavailability(normalized):
        raise HTTPException(status_code=400, detail=reason)
    return normalized


def _validate_alias(alias: str) -> None:
    if not _ALIAS_RE.match(alias):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Alias {alias!r} is invalid. Must start with a lowercase "
                "letter and contain only lowercase letters, digits, and "
                "underscores."
            ),
        )


def _calendar_name_variants(table_name: str, connection, source) -> set[str]:
    """Stored names resolving to this physical table in this source's context.

    Classification historically stored short names. A short or dataset-qualified
    name is equivalent only when the existing qualification owner resolves it
    to this exact schema/project, never merely because the last segment matches.
    """
    qualified = qualify_physical_name(table_name, connection, source)
    parts = qualified.split(".")
    candidates = {".".join(parts[index:]) for index in range(len(parts))}
    return {
        candidate for candidate in candidates
        if qualify_physical_name(candidate, connection, source) == qualified
    }


async def _effective_year_label_format(db) -> str:
    """Resolve and validate the tenant caption token for a calendar rebuild."""
    value = await get_setting(FISCAL_YEAR_LABEL_SETTING, tenant_session=db)
    try:
        return extract_fiscal_year_label_format(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc


async def _ensure_calendar_year_label_column(
    db,
    *,
    model_table_id: UUID,
    include: bool,
    column_name: str = _CALENDAR_YEAR_LABEL_COLUMN,
    source_metadata: dict | None = None,
    history_capture: dict | None = None,
) -> ModelColumn | None:
    """Advertise the calendar's year caption column on one calendar alias.

    ``column_name`` is the generated ``year_label`` for a calendar Tessallite
    built, or the column the modeller chose at bind (Bug-10629). The lookup is
    by physical column name inside this one calendar table.
    """
    if not include or not column_name:
        return None
    existing = (
        await db.execute(
            select(ModelColumn).where(
                ModelColumn.model_table_id == model_table_id,
                ModelColumn.column_name == column_name,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        metadata = await _calendar_column_metadata(
            db, model_table_id=model_table_id, column_name=column_name,
            source_metadata=source_metadata,
        )
        if existing.is_hidden:
            metadata["is_hidden"] = True
            metadata["hidden_reason"] = existing.hidden_reason
        if history_capture is not None and any(
            getattr(existing, key) != value for key, value in metadata.items()
        ):
            history_capture.setdefault("calendar_alias_columns", []).append({
                "id": str(existing.id),
                "model_table_id": str(existing.model_table_id),
                "column_name": existing.column_name,
                "display_name": existing.display_name,
                "description": existing.description,
                "is_hidden": existing.is_hidden,
                "hidden_reason": existing.hidden_reason,
                "is_primary_key": existing.is_primary_key,
                "data_type": existing.data_type,
                "is_nullable": existing.is_nullable,
                "alias_of_column_id": str(existing.alias_of_column_id) if existing.alias_of_column_id else None,
                "created": False,
                "after": {key: str(value) if isinstance(value, UUID) else value for key, value in metadata.items()},
            })
        for key, value in metadata.items():
            setattr(existing, key, value)
        return existing
    column = ModelColumn(
        model_table_id=model_table_id,
        column_name=column_name,
        display_name="Year Label",
        **(await _calendar_column_metadata(
            db, model_table_id=model_table_id, column_name=column_name,
            source_metadata=source_metadata,
        )),
    )
    db.add(column)
    await db.flush()
    if history_capture is not None:
        history_capture.setdefault("calendar_alias_columns", []).append({
            "id": str(column.id),
            "model_table_id": str(column.model_table_id),
            "column_name": column.column_name,
            "display_name": column.display_name,
            "description": column.description,
            "is_hidden": column.is_hidden,
            "hidden_reason": column.hidden_reason,
            "is_primary_key": column.is_primary_key,
            "data_type": column.data_type,
            "is_nullable": column.is_nullable,
            "created": True,
            "after": row_to_snapshot_dict(column),
        })
    return column


async def _ensure_calendar_alias_year_labels(
    db,
    *,
    model_id: UUID,
    calendar_id: UUID,
    calendar_type: str,
    include_year_label: bool | None = None,
    caption_column: str = _CALENDAR_YEAR_LABEL_COLUMN,
    history_capture: dict | None = None,
) -> None:
    """Reconcile every existing calendar alias after a normal rebuild."""
    include = (
        calendar_type in _CALENDAR_YEAR_LABEL_TYPES
        if include_year_label is None else include_year_label
    )
    aliases = (
        await db.execute(
            select(ModelTable).where(
                ModelTable.model_id == model_id,
                ModelTable.calendar_table_id == calendar_id,
            ).order_by(
                (ModelTable.table_type == "calendar").desc(),
                ModelTable.alias_of_table_id.asc().nulls_first(), ModelTable.id,
            )
        )
    ).scalars().all()
    calendar = await db.get(CalendarTable, calendar_id)
    for alias in aliases:
        await _ensure_calendar_year_label_column(
            db, model_table_id=alias.id, include=include,
            column_name=caption_column, source_metadata=getattr(calendar, "_source_column_metadata", None),
            history_capture=history_capture,
        )


async def _ensure_calendar_period_columns(
    db, *, model_table_id: UUID, calendar, history_capture: dict | None = None,
) -> None:
    """Advertise the calendar's period columns on one calendar alias.

    Bug-11597: lookup is by physical column name inside this one calendar
    table; existing identities and references survive metadata reconciliation.
    """
    present = {
        column.column_name: column for column in (await db.execute(
            select(ModelColumn).where(ModelColumn.model_table_id == model_table_id)
        )).scalars().all()
    }
    source_metadata = getattr(calendar, "_source_column_metadata", None)
    column_names = [getattr(calendar, slot, None) for slot in _CALENDAR_COLUMN_TYPES]
    # A previously adopted occurrence may also contain discovered columns
    # outside the current mappings. Repair those links in the same history
    # transaction so a remap never leaves a partially linked companion.
    table = await db.get(ModelTable, model_table_id)
    if table.table_type == "dim_detail" and table.calendar_table_id == calendar.id:
        column_names.extend(
            name for name, column in present.items() if column.alias_of_column_id is None
        )
    gregorian_month = STANDARD_COLUMNS["month_column"]
    if (
        getattr(calendar, "autocreated", False)
        and getattr(calendar, "calendar_type", None) == "fiscal"
        and gregorian_month in (source_metadata or {})
    ):
        # Generated fiscal tables expose the Gregorian month as a separate field.
        column_names.append(gregorian_month)
    if getattr(calendar, "autocreated", False) and "iso_year" in (source_metadata or {}):
        column_names.append("iso_year")

    for column_name in dict.fromkeys(column_names):
        if not column_name:
            continue
        metadata = await _calendar_column_metadata(
            db, model_table_id=model_table_id, column_name=column_name,
            source_metadata=source_metadata,
        )
        existing = present.get(column_name)
        if existing is not None:
            # An occurrence may be more restrictive, never less restrictive
            # than its canonical field. Keep its identity and all references.
            if existing.is_hidden:
                metadata["is_hidden"] = True
                metadata["hidden_reason"] = existing.hidden_reason
            if any(getattr(existing, key) != value for key, value in metadata.items()):
                if history_capture is not None:
                    history_capture.setdefault("calendar_alias_columns", []).append({
                        "id": str(existing.id), "model_table_id": str(existing.model_table_id),
                        **{key: getattr(existing, key) for key in (
                            "column_name", "display_name", "description", "is_hidden", "hidden_reason",
                            "is_primary_key", "data_type", "is_nullable",
                        )},
                        "alias_of_column_id": str(existing.alias_of_column_id) if existing.alias_of_column_id else None,
                        "created": False,
                        "after": {key: str(value) if isinstance(value, UUID) else value for key, value in metadata.items()},
                    })
                for key, value in metadata.items():
                    setattr(existing, key, value)
            continue
        column = ModelColumn(
            model_table_id=model_table_id, column_name=column_name,
            display_name=column_name.replace("_", " ").title(), **metadata,
        )
        db.add(column)
        await db.flush()
        present[column_name] = column
        if history_capture is not None:
            history_capture.setdefault("calendar_alias_columns", []).append({
                "id": str(column.id),
                "model_table_id": str(column.model_table_id),
                "column_name": column.column_name,
                "display_name": column.display_name,
                "description": column.description,
                "is_hidden": column.is_hidden,
                "hidden_reason": column.hidden_reason,
                "is_primary_key": column.is_primary_key,
                "data_type": column.data_type,
                "is_nullable": column.is_nullable,
                "created": True,
                "after": row_to_snapshot_dict(column),
            })


async def _ensure_calendar_aliases_period_columns(
    db, *, model_id: UUID, calendar, history_capture: dict | None = None,
) -> None:
    """Reconcile every existing alias of ``calendar`` after a remap (Bug-11597)."""
    for alias_id in (await db.execute(
        select(ModelTable.id).where(
            ModelTable.model_id == model_id,
            ModelTable.calendar_table_id == calendar.id,
        ).order_by(
            (ModelTable.table_type == "calendar").desc(),
            ModelTable.alias_of_table_id.asc().nulls_first(), ModelTable.id,
        )
    )).scalars().all():
        await _ensure_calendar_period_columns(
            db, model_table_id=alias_id, calendar=calendar, history_capture=history_capture,
        )
    await db.flush()


async def _reconcile_calendar_remap(
    db, *, project_id: UUID, model_id: UUID, calendar, old_mappings: dict, old_caption: str | None,
    history_capture: dict | None = None,
    rebuilding: bool = False,
) -> None:
    """Bring aliases and generated hierarchies onto a calendar's new mapping.

    Shared by Update, Bind existing and Generate over a registration: aliases
    advertise every mapped column (Bug-11597), generated hierarchies are re-keyed
    and take the fiscal start (Bug-11688 / Bug-11690), and generated year
    captions follow the declared caption (Bug-11594).
    """
    await _ensure_calendar_aliases_period_columns(
        db, model_id=model_id, calendar=calendar, history_capture=history_capture,
    )
    await retarget_calendar_period_columns(
        db, project_id=project_id, model_id=model_id, calendar_table_id=calendar.id,
        old_mappings=old_mappings,
        new_mappings={field: getattr(calendar, field) for field in _CALENDAR_COLUMN_FIELDS},
        fiscal_year_start_month=calendar.fiscal_year_start_month,
        history_capture=history_capture,
        rebuilding=rebuilding,
    )
    await retarget_calendar_year_captions(
        db, model_id=model_id, calendar_table_id=calendar.id,
        old_caption_column=old_caption,
        new_caption_column=_declared_year_caption(calendar),
        history_capture=history_capture,
    )


async def _verify_fiscal_calendar_remap(
    db, *, model_id: UUID, calendar: CalendarTable, source: DataSource, connection: ProjectConnection,
    calendar_type: str, fiscal_start: int, mappings: dict[str, str | None], source_metadata: dict, bearer: str,
) -> None:
    """Validate replacement keys before a metadata-only remap can retarget them."""
    if calendar_type != "fiscal" or not any(
        mappings[field] and mappings[field] != getattr(calendar, field)
        for field in _CALENDAR_COLUMN_FIELDS if field != "week_column"
    ):
        return
    hierarchies = await _generated_calendar_hierarchies(db, model_id=model_id, calendar_table_id=calendar.id)
    if any(hierarchy.calendar_type == "fiscal" for hierarchy in hierarchies):
        await verify_fiscal_calendar_mappings(
            model_id=model_id, source_id=source.id,
            table_name=qualify_physical_name(calendar.table_name, connection, source),
            connection_type=connection.connection_type, date_column=mappings["date_column"],
            mappings=mappings, day_column_type=source_metadata.get(mappings["day_column"], {}).get("data_type"),
            fiscal_start=fiscal_start, bearer=bearer,
        )


def _generated_calendar_metadata(calendar_type: str) -> dict:
    """The columns Generate writes, in general types.

    The check pass uses these before the table exists. The attach pass records
    the types the source reports (``_built_calendar_metadata``).
    """
    metadata = {
        name: {"data_type": _CALENDAR_COLUMN_TYPES[slot], "is_nullable": False}
        for slot, name in CALENDAR_COLUMN_SETS.get(calendar_type, STANDARD_COLUMNS).items()
        if name
    } | ({_CALENDAR_YEAR_LABEL_COLUMN: {"data_type": "text", "is_nullable": False}}
         if calendar_type in _CALENDAR_YEAR_LABEL_TYPES else {})
    if calendar_type in {"standard", "fiscal", "thai_buddhist"}:
        metadata["iso_year"] = {"data_type": "integer", "is_nullable": False}
    if calendar_type == "fiscal":
        metadata[STANDARD_COLUMNS["month_column"]] = {"data_type": "integer", "is_nullable": False}
    return metadata


def _generated_calendar_column_names(calendar_type: str) -> set[str]:
    """Physical output of the existing calendar emitter, including its optional caption."""
    return set(_generated_calendar_metadata(calendar_type))


async def _built_calendar_metadata(
    plan: CalendarPlan, *, calendar_type: str, connection: ProjectConnection, bearer: str,
) -> dict:
    """The built table's columns as its source spells them.

    Schema drift compares the recorded type with the discovered one, so a type
    assumed here would be reported as changed at the next check.
    """
    names = _generated_calendar_column_names(calendar_type)
    # A Snowflake account can store quoted names in capitals.
    discovered = {
        name.lower(): row for name, row in
        (await _discover_calendar_columns(plan.qualified_name, connection, bearer)).items()
    }
    if names - discovered.keys():
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=(
            "The calendar table was built, but the source did not report all of its "
            "columns. The model was not changed. Generate the calendar again."
        ))
    return {
        name: {key: discovered[name][key] for key in ("data_type", "is_nullable")} for name in names
    }


async def _refuse_dropped_column_references(
    db, *, project_id: UUID, model_id: UUID, calendar,
) -> list[ModelColumn]:
    """Refuse a Generate that would drop a column a modeller still uses.

    Bug-11698: Generate rebuilds the physical table with the selected type's
    real output columns. Run after generated hierarchies have moved onto the new
    columns, so any remaining reference to another column of the calendar's
    model tables is hand-built and would break when the table is rebuilt.
    """
    kept = _generated_calendar_column_names(calendar.calendar_type or "standard")
    dropped = list((await db.execute(
        select(ModelColumn)
        .join(ModelTable, ModelTable.id == ModelColumn.model_table_id)
        .where(
            ModelTable.model_id == model_id,
            ModelTable.calendar_table_id == calendar.id,
            ModelColumn.column_name.not_in(kept),
        )
    )).scalars().all())
    if not dropped:
        return []
    # Older direct aliases have no calendar marker. Migration 0267 links
    # their columns to canonical columns with ON DELETE CASCADE, so their
    # consumers must participate in this same dependency check.
    calendar_tables = select(ModelTable.id).where(
        ModelTable.model_id == model_id,
        ModelTable.calendar_table_id == calendar.id,
    ).cte("calendar_alias_descendants", recursive=True)
    calendar_tables = calendar_tables.union(select(ModelTable.id).join(
        calendar_tables, ModelTable.alias_of_table_id == calendar_tables.c.id,
    ).where(ModelTable.model_id == model_id))
    dropped_ids = {str(column_id) for column_id in (await db.execute(
        select(ModelColumn.id).where(
            ModelColumn.model_table_id.in_(select(calendar_tables.c.id)),
            ModelColumn.column_name.not_in(kept),
        )
    )).scalars().all()}
    # The existing dependency owner resolves all persisted column consumers,
    # including measures and declared expressions. Do not maintain a second
    # calendar-specific list of references that can silently omit a family.
    snapshot = await ModelDependencyLoader(db).load(project_id, model_id)
    graph = build_graph(snapshot)
    hierarchy_names = {hierarchy.id: hierarchy.name for hierarchy in snapshot.hierarchies}
    users: set[str] = set()
    for key in graph.nodes:
        if key.object_type != ObjectType.COLUMN or key.object_id not in dropped_ids:
            continue
        for edge in graph.dependents_of(key):
            node = graph.node(edge.dependent)
            name = node.name
            if edge.dependent.object_type == ObjectType.HIERARCHY_LEVEL:
                name = f"{hierarchy_names[node.container_ids['hierarchy_id']]}.{name}"
            elif edge.dependent.object_type == ObjectType.RELATIONSHIP:
                name = f"Join {edge.dependent.object_id}"
            users.add(name)
    if users:
        raise HTTPException(status_code=409, detail=(
            "Generate rebuilds this calendar table with Tessallite's own columns, "
            "and these fields use a column that the rebuilt table will not have: "
            f"{', '.join(sorted(users))}. Change or remove them first, or keep "
            "using Bind existing for this table."
        ))
    return dropped


_INCOMPATIBLE_UNTIL_REMAPPED = (
    "Data mapped to this calendar is incompatible with the change until the "
    "mapping is redone: check the hierarchies, dimensions and attributes built "
    "on this calendar."
)


def _period_math_change_text(old_type, new_type, old_month, new_month) -> str:
    """Describe a calendar type and fiscal start change; empty when neither changed."""
    changed = " ".join(
        part for part in (
            f"The calendar type changed from '{old_type}' to '{new_type}'."
            if (old_type or "standard") != (new_type or "standard") else "",
            f"The fiscal year start month changed from {old_month} to {new_month}."
            if new_month != old_month else "",
        ) if part
    )
    if not changed:
        return ""
    return (
        f"{changed} Regenerating this calendar table in place can affect live reports "
        "on the deployed model straight away. Keeping deployed reports consistent "
        "is the modeller's and operations' responsibility."
    )


def _require_bound_calendar_rebuild_confirmation(calendar, *, confirmed: bool, table_name: str | None = None) -> None:
    """All destructive Generate paths share the bound-table consent rule."""
    if confirmed or (calendar is not None and calendar.autocreated):
        return
    table_name = calendar.table_name if calendar is not None else table_name
    if table_name is None:
        return
    raise HTTPException(status_code=409, detail={
        "code": "CALENDAR_REBUILD_CONFIRMATION_REQUIRED",
        "table_name": table_name,
        "message": (
            f"Generate will drop and rebuild the modeller-supplied table '{table_name}' "
            "in place using Tessallite's calendar columns and date range. Extra columns, "
            "rows, constraints and indexes will be lost, and other users of the table "
            "may be affected. Explicitly confirm this rebuild to continue."
        ),
    })


async def _follow_period_math_change(
    db, *, project_id: UUID, model_id: UUID, source, calendar, connection,
    old_type: str | None, old_month: int, bearer: str, current_user,
    confirm_rebuild: bool = False, prebuilt: CalendarPlan | None = None,
) -> list[str]:
    """Rebuild for new period semantics before they commit.

    Bug-13236: the rebuild itself runs between two passes of the caller
    (``run_with_calendar_build``); this pass attaches it under the model lock.
    """
    changed = _period_math_change_text(
        old_type, calendar.calendar_type, old_month, calendar.fiscal_year_start_month,
    )
    if not changed:
        return []
    warnings = await _regenerate_calendar(
        db=db,
        project_id=project_id, model_id=model_id, source_id=source.id,
        table_name=qualify_physical_name(calendar.table_name, connection, source),
        calendar=calendar, connection=connection, changed=changed,
        bearer=bearer, current_user=current_user,
        confirm_rebuild=confirm_rebuild,
        expected_revision=(calendar.id, calendar.updated_at),
        prebuilt=prebuilt, physical_calendar_type=old_type,
    )
    if (old_type or "standard") != (calendar.calendar_type or "standard"):
        warnings.extend(await _old_type_hierarchy_warnings(
            db, model_id=model_id, calendar=calendar, old_type=old_type,
        ))
    return warnings


async def _old_type_hierarchy_warnings(db, *, model_id: UUID, calendar, old_type) -> list[str]:
    """Bug-11689: name hierarchies still built for another calendar type.

    They are not converted. Hierarchy Health reports each one as a calendar
    type mismatch until the modeller creates it again for the new type.
    """
    names = await calendar_dependent_hierarchy_names(
        db, model_id=model_id, calendar_table_id=calendar.id,
        other_than_type=calendar.calendar_type,
    )
    if not names:
        return []
    return [
        f"These hierarchies are built for the calendar type '{old_type}', and their "
        f"data is incompatible with the change until they are created again for "
        f"'{calendar.calendar_type}': {', '.join(names)}."
    ]


async def _regenerate_calendar(
    *, db, project_id: UUID, model_id: UUID, source_id: UUID, table_name: str, calendar, connection,
    changed: str, bearer: str, current_user, confirm_rebuild: bool = False,
    expected_revision: tuple[UUID, datetime],
    prebuilt: CalendarPlan | None = None, physical_calendar_type: str | None = None,
) -> list[str]:
    try:
        if not calendar.date_column:
            raise HTTPException(status_code=409, detail="the calendar has no date column")
        if prebuilt is not None:
            # The rebuilt table covers the range read in the first pass.
            start_date, end_date = prebuilt.start_date, prebuilt.end_date
        else:
            connector = normalize_connection_type((connection.connection_type or "").lower())
            results = await _introspect_batch_via_router(str(model_id), [(
                "cal", _build_minmax_sql(
                    connector, table_name=table_name, date_col=calendar.date_column,
                ),
            )], bearer, source_id=str(source_id))
            try:
                lo, hi = _coverage_range(results, "cal")
            except ValueError as exc:
                raise HTTPException(
                    status_code=502, detail=f"its date range could not be read: {exc}",
                ) from exc
            if lo is None or hi is None:
                raise HTTPException(status_code=502, detail="its date range could not be read: no dates")
            start_date = date.fromisoformat(str(lo)[:10])
            end_date = date.fromisoformat(str(hi)[:10])
        try:
            body = CalendarAutoCreateRequest(
                table_name=table_name,
                start_date=start_date,
                end_date=end_date,
                calendar_type=calendar.calendar_type,
                retail_week_pattern=getattr(calendar, "retail_week_pattern", None) if calendar.calendar_type == "retail_445" else None,
                fiscal_year_start_month=calendar.fiscal_year_start_month,
                confirm_rebuild=confirm_rebuild,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        generated = await _generate_calendar(
            db_session=db, commit=False, project_id=project_id, model_id=model_id, source_id=source_id,
            body=body, current_user=current_user,
            expected_revision=expected_revision,
            prebuilt=prebuilt, physical_calendar_type=physical_calendar_type,
        )
    except Exception:
        await db.rollback()
        raise
    return [
        f"{changed} Generate rebuilt this calendar table for the change and mapped "
        f"its period columns again. {_INCOMPATIBLE_UNTIL_REMAPPED} Aggregates over "
        "the calendar are served again after their next refresh.",
        *(generated.warnings or []),
    ]


async def _next_alias(db, model_id: UUID, base: str) -> str:
    """Return ``base`` if no ModelTable in the model already uses it,
    otherwise ``base_2``, ``base_3``, ... — same scheme as tables.py.

    The read-then-insert has a check-then-act race window; Bug-5246
    adds an IntegrityError retry in ``_create_calendar_alias`` so a
    concurrent duplicate alias triggers a re-pick rather than a
    silent duplication or crash.
    """
    existing = (
        await db.execute(
            select(ModelTable.alias).where(ModelTable.model_id == model_id)
        )
    ).scalars().all()
    used = set(existing)
    if base not in used:
        return base
    n = 2
    while f"{base}_{n}" in used:
        n += 1
    return f"{base}_{n}"


async def _create_calendar_alias(
    db,
    *,
    model_id: UUID,
    source_id: UUID,
    calendar: CalendarTable,
    physical_names: set[str],
    alias: Optional[str],
    display_name: Optional[str],
    include_year_label: bool = False,
    caption_column: str = _CALENDAR_YEAR_LABEL_COLUMN,
    history_capture: dict | None = None,
) -> ModelTable:
    """Create a ModelTable alias for ``calendar`` and pre-populate one
    ModelColumn per non-NULL standard column on the calendar.

    Returns the newly created ModelTable (already flushed)."""
    # If a ModelTable with the same physical table already exists in this model
    # (e.g. the user added it via Discover Tables before registering the calendar),
    # reuse that row instead of creating a duplicate. BQ names can be 3-part
    # (project.dataset.table) while Discover Tables produces 2-part (dataset.table),
    # so check both forms.
    existing_mt = (
        await db.execute(
            select(ModelTable)
            .where(
                ModelTable.model_id == model_id,
                ModelTable.source_id == source_id,
                ModelTable.alias_of_table_id.is_(None),
                # Dedicated hierarchy companions are uses of the calendar,
                # not the named canonical registration being configured.
                ((ModelTable.table_type == "calendar") | ModelTable.calendar_table_id.is_(None)),
                ModelTable.physical_name.in_(physical_names),
            )
            .order_by((ModelTable.table_type == "calendar").desc(), ModelTable.id)
            .limit(1)
        )
    ).scalar_one_or_none()

    if alias:
        _validate_alias(alias)
        criteria = [ModelTable.model_id == model_id, ModelTable.alias == alias]
        if existing_mt is not None:
            criteria.append(ModelTable.id != existing_mt.id)
        if (await db.execute(select(func.count()).where(*criteria))).scalar():
            raise HTTPException(status_code=409, detail=f"Alias {alias!r} is already in use within this model.")

    if existing_mt is not None:
        if existing_mt.table_type != "calendar":
            await _assert_no_alias_dependents(db, existing_mt)
        if history_capture is not None and not any(
            row.get("id") == str(existing_mt.id)
            for row in history_capture.setdefault("reused_model_tables", [])
        ):
            history_capture["reused_model_tables"].append({
                "id": str(existing_mt.id),
                "calendar_table_id": (
                    str(existing_mt.calendar_table_id)
                    if existing_mt.calendar_table_id is not None else None
                ),
                "table_type": existing_mt.table_type,
                "alias": existing_mt.alias,
                "display_name": existing_mt.display_name,
            })
        if alias:
            existing_mt.alias = alias
        if display_name:
            existing_mt.display_name = display_name
        existing_mt.calendar_table_id = calendar.id
        existing_mt.table_type = "calendar"
        # Bug-11690: a reused table advertises every mapped column too.
        await _ensure_calendar_period_columns(
            db, model_table_id=existing_mt.id, calendar=calendar, history_capture=history_capture,
        )
        await _ensure_calendar_year_label_column(
            db, model_table_id=existing_mt.id, include=include_year_label,
            column_name=caption_column, source_metadata=getattr(calendar, "_source_column_metadata", None), history_capture=history_capture,
        )
        await db.flush()
        return existing_mt

    try:
        check_registrable_name(calendar.table_name)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    chosen_alias = alias or await _next_alias(db, model_id, _DEFAULT_ALIAS_BASE)

    # Bug-5246: wrap alias allocation + flush in a SAVEPOINT-protected
    # retry loop so a concurrent duplicate alias triggers a re-pick
    # rather than a crash or silent duplication.  Using begin_nested()
    # ensures only the failed alias INSERT is rolled back; the parent
    # transaction's prior work (e.g. a CalendarTable flush in
    # auto_create_calendar or bind_calendar) survives intact.
    _MAX_ALIAS_RETRIES = 3
    for _attempt in range(_MAX_ALIAS_RETRIES):
        table = ModelTable(
            model_id=model_id,
            source_id=source_id,
            table_type="calendar",
            physical_name=calendar.table_name,
            alias=chosen_alias,
            display_name=display_name or chosen_alias.replace("_", " ").title(),
            calendar_table_id=calendar.id,
        )
        try:
            async with db.begin_nested():
                db.add(table)
                await db.flush()
            break
        except IntegrityError:
            if alias:
                # User-supplied alias collision — do not retry with a
                # different one; report the conflict.
                raise HTTPException(
                    status_code=409,
                    detail=f"Alias {alias!r} is already in use within this model.",
                )
            chosen_alias = await _next_alias(db, model_id, _DEFAULT_ALIAS_BASE)
    else:
        raise HTTPException(
            status_code=409,
            detail="Could not allocate a unique calendar alias after retries.",
        )

    await _ensure_calendar_period_columns(
        db, model_table_id=table.id, calendar=calendar, history_capture=history_capture,
    )
    await _ensure_calendar_year_label_column(
        db, model_table_id=table.id, include=include_year_label,
        column_name=caption_column, source_metadata=getattr(calendar, "_source_column_metadata", None), history_capture=history_capture,
    )
    await db.flush()
    if history_capture is not None:
        history_capture.setdefault("generated_model_table_ids", []).append(table.id)
    return table


# ---------------------------------------------------------------------------
# GET /types — which calendar types are usable in this deployment
# ---------------------------------------------------------------------------


class CalendarTypeAvailability(BaseModel):
    calendar_type: str
    available: bool
    unavailable_reason: str | None
    supports_expressions: bool
    columns: dict[str, str]
    default_start_date: date
    default_end_date: date
    retail_week_patterns: list[str] | None = None


@router.get(
    "/types",
    response_model=list[CalendarTypeAvailability],
    dependencies=[require_role("modeler")],
)
async def list_calendar_types(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[CalendarTypeAvailability]:
    """Return the calendar options and defaults for this model source."""
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        _, connection = await _load_source_with_connection(db, source_id, model_id, project_id=project_id)
        dialect_reason = None
        try:
            _normalise_dialect(connection.connection_type)
        except HTTPException as exc:
            dialect_reason = exc.detail

        defaults = CalendarAutoCreateRequest(table_name="calendar")
        options = []
        for calendar_type in sorted(CALENDAR_TYPES, key=lambda value: (value != defaults.calendar_type, value)):
            reason = dialect_reason or calendar_type_unavailability(calendar_type)
            columns = dict(CALENDAR_COLUMN_SETS[calendar_type])
            if calendar_type in _CALENDAR_CAPTION_TYPES:
                columns["year_caption_column"] = _CALENDAR_YEAR_LABEL_COLUMN
            options.append(CalendarTypeAvailability(
                calendar_type=calendar_type,
                available=reason is None,
                unavailable_reason=reason,
                supports_expressions=calendar_type in EXPRESSION_CAPABLE_CALENDAR_TYPES,
                columns=columns,
                default_start_date=defaults.start_date,
                default_end_date=defaults.end_date,
                retail_week_patterns=(
                    list(RETAIL_WEEK_PATTERNS) if calendar_type == "retail_445" else None
                ),
            ))
        return options
    return []


# ---------------------------------------------------------------------------
# GET — list calendars on this source
# ---------------------------------------------------------------------------


@router.get("", response_model=list[CalendarTableResponse], dependencies=[require_role("modeler")])
async def list_calendars(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[CalendarTableResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        source = await load_scoped_record(db, DataSource, source_id, model_id=model_id)
        if source is None:
            raise HTTPException(status_code=404, detail="DataSource not found")
        # Bug-5244: include auto-created calendars in the list response
        # so the UI can display them. The `autocreated` flag is preserved
        # on each row so callers can still distinguish if needed.
        rows = (
            await db.execute(
                select(CalendarTable)
                .where(CalendarTable.data_source_id == source_id)
                .order_by(CalendarTable.created_at)
            )
        ).scalars().all()
        return [CalendarTableResponse.model_validate(c) for c in rows]


@router.post("/{calendar_id}/associate", dependencies=[require_role("modeler")])
async def associate_calendar(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    calendar_id: UUID,
    body: CalendarAssociationRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> CalendarAssociationChanges:
    """Join a physical date column to the calendar's declared date key."""
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        proofs = await _discover_calendar_association_proofs(
            db, project_id=project_id, model_id=model_id, source_id=source_id,
            calendar_id=calendar_id, body=body, bearer=forward_user_token(current_user),
        )
        db.expire_all()
        await acquire_model_definition_lock(db, model_id)
        await lock_discovery_connections(
            db, project_id=project_id, revisions=(proof.connection_revision for proof in proofs),
        )
        changes = await _associate_calendar_in_session(
            db, project_id, model_id, source_id, calendar_id, body, proofs=proofs, bearer=forward_user_token(current_user),
        )
        await db.commit()
        return changes


async def _resolve_calendar_association_targets(db, project_id, model_id, source_id, calendar_id, body):
    calendar = await ensure_calendar_table_in_model(
        db, calendar_table_id=calendar_id, model_id=model_id, project_id=project_id, required=True,
    )
    if calendar.data_source_id != source_id:
        raise HTTPException(status_code=422, detail="The calendar must belong to this source.")
    column = await ensure_ref_in_model(
        db, ModelColumn, ref_id=body.source_column_id, model_id=model_id, project_id=project_id,
        field_name="source_column_id", required=True, noun="a column in this model",
    )
    date_table = await db.scalar(scoped_select(ModelTable, model_id=model_id, project_id=project_id).where(
        ModelTable.id == column.model_table_id, ModelTable.source_id == source_id,
    ))
    source, connection = await _load_source_with_connection(db, source_id, model_id, project_id=project_id)
    effective = resolve_source_scalar_type(column.data_type, connection.connection_type)
    if (date_table is None or date_table.table_type == "calendar"
            or column.drift_removed or not is_date_anchor_type(effective)):
        raise HTTPException(status_code=422, detail="Select a source date or timestamp column to join to the calendar.")

    physical_names = _calendar_name_variants(calendar.table_name, connection, source)
    occurrences = (
        ModelTable.model_id == model_id, ModelTable.source_id == source_id,
        ModelTable.calendar_table_id == calendar.id, ModelTable.physical_name.in_(physical_names),
    )
    canonical = await db.scalar(select(ModelTable).where(
        *occurrences, ModelTable.table_type == "calendar", ModelTable.alias_of_table_id.is_(None),
    ).order_by(ModelTable.id).limit(1))
    if canonical is None:
        raise HTTPException(status_code=409, detail="The registration has no calendar model table.")
    key = await db.scalar(select(ModelColumn).where(
        ModelColumn.model_table_id == canonical.id,
        ModelColumn.column_name == calendar.date_column, ModelColumn.drift_removed.is_(False),
    ))
    if key is None or not is_date_anchor_type(resolve_source_scalar_type(key.data_type, connection.connection_type)):
        raise HTTPException(status_code=422, detail="The calendar must declare a valid date key column.")
    return calendar, column, date_table, source, connection, occurrences, canonical, key


async def _discover_calendar_association_proofs(
    db, *, project_id, model_id, source_id, calendar_id, body, bearer: str,
) -> tuple[JoinColumnProof, JoinColumnProof]:
    """Verify both join columns against source discovery before taking the model lock."""
    _, column, date_table, _, _, _, canonical, key = await _resolve_calendar_association_targets(
        db, project_id, model_id, source_id, calendar_id, body,
    )
    return await discover_join_keys(
        db, project_id=project_id, model_id=model_id, bearer=bearer, source_columns={},
        left=(date_table.id, column.column_name), right=(canonical.id, key.column_name),
    )


def _calendar_join_key_sql(
    *, connection_type: str, table_name: str, column_name: str,
    left_type: str | None, right_type: str | None,
) -> str:
    key = safe_ident(column_name)
    _, join_key = coerce_join_types(key, left_type, key, right_type)
    table = quote_table_ref("postgresql", table_name)
    return transpile_preview_sql(
        normalize_connection_type(connection_type),
        f"SELECT 1 AS duplicate_key FROM {table} WHERE {key} IS NOT NULL "
        f"GROUP BY {join_key} HAVING COUNT(*) > 1 LIMIT 1",
    )


def _refuse_duplicate_calendar_key(rows, table, column):
    if rows:
        raise HTTPException(
            status_code=422,
            detail=f"Calendar table '{table}' has duplicate values for join key '{column}'. "
                   "Use a calendar with one row per join key.",
        )


async def verify_calendar_join_key(*, model_id, source, connection, table, key, left_type, bearer):
    name = qualify_physical_name(table.physical_name, connection, source)
    try:
        sql = _calendar_join_key_sql(
            connection_type=connection.connection_type, table_name=name, column_name=key.column_name,
            left_type=left_type, right_type=key.data_type,
        )
        results = await _introspect_batch_via_router(
            str(model_id), [("calendar_join_key", sql)], bearer, source_id=str(source.id),
        )
        rows, _, error = results["calendar_join_key"]
        if error is not None or not isinstance(rows, list):
            raise ValueError("The source did not return calendar join key evidence.")
    except (httpx.RequestError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="The calendar join key could not be verified.") from exc
    _refuse_duplicate_calendar_key(rows, name, key.column_name)


async def _associate_calendar_in_session(
    db, project_id, model_id, source_id, calendar_id, body, *,
    proofs: tuple[JoinColumnProof, JoinColumnProof], bearer: str,
):
    calendar, column, date_table, source, connection, occurrences, canonical, key = (
        await _resolve_calendar_association_targets(db, project_id, model_id, source_id, calendar_id, body)
    )
    legacy_marker = date_table.calendar_table_id
    if legacy_marker is not None:
        previous = await db.scalar(scoped_select(CalendarTable, model_id=model_id, project_id=project_id).where(
            CalendarTable.id == date_table.calendar_table_id, CalendarTable.data_source_id == source_id,
        ))
        if previous and date_table.physical_name in _calendar_name_variants(previous.table_name, connection, source):
            raise HTTPException(status_code=422, detail="Select a date column outside the calendar table.")

    alias = body.alias if body.create_alias else None
    criteria = [*occurrences, ModelColumn.column_name == key.column_name]
    if body.create_alias:
        criteria.append(ModelTable.id != canonical.id)
        if alias:
            criteria.append(ModelTable.alias == alias)
    existing = await find_joined_calendar_columns(db, model_id, column.id, *criteria)
    join_table, join_key = existing or (canonical, key)
    await verify_calendar_join_key(
        model_id=model_id, source=source, connection=connection, table=join_table,
        key=join_key, left_type=column.data_type, bearer=bearer,
    )
    if legacy_marker is not None:
        # Older dimension saves put the chosen registration on the source table.
        date_table.calendar_table_id = None
    if existing is not None:
        return CalendarAssociationChanges(removed_legacy_marker=legacy_marker is not None)

    direct_in_use = await db.scalar(select(Join.id).where(
        Join.model_id == model_id,
        or_(Join.left_table_id == canonical.id, Join.right_table_id == canonical.id),
    ).limit(1))
    target = canonical
    if body.create_alias or direct_in_use:
        target = await create_model_table(
            db, project_id=project_id, model_id=model_id, source_id=source_id,
            body=ModelTableCreate(
                physical_name=canonical.physical_name, table_type="calendar",
                alias_of_table_id=canonical.id, alias=alias,
                display_name=alias or canonical.display_name,
            ),
        )
    left_proof, right_proof = proofs
    join_proofs = (
        left_proof,
        right_proof if target is canonical
        else JoinColumnProof(None, right_proof.canonical, right_proof.connection_revision),
    )
    join = await create_model_join(
        db, project_id=project_id, model_id=model_id,
        body=JoinCreate(
            left_table_id=date_table.id, left_column_name=column.column_name,
            right_table_id=target.id, right_column_name=key.column_name,
            join_type="left", cardinality="many_to_one",
        ),
        proofs=join_proofs,
    )
    changes = CalendarAssociationChanges(
        join_id=join.id, created_alias_id=target.id if target is not canonical else None,
        removed_legacy_marker=legacy_marker is not None,
    )
    return changes


@router.delete(
    "/{calendar_id}/associate/{join_id}", status_code=204, dependencies=[require_role("modeler")],
)
async def undo_calendar_association(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    calendar_id: UUID,
    join_id: UUID,
    source_column_id: UUID,
    created_alias_id: UUID | None = None,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    """Remove the association and its otherwise unused dedicated alias together."""
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        await _undo_calendar_association_in_session(
            db, project_id, model_id, source_id, calendar_id, join_id, source_column_id, created_alias_id,
            tenant_id=current_user.tenant_id,
        )
        await db.commit()
        return


async def _undo_calendar_association_in_session(
    db, project_id, model_id, source_id, calendar_id, join_id, source_column_id, created_alias_id,
    *, tenant_id: str,
):
    from src.dependencies.guard import assert_no_declaration_table_references

    join = await db.scalar(scoped_select(Join, model_id=model_id, project_id=project_id).where(
        Join.id == join_id,
    ))
    if join is None:
        return
    calendar = await ensure_calendar_table_in_model(
        db, calendar_table_id=calendar_id, model_id=model_id, project_id=project_id, required=True,
    )
    source, connection = await _load_source_with_connection(db, source_id, model_id, project_id=project_id)
    target = await load_scoped_record(db, ModelTable, join.right_table_id, model_id=model_id, source_id=source_id)
    left = await load_scoped_record(db, ModelTable, join.left_table_id, model_id=model_id, source_id=source_id)
    right_key = await load_scoped_record(
        db, ModelColumn, join.right_column_id, model_table_id=target.id,
    ) if target is not None else None
    if (
        calendar.data_source_id != source_id
        or target is None
        or target.calendar_table_id != calendar_id
        or target.physical_name not in _calendar_name_variants(calendar.table_name, connection, source)
        or left is None
        or join.left_column_id != source_column_id
        or right_key is None
        or right_key.column_name != calendar.date_column
        or (join.join_type, join.cardinality, join.population_participation, join.population_participation_source)
        != ("left", "many_to_one", "preserve_base_rows", "default")
        or (created_alias_id is not None and (target.id != created_alias_id or target.alias_of_table_id is None))
        or (created_alias_id is None and (target.alias_of_table_id is not None or target.table_type != "calendar"))
    ):
        raise HTTPException(status_code=409, detail="This calendar join has changed. Review it in the Joins editor.")

    graph = build_graph(await ModelDependencyLoader(db).load(project_id, model_id))

    def key(kind, entity_id):
        return NodeKey(graph.tenant_id, graph.project_id, graph.model_id, kind, str(entity_id))

    join_key = key(ObjectType.RELATIONSHIP, join.id)
    table_key = key(ObjectType.TABLE, target.id)
    column_keys = {
        edge.dependent for edge in graph.dependents_of(table_key)
        if edge.dependent.object_type == ObjectType.COLUMN
    }
    anchored = await db.scalar(select(HierarchyDefinition.id).where(
        HierarchyDefinition.model_id == model_id,
        HierarchyDefinition.date_config["source_attribute_id"].astext == str(right_key.id),
        func.coalesce(
            HierarchyDefinition.date_config["source_attribute_source"].astext, "physical_column",
        ) == "physical_column",
    ).limit(1))
    owned = column_keys | {join_key}
    if anchored or any(
        edge.dependent not in owned
        for node in column_keys | {table_key}
        for edge in graph.dependents_of(node)
    ):
        raise HTTPException(status_code=409, detail="Other model objects now use this calendar join.")

    await assert_no_declaration_table_references(
        db, model_id=model_id, table_ids=[target.id], operation="remove this calendar join",
    )
    await delete_model_join(
        db, tenant_id=tenant_id, project_id=project_id, model_id=model_id, join_id=join.id,
    )
    if created_alias_id is not None:
        await db.delete(target)


class _CreateDimension(BaseModel):
    kind: Literal["create"]
    data: DimensionCreate


class _UpdateDimension(BaseModel):
    kind: Literal["update"]
    id: UUID
    data: DimensionUpdate


class _DeleteDimension(BaseModel):
    kind: Literal["delete"]
    id: UUID


class _UndoAssociation(BaseModel):
    join_id: UUID | None
    created_alias_id: UUID | None = None


class CalendarAssociationReplayRequest(BaseModel):
    association: CalendarAssociationRequest
    dimension: Annotated[_CreateDimension | _UpdateDimension | _DeleteDimension, Field(discriminator="kind")]
    undo: _UndoAssociation | None = None


class CalendarAssociationReplayResult(BaseModel):
    dimension_id: UUID | None
    changes: CalendarAssociationChanges


@router.post("/{calendar_id}/associate/replay", dependencies=[require_role("modeler")])
async def replay_calendar_association(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    calendar_id: UUID,
    body: CalendarAssociationReplayRequest,
    request: Request,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> CalendarAssociationReplayResult:
    """Replay a dimension edit and its calendar association in one transaction."""
    from src.api.dimensions import (
        create_dimension_in_session, delete_dimension_in_session, update_dimension_in_session,
    )

    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        proofs = None
        if body.undo is None:
            proofs = await _discover_calendar_association_proofs(
                db, project_id=project_id, model_id=model_id, source_id=source_id,
                calendar_id=calendar_id, body=body.association, bearer=forward_user_token(current_user),
            )
            db.expire_all()
        await acquire_model_definition_lock(db, model_id)
        if proofs is not None:
            await lock_discovery_connections(
                db, project_id=project_id, revisions=(proof.connection_revision for proof in proofs),
            )
        op = body.dimension
        dimension_id = None
        if isinstance(op, _CreateDimension):
            dimension_id = (await create_dimension_in_session(db, project_id, model_id, op.data, current_user)).id
        elif isinstance(op, _UpdateDimension):
            await update_dimension_in_session(db, project_id, model_id, op.id, op.data, current_user)
            dimension_id = op.id
        else:
            await delete_dimension_in_session(db, project_id, model_id, op.id, request, current_user)

        if body.undo is None:
            assert proofs is not None
            changes = await _associate_calendar_in_session(
                db, project_id, model_id, source_id, calendar_id, body.association, proofs=proofs, bearer=forward_user_token(current_user),
            )
        else:
            if body.undo.join_id is not None:
                await _undo_calendar_association_in_session(
                    db, project_id, model_id, source_id, calendar_id, body.undo.join_id,
                    body.association.source_column_id, body.undo.created_alias_id,
                    tenant_id=current_user.tenant_id,
                )
            changes = CalendarAssociationChanges()
        await db.commit()
        return CalendarAssociationReplayResult(dimension_id=dimension_id, changes=changes)


# ---------------------------------------------------------------------------
# POST /script — emit DDL without executing it
# ---------------------------------------------------------------------------


@router.post(
    "/script",
    response_model=CalendarScriptResponse,
    dependencies=[require_role("modeler")],
)
async def emit_calendar_script(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    body: CalendarScriptRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> CalendarScriptResponse:
    _validate_table_name(body.table_name)  # Bug-7206
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        source, connection = await _load_source_with_connection(db, source_id, model_id, project_id=project_id)
        dialect = _normalise_dialect(connection.connection_type)
        calendar_type = _validate_calendar_type(body.calendar_type) or "standard"
        pattern = _retail_pattern(calendar_type, getattr(body, "retail_week_pattern", None))
        year_label_format = (
            await _effective_year_label_format(db)
            if calendar_type in _CALENDAR_CAPTION_TYPES
            else DEFAULT_FISCAL_YEAR_LABEL_FORMAT
        )
        qualified_name = qualify_physical_name(body.table_name, connection, source)
        try:
            ddl = emit_calendar_ddl(
                dialect, qualified_name, body.start_date, body.end_date,
                fiscal_year_start_month=body.fiscal_year_start_month,
                calendar_type=calendar_type,
                year_label_format=year_label_format,
                retail_week_pattern=pattern or DEFAULT_RETAIL_WEEK_PATTERN,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        columns = CALENDAR_COLUMN_SETS.get(calendar_type, STANDARD_COLUMNS)
        return CalendarScriptResponse(
            dialect=dialect,
            table_name=qualified_name,
            ddl=ddl,
            standard_columns=dict(columns),
        )


# ---------------------------------------------------------------------------
# POST /auto-create — emit DDL, execute it, register the calendar, create alias
# ---------------------------------------------------------------------------


@router.post(
    "/auto-create",
    response_model=CalendarTableResponse,
    dependencies=[require_role("modeler")],
)
async def auto_create_calendar(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    body: CalendarAutoCreateRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> CalendarTableResponse:
    return await run_with_calendar_build(
        lambda prebuilt: _generate_calendar(
            project_id=project_id, model_id=model_id, source_id=source_id,
            body=body, current_user=current_user, prebuilt=prebuilt,
        ),
        _calendar_script_runner(current_user.tenant_id),
        guard=partial(_guard_calendar_build, current_user.tenant_id),
    )


def _snapshot_connection_id(source: dict) -> UUID | None:
    if source.get("project_connection_id"):
        try:
            return UUID(str(source["project_connection_id"]))
        except ValueError:
            pass
    return None


async def _snapshot_connections(db, snapshots):
    scoped_ids = {
        (project_id, connection_id)
        for project_id, snapshot in snapshots
        for row in snapshot.get("data_sources") or []
        if (connection_id := _snapshot_connection_id(row)) is not None
    }
    if not scoped_ids:
        return {}
    query = select(ProjectConnection).where(tuple_(ProjectConnection.project_id, ProjectConnection.id).in_(scoped_ids))
    return {conn.id: conn for conn in await db.scalars(query.execution_options(populate_existing=True))}


async def _require_calendar_storage_key(db, connection, name, *, tenant_id, allow_missing=False, registered=False):
    try:
        storage = await physical_table_storage_key(
            connection, name, tenant_session=db, tenant_id=tenant_id, allow_missing=allow_missing, registered=registered,
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail="The calendar source location could not be verified.") from exc
    if storage is None:
        raise HTTPException(status_code=409, detail="The calendar source location could not be resolved.")
    return storage


def _snapshot_storage_lookup(snapshot, connections, project_id):
    sources = {str(row["id"]): row for row in snapshot.get("data_sources") or []}

    def resolve(source_id, physical_name, *, registered=False):
        # A registered model table is read as written: a bare name resolves in
        # the source session. A calendar registration names the table that
        # Generate qualified and wrote.
        source = sources.get(str(source_id))
        connection = connections.get(_snapshot_connection_id(source)) if source else None
        if connection is None or connection.project_id != project_id or not physical_name:
            return None
        if registered:
            return connection, physical_name
        return connection, qualify_physical_name(physical_name, connection, SimpleNamespace(**source))

    return resolve


def _possibly_same_relation(left: str, right: str, *, exact_case: bool = False) -> bool:
    # Compare the declared components both names have. Short names can still
    # resolve through a connector default, and Redshift can fold identifier
    # case. PostgreSQL stores only the first 63 bytes of each component.
    def components(name):
        parts = [identifier_node(part).name.encode()[:63].decode(errors="ignore") for part in name.split(".")]
        return reversed(parts if exact_case else [part.casefold() for part in parts])

    return all(a == b for a, b in zip(components(left), components(right)))


async def _published_calendar_relations(db, *, storage, tenant_id: str):
    """Yield each published reader and its relation proven to read this storage."""
    published = [(model_id, owner, snapshot) for model_id, owner, snapshot in (await db.execute(
        select(Model.id, Model.project_id, ModelVersion.snapshot_json).select_from(Model)
        .join(ModelVersion, (Model.deployed_version_id == ModelVersion.id) & (Model.id == ModelVersion.model_id))
    )).all() if snapshot is not None]
    connections = await _snapshot_connections(db, [(owner, snapshot) for _, owner, snapshot in published])
    target_name = storage[1]
    matches = {}
    for model_id, project_id, snapshot in published:
        resolve = _snapshot_storage_lookup(snapshot, connections, project_id)
        rows = [
            *((row, True) for row in snapshot.get("tables") or []),
            *((row, False) for row in snapshot.get("calendar_tables") or []),
        ]
        for row, registered in rows:
            name = row.get("physical_name") or row.get("table_name") or ""
            if not _possibly_same_relation(name, target_name):
                continue
            location = resolve(row.get("source_id") or row.get("data_source_id"), name, registered=registered)
            if location is None:
                raise HTTPException(status_code=409, detail="A published table's source location could not be verified.")
            connection, name = location
            probe = connection.id, name, registered
            if not _possibly_same_relation(
                name, target_name, exact_case=normalize_connection_type(connection.connection_type) == "postgresql",
            ):
                continue
            if probe not in matches:
                matches[probe] = (
                    await _require_calendar_storage_key(
                        db, connection, name, tenant_id=tenant_id, registered=registered,
                    ) == storage
                )
            if matches[probe]:
                yield model_id, connection.id, name


async def _refuse_published_calendar_rebuild(db, *, storage, qualified_name: str, tenant_id: str) -> None:
    """A draft may not replace physical storage referenced by a deployment."""
    async for _ in _published_calendar_relations(db, storage=storage, tenant_id=tenant_id):
        raise HTTPException(status_code=409, detail={
            "code": "CALENDAR_PUBLISHED_STORAGE_IN_USE",
            "message": (
                f"Published reports use calendar table '{qualified_name}'. "
                "Generate under a new physical table name and deploy the new "
                "calendar binding before retiring the old table."
            ),
        })


async def check_calendar_keys_ahead(
    db, *, project_id, snapshot, current_user, connection_mapping: dict[str, str] | None = None,
) -> frozenset:
    """Check the saved calendar join keys before publication takes its locks.

    ``connection_mapping`` names this project's connections for the sources of
    an import bundle.

    Returns the settled checks, for ``validate_calendar_publication_keys`` to
    skip under the locks. Never raises: a key with duplicates is checked again,
    and refused, there.
    """
    passed = set()
    try:
        if connection_mapping is not None:
            snapshot, _ = remap_connections({
                **snapshot,
                "data_sources": [dict(row) for row in snapshot.get("data_sources") or []],
                "data_targets": [],
            }, connection_mapping)
        await validate_calendar_publication_keys(
            db, project_id=project_id, snapshot=snapshot, current_user=current_user, passed=passed,
        )
    except HTTPException:
        pass
    except Exception:
        logger.warning("The calendar join keys could not be checked before publication", exc_info=True)
    return frozenset(passed)


async def validate_calendar_publication_keys(
    db, *, project_id, snapshot, current_user, checked_ahead: frozenset = frozenset(), passed: set | None = None,
) -> None:
    """Refuse publication when the source shows duplicate calendar join keys.

    A model is metadata: it can be published before its connection works and be
    linked to another connection later. A source that does not answer therefore
    leaves the key unmeasured, as it does for any join, and never refuses.

    The selected definition can be historical or a new, uncommitted import.
    Resolve the snapshot's source instead of the current draft's route.
    ``checked_ahead`` holds the checks settled before the caller's locks;
    each names the exact query and connection state, so an edited key,
    calendar or connection is checked again. ``passed`` collects this run's.
    """
    saved_tables = snapshot.get("tables") or []
    # Date intelligence can create an unmarked companion of an unbound
    # calendar spine. Recognise it by the source-qualified relation saved in
    # the same snapshot, as the editor does for calendar occurrences.
    spines = {
        (row.get("source_id"), row.get("physical_name")) for row in saved_tables
        if row.get("table_type") == "calendar" and row.get("source_id") and row.get("physical_name")
    }
    tables = {
        str(row["id"]): row for row in saved_tables
        if row.get("table_type") == "calendar"
        or (row.get("table_type") == "dim_detail" and (
            row.get("calendar_table_id") or (row.get("source_id"), row.get("physical_name")) in spines
        ))
    }
    joins = []
    for join in snapshot.get("joins") or []:
        for endpoint in eligible_calendar_join_endpoints(join):
            table = tables.get(str(endpoint.calendar_table_id))
            if table is not None:
                joins.append((endpoint, table))
    if not joins:
        return

    columns = {str(row["id"]): row for row in snapshot.get("columns") or []}
    connections = await _snapshot_connections(db, [(project_id, snapshot)])
    resolve = _snapshot_storage_lookup(snapshot, connections, project_id)
    checked = set() if passed is None else passed
    for endpoint, table in joins:
        source_column = columns.get(str(endpoint.source_column_id))
        calendar_column = columns.get(str(endpoint.calendar_column_id))
        location = resolve(table.get("source_id"), table.get("physical_name"), registered=True)
        if location is None or source_column is None or calendar_column is None:
            raise HTTPException(status_code=409, detail="The saved calendar join cannot be resolved.")
        connection, name = location
        try:
            sql = _calendar_join_key_sql(
                connection_type=connection.connection_type, table_name=name, column_name=calendar_column["column_name"],
                left_type=source_column.get("data_type"), right_type=calendar_column.get("data_type"),
            )
            probe = connection.id, connection.updated_at, sql
            if probe in checked or probe in checked_ahead:
                continue
            rows, _ = await execute_source_sql(
                connection, sql, tenant_session=db, tenant_slug=current_user.tenant_id,
                purpose="calendar_join_validation", max_rows=1,
            )
        except Exception:
            logger.warning("Calendar join key %s.%s is unmeasured: the source did not answer",
                           name, calendar_column["column_name"], exc_info=True)
            rows = []
        _refuse_duplicate_calendar_key(rows, name, calendar_column["column_name"])
        checked.add(probe)


async def validate_calendar_connection_update(db, *, previous_connection, connection, current_user) -> None:
    """Check that a connection edit preserves the deployed calendar keys.

    A deployed calendar that cannot be read serves no report, so there is
    nothing to preserve: the edit then links the model to its source, whether
    or not that source answers yet.
    """
    snapshots = await db.scalars(
        select(ModelVersion.snapshot_json).select_from(Model)
        .join(ModelVersion, Model.deployed_version_id == ModelVersion.id)
        .where(Model.project_id == connection.project_id)
    )
    for snapshot in snapshots:
        if not snapshot:
            continue
        proposed = _snapshot_storage_lookup(snapshot, {connection.id: connection}, connection.project_id)
        previous = _snapshot_storage_lookup(snapshot, {connection.id: previous_connection}, connection.project_id)
        for definition in snapshot.get("calendar_tables") or []:
            source_id, table_name = definition.get("data_source_id"), definition.get("table_name")
            if (location := proposed(source_id, table_name)) is None:
                continue
            _, name = location
            deployed = previous(source_id, table_name)
            if deployed is not None and not await calendar_answers(db, *deployed, tenant_id=current_user.tenant_id):
                continue
            storage = await _require_calendar_storage_key(db, connection, name, tenant_id=current_user.tenant_id)
            physical_name = (
                ".".join(storage[1].split(".")[-2:])
                if _normalise_dialect(connection.connection_type) in {"postgresql", "redshift"} else name
            )
            schema, _, table = physical_name.rpartition(".")
            try:
                columns = await discover_columns(
                    connection, schema=schema, table=table, tenant_session=db, with_primary_keys=False,
                )
            except Exception as exc:
                raise HTTPException(status_code=503, detail="The calendar source columns could not be verified.") from exc
            physical = {column["column_name"]: column for column in columns}
            applicable_tables = {
                str(row["id"]) for row in snapshot.get("tables") or []
                if proposed(row.get("source_id"), row.get("physical_name")) == location
            }
            expected = {
                row["column_name"] for row in snapshot.get("columns") or []
                if str(row.get("model_table_id")) in applicable_tables and not row.get("drift_removed")
            }
            try:
                if not physical or expected - physical.keys():
                    raise ValueError("The destination is missing columns from the deployed calendar table.")
                mappings = {field: definition.get(field) for field in (*_CALENDAR_COLUMN_FIELDS, "year_caption_column")}
                _validate_period_source_types(mappings, physical, connection.connection_type)
                await verify_calendar_period_storage(
                    db, connection, name, definition, physical, tenant_id=current_user.tenant_id,
                    max_days=_MAX_CALENDAR_SPAN_DAYS + 1, previous_location=deployed,
                    verify_generated_periods=bool(definition.get("autocreated")) or (
                        definition.get("calendar_type") == "fiscal" and bool(definition.get("date_column"))
                    ),
                )
            except (HTTPException, ValueError) as exc:
                if isinstance(exc, HTTPException) and exc.status_code == 503:
                    raise
                raise HTTPException(status_code=409, detail={
                    "code": "CALENDAR_STORAGE_INCOMPATIBLE",
                    "message": (
                        f"Calendar storage '{name}' is missing or incompatible with this version. "
                        "Restore the required storage or save and publish a compatible calendar binding."
                    ),
                }) from exc


@asynccontextmanager
async def _calendar_generation_session(tenant_id, db_session):
    if db_session is not None:
        yield db_session
    else:
        async for session in get_tenant_db(tenant_id):
            yield session


async def _calendar_bound_outside_model(db, model_id: UUID, calendar_id: UUID) -> bool:
    """Removing the registration would clear another model's table binding."""
    return await referenced_outside_model(
        db, model_id, {ModelTable: ModelTable.calendar_table_id == calendar_id},
    )


async def _calendar_table_after_images(db, model_id: UUID, metadata: dict) -> list[dict]:
    """Capture the table fields Undo deletes or restores, under the model lock."""
    table_ids = {
        UUID(str(value)) for value in metadata.get("generated_model_table_ids", [])
    } | {
        UUID(str(row["id"])) for row in metadata.get("reused_model_tables", [])
    }
    if not table_ids:
        return []
    tables = (await db.execute(select(ModelTable).where(
        ModelTable.model_id == model_id, ModelTable.id.in_(table_ids),
    ).order_by(ModelTable.id))).scalars().all()
    return [_calendar_model_table_state(table) for table in tables]


def _calendar_model_table_state(table: ModelTable) -> dict:
    return {
        "id": str(table.id),
        "calendar_table_id": str(table.calendar_table_id) if table.calendar_table_id else None,
        "table_type": table.table_type,
        "alias": table.alias,
        "display_name": table.display_name,
    }


async def _calendar_redo_state(db, *, model_id, source_id, calendar, physical_names,
                               legacy_table_ids: bool = False) -> dict:
    """The registration, linked tables and history heads a replay may replace."""
    history_scope = (
        CalendarHistoryProvenance.model_id == model_id,
        CalendarHistoryProvenance.data_source_id == source_id,
        CalendarHistoryProvenance.physical_table.in_(physical_names),
        CalendarHistoryProvenance.generated_metadata["unregistered"].astext.is_(None),
    )
    order = (CalendarHistoryProvenance.created_at.desc(), CalendarHistoryProvenance.id.desc())
    latest_generation = (await db.execute(select(CalendarHistoryProvenance.token).where(
        *history_scope,
    ).order_by(*order).limit(1))).scalar_one_or_none()
    active = (await db.execute(select(CalendarHistoryProvenance.token).where(
        *history_scope, CalendarHistoryProvenance.calendar_id.is_not(None),
    ).order_by(*order).limit(1))).scalar_one_or_none()
    # Undo may detach a reused table from a removed registration. Its source
    # identity must still protect subsequent alias/display-name edits on Redo.
    table_scope = ModelTable.physical_name.in_(physical_names)
    if calendar is not None:
        table_scope = table_scope | (ModelTable.calendar_table_id == calendar.id)
    tables = (await db.execute(select(ModelTable).where(
        ModelTable.model_id == model_id, ModelTable.source_id == source_id,
        table_scope,
    ))).scalars().all()
    # Only tables created by an active history entry may acquire a new row ID
    # when that entry is replayed. The spine and each companion's source date
    # retain identity across recreations, regardless of hierarchy query order.
    # All surviving authored tables keep their UUID.
    histories = (await db.execute(select(CalendarHistoryProvenance).where(
        *history_scope, CalendarHistoryProvenance.calendar_id.is_not(None),
    ))).scalars().all()
    join_ids = {
        UUID(str(value)) for history in histories
        for value in (history.generated_metadata or {}).get("generated_join_ids", [])
    }
    joins = (await db.execute(select(Join).where(
        Join.model_id == model_id, Join.id.in_(join_ids),
    ))).scalars().all() if join_ids else []
    companion_dates = {str(join.right_table_id): str(join.left_column_id) for join in joins}
    tables_by_id = {str(table.id): table for table in tables}
    history_table_ids = {}
    for history in histories:
        for index, value in enumerate((history.generated_metadata or {}).get("generated_model_table_ids", [])):
            table_id = str(value)
            table = tables_by_id.get(table_id)
            if legacy_table_ids:
                history_table_ids[table_id] = f"history:{history.token}:{index}"
            elif table is not None and table.table_type == "calendar":
                history_table_ids[table_id] = f"history:{history.token}:calendar"
            elif table_id in companion_dates:
                history_table_ids[table_id] = f"history:{history.token}:date:{companion_dates[table_id]}"
    table_states = [
        {**_calendar_model_table_state(table),
         "id": history_table_ids.get(str(table.id), str(table.id))}
        for table in tables
    ]
    return {
        **({} if legacy_table_ids else {"schema_version": 2}),
        "calendar_id": str(calendar.id) if calendar else None,
        "definition": {name: getattr(calendar, name) for name in _CALENDAR_DEFINITION_FIELDS} if calendar else None,
        "latest_generation": str(latest_generation) if latest_generation else None,
        "active_history": str(active) if active else None,
        "model_tables": sorted(table_states, key=lambda row: row["id"]),
    }


async def _extend_generated_calendar(
    db, *, connection, existing, name, calendar_type, fiscal_start, pattern, body,
    prebuilt, storage, current_user, model_id,
) -> CalendarTableResponse:
    """Extend an existing physical table without editing its registration."""
    dialect = _normalise_dialect(connection.connection_type)
    if (
        existing is None or not existing.autocreated or existing.dialect != dialect
        or existing.date_column != "date_key" or existing.calendar_type != calendar_type
        or (calendar_type == "fiscal" and existing.fiscal_year_start_month != fiscal_start)
        or (pattern is not None and pattern != (existing.retail_week_pattern or DEFAULT_RETAIL_WEEK_PATTERN))
    ):
        raise HTTPException(status_code=409, detail=(
            "Extend requires an existing generated calendar with the same source, "
            "type, and period settings. Choose the original settings."
        ))
    if calendar_type == "standard" and existing.fiscal_year_start_month != 1:
        raise HTTPException(status_code=409, detail=(
            "This older Standard calendar was generated with a fiscal start. "
            "Generate a Standard calendar under a new physical name and publish "
            "its binding before extending it."
        ))
    if not (connection.config or {}).get("write_access"):
        raise HTTPException(status_code=501, detail="Enable write access on the calendar source to extend it.")
    revision = (existing.id, existing.updated_at)
    if prebuilt is not None:
        if prebuilt.carried["extension_revision"] != revision:
            raise HTTPException(status_code=409, detail=(
                "The source dates were added, but the calendar registration changed during Generate."
            ))
        return CalendarTableResponse.model_validate(existing)

    model_table_id = await db.scalar(
        select(ModelTable.id).where(
            ModelTable.model_id == model_id,
            ModelTable.calendar_table_id == existing.id,
            ModelTable.table_type == "calendar",
        ).order_by(ModelTable.id).limit(1)
    )
    if model_table_id is None:
        raise HTTPException(status_code=409, detail="Register the generated table in the model before extending it.")
    from src.api.connections import _connection_introspect_via_router

    discovered = await _connection_introspect_via_router(
        "discover-columns", {
            "project_id": str(connection.project_id), "model_id": str(model_id),
            "model_table_id": str(model_table_id),
        }, forward_user_token(current_user),
    )
    physical_columns = {row["column_name"] for row in discovered}
    generated = _generated_calendar_column_names(calendar_type)
    # Legacy generated calendars can omit columns added by newer generators.
    optional = {"iso_year", "year_label", FISCAL_PERIOD_COLUMN}
    if generated - optional - physical_columns:
        raise HTTPException(status_code=409, detail="The source table is missing generated calendar columns.")
    if physical_columns - generated:
        raise HTTPException(status_code=409, detail=(
            "The generated calendar has additional source columns. Add dates on the source "
            "with values for those columns, or generate a new calendar under a different name."
        ))
    label_format = DEFAULT_FISCAL_YEAR_LABEL_FORMAT
    if "year_label" in physical_columns and (calendar_type == "retail_445" or calendar_type == "fiscal" and fiscal_start != 1):
        history = CalendarHistoryProvenance.generated_metadata
        generation_format = await db.scalar(
            select(history["source_period_provenance"]["after_definition"]["fiscal_year_label_format"].astext)
            .where(CalendarHistoryProvenance.calendar_id == existing.id,
                   history["source_period_provenance"]["physical_rebuild"].astext == "true")
            .order_by(CalendarHistoryProvenance.created_at.desc(), CalendarHistoryProvenance.id.desc())
            .limit(1)
        )
        if generation_format:
            label_format = generation_format
        else:
            # A restored or imported generated calendar can have its source
            # captions but no local Generate history.
            year = quote_identifier("postgresql", CALENDAR_COLUMN_SETS[calendar_type]["year_column"])
            caption = quote_identifier("postgresql", _CALENDAR_YEAR_LABEL_COLUMN)
            sql = transpile_preview_sql(
                dialect, f"SELECT {year} AS sample_year, {caption} AS sample_caption "
                         f"FROM {quote_table_ref('postgresql', name)} LIMIT 1",
            )
            rows, _, error = (await _introspect_batch_via_router(
                str(model_id), [("caption", sql)], forward_user_token(current_user),
                source_id=str(existing.data_source_id),
            )).get("caption", ([], [], "no result"))
            if error:
                raise HTTPException(status_code=503, detail="The table's year caption could not be read.")
            if rows:
                sample = {key.casefold(): value for key, value in rows[0].items()}
                try:
                    year_key = int(sample.get("sample_year"))
                except (TypeError, ValueError) as exc:
                    raise HTTPException(status_code=409, detail="The table's year key could not be verified.") from exc
                label_format = next((
                    token for token in FISCAL_YEAR_LABEL_FORMATS
                    if sample.get("sample_caption") == render_fiscal_year_label(year_key, token)
                ), None)
                if label_format is None:
                    raise HTTPException(status_code=409, detail="The table's year caption format could not be verified.")
    try:
        script = emit_calendar_extension(
            dialect, name, body.start_date, body.end_date,
            fiscal_year_start_month=fiscal_start, calendar_type=calendar_type,
            year_label_format=label_format,
            retail_week_pattern=existing.retail_week_pattern or DEFAULT_RETAIL_WEEK_PATTERN,
            existing_columns=physical_columns,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    plan = CalendarPlan(
        qualified_name=name, dialect=dialect, calendar_type=calendar_type,
        fiscal_year_start_month=fiscal_start, start_date=body.start_date, end_date=body.end_date,
        physical_exists=True, replace=False, build=None, extension=script,
        carried={"storage_key": storage, "extension_revision": revision},
    )
    frozen_connection = freeze_source_execution_connection(connection)
    await db.rollback()
    raise CalendarBuildRequired(plan, frozen_connection)


async def _generate_calendar(
    *, project_id: UUID, model_id: UUID, source_id: UUID,
    body: CalendarAutoCreateRequest, current_user: CurrentUser,
    expected_revision: tuple[UUID, datetime] | None = None,
    db_session=None, commit: bool = True,
    prebuilt: CalendarPlan | None = None,
    physical_calendar_type: str | None = None,
) -> CalendarTableResponse:
    """One Generate owner, also used within Update/Bind transactions.

    Bug-13236 (owner design 2026-11-07): no source DDL or DML runs under the
    model definition lock. Without ``prebuilt`` this runs every check and
    refusal of the metadata change, rolls it back and raises
    ``CalendarBuildRequired``, so a refused request never touches the source; the caller
    (``run_with_calendar_build``) builds the table outside the model lock and calls
    again with the plan, which is re-checked here under the lock before the
    metadata is attached. ``physical_calendar_type`` is the type of the table on
    the source when the caller has already changed the registration's type.
    """
    _validate_table_name(body.table_name)
    async with _calendar_generation_session(current_user.tenant_id, db_session) as db:
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        source, connection = await _load_source_with_connection(db, source_id, model_id, project_id=project_id)
        dialect = _normalise_dialect(connection.connection_type)
        calendar_type = _validate_calendar_type(body.calendar_type) or "standard"
        pattern = _retail_pattern(calendar_type, getattr(body, "retail_week_pattern", None))
        fiscal_start = 1 if calendar_type == "standard" else body.fiscal_year_start_month
        year_label_format = (
            await _effective_year_label_format(db)
            if calendar_type in _CALENDAR_CAPTION_TYPES
            else DEFAULT_FISCAL_YEAR_LABEL_FORMAT
        )
        qualified_name = qualify_physical_name(body.table_name, connection, source)
        storage = await _require_calendar_storage_key(
            db, connection, qualified_name, tenant_id=current_user.tenant_id,
            allow_missing=not getattr(body, "extend_existing", False),
        )
        if dialect in {"postgresql", "redshift"} and "." not in qualified_name:
            qualified_name = ".".join(storage[1].split(".")[-2:])
        if prebuilt is not None and prebuilt.carried["storage_key"] != storage:
            raise HTTPException(status_code=409, detail="The calendar source changed during Generate. Retry Generate.")
        columns = CALENDAR_COLUMN_SETS.get(calendar_type, STANDARD_COLUMNS)

        # Resolve through the same physical identity as Bind, including a
        # source-qualified registration, before mutating metadata or source.
        name_variants = _calendar_name_variants(qualified_name, connection, source)
        existing = (
            await db.execute(
                select(CalendarTable).where(
                    CalendarTable.data_source_id == source.id,
                    CalendarTable.table_name.in_(name_variants),
                )
            )
        ).scalar_one_or_none()
        # Bug-12082: a delayed range probe cannot authorize replacing a newer
        # edit or Generate. Check under the same model lock as the source DDL.
        if expected_revision is not None and (
            existing is None or (existing.id, existing.updated_at) != expected_revision
        ):
            await db.rollback()
            raise HTTPException(status_code=409, detail=(
                "a later calendar change superseded this automatic rebuild; "
                "this request did not rebuild the source table"
            ))
        if calendar_type == "retail_445" and existing is not None and pattern is None:
            pattern = getattr(existing, "retail_week_pattern", None)
        if getattr(body, "extend_existing", False):
            return await _extend_generated_calendar(
                db, connection=connection, existing=existing, name=qualified_name,
                calendar_type=calendar_type, fiscal_start=fiscal_start, pattern=pattern,
                body=body, prebuilt=prebuilt, storage=storage, current_user=current_user, model_id=model_id,
            )
        physical_exists = existing is not None
        if prebuilt is not None:
            # The table was built after the check phase probed it.
            physical_exists = prebuilt.physical_exists
        elif existing is None:
            try:
                await verify_source_table_exists(
                    qualified_name, connection, model_id=model_id, source_id=source.id,
                    tenant_id=current_user.tenant_id,
                )
                physical_exists = True
            except SourceTableNotFoundError:
                physical_exists = False
            except SourceProbeUnavailableError as exc:
                raise HTTPException(status_code=503, detail=(
                    "Cannot establish whether the calendar physical table exists; "
                    "no source or model changes were made."
                )) from exc
        _require_bound_calendar_rebuild_confirmation(
            existing, confirmed=body.confirm_rebuild,
            table_name=qualified_name if physical_exists else None,
        )
        if prebuilt is None:
            await _refuse_published_calendar_rebuild(
                db, storage=storage, qualified_name=qualified_name, tenant_id=current_user.tenant_id,
            )

        try:
            ddl = emit_calendar_ddl(
                dialect, qualified_name, body.start_date, body.end_date,
                fiscal_year_start_month=fiscal_start,
                calendar_type=calendar_type,
                year_label_format=year_label_format,
                retail_week_pattern=pattern or DEFAULT_RETAIL_WEEK_PATTERN,
                # A negative probe cannot authorize deleting a table created
                # by another actor before this DDL reaches the source.
                replace_existing=physical_exists,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        executor_available = (connection.config or {}).get("write_access", False)
        if not executor_available:
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail={
                    "message": (
                        "The connection does not have 'Allow Tessallite to run DDL "
                        "on this source' enabled. Edit the connection settings and "
                        "enable this option, then try again. Alternatively, run the "
                        "DDL below on your data source manually and use the Bind "
                        "existing tab to register the table."
                    ),
                    "ddl": ddl,
                },
            )

        if dialect not in DDL_CAPABLE_CONNECTORS:
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail={
                    "message": (
                        f"Auto-create executor for dialect {dialect!r} is not "
                        "wired; use Get script + Bind existing."
                    ),
                    "ddl": ddl,
                },
            )

        # Bug-13236: the physical build (empty table, then an idempotent fill
        # keyed on date_key) runs between the check phase and this attach phase
        # with no model definition transaction held. An existing table of the same
        # shape is filled in place; any other existing table is dropped first.
        try:
            build = emit_calendar_build(
                dialect, qualified_name, body.start_date, body.end_date,
                fiscal_year_start_month=fiscal_start,
                calendar_type=calendar_type,
                year_label_format=year_label_format,
                retail_week_pattern=pattern or DEFAULT_RETAIL_WEEK_PATTERN,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        physical_type = physical_calendar_type or (existing.calendar_type if existing is not None else None)
        same_shape = (
            existing is not None and existing.autocreated
            and (physical_type or "standard") == calendar_type and existing.dialect == dialect
        )
        if same_shape:
            # New generated columns change the table shape. Decide before
            # writing instead of trying a fill and dropping on any failure.
            expected = _generated_calendar_column_names(calendar_type)
            present = await db.scalars(
                select(ModelColumn.column_name).join(ModelTable).where(
                    ModelTable.model_id == model_id,
                    ModelTable.calendar_table_id == existing.id,
                    ModelColumn.column_name.in_(expected),
                    ModelColumn.drift_removed.is_(False),
                )
            )
            same_shape = expected <= set(present)
        plan = CalendarPlan(
            qualified_name=qualified_name, dialect=dialect, calendar_type=calendar_type,
            fiscal_year_start_month=fiscal_start,
            start_date=body.start_date, end_date=body.end_date,
            physical_exists=physical_exists, replace=physical_exists and not same_shape,
            build=build, carried={"storage_key": storage, "retail_week_pattern": pattern, "year_label_format": year_label_format},
        )
        if prebuilt is not None:
            refuse_changed_plan(prebuilt, plan)
        frozen_connection = freeze_source_execution_connection(connection)
        column_metadata = _generated_calendar_metadata(calendar_type) if prebuilt is None else (
            await _built_calendar_metadata(
                plan, calendar_type=calendar_type, connection=connection,
                bearer=forward_user_token(current_user),
            )
        )

        # Idempotent: re-pressing Generate with the same (source, table_name)
        # refreshes the existing calendar instead of duplicating.
        history_capture: dict = {
            "calendar_created": existing is None,
            "calendar_before": (
                {
                    name: getattr(existing, name)
                    for name in _CALENDAR_DEFINITION_FIELDS
                }
                if existing is not None else None
            ),
            "generated_model_table_ids": [],
            "generated_hierarchy_ids": [],
            "generated_join_ids": [],
            "generated_uda_ids": [],
            "generated_dimension_ids": [],
            "generated_level_attribute_ids": [],
            "dimension_source_columns": [],
            "hierarchy_level_keys": [],
            "hierarchy_level_attributes": [],
            "hierarchy_date_configs": [],
            "hierarchy_fiscal_starts": [],
            "join_right_columns": [],
            "calendar_alias_columns": [],
            "reused_model_tables": [],
            "reused_join_ids": [],
        }

        old_mappings = old_caption = old_type = old_month = old_pattern = None
        if existing is not None:
            # Bug-11689 (owner decision, replacing the Bug-7208 refusal): a
            # Generate may change the type of an existing registration.
            old_type = existing.calendar_type
            old_pattern = getattr(existing, "retail_week_pattern", None)
            old_month = existing.fiscal_year_start_month
            old_mappings = {field: getattr(existing, field, None) for field in _CALENDAR_COLUMN_FIELDS}
            old_caption = _declared_year_caption(existing)
            existing.dialect = dialect
            existing.date_column = columns.get("date_column")
            existing.year_column = columns.get("year_column")
            existing.half_column = columns.get("half_column")
            existing.quarter_column = columns.get("quarter_column")
            existing.month_column = columns.get("month_column")
            existing.week_column = columns.get("week_column")
            existing.day_column = columns.get("day_column")
            existing.autocreated = True
            existing.fiscal_year_start_month = fiscal_start
            existing.retail_week_pattern = pattern
            existing.calendar_type = calendar_type
            existing.year_caption_column = (
                _CALENDAR_YEAR_LABEL_COLUMN if calendar_type in _CALENDAR_CAPTION_TYPES else None
            )
            cal = existing
            cal._source_column_metadata = column_metadata
            await db.flush()
            # Ensure the calendar has at least one alias in this model.
            alias_count = (
                await db.execute(
                    select(func.count()).where(
                        ModelTable.model_id == model_id,
                        ModelTable.calendar_table_id == cal.id,
                    )
                )
            ).scalar() or 0
            if alias_count == 0:
                await _create_calendar_alias(
                    db,
                    model_id=model_id,
                    source_id=source.id,
                    calendar=cal, physical_names=name_variants,
                    alias=body.alias,
                    display_name=body.display_name,
                    include_year_label=calendar_type in _CALENDAR_YEAR_LABEL_TYPES,
                    history_capture=history_capture,
                )
            else:
                # An idempotent Generate reuses every alias already linked to
                # this calendar.  Record the complete pre-write ownership
                # state, not just the first alias used to drive hierarchy
                # generation, so the immediate history undo can restore the
                # exact table metadata without treating it as an unexpected
                # user alias.
                existing_aliases = (
                    await db.execute(
                        select(ModelTable).where(
                            ModelTable.model_id == model_id,
                            ModelTable.calendar_table_id == cal.id,
                        )
                    )
                ).scalars().all()
                history_capture["reused_model_tables"].extend(
                    {
                        "id": str(alias_table.id),
                        "calendar_table_id": (
                            str(alias_table.calendar_table_id)
                            if alias_table.calendar_table_id is not None else None
                        ),
                        "table_type": alias_table.table_type,
                        "alias": getattr(alias_table, "alias", None),
                        "display_name": getattr(alias_table, "display_name", None),
                    }
                    for alias_table in existing_aliases
                )
                existing_alias_ids = {alias_table.id for alias_table in existing_aliases}
                existing_joins = (
                    await db.execute(
                        select(Join).where(
                            Join.model_id == model_id,
                            (Join.left_table_id.in_(existing_alias_ids)
                             | Join.right_table_id.in_(existing_alias_ids)),
                        )
                    )
                ).scalars().all()
                history_capture["reused_join_ids"].extend(
                    str(join.id) for join in existing_joins
                )
        else:
            cal = CalendarTable(
                data_source_id=source.id,
                table_name=qualified_name,
                dialect=dialect,
                date_column=columns.get("date_column"),
                year_column=columns.get("year_column"),
                half_column=columns.get("half_column"),
                quarter_column=columns.get("quarter_column"),
                month_column=columns.get("month_column"),
                week_column=columns.get("week_column"),
                day_column=columns.get("day_column"),
                autocreated=True,
                fiscal_year_start_month=fiscal_start,
                calendar_type=calendar_type,
                retail_week_pattern=pattern,
                year_caption_column=(
                    _CALENDAR_YEAR_LABEL_COLUMN if calendar_type in _CALENDAR_CAPTION_TYPES else None
                ),
            )
            cal._source_column_metadata = column_metadata
            db.add(cal)
            await db.flush()
            await _create_calendar_alias(
                db,
                model_id=model_id,
                source_id=source.id,
                calendar=cal, physical_names=name_variants,
                alias=body.alias,
                display_name=body.display_name,
                include_year_label=calendar_type in _CALENDAR_YEAR_LABEL_TYPES,
                history_capture=history_capture,
            )

        if existing is not None and alias_count and (body.alias or body.display_name):
            await _create_calendar_alias(
                db, model_id=model_id, source_id=source.id, calendar=cal, physical_names=name_variants,
                alias=body.alias, display_name=body.display_name,
                include_year_label=calendar_type in _CALENDAR_YEAR_LABEL_TYPES,
                history_capture=history_capture,
            )

        if calendar_type in _CALENDAR_YEAR_LABEL_TYPES:
            await _ensure_calendar_alias_year_labels(
                db,
                model_id=model_id,
                calendar_id=cal.id,
                calendar_type=calendar_type,
                history_capture=history_capture,
            )
            await db.flush()

        # Capture dependencies before pruning obsolete levels and companion
        # dimensions; those old grain names must stop serving as well.
        await _invalidate_time_grained_aggregates(
            db, model_id=model_id, calendar_table_id=cal.id,
        )
        removed_levels: list[str] = []
        obsolete_columns: list[ModelColumn] = []
        if old_mappings is not None:
            # Bug-11690: the rebuilt table has the generated column names. Every
            # alias advertises them and generated hierarchies move onto them,
            # including the year caption, before captions are reconciled.
            await _reconcile_calendar_remap(
                db, project_id=project_id, model_id=model_id, calendar=cal, old_mappings=old_mappings,
                old_caption=old_caption, history_capture=history_capture, rebuilding=True,
            )
            removed_levels = await prune_generated_calendar_levels(
                db, model_id=model_id, calendar_table_id=cal.id,
                retained_column_names=_generated_calendar_column_names(calendar_type),
            )
            obsolete_columns = await _refuse_dropped_column_references(
                db, project_id=project_id, model_id=model_id, calendar=cal,
            )

        # Stage and validate the metadata removal before destructive source DDL.
        # It becomes durable only after the physical rebuild succeeds; DDL
        # failure rolls this transaction back along with the hierarchy changes.
        pruned_columns = [f"{column.model_table_id}.{column.column_name}" for column in obsolete_columns]
        for column in obsolete_columns:
            await db.delete(column)
        await db.flush()

        # Register only. The modeller chooses date columns and this calendar
        # in the existing association/batch workflow before any use is created.
        auto_created_aliases: list[str] = []
        try:
            await reconcile_generated_calendar_captions(
                db, model_id=model_id, calendar_table_id=cal.id,
                calendar_type=calendar_type,
                caption_column_name=cal.year_caption_column,
                history_capture=history_capture,
            )
        except HTTPException:
            await db.rollback()
            raise
        except Exception as exc:
            await db.rollback()
            raise HTTPException(status_code=500, detail=(
                "Calendar metadata reconciliation failed; "
                + _calendar_unchanged_text(prebuilt)
            )) from exc

        # Read only the previous generation's bounded summary, before the
        # irreversible source rebuild. JSON-path projections avoid loading any
        # historical chain from the generated_metadata document.
        previous_period_provenance = None
        if not history_capture["calendar_created"]:
            metadata = CalendarHistoryProvenance.generated_metadata
            try:
                prior = (await db.execute(
                    select(
                        CalendarHistoryProvenance.id,
                        metadata["source_period_provenance"]["after_definition"].astext,
                        metadata["source_period_provenance"]["requested_start_date"].astext,
                        metadata["source_period_provenance"]["requested_end_date"].astext,
                    )
                    .where(
                        CalendarHistoryProvenance.model_id == model_id,
                        CalendarHistoryProvenance.calendar_id == cal.id,
                    )
                    .order_by(
                        CalendarHistoryProvenance.created_at.desc(),
                        CalendarHistoryProvenance.id.desc(),
                    )
                    .limit(1)
                )).first()
            except Exception as exc:
                await db.rollback()
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=(
                        "Calendar history could not be prepared; "
                        + _calendar_unchanged_text(prebuilt)
                    ),
                ) from exc
            if prior is not None and prior[1] is not None:
                try:
                    previous_period_provenance = {
                        "history_id": str(prior[0]),
                        "after_definition": json.loads(prior[1]),
                        "requested_start_date": prior[2],
                        "requested_end_date": prior[3],
                    }
                except (TypeError, ValueError):
                    # Undo will refuse when the prior physical state cannot be
                    # proven from a bounded legacy summary.
                    previous_period_provenance = None

        # Bug-13236: every metadata check and refusal above ran in this
        # transaction. The check phase stops here, before any source change,
        # rolls back and asks for the build; the attach phase continues.
        if prebuilt is None:
            await db.rollback()
            raise CalendarBuildRequired(plan, frozen_connection)

        # A range-only Generate must also obsolete older automatic requests,
        # even when every mapped field has retained the same value.
        cal.updated_at = func.clock_timestamp()
        history_token = uuid4()
        db.add(CalendarHistoryProvenance(
            token=history_token,
            model_id=model_id,
            data_source_id=source.id,
            calendar_id=cal.id,
            physical_table=qualified_name,
            created_at=func.clock_timestamp(),
            generated_metadata={
                "dialect": dialect,
                "calendar_type": calendar_type,
                "retail_week_pattern": pattern,
                "year_caption_column": cal.year_caption_column,
                **{name: getattr(cal, name) for name in _CALENDAR_COLUMN_FIELDS},
                "auto_created_aliases": auto_created_aliases,
                "calendar_created": history_capture["calendar_created"],
                "calendar_before": history_capture["calendar_before"],
                "companion_aliases": history_capture.get("companion_aliases", {}),
                "calendar_after": {name: getattr(cal, name) for name in _CALENDAR_DEFINITION_FIELDS},
                "source_period_provenance": {
                    "physical_rebuild": True,
                    "before_definition": history_capture["calendar_before"],
                    "after_definition": {
                        "calendar_type": calendar_type,
                        "retail_week_pattern": pattern,
                        **{name: getattr(cal, name) for name in _CALENDAR_COLUMN_FIELDS},
                        "fiscal_year_start_month": cal.fiscal_year_start_month,
                        "fiscal_year_label_format": year_label_format,
                    },
                    "previous_period": previous_period_provenance,
                    "requested_start_date": str(body.start_date),
                    "requested_end_date": str(body.end_date),
                },
                **{
                    key: [str(value) for value in history_capture[key]]
                    for key in (
                        "generated_model_table_ids", "generated_hierarchy_ids",
                        "generated_join_ids", "generated_uda_ids",
                        "generated_dimension_ids", "generated_level_attribute_ids",
                    )
                },
                "dimension_source_columns": history_capture["dimension_source_columns"],
                "hierarchy_level_keys": history_capture["hierarchy_level_keys"],
                "hierarchy_level_attributes": history_capture["hierarchy_level_attributes"],
                "hierarchy_date_configs": history_capture["hierarchy_date_configs"],
                "hierarchy_fiscal_starts": history_capture["hierarchy_fiscal_starts"],
                "join_right_columns": history_capture["join_right_columns"],
                "calendar_alias_columns": history_capture["calendar_alias_columns"],
                "reused_model_tables": history_capture["reused_model_tables"],
                "model_tables_after": await _calendar_table_after_images(db, model_id, history_capture),
                "reused_join_ids": history_capture["reused_join_ids"],
                "pruned_hierarchy_levels": removed_levels,
                "pruned_model_columns": pruned_columns,
            },
        ))
        await db.flush()

        try:
            if commit:
                await db.commit()
        except Exception as exc:
            # Narrow window: the source DDL succeeded but the metadata commit
            # failed. Surface it explicitly rather than claiming a clean rollback
            # — the operator must reconcile by re-running Generate (idempotent).
            await db.rollback()
            logger.error(
                "Calendar auto-create: source DDL applied but metadata commit "
                "failed for model %s calendar %s: %s",
                model_id, qualified_name, exc, exc_info=True,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=(
                    "The source calendar table was rebuilt, but saving the model "
                    "metadata failed. Re-run Generate (it is idempotent) to "
                    "reconcile the metadata with the source."
                ),
            ) from exc
        await db.refresh(cal)

        resp = CalendarTableResponse.model_validate(cal)
        resp.auto_created_aliases = auto_created_aliases
        resp.history_provenance = {"token": str(history_token)}
        changed = (
            _period_math_change_text(old_type, calendar_type, old_month, fiscal_start)
            if existing is not None else ""
        )
        if existing is not None and old_type == calendar_type == "retail_445" and (
            (old_pattern or DEFAULT_RETAIL_WEEK_PATTERN) != (pattern or DEFAULT_RETAIL_WEEK_PATTERN)
        ):
            changed = "The retail week pattern changed."
        if changed:
            # Bug-11689 / Bug-11691: the owner-required warning, as on the edit
            # and Bind existing paths.
            resp.warnings = [f"{changed} {_INCOMPATIBLE_UNTIL_REMAPPED}"]
            if (old_type or "standard") != calendar_type:
                resp.warnings.extend(await _old_type_hierarchy_warnings(
                    db, model_id=model_id, calendar=cal, old_type=old_type,
                ))
        if removed_levels:
            resp.warnings.append(
                "Removed generated hierarchy levels that the new calendar type "
                f"does not supply: {', '.join(removed_levels)}. {_INCOMPATIBLE_UNTIL_REMAPPED}"
            )
        return resp


# ---------------------------------------------------------------------------
# POST /bind — register an existing physical calendar table
# ---------------------------------------------------------------------------


@router.post(
    "/bind",
    response_model=CalendarTableResponse,
    dependencies=[require_role("modeler")],
)
async def bind_calendar(
    request: Request,
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    body: CalendarBindRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> CalendarTableResponse:
    # Bug-13236: a period-math change rebuilds the table between two passes.
    return await run_with_calendar_build(
        lambda prebuilt: _bind_calendar(
            request, project_id, model_id, source_id, body, current_user, prebuilt=prebuilt,
        ),
        _calendar_script_runner(current_user.tenant_id),
        guard=partial(_guard_calendar_build, current_user.tenant_id),
    )


async def _bind_calendar(
    request: Request,
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    body: CalendarBindRequest,
    current_user: CurrentUser,
    *,
    prebuilt: CalendarPlan | None = None,
) -> CalendarTableResponse:
    _validate_table_name(body.table_name)  # Bug-7206
    bearer = _extract_bearer(request)

    async for db in get_tenant_db(current_user.tenant_id):
        # Bug-7982 completion round: like auto_create_calendar, this lock is
        # held across source verification reads (_verify_table_exists /
        # _verify_calendar_columns — network I/O). `acquire_model_definition_lock`'s
        # `lock_timeout` bounds how long any OTHER writer waits on this model's
        # lock if those reads are slow.
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        source, connection = await _load_source_with_connection(db, source_id, model_id, project_id=project_id)
        dialect = body.dialect or _normalise_dialect(connection.connection_type)
        if dialect not in CALENDAR_DIALECTS:
            raise HTTPException(status_code=400, detail=f"Unsupported dialect {dialect!r}")
        calendar_type = _validate_calendar_type(body.calendar_type)
        if not (body.date_column or body.year_column):
            raise HTTPException(
                status_code=400,
                detail="At least one of date_column or year_column must be provided",
            )

        pattern = _retail_pattern(calendar_type, getattr(body, "retail_week_pattern", None))
        qualified_name = qualify_physical_name(body.table_name, connection, source)
        provenance = None
        if getattr(body, "history_provenance", None):
            try:
                provenance_token = UUID(body.history_provenance)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail="Invalid calendar history provenance.") from exc
            provenance = (await db.execute(
                select(CalendarHistoryProvenance).where(
                    CalendarHistoryProvenance.token == provenance_token,
                    CalendarHistoryProvenance.generated_metadata["unregistered"].astext.is_(None),
                    CalendarHistoryProvenance.model_id == model_id,
                    CalendarHistoryProvenance.data_source_id == source.id,
                )
            )).scalar_one_or_none()
            if provenance is None or provenance.calendar_id is not None:
                raise HTTPException(status_code=409, detail="Calendar history provenance is not valid for redo.")
            if qualify_physical_name(provenance.physical_table, connection, source) != qualified_name:
                raise HTTPException(status_code=409, detail="Calendar history provenance does not match this physical table.")
            expected = (provenance.generated_metadata or {}).get("calendar_after")
            actual = {
                "dialect": dialect, "calendar_type": calendar_type,
                "retail_week_pattern": pattern,
                "fiscal_year_start_month": body.fiscal_year_start_month,
                "year_caption_column": (body.year_caption_column or "").strip() or None,
                **{name: getattr(body, name) for name in _CALENDAR_COLUMN_FIELDS},
            }
            if isinstance(expected, dict):
                expected = {"retail_week_pattern": None, **expected}
            if not isinstance(expected, dict) or any(
                field not in expected or expected[field] != value for field, value in actual.items()
            ):
                raise HTTPException(status_code=409, detail="Calendar history provenance metadata mismatch.")
        await _verify_table_exists(
            qualified_name, connection,
            model_id=model_id, source_id=source.id, bearer=bearer,
        )
        caption_column = (body.year_caption_column or "").strip() or None
        _validate_year_caption_mapping(calendar_type, caption_column, {
            field: getattr(body, field) for field in _CALENDAR_COLUMN_FIELDS
        })
        if prebuilt is not None and "verified_columns" in prebuilt.carried:
            # Bug-13236: verified in the check phase, before the table was rebuilt.
            source_metadata = prebuilt.carried["verified_columns"]
        else:
            source_metadata = await _verify_calendar_columns(
                qualified_name, connection,
                model_id=model_id, source_id=source.id, bearer=bearer,
                column_mappings={
                    **{field: getattr(body, field) for field in _CALENDAR_COLUMN_FIELDS},
                    "year_caption_column": caption_column,
                },
            )
        include_year_label = caption_column is not None

        history_capture = None
        if provenance is not None:
            recorded = provenance.generated_metadata or {}
            history_capture = {
                "calendar_created": recorded.get("calendar_created", True),
                "calendar_before": recorded.get("calendar_before"),
                "generated_model_table_ids": [],
                "generated_hierarchy_ids": [],
                "generated_join_ids": [],
                "generated_uda_ids": [],
                "generated_dimension_ids": [],
                "generated_level_attribute_ids": [],
                "dimension_source_columns": [],
                "hierarchy_level_keys": [],
                "hierarchy_level_attributes": [],
                "hierarchy_date_configs": [],
                "hierarchy_fiscal_starts": [],
                "join_right_columns": [],
                "calendar_alias_columns": [],
                "reused_model_tables": [],
                "reused_join_ids": [],
            }

        # Idempotent: if a CalendarTable for this (source, table_name) already
        # exists, update its column mappings rather than creating a duplicate.
        # BigQuery discovery can store dataset.table while a manual bind sends
        # project.dataset.table; treat those as the same source table.
        name_variants = _calendar_name_variants(qualified_name, connection, source)
        existing = (
            await db.execute(
                select(CalendarTable).where(
                    CalendarTable.data_source_id == source.id,
                    CalendarTable.table_name.in_(name_variants),
                )
            )
        ).scalar_one_or_none()

        if provenance is not None:
            redo_state = (provenance.generated_metadata or {}).get("redo_state")
            legacy_table_ids = isinstance(redo_state, dict) and any(
                isinstance(row, dict) and isinstance(row.get("id"), str)
                and row["id"].startswith("history:") and row["id"].rsplit(":", 1)[-1].isdigit()
                for row in redo_state.get("model_tables", [])
            )
            current_state = await _calendar_redo_state(
                db, model_id=model_id, source_id=source.id, calendar=existing,
                physical_names=name_variants,
                legacy_table_ids=legacy_table_ids,
            )
            if isinstance(redo_state, dict) and "schema_version" not in redo_state:
                current_state.pop("schema_version", None)
            if isinstance(redo_state, dict) and isinstance(redo_state.get("definition"), dict):
                redo_state = {**redo_state, "definition": {"retail_week_pattern": None, **redo_state["definition"]}}
            if not isinstance(redo_state, dict) or redo_state != current_state:
                raise HTTPException(status_code=409, detail=(
                    "Calendar history redo found a later registration edit or generation; "
                    "refusing to overwrite the current calendar state."
                ))
            try:
                # A source write can commit before Generate attaches its metadata.
                # Redo checks the current keys before applying its own mapping.
                await verify_calendar_period_storage(
                    db, connection, qualified_name, actual, source_metadata, tenant_id=current_user.tenant_id,
                    max_days=_MAX_CALENDAR_SPAN_DAYS + 1,
                )
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=(
                    "Calendar history redo found a later registration edit or generation; "
                    "the current calendar period values do not match this history entry."
                )) from exc

        old_caption = _declared_year_caption(existing) if existing is not None else None
        old_mappings = None
        old_type = old_month = None
        period_math_changed = False
        if existing is not None:
            if provenance is None and existing.calendar_type == calendar_type == "retail_445":
                saved_pattern = getattr(existing, "retail_week_pattern", None)
                if existing.autocreated and pattern not in (None, saved_pattern or DEFAULT_RETAIL_WEEK_PATTERN):
                    raise HTTPException(status_code=409, detail=(
                        "This generated calendar uses a different retail week pattern. "
                        "Use Generate new to change the pattern."
                    ))
                if existing.autocreated or pattern is None:
                    pattern = saved_pattern
            rebuilding = provenance is None and bool(_period_math_change_text(
                existing.calendar_type, calendar_type,
                existing.fiscal_year_start_month, body.fiscal_year_start_month,
            ))
            mappings = {field: getattr(body, field) for field in _CALENDAR_COLUMN_FIELDS}
            if rebuilding:
                _require_bound_calendar_rebuild_confirmation(existing, confirmed=body.confirm_rebuild)
            else:
                await _verify_fiscal_calendar_remap(
                    db, model_id=model_id, calendar=existing, source=source, connection=connection,
                    calendar_type=calendar_type, fiscal_start=body.fiscal_year_start_month,
                    mappings=mappings, source_metadata=source_metadata, bearer=bearer,
                )
            old_mappings = {field: getattr(existing, field, None) for field in _CALENDAR_COLUMN_FIELDS}
            period_math_changed = _calendar_period_math_changed(existing, {
                "calendar_type": calendar_type,
                "fiscal_year_start_month": body.fiscal_year_start_month,
                **mappings,
            })
            if provenance is None:
                old_type = existing.calendar_type
                old_month = existing.fiscal_year_start_month
            existing.dialect = dialect
            existing.date_column = body.date_column
            existing.year_column = body.year_column
            existing.half_column = body.half_column
            existing.quarter_column = body.quarter_column
            existing.month_column = body.month_column
            existing.week_column = body.week_column
            existing.day_column = body.day_column
            # Bug-11691: binding again does not change who built the physical
            # table; a generated table stays generated.
            existing.autocreated = bool(existing.autocreated) or provenance is not None
            existing.fiscal_year_start_month = body.fiscal_year_start_month
            existing.calendar_type = calendar_type
            existing.retail_week_pattern = pattern
            existing.year_caption_column = caption_column
            cal = existing
            cal._source_column_metadata = source_metadata
            await db.flush()
            alias_count = (
                await db.execute(
                    select(func.count()).where(
                        ModelTable.model_id == model_id,
                        ModelTable.calendar_table_id == cal.id,
                    )
                )
            ).scalar() or 0
            if alias_count == 0:
                await _create_calendar_alias(
                    db,
                    model_id=model_id,
                    source_id=source.id,
                    calendar=cal, physical_names=name_variants,
                    alias=body.alias,
                    display_name=body.display_name,
                    include_year_label=include_year_label,
                    caption_column=caption_column or _CALENDAR_YEAR_LABEL_COLUMN,
                    history_capture=history_capture,
                )
            else:
                existing_aliases = list((await db.execute(
                    select(ModelTable).where(
                        ModelTable.model_id == model_id,
                        ModelTable.calendar_table_id == cal.id,
                    )
                )).scalars().all())
                if not existing_aliases:
                    raise HTTPException(
                        status_code=409,
                        detail="Calendar alias disappeared while binding history.",
                    )
                if history_capture is not None:
                    # A redo of an existing-calendar Generate must carry the
                    # same pre-existing aliases into the next undo record.
                    # Otherwise the second undo would classify those unchanged
                    # aliases as post-history dependencies and refuse itself.
                    history_capture["reused_model_tables"].extend(
                        {
                            "id": str(alias_table.id),
                            "calendar_table_id": (
                                str(alias_table.calendar_table_id)
                                if alias_table.calendar_table_id is not None else None
                            ),
                            "table_type": alias_table.table_type,
                            "alias": getattr(alias_table, "alias", None),
                            "display_name": getattr(alias_table, "display_name", None),
                        }
                        for alias_table in existing_aliases
                    )
                    existing_alias_ids = {alias_table.id for alias_table in existing_aliases}
                    existing_joins = (
                        await db.execute(
                            select(Join).where(
                                Join.model_id == model_id,
                                (Join.left_table_id.in_(existing_alias_ids)
                                 | Join.right_table_id.in_(existing_alias_ids)),
                            )
                        )
                    ).scalars().all()
                    history_capture["reused_join_ids"].extend(
                        str(join.id) for join in existing_joins
                    )
        else:
            cal = CalendarTable(
                # Preserve history identity when its creation is replayed, so
                # subsequent undone entries still target the same registration.
                id=UUID(provenance.generated_metadata["calendar_id_before_undo"]) if provenance else uuid4(),
                data_source_id=source.id,
                table_name=qualified_name,
                dialect=dialect,
                date_column=body.date_column,
                year_column=body.year_column,
                half_column=body.half_column,
                quarter_column=body.quarter_column,
                month_column=body.month_column,
                week_column=body.week_column,
                day_column=body.day_column,
                autocreated=provenance is not None,
                fiscal_year_start_month=body.fiscal_year_start_month,
                calendar_type=calendar_type,
                retail_week_pattern=pattern,
                year_caption_column=caption_column,
            )
            cal._source_column_metadata = source_metadata
            db.add(cal)
            await db.flush()
            await _create_calendar_alias(
                db,
                model_id=model_id,
                source_id=source.id,
                calendar=cal, physical_names=name_variants,
                alias=body.alias,
                display_name=body.display_name,
                include_year_label=include_year_label,
                caption_column=caption_column or _CALENDAR_YEAR_LABEL_COLUMN,
                history_capture=history_capture,
            )
        if existing is not None and alias_count and (body.alias or body.display_name):
            await _create_calendar_alias(
                db, model_id=model_id, source_id=source.id, calendar=cal, physical_names=name_variants,
                alias=body.alias, display_name=body.display_name,
                include_year_label=include_year_label,
                caption_column=caption_column or _CALENDAR_YEAR_LABEL_COLUMN,
                history_capture=history_capture,
            )
        if calendar_type in _CALENDAR_CAPTION_TYPES:
            await _ensure_calendar_alias_year_labels(
                db,
                model_id=model_id,
                calendar_id=cal.id,
                calendar_type=calendar_type,
                include_year_label=include_year_label,
                caption_column=caption_column or _CALENDAR_YEAR_LABEL_COLUMN,
                history_capture=history_capture,
            )
            await db.flush()

        if existing is not None:
            # Bug-11637: re-binding a registration reconciles its model
            # metadata exactly as an edit does (Bug-11594 / Bug-11597 /
            # Bug-11688). History redo must replay that reconciliation too,
            # recording the same complete inverse for the next Undo.
            await _reconcile_calendar_remap(
                db, project_id=project_id, model_id=model_id, calendar=cal, old_mappings=old_mappings,
                old_caption=old_caption, history_capture=history_capture,
                rebuilding=bool(_period_math_change_text(
                    old_type, cal.calendar_type, old_month, cal.fiscal_year_start_month,
                )),
            )
            if period_math_changed and provenance is None:
                # Bug-11687: same invalidation boundary as the calendar edit.
                await _invalidate_time_grained_aggregates(db, model_id=model_id, calendar_table_id=cal.id)

        auto_created_aliases: list[str] = []
        try:
            await reconcile_generated_calendar_captions(
                db, model_id=model_id, calendar_table_id=cal.id,
                calendar_type=calendar_type, caption_column_name=caption_column,
                history_capture=history_capture,
                companion_aliases=(provenance.generated_metadata or {}).get("companion_aliases") if provenance else None,
            )
        except HTTPException:
            await db.rollback()
            raise
        except Exception as exc:
            await db.rollback()
            raise HTTPException(status_code=500, detail=(
                "Calendar metadata reconciliation failed; the calendar changes "
                "were rolled back."
            )) from exc

        if provenance is not None and all(
            key in (provenance.generated_metadata or {})
            for key in (
                "calendar_created", "generated_model_table_ids",
                "generated_hierarchy_ids", "generated_join_ids",
                "generated_uda_ids", "generated_dimension_ids",
                "reused_model_tables",
            )
        ):
            # Redo restores the generated serving metadata and must use the
            # same aggregate invalidation boundary as the original create and
            # the metadata-only undo.
            await _invalidate_time_grained_aggregates(db, model_id=model_id, calendar_table_id=cal.id)

        if provenance is not None:
            provenance.calendar_id = cal.id
            provenance.generated_metadata = {
                **provenance.generated_metadata,
                "companion_aliases": history_capture.get("companion_aliases", {}),
                "calendar_after": {name: getattr(cal, name) for name in _CALENDAR_DEFINITION_FIELDS},
                "auto_created_aliases": auto_created_aliases,
                **{
                    key: [str(value) for value in history_capture[key]]
                    for key in (
                        "generated_model_table_ids", "generated_hierarchy_ids",
                        "generated_join_ids", "generated_uda_ids",
                        "generated_dimension_ids", "generated_level_attribute_ids",
                    )
                },
                "dimension_source_columns": history_capture["dimension_source_columns"],
                "hierarchy_level_keys": history_capture["hierarchy_level_keys"],
                "hierarchy_level_attributes": history_capture["hierarchy_level_attributes"],
                "hierarchy_date_configs": history_capture["hierarchy_date_configs"],
                "hierarchy_fiscal_starts": history_capture["hierarchy_fiscal_starts"],
                "join_right_columns": history_capture["join_right_columns"],
                "calendar_alias_columns": history_capture["calendar_alias_columns"],
                "reused_model_tables": history_capture["reused_model_tables"],
                "model_tables_after": await _calendar_table_after_images(db, model_id, history_capture),
                "reused_join_ids": history_capture["reused_join_ids"],
            }
        await db.flush()
        await db.refresh(cal)
        warnings: list[str] = []
        if old_month is not None:
            try:
                warnings = await _follow_period_math_change(
                    db, project_id=project_id, model_id=model_id, source=source,
                    calendar=cal, connection=connection, old_type=old_type, old_month=old_month,
                    bearer=bearer, current_user=current_user,
                    confirm_rebuild=body.confirm_rebuild, prebuilt=prebuilt,
                )
            except CalendarBuildRequired as needed:
                needed.plan.carried["verified_columns"] = source_metadata
                raise
        await db.commit()
        await db.refresh(cal)

        resp = CalendarTableResponse.model_validate(cal)
        resp.auto_created_aliases = auto_created_aliases
        resp.warnings = warnings
        if provenance is not None:
            resp.history_provenance = {"token": str(provenance.token)}
        return resp


# ---------------------------------------------------------------------------
# GET /{calendar_id}/coverage — fact-vs-calendar date-range validation
# (F-016-23, architecture_multi-calendar.md near-term item #1)
# ---------------------------------------------------------------------------


def _build_minmax_sql(connector: str, *, table_name: str, date_col: str) -> str:
    """MIN/MAX of a date column, canonical-PG then transpiled to the source
    dialect. All identifiers are connector-quoted; no raw interpolation of
    table/column names beyond the quoter (the inputs are model-defined names,
    not user free-text)."""
    from shared.connector_qualify import (
        quote_table_ref,
        transpile_preview_sql,
    )

    pg_table = quote_table_ref("postgresql", table_name)
    pg_col = safe_ident(date_col)
    canonical = (
        f"SELECT MIN({pg_col}) AS lo, MAX({pg_col}) AS hi FROM {pg_table}"
    )
    return transpile_preview_sql(connector, canonical)


def _build_gap_count_sql(
    connector: str,
    *,
    table_name: str,
    date_col: str,
    range_lo: str,
    range_hi: str,
) -> str:
    """Bug-7197: count distinct dates in the calendar between two date
    boundaries.  By comparing this count to the expected number of days in
    the range we can detect interior gaps (missing dates within the range
    that MIN/MAX alone cannot see).

    All identifiers and literals are quoted by ``shared.connector_qualify``;
    dates are passed as CAST expressions to avoid dialect-specific date syntax
    (sqlglot transpiles the canonical PG ``CAST('...' AS DATE)`` to the target
    dialect)."""
    from shared.connector_qualify import (
        quote_literal,
        quote_table_ref,
        transpile_preview_sql,
    )

    pg_table = quote_table_ref("postgresql", table_name)
    pg_col = f"CAST({safe_ident(date_col)} AS DATE)"
    lo, hi = quote_literal("postgresql", range_lo), quote_literal("postgresql", range_hi)
    canonical = (
        f"SELECT COUNT(DISTINCT {pg_col}) AS cnt "
        f"FROM {pg_table} "
        f"WHERE {pg_col} >= CAST({lo} AS DATE) "
        f"AND {pg_col} <= CAST({hi} AS DATE)"
    )
    return transpile_preview_sql(connector, canonical)


# Bug-9900: minimum project role for the calendar coverage probe. The probes
# read the PHYSICAL source tables through the query-router
# ``/introspect/batch`` route, which applies no persona, no column-level
# security and no row-level security. Like the table preview (Bug-9896, audit
# row A38, decision 4.4c) it is therefore a MODELLING surface, not a data
# surface, and is gated at modeller-or-above. ``forbid_embed_user`` stays: an
# embed token is never a modeller.
COVERAGE_MIN_ROLE = PROJECT_MODELER_ROLE


async def _resolve_model_bound_fact(
    db, *, project_id: UUID, model_id: UUID, source_id: UUID,
    fact_table_id: UUID, fact_date_column_id: UUID,
) -> tuple[ModelTable, ModelColumn]:
    """Resolve the selected table and its date column within the model source."""
    row = (await db.execute(
        scoped_select(ModelTable, model_id=model_id, project_id=project_id)
        .join(ModelColumn, ModelColumn.model_table_id == ModelTable.id)
        .add_columns(ModelColumn)
        .where(
            ModelTable.id == fact_table_id,
            ModelTable.source_id == source_id,
            ModelColumn.id == fact_date_column_id,
            ModelColumn.drift_removed.is_(False),
        )
    )).one_or_none()
    if row is None:
        raise HTTPException(
            status_code=422,
            detail="Select a table and one of its current columns in this model source.",
        )
    return row[0], row[1]


def _calendar_probe_row(results, key: str, label: str) -> dict:
    rows, _, error = results.get(key, ([], [], None))
    if error:
        raise ValueError(f"{label} query failed. {error}")
    if len(rows) != 1:
        raise ValueError(f"{label} query returned no usable result.")
    # These aliases are service-owned. Drivers can fold their casing.
    return {name.casefold(): value for name, value in rows[0].items()}


def _coverage_range(results, key: str) -> tuple[object, object]:
    label = "Calendar range" if key == "cal" else "Fact date range"
    row = _calendar_probe_row(results, key, label)
    if not {"lo", "hi"} <= row.keys():
        raise ValueError(f"{label} query returned no usable result.")
    return row["lo"], row["hi"]


def _coverage_date(value: object, *, integer_key: bool = False) -> date:
    text = str(value).strip()
    if integer_key:
        if len(text) == 8 and text.isascii() and text.isdecimal():
            return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
        raise ValueError("Expected an integer date key in YYYYMMDD format.")
    # Read the date part of DATE and TIMESTAMP values without applying the
    # model-service host's time zone.
    return datetime.strptime(text[:10], "%Y-%m-%d").date()


def _build_unmatched_integer_keys_sql(
    connector: str, *, fact_table: str, fact_column: str, calendar_table: str, calendar_column: str,
) -> str:
    """Ask the source whether any non-null fact key lacks a calendar date."""
    fact_ref = quote_table_ref("postgresql", fact_table)
    calendar_ref = quote_table_ref("postgresql", calendar_table)
    fact_key = f"f.{safe_ident(fact_column)}"
    calendar_day = f"CAST(c.{safe_ident(calendar_column)} AS DATE)"
    # Encode the known calendar date as YYYYMMDD. Casting arbitrary fact keys
    # to dates could fail or normalize an invalid key to a different day.
    calendar_key = (
        f"EXTRACT(YEAR FROM {calendar_day}) * 10000 + "
        f"EXTRACT(MONTH FROM {calendar_day}) * 100 + EXTRACT(DAY FROM {calendar_day})"
    )
    canonical = (
        f"SELECT CASE WHEN EXISTS (SELECT 1 FROM {fact_ref} AS f "
        f"WHERE {fact_key} IS NOT NULL AND NOT EXISTS ("
        f"SELECT 1 FROM {calendar_ref} AS c WHERE {fact_key} = {calendar_key}"
        ")) THEN 1 ELSE 0 END AS has_unmatched"
    )
    return transpile_preview_sql(connector, canonical)


@router.get(
    "/{calendar_id}/coverage",
    response_model=CalendarCoverageResponse,
    dependencies=[require_role(COVERAGE_MIN_ROLE)],
)
async def check_calendar_coverage(
    request: Request,
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    calendar_id: UUID,
    fact_table_id: UUID,
    fact_date_column_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> CalendarCoverageResponse:
    """Compare source dates through the modeller-only introspection route."""
    bearer = _extract_bearer(request)
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        source, connection = await _load_source_with_connection(db, source_id, model_id, project_id=project_id)
        cal = await load_scoped_record(db, CalendarTable, calendar_id, data_source_id=source_id)
        if cal is None:
            raise HTTPException(status_code=404, detail="Calendar not found")

        fact_table, fact_column = await _resolve_model_bound_fact(
            db, project_id=project_id, model_id=model_id, source_id=source_id,
            fact_table_id=fact_table_id, fact_date_column_id=fact_date_column_id,
        )
        report = CalendarCoverageResponse(covered=None)
        if not cal.date_column:
            report.warning = "This calendar has no mapped date column."
            return report
        integer_key = is_integer_type(fact_column.data_type)
        effective = resolve_source_scalar_type(fact_column.data_type, connection.connection_type)
        if not integer_key and not is_date_anchor_type(effective):
            report.warning = "Select a date, timestamp or integer YYYYMMDD fact column."
            return report

        connector = normalize_connection_type((connection.connection_type or "").lower())
        cal_qualified = qualify_physical_name(cal.table_name, connection, source)
        cal_column = cal.date_column
        fact_qualified = qualify_physical_name(fact_table.physical_name, connection, source)
        fact_column_name = fact_column.column_name

        async def probe(queries):
            return await _introspect_batch_via_router(
                str(model_id), queries, bearer, source_id=str(source_id),
            )

        try:
            results = await probe([
                ("cal", _build_minmax_sql(connector, table_name=cal_qualified, date_col=cal_column)),
                ("fact", _build_minmax_sql(connector, table_name=fact_qualified, date_col=fact_column_name)),
            ])
            cal_lo, cal_hi = _coverage_range(results, "cal")
            fact_lo, fact_hi = _coverage_range(results, "fact")
            if (cal_lo is None) != (cal_hi is None) or (fact_lo is None) != (fact_hi is None):
                raise ValueError("The source returned an incomplete date range.")

            if cal_lo is not None:
                cal_lo_d, cal_hi_d = _coverage_date(cal_lo), _coverage_date(cal_hi)
                report.calendar_min, report.calendar_max = cal_lo_d.isoformat(), cal_hi_d.isoformat()
            if fact_lo is None:
                report.covered = True
                return report
            try:
                fact_lo_d = _coverage_date(fact_lo, integer_key=integer_key)
                fact_hi_d = _coverage_date(fact_hi, integer_key=integer_key)
            except ValueError as exc:
                raise ValueError("The fact range contains an invalid date boundary.") from exc
            fact_lo, fact_hi = fact_lo_d.isoformat(), fact_hi_d.isoformat()
            report.fact_min, report.fact_max = fact_lo, fact_hi
            if cal_lo is None:
                report.covered = False
                report.warning = "The calendar contains no dates to cover the fact date range."
                return report
            cal_lo, cal_hi = report.calendar_min, report.calendar_max
            below, above = fact_lo_d < cal_lo_d, fact_hi_d > cal_hi_d
            if cal_lo_d > cal_hi_d or fact_lo_d > fact_hi_d:
                raise ValueError("The source returned inconsistent date boundaries.")
            overlap_lo = max(cal_lo_d, fact_lo_d)
            overlap_hi = min(cal_hi_d, fact_hi_d)
        except httpx.RequestError:
            report.warning = "The calendar coverage probe could not reach the source."
            return report
        except HTTPException as exc:
            if exc.status_code in (401, 403):
                raise
            report.warning = str(exc.detail)
            return report
        except (ValueError, SqlglotError) as exc:
            report.warning = str(exc)
            return report

        boundary_gap = below or above
        interior_gap = None
        cal_date_count = None
        expected_date_count = None
        if overlap_lo <= overlap_hi:
            expected_days = (overlap_hi - overlap_lo).days + 1
            try:
                gap_results = await probe([("gap", _build_gap_count_sql(
                    connector, table_name=cal_qualified, date_col=cal_column,
                    range_lo=overlap_lo.isoformat(), range_hi=overlap_hi.isoformat(),
                ))])
                raw_count = _calendar_probe_row(gap_results, "gap", "Calendar continuity").get("cnt")
                if not str(raw_count).isascii() or not str(raw_count).isdecimal():
                    raise ValueError("The calendar continuity query returned no usable count.")
                actual_count = int(raw_count)
                if actual_count > expected_days:
                    raise ValueError("The calendar continuity query returned an invalid count.")
                cal_date_count, expected_date_count = actual_count, expected_days
                interior_gap = actual_count < expected_days
                if not (boundary_gap or interior_gap):
                    if integer_key:
                        key_results = await probe([("integer_keys", _build_unmatched_integer_keys_sql(
                            connector, fact_table=fact_qualified, fact_column=fact_column_name,
                            calendar_table=cal_qualified, calendar_column=cal_column,
                        ))])
                        key_row = _calendar_probe_row(key_results, "integer_keys", "Integer fact key")
                        has_unmatched = str(key_row.get("has_unmatched"))
                        if has_unmatched not in ("0", "1"):
                            raise ValueError("The integer fact key check returned no usable result.")
                        report.covered = has_unmatched == "0"
                        if not report.covered:
                            report.warning = "Some integer YYYYMMDD fact keys have no matching calendar date."
                    else:
                        report.covered = True
            except httpx.RequestError:
                report.warning = "The calendar coverage probe could not reach the source."
            except HTTPException as exc:
                if exc.status_code in (401, 403):
                    raise
                report.warning = str(exc.detail)
            except (ValueError, SqlglotError) as exc:
                report.warning = str(exc)

        if not boundary_gap and not interior_gap:
            return CalendarCoverageResponse(
                covered=report.covered,
                warning=report.warning,
                calendar_min=cal_lo, calendar_max=cal_hi,
                fact_min=fact_lo, fact_max=fact_hi,
                interior_gap=interior_gap,
                calendar_date_count=cal_date_count,
                expected_date_count=expected_date_count,
            )

        parts = []
        if below:
            parts.append(f"fact rows from {fact_lo} predate the calendar start {cal_lo}")
        if above:
            parts.append(f"fact rows to {fact_hi} run past the calendar end {cal_hi}")
        if interior_gap:
            parts.append(
                f"the calendar has {cal_date_count} dates in the overlap "
                f"but {expected_date_count} are expected (interior gaps detected)"
            )

        if boundary_gap and interior_gap:
            gap_label = "both" if (below and above) else ("below" if below else "above")
            gap_label = f"{gap_label}+interior"
        elif interior_gap:
            gap_label = "interior"
        else:
            gap_label = "both" if (below and above) else ("below" if below else "above")

        warning = (
            "The calendar does not cover the full fact date range ("
            + "; ".join(parts)
            + "). Those rows produce NULL period values and drop silently from "
            "period rollups. Extend the calendar to cover the fact range."
        )
        if report.warning:
            warning += f" Interior coverage could not be checked. {report.warning}"
        return CalendarCoverageResponse(
            covered=False,
            calendar_min=cal_lo, calendar_max=cal_hi,
            fact_min=fact_lo, fact_max=fact_hi,
            gap=gap_label, warning=warning,
            interior_gap=interior_gap,
            calendar_date_count=cal_date_count,
            expected_date_count=expected_date_count,
        )

    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---------------------------------------------------------------------------
# PUT /{calendar_id} — update column meanings on an existing calendar
# ---------------------------------------------------------------------------


@router.put(
    "/{calendar_id}",
    response_model=CalendarTableResponse,
    dependencies=[require_role("modeler")],
)
async def update_calendar(
    request: Request,
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    calendar_id: UUID,
    body: CalendarUpdateRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> CalendarTableResponse:
    # Bug-13236: a period-math change rebuilds the table between two passes.
    return await run_with_calendar_build(
        lambda prebuilt: _update_calendar(
            request, project_id, model_id, source_id, calendar_id, body, current_user,
            prebuilt=prebuilt,
        ),
        _calendar_script_runner(current_user.tenant_id),
        guard=partial(_guard_calendar_build, current_user.tenant_id),
    )


async def _update_calendar(
    request: Request,
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    calendar_id: UUID,
    body: CalendarUpdateRequest,
    current_user: CurrentUser,
    *,
    prebuilt: CalendarPlan | None = None,
) -> CalendarTableResponse:
    bearer = _extract_bearer(request)
    async for db in get_tenant_db(current_user.tenant_id):
        # F-016-12: verify the source belongs to this model/project before
        # mutating, matching the chain every sibling endpoint applies.
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        source, connection = await _load_source_with_connection(
            db, source_id, model_id, project_id=project_id
        )
        cal = await load_scoped_record(db, CalendarTable, calendar_id, data_source_id=source_id)
        if cal is None:
            raise HTTPException(status_code=404, detail="CalendarTable not found")

        # Consent belongs to this operation, never to persisted calendar state.
        updates = body.model_dump(exclude_unset=True, exclude={"confirm_rebuild"})

        # F-016-11: validate calendar_type. Bug-11689 (owner decision,
        # replacing the Bug-11596 refusal): a type change is accepted and
        # followed within this transaction by _follow_period_math_change.
        if "calendar_type" in updates:
            # Bug-7210: reject explicit null — calendar_type is NOT NULL
            # in the DB; an explicit null would IntegrityError (500).
            if updates["calendar_type"] is None:
                raise HTTPException(
                    status_code=422,
                    detail="calendar_type cannot be cleared (must be a valid calendar type).",
                )
            updates["calendar_type"] = _validate_calendar_type(updates["calendar_type"])
            if (
                updates["calendar_type"] not in _CALENDAR_CAPTION_TYPES
                and "year_caption_column" not in updates
                and cal.year_caption_column
            ):
                # A standard calendar's year number is its caption.
                updates["year_caption_column"] = None

        # Bug-11691 (owner decision, replacing the Bug-7215 refusal): a new
        # fiscal start month is followed by Generate before commit. A failure
        # leaves the previous usable definition in place.
        if "fiscal_year_start_month" in updates:
            # Codex F5: reject explicit null -- the DB column is NOT NULL
            # and an explicit null would produce an IntegrityError (500).
            if updates["fiscal_year_start_month"] is None:
                raise HTTPException(
                    status_code=422,
                    detail="fiscal_year_start_month cannot be cleared (must be 1-12).",
                )

        # A standard calendar uses January. Normalize the final pair, including
        # partial type-only updates, before detecting period changes.
        if updates.get("calendar_type", cal.calendar_type) == "standard":
            updates["fiscal_year_start_month"] = 1

        final_type = updates.get("calendar_type", cal.calendar_type)
        final_start = updates.get("fiscal_year_start_month", cal.fiscal_year_start_month)
        rebuilding = bool(_period_math_change_text(
            cal.calendar_type, final_type, cal.fiscal_year_start_month, final_start,
        ))
        if rebuilding:
            _require_bound_calendar_rebuild_confirmation(cal, confirmed=body.confirm_rebuild)

        mapping_fields = (*_CALENDAR_COLUMN_FIELDS, "year_caption_column")
        if "year_caption_column" in updates:
            updates["year_caption_column"] = (updates["year_caption_column"] or "").strip() or None
        mapping_changed = any(field in updates for field in mapping_fields)
        final_mappings = {
            field: updates.get(field, getattr(cal, field))
            for field in mapping_fields
        }
        if mapping_changed:
            _validate_year_caption_mapping(
                final_type,
                final_mappings["year_caption_column"],
                {field: final_mappings[field] for field in _CALENDAR_COLUMN_FIELDS},
            )
        if mapping_changed and prebuilt is not None and "verified_columns" in prebuilt.carried:
            # Bug-13236: verified in the check phase, before the table was rebuilt.
            cal._source_column_metadata = prebuilt.carried["verified_columns"]
        elif mapping_changed:
            source_metadata = await _verify_calendar_columns(
                qualify_physical_name(cal.table_name, connection, source), connection,
                model_id=model_id, source_id=source_id, bearer=bearer,
                column_mappings=final_mappings,
            )
            if not rebuilding:
                await _verify_fiscal_calendar_remap(
                    db, model_id=model_id, calendar=cal, source=source, connection=connection,
                    calendar_type=final_type, fiscal_start=final_start, mappings=final_mappings,
                    source_metadata=source_metadata, bearer=bearer,
                )
            cal._source_column_metadata = source_metadata

        # F-016-03: a calendar's period math (type, fiscal start or
        # period-column map) can change here. When it does, every time-grained aggregate
        # built on the OLD grain now holds stale rows, so invalidate them with the
        # same helper + pending/refresh_prior_status contract auto-create uses,
        # atomically in this transaction. Without this an active aggregate keeps
        # being served against the new calendar and diverges from source.
        _calendar_math_changed = _calendar_period_math_changed(cal, updates)
        old_caption = _declared_year_caption(cal)
        old_mappings = {field: getattr(cal, field) for field in _CALENDAR_COLUMN_FIELDS}
        old_type = cal.calendar_type
        old_month = cal.fiscal_year_start_month

        for k, v in updates.items():
            setattr(cal, k, v)
        if "year_caption_column" in updates:
            new_caption = _declared_year_caption(cal)
            if new_caption:
                await _ensure_calendar_alias_year_labels(
                    db, model_id=model_id, calendar_id=cal.id,
                    calendar_type=cal.calendar_type, include_year_label=True,
                    caption_column=new_caption,
                )
        if mapping_changed or _calendar_math_changed:
            # Bug-11597: the calendar's aliases advertise every mapped column;
            # Bug-11688: generated hierarchies follow the remap.
            await _reconcile_calendar_remap(
                db, project_id=project_id, model_id=model_id, calendar=cal,
                old_mappings=old_mappings, old_caption=old_caption,
                rebuilding=rebuilding,
            )
        periods_remapped = any(field in updates for field in _CALENDAR_COLUMN_FIELDS)
        if ("year_caption_column" in updates and new_caption) or (periods_remapped and not rebuilding):
            # A new period mapping can complete a hierarchy an earlier
            # reconciliation left partly on the fact date, or refuse it; a
            # rebuild reconciles in the Generate that follows. A Year level
            # moved here takes the caption the registration declares now; a
            # cleared caption is not taken from older hierarchy metadata.
            await reconcile_generated_calendar_captions(
                db, model_id=model_id, calendar_table_id=cal.id,
                calendar_type=cal.calendar_type,
                caption_column_name=_declared_year_caption(cal) or "",
            )
        if _calendar_math_changed:
            await _invalidate_time_grained_aggregates(db, model_id=model_id, calendar_table_id=cal.id)
        await db.flush()
        await db.refresh(cal)
        try:
            warnings = await _follow_period_math_change(
                db, project_id=project_id, model_id=model_id, source=source,
                calendar=cal, connection=connection, old_type=old_type, old_month=old_month,
                bearer=bearer, current_user=current_user,
                confirm_rebuild=body.confirm_rebuild, prebuilt=prebuilt,
            )
        except CalendarBuildRequired as needed:
            if mapping_changed:
                needed.plan.carried["verified_columns"] = cal._source_column_metadata
            raise
        await db.commit()
        await db.refresh(cal)
        resp = CalendarTableResponse.model_validate(cal)
        resp.warnings = warnings
        return resp


# ---------------------------------------------------------------------------
# POST /{calendar_id}/undo-auto-create — metadata-only history inverse
# ---------------------------------------------------------------------------


@router.post(
    "/{calendar_id}/undo-auto-create",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def undo_auto_created_calendar(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    calendar_id: UUID,
    body: CalendarUndoRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    """Reverse calendar metadata without touching the physical source table.

    Calendar provisioning can create a spine alias, generated companion
    aliases, joins, and date hierarchies. History undo must remove those
    tenant metadata rows in one transaction; replay uses ``bind`` to attach
    the still-existing physical table and rebuilds the dependent metadata.
    No source executor or DDL is called by this endpoint.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        source, connection = await _load_source_with_connection(db, source_id, model_id, project_id=project_id)
        cal = await load_scoped_record(db, CalendarTable, calendar_id, data_source_id=source_id)
        if cal is None:
            raise HTTPException(status_code=404, detail="CalendarTable not found")
        try:
            provenance_token = UUID(body.history_provenance)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail="Invalid calendar history provenance.") from exc
        provenance = (await db.execute(
            select(CalendarHistoryProvenance).where(
                CalendarHistoryProvenance.token == provenance_token,
                CalendarHistoryProvenance.model_id == model_id,
                CalendarHistoryProvenance.data_source_id == source_id,
            )
        )).scalar_one_or_none()
        if (
            provenance is None
            or provenance.calendar_id != calendar_id
            or qualify_physical_name(provenance.physical_table, connection, source)
            != qualify_physical_name(cal.table_name, connection, source)
            or not cal.autocreated
        ):
            raise HTTPException(status_code=409, detail="Calendar history provenance does not authorize this undo.")

        generated_metadata = provenance.generated_metadata or {}
        # The active history stack, read under the same lock as Generate and
        # Bind. Undo clears calendar_id, exposing its predecessor for another
        # valid inverse; older active tokens cannot override a newer rebuild.
        latest_token = (await db.execute(
            select(CalendarHistoryProvenance.token).where(
                CalendarHistoryProvenance.model_id == model_id,
                CalendarHistoryProvenance.data_source_id == source_id,
                CalendarHistoryProvenance.calendar_id == calendar_id,
            ).order_by(
                CalendarHistoryProvenance.created_at.desc(),
                CalendarHistoryProvenance.id.desc(),
            ).limit(1)
        )).scalar_one_or_none()
        if latest_token != provenance_token:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot undo a superseded calendar Generate. Regenerate the "
                    "intended calendar definition instead."
                ),
            )
        expected_definition = generated_metadata.get("calendar_after")
        if isinstance(expected_definition, dict):
            expected_definition = {"retail_week_pattern": None, **expected_definition}
        if expected_definition != {name: getattr(cal, name) for name in _CALENDAR_DEFINITION_FIELDS}:
            raise HTTPException(status_code=409, detail=(
                "Cannot undo after a later calendar edit, or when older history "
                "lacks the complete calendar definition needed to check it. "
                "Regenerate the intended definition instead."
            ))
        source_period = generated_metadata.get("source_period_provenance") or {}
        previous = generated_metadata.get("calendar_before") or {}
        previous_type = previous.get("calendar_type")
        previous_caption = previous.get("year_caption_column")
        if not previous_caption and previous.get("autocreated") and previous_type in _CALENDAR_CAPTION_TYPES:
            previous_caption = _CALENDAR_YEAR_LABEL_COLUMN
        recorded_caption = generated_metadata.get("year_caption_column")
        if not recorded_caption and generated_metadata.get("calendar_type") in _CALENDAR_CAPTION_TYPES:
            recorded_caption = _CALENDAR_YEAR_LABEL_COLUMN
        if (
            "hierarchy_level_attributes" not in generated_metadata
            and previous_caption
            and previous_caption != recorded_caption
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot undo this Generate because older history cannot restore "
                    "the previous year captions. Generate the previous calendar type "
                    "and recreate the captions explicitly."
                ),
            )
        legacy_pruning = (
            "pruned_hierarchy_levels" not in generated_metadata
            and previous_type in CALENDAR_COLUMN_SETS
            and bool(
                _generated_calendar_column_names(previous_type)
                - _generated_calendar_column_names(generated_metadata.get("calendar_type") or "standard")
            )
        )
        if legacy_pruning:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot undo this Generate because older history cannot restore "
                    "metadata removed by this calendar type change. Generate the "
                    "previous calendar type and recreate the missing levels explicitly."
                ),
            )
        if generated_metadata.get("pruned_hierarchy_levels"):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot undo this Generate because it removed generated hierarchy "
                    "levels and their companion metadata that history cannot restore: "
                    f"{', '.join(generated_metadata['pruned_hierarchy_levels'])}. "
                    "Generate the previous calendar type and recreate the missing "
                    "levels explicitly."
                ),
            )
        if generated_metadata.get("pruned_model_columns"):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot undo this Generate because history cannot restore the "
                    "removed calendar columns. Generate the previous calendar type "
                    "and recreate the missing fields explicitly."
                ),
            )
        ownership_keys = (
            "calendar_created",
            "generated_model_table_ids",
            "generated_hierarchy_ids",
            "generated_join_ids",
            "generated_uda_ids",
            "generated_dimension_ids",
            "reused_model_tables",
        )
        if all(key in generated_metadata for key in ownership_keys):
            def _ids(key: str) -> set[UUID]:
                return {UUID(str(value)) for value in generated_metadata.get(key, [])}

            generated_table_ids = _ids("generated_model_table_ids")
            generated_hierarchy_ids = _ids("generated_hierarchy_ids")
            generated_join_ids = _ids("generated_join_ids")
            generated_dimension_ids = _ids("generated_dimension_ids")
            reused_table_records = generated_metadata.get("reused_model_tables") or []
            reused_table_ids = {
                UUID(str(record["id"]))
                for record in reused_table_records
                if isinstance(record, dict) and record.get("id")
            }
            expected_tables = generated_metadata.get("model_tables_after")
            current_tables = await _calendar_table_after_images(db, model_id, generated_metadata)
            if (expected_tables != current_tables
                    or len(current_tables) != len(generated_table_ids | reused_table_ids)):
                raise HTTPException(status_code=409, detail=(
                    "Cannot undo after a later calendar table edit, or when older "
                    "history lacks complete table metadata needed to check it."
                ))
            # Refuse authored column consumers before deleting any history-owned
            # metadata; attribute_id has no FK to protect this reference.
            for record in generated_metadata.get("calendar_alias_columns") or []:
                if (not isinstance(record, dict) or not record.get("created")
                        or UUID(str(record.get("model_table_id"))) not in (reused_table_ids | generated_table_ids)):
                    continue
                column_id = UUID(str(record["id"]))
                column = await db.scalar(
                    scoped_select(ModelColumn, model_id=model_id, project_id=project_id)
                    .where(ModelColumn.id == column_id)
                )
                if column is None or record.get("after") != row_to_snapshot_dict(column):
                    raise HTTPException(status_code=409, detail=(
                        "Cannot undo after a later generated column edit, or when "
                        "older history lacks its complete column after-image."
                    ))
                consumers = []
                for consumer, field in (
                    (Dimension, Dimension.source_column_id),
                    (HierarchyLevel, HierarchyLevel.key_attribute_id),
                    (UserDefinedAttributeColumnRef, UserDefinedAttributeColumnRef.column_id),
                    (HierarchyLevelAttribute, HierarchyLevelAttribute.attribute_id),
                ):
                    if (await db.execute(
                        select(func.count()).select_from(consumer).where(field == column_id)
                    )).scalar() or 0:
                        consumers.append(consumer.__tablename__)
                if consumers:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Cannot undo the calendar because a generated column has "
                            f"later dependencies: {', '.join(consumers)}."
                        ),
                    )
            reused_join_ids = _ids("reused_join_ids")

            # Reconcile only rows this server-issued history record created.
            # A user join added after provisioning is a real dependency and
            # must refuse the undo rather than being swept away by a broad
            # calendar-table predicate.
            all_calendar_tables = list((await db.execute(
                select(ModelTable).where(
                    ModelTable.model_id == model_id,
                    ModelTable.calendar_table_id == calendar_id,
                )
            )).scalars().all())
            if generated_metadata.get("calendar_created") and await _calendar_bound_outside_model(
                db, model_id, calendar_id,
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Cannot undo the calendar because a table binding "
                        "outside this model depends on it."
                    ),
                )
            table_scope = generated_table_ids | reused_table_ids
            unexpected_aliases = [
                table for table in all_calendar_tables
                if table.id not in table_scope
            ]
            if unexpected_aliases:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Cannot undo the calendar because a non-generated "
                        "calendar alias depends on it. Remove that alias first."
                    ),
                )

            all_joins = list((await db.execute(
                select(Join).where(
                    Join.model_id == model_id,
                    (
                        (Join.left_table_id.in_(table_scope)
                         | Join.right_table_id.in_(table_scope))
                        if table_scope else Join.id.is_(None)
                    ),
                )
            )).scalars().all())
            unexpected_joins = [
                join for join in all_joins
                if join.id not in generated_join_ids
                and join.id not in reused_join_ids
            ]
            if unexpected_joins:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Cannot undo the calendar because a non-generated join "
                        "depends on generated calendar metadata. Remove it first."
                    ),
                )

            if generated_metadata.get("calendar_created"):
                dependent_measures = list((await db.execute(
                    select(Measure.name).where(
                        Measure.resolved_calendar_id == calendar_id
                    )
                )).scalars().all())
                if dependent_measures:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Cannot undo the calendar because measures depend on "
                            "it. Remove those dependencies first."
                        ),
                    )

            generated_dimensions = list((await db.execute(
                select(Dimension).where(
                    Dimension.model_id == model_id,
                    Dimension.id.in_(generated_dimension_ids)
                    if generated_dimension_ids else Dimension.id.is_(None),
                )
            )).scalars().all())
            await assert_dimensions_deletable(
                db, model_id, {dimension.name for dimension in generated_dimensions},
            )
            generated_hierarchies = list((await db.execute(
                select(HierarchyDefinition).where(
                    HierarchyDefinition.model_id == model_id,
                    HierarchyDefinition.id.in_(generated_hierarchy_ids)
                    if generated_hierarchy_ids else HierarchyDefinition.id.is_(None),
                )
            )).scalars().all())
            generated_joins = [
                join for join in all_joins if join.id in generated_join_ids
            ]
            generated_tables = [
                table for table in all_calendar_tables if table.id in generated_table_ids
            ]
            if not generated_metadata.get("calendar_created", True):
                prior = source_period.get("previous_period") or {}
                prior_after = prior.get("after_definition")
                current_after = source_period.get("after_definition")
                if isinstance(prior_after, dict):
                    prior_after = {"retail_week_pattern": None, **prior_after}
                if isinstance(current_after, dict):
                    current_after = {"retail_week_pattern": None, **current_after}
                compatible_source_state = (
                    source_period.get("physical_rebuild") is True
                    and isinstance(prior_after, dict)
                    and isinstance(current_after, dict)
                    and "fiscal_year_label_format" in prior_after
                    and "fiscal_year_label_format" in current_after
                    and prior_after == current_after
                    and prior.get("requested_start_date") == source_period.get("requested_start_date")
                    and prior.get("requested_end_date") == source_period.get("requested_end_date")
                )
                if not compatible_source_state:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Cannot undo calendar metadata after an incompatible physical "
                            "period rebuild: source rows/date coverage were not restored. "
                            "Regenerate the intended calendar definition instead."
                        ),
                    )
            await _invalidate_time_grained_aggregates(
                db, model_id=model_id, calendar_table_id=calendar_id,
            )

            # Restore every generated dimension's key binding to its exact
            # pre-action value before removing generated rows.  This covers a
            # reused alias where F1 reconciled an existing hierarchy in place.
            # (Records written before Bug-10630 may carry
            # ``dimension_display_columns``; the column is gone, so they are
            # ignored.) Bug-10627: remove the year-level caption declarations this action
            # added to a reused hierarchy (generated hierarchies cascade).
            for attribute_id in _ids("generated_level_attribute_ids"):
                level_attribute = await db.scalar(
                    scoped_select(HierarchyLevelAttribute, model_id=model_id, project_id=project_id)
                    .where(HierarchyLevelAttribute.id == attribute_id)
                )
                if level_attribute is not None:
                    await db.delete(level_attribute)
            await db.flush()
            try:
                for record in generated_metadata.get("hierarchy_level_attributes") or []:
                    await db.merge(HierarchyLevelAttribute(
                        id=UUID(record["id"]), level_id=UUID(record["level_id"]),
                        attribute_id=UUID(record["attribute_id"]),
                        attribute_source=record["attribute_source"], role=record["role"],
                    ))
                await db.flush()
            except IntegrityError as exc:
                await db.rollback()
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Cannot undo this Generate because the previous year caption "
                        "conflicts with later hierarchy changes. Remove those changes first."
                    ),
                ) from exc
            for record in generated_metadata.get("dimension_source_columns") or []:
                if not isinstance(record, dict) or not record.get("id"):
                    continue
                dimension = await load_scoped_record(db, Dimension, UUID(str(record["id"])), model_id=model_id)
                if dimension is not None:
                    prior_source = record.get("source_column_id")
                    prior_uda = record.get("user_defined_attribute_id")
                    await set_dimension_backing(
                        db, dimension, source_column_id=UUID(str(prior_source)) if prior_source else None,
                        uda_id=UUID(str(prior_uda)) if prior_uda else None,
                    )
            for record in generated_metadata.get("hierarchy_level_keys") or []:
                if not isinstance(record, dict) or not record.get("id"):
                    continue
                level = await db.scalar(
                    scoped_select(HierarchyLevel, model_id=model_id, project_id=project_id)
                    .where(HierarchyLevel.id == UUID(str(record["id"])))
                )
                if level is not None:
                    level.key_attribute_id = UUID(str(record["key_attribute_id"]))
                    level.key_attribute_source = record.get("key_attribute_source") or level.key_attribute_source
                    level.key_encoding = record.get("key_encoding")
                    if day_calculation := record.get("day_calculation"):
                        uda = await load_scoped_record(db, UserDefinedAttribute, level.key_attribute_id, model_id=model_id)
                        ref = await load_scoped_record(
                            db, UserDefinedAttributeColumnRef, UUID(day_calculation["column_ref_id"]),
                            attribute_id=uda.id,
                        ) if uda is not None else None
                        if (
                            uda is None or ref is None
                            or uda.expression != day_calculation["expression_after"]
                            or str(ref.column_id) != day_calculation["column_id_after"]
                        ):
                            raise HTTPException(status_code=409, detail=(
                                "Cannot undo this calendar change because its generated Day key has changed."
                            ))
                        uda.expression = day_calculation["expression"]
                        ref.column_id = UUID(day_calculation["column_id"])

            for record in generated_metadata.get("hierarchy_date_configs") or []:
                hierarchy = (await db.execute(select(HierarchyDefinition).where(
                    HierarchyDefinition.id == UUID(record["id"]),
                    HierarchyDefinition.model_id == model_id,
                ))).scalar_one_or_none()
                if hierarchy is not None:
                    hierarchy.date_config = record["date_config"]
            for record in generated_metadata.get("hierarchy_fiscal_starts") or []:
                hierarchy = (await db.execute(select(HierarchyDefinition).where(
                    HierarchyDefinition.id == UUID(record["id"]),
                    HierarchyDefinition.model_id == model_id,
                ))).scalar_one_or_none()
                if hierarchy is not None:
                    hierarchy.fiscal_year_start_month = record["fiscal_year_start_month"]
            for record in generated_metadata.get("join_right_columns") or []:
                join = (await db.execute(select(Join).where(
                    Join.id == UUID(record["id"]), Join.model_id == model_id,
                ))).scalar_one_or_none()
                if join is not None:
                    join.right_column_id = UUID(record["right_column_id"])

            for dimension in generated_dimensions:
                await db.delete(dimension)
            for join in generated_joins:
                await db.delete(join)
            for hierarchy in generated_hierarchies:
                await db.delete(hierarchy)
            for table in generated_tables:
                await db.delete(table)
            await db.flush()

            await _delete_unreferenced_generated_udas(
                db,
                model_id=model_id,
                candidate_uda_ids=list(_ids("generated_uda_ids")),
            )

            # Reconciliation may also have corrected an existing column's
            # physical type/nullability or canonical visibility. Restore its
            # before-image only while the recorded post-image is still current.
            for record in generated_metadata.get("calendar_alias_columns") or []:
                after = record.get("after") if isinstance(record, dict) else None
                if not after or record.get("created"):
                    continue
                column = (await db.execute(
                    select(ModelColumn).join(ModelTable).where(
                        ModelTable.model_id == model_id,
                        ModelTable.id.in_(reused_table_ids),
                        ModelColumn.id == UUID(record["id"]),
                        ModelColumn.model_table_id == UUID(record["model_table_id"]),
                    )
                )).scalar_one_or_none()
                if column is None or any(row_to_snapshot_dict(column).get(key) != value for key, value in after.items()):
                    raise HTTPException(status_code=409, detail=(
                        "Cannot undo calendar reconciliation after a later column metadata edit."
                    ))
                for key in after:
                    setattr(column, key, UUID(record[key]) if key == "alias_of_column_id" and record[key] else record[key])

            # A year_label column created on a reused alias is owned by this
            # history record.  Remove only those columns, and refuse if a
            # later modeller dependency still points at one of them.
            for record in generated_metadata.get("calendar_alias_columns") or []:
                if not isinstance(record, dict) or not record.get("created"):
                    continue
                reused_ids = {
                    str(item.get("id")) for item in reused_table_records
                    if isinstance(item, dict) and item.get("id")
                }
                if str(record.get("model_table_id")) not in reused_ids:
                    # Columns on a generated alias are removed by the alias
                    # cascade above; this inverse owns only reused aliases.
                    continue
                try:
                    column_id = UUID(str(record["id"]))
                except (KeyError, ValueError):
                    continue
                column = await db.scalar(
                    scoped_select(ModelColumn, model_id=model_id, project_id=project_id)
                    .where(ModelColumn.id == column_id)
                )
                if column is None:
                    continue
                references = []
                for model_column_cls, field in (
                    (Dimension, Dimension.source_column_id),
                    (HierarchyLevel, HierarchyLevel.key_attribute_id),
                    (UserDefinedAttributeColumnRef, UserDefinedAttributeColumnRef.column_id),
                    (HierarchyLevelAttribute, HierarchyLevelAttribute.attribute_id),
                ):
                    count = (await db.execute(
                        select(func.count()).select_from(model_column_cls).where(field == column_id)
                    )).scalar() or 0
                    if count:
                        references.append(model_column_cls.__tablename__)
                if references:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Cannot undo the calendar because the generated "
                            f"year_label column has later dependencies: {', '.join(references)}."
                        ),
                    )
                await db.delete(column)
            await db.flush()

            for record in reused_table_records:
                if not isinstance(record, dict) or not record.get("id"):
                    continue
                table = await load_scoped_record(db, ModelTable, UUID(str(record["id"])), model_id=model_id)
                if table is None:
                    continue
                previous_calendar = record.get("calendar_table_id")
                table.calendar_table_id = (
                    UUID(str(previous_calendar)) if previous_calendar else None
                )
                table.table_type = record.get("table_type") or table.table_type
                if record.get("alias_of_table_id"):
                    table.alias_of_table_id = UUID(record["alias_of_table_id"])
                for field in ("alias", "display_name"):
                    if record.get(field) is not None:
                        setattr(table, field, record[field])

            if generated_metadata.get("calendar_created"):
                await db.delete(cal)
            else:
                previous = generated_metadata.get("calendar_before") or {}
                for field in _CALENDAR_DEFINITION_FIELDS:
                    if field in previous:
                        setattr(cal, field, previous[field])

            provenance.calendar_id = None
            await db.flush()
            provenance.generated_metadata = {
                **generated_metadata,
                "calendar_id_before_undo": str(calendar_id),
                "redo_state": await _calendar_redo_state(
                    db, model_id=model_id, source_id=source_id,
                    calendar=None if generated_metadata.get("calendar_created") else cal,
                    physical_names=_calendar_name_variants(cal.table_name, connection, source),
                ),
            }
            await db.commit()
            return

        else:
            # Legacy records without complete ownership images cannot authorize
            # deletion by calendar marker or object name. Refuse rather than
            # risk removing aliases, joins, or hierarchies authored later.
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot safely undo this legacy calendar history because its "
                    "ownership provenance is incomplete. Keep the registration "
                    "and remove only metadata whose ownership can be proven."
                ),
            )


# ---------------------------------------------------------------------------
# DELETE /{calendar_id} — drop the registration when it has no dependent aliases
# ---------------------------------------------------------------------------


_CALENDAR_RECOVERY_LIFETIME = timedelta(days=1)


@router.delete(
    "/{calendar_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    responses={200: {"model": CalendarRecovery}},
    dependencies=[require_role("modeler")],
)
async def delete_calendar(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    calendar_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    recoverable: bool = False,
) -> JSONResponse | None:
    async for db in get_tenant_db(current_user.tenant_id):
        # F-016-12: verify source-to-model/project chain before deleting.
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        source, connection = await _load_source_with_connection(db, source_id, model_id, project_id=project_id)
        cal = await load_scoped_record(db, CalendarTable, calendar_id, data_source_id=source_id)
        if cal is None:
            if recoverable:
                raise HTTPException(status_code=404, detail="Calendar not found")
            return None

        # The registration's canonical table can remain as a dimension table.
        # Refuse removal while another model object uses the calendar.
        dependents: list[str] = []
        measure_result = await db.execute(
            select(Measure.name, Measure.model_id).where(
                Measure.resolved_calendar_id == calendar_id
            )
        )
        measures = measure_result.all()
        dep_measures = [name for name, owner_id in measures if owner_id == model_id]
        if any(owner_id != model_id for _, owner_id in measures):
            dependents.append("references outside this model")
        if dep_measures:
            dependents.append(
                f"measures: {', '.join(dep_measures[:10])}"
                + (f" (+{len(dep_measures) - 10} more)"
                   if len(dep_measures) > 10 else "")
            )
        hierarchy_names = await calendar_dependent_hierarchy_names(
            db, model_id=model_id, calendar_table_id=calendar_id,
        )
        if hierarchy_names:
            dependents.append(f"hierarchies: {', '.join(hierarchy_names)}")

        registrations = (await db.scalars(
            select(ModelTable).where(
                ModelTable.model_id == model_id, ModelTable.calendar_table_id == calendar_id,
            )
        )).all()
        physical_names = _calendar_name_variants(cal.table_name, connection, source)
        canonical = [
            table for table in registrations
            if table.source_id == source_id and table.table_type == "calendar" and table.alias_of_table_id is None
            and table.physical_name in physical_names
        ]
        aliases = [
            table.alias for table in registrations
            if table.source_id == source_id and table not in canonical
        ]
        if any(table.source_id != source_id for table in registrations) or (
            await _calendar_bound_outside_model(db, model_id, calendar_id)
        ):
            dependents.append("table bindings outside this model source")
        if aliases:
            dependents.append(f"calendar aliases or bindings: {', '.join(aliases[:10])}")
        if dependents:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot delete calendar: it is referenced by "
                    + "; ".join(dependents)
                    + ". Remove the references first."
                ),
            )

        await _assert_calendar_tables_unused(db, project_id, model_id, canonical, operation="unregister this calendar")
        for table in canonical:
            table.table_type = "dim_detail"
            await _finish_table_type_change(db, table, "calendar")

        # Undo reattaches the exact registration under its original ID so
        # earlier Generate history still refers to the right definition.
        history = CalendarHistoryProvenance
        await db.execute(delete(history).where(
            history.model_id == model_id,
            history.data_source_id == source_id,
            history.generated_metadata["unregistered"].astext.is_not(None),
            or_(
                history.physical_table.in_(physical_names),
                history.created_at <= func.now() - _CALENDAR_RECOVERY_LIFETIME,
            ),
        ))
        response = None
        if recoverable:
            token = uuid4()
            db.add(history(
                token=token, model_id=model_id, data_source_id=source_id, physical_table=cal.table_name,
                generated_metadata={
                    "unregistered": str(calendar_id),
                    "actor_id": str(current_user.user_id),
                    "definition": {name: getattr(cal, name) for name in _CALENDAR_DEFINITION_FIELDS},
                    "detached_tables": [
                        await _calendar_unregistration_table_state(db, table) for table in canonical
                    ],
                },
            ))
            response = JSONResponse(CalendarRecovery(recovery_token=token).model_dump(mode="json"))

        await db.delete(cal)
        await db.commit()
        return response
    raise HTTPException(status_code=500, detail="DB session exhausted")


async def _calendar_unregistration_table_state(db, table: ModelTable) -> dict:
    columns = (await db.execute(
        select(ModelColumn.id, ModelColumn.column_name, ModelColumn.data_type, ModelColumn.drift_removed)
        .where(ModelColumn.model_table_id == table.id)
        .order_by(ModelColumn.id)
    )).all()
    return {
        **_calendar_model_table_state(table),
        "physical_name": table.physical_name,
        "columns": [[str(column_id), name, kind, removed] for column_id, name, kind, removed in columns],
    }


async def _assert_calendar_tables_unused(db, project_id, model_id, tables, *, operation):
    if not tables:
        return

    from src.dependencies.guard import assert_no_declaration_table_references

    await assert_no_declaration_table_references(
        db, model_id=model_id, table_ids=[table.id for table in tables], operation=operation,
    )
    graph = build_graph(await ModelDependencyLoader(db).load(project_id, model_id))
    for table in tables:
        await _assert_no_alias_dependents(db, table)
        table_key = NodeKey(graph.tenant_id, graph.project_id, graph.model_id, ObjectType.TABLE, str(table.id))
        columns = {
            edge.dependent for edge in graph.dependents_of(table_key)
            if edge.dependent.object_type == ObjectType.COLUMN
        }
        if any(
            edge.dependent not in columns
            for key in columns | {table_key}
            for edge in graph.dependents_of(key)
        ):
            raise HTTPException(
                status_code=409,
                detail=f"Cannot {operation}: model objects use table {table.alias!r}. Remove those references first.",
            )


@router.post(
    "/restore-deleted",
    response_model=CalendarTableResponse,
    dependencies=[require_role("modeler")],
)
async def restore_deleted_calendar(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    body: CalendarRecovery,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> CalendarTableResponse:
    """Undo unregister using the same model and calendar identities."""
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        source, connection = await _load_source_with_connection(db, source_id, model_id, project_id=project_id)
        history = CalendarHistoryProvenance
        removed = await db.scalar(select(history).where(
            history.token == body.recovery_token,
            history.model_id == model_id,
            history.data_source_id == source_id,
            history.generated_metadata["unregistered"].astext.is_not(None),
            history.generated_metadata["actor_id"].astext == str(current_user.user_id),
            history.created_at > func.now() - _CALENDAR_RECOVERY_LIFETIME,
        ))
        if removed is None:
            raise HTTPException(status_code=404, detail="Calendar recovery record not found.")

        record = removed.generated_metadata
        calendar_id = UUID(record["unregistered"])
        physical_names = _calendar_name_variants(removed.physical_table, connection, source)
        if await db.scalar(select(CalendarTable.id).where(or_(
            CalendarTable.id == calendar_id,
            (CalendarTable.data_source_id == source_id) & CalendarTable.table_name.in_(physical_names),
        )).limit(1)):
            raise HTTPException(status_code=409, detail="A calendar is already registered for this source table.")

        tables = []
        for after in record["detached_tables"]:
            table = await db.scalar(scoped_select(ModelTable, model_id=model_id, project_id=project_id).where(
                ModelTable.id == UUID(after["id"]), ModelTable.source_id == source_id,
            ))
            if (
                table is None or table.physical_name not in physical_names or table.alias_of_table_id is not None
                or await _calendar_unregistration_table_state(db, table) != after
            ):
                raise HTTPException(status_code=409, detail="The model table changed after the calendar was unregistered.")
            tables.append(table)
        await _assert_calendar_tables_unused(db, project_id, model_id, tables, operation="restore this calendar")

        calendar = CalendarTable(
            id=calendar_id, data_source_id=source_id, table_name=removed.physical_table,
            **record["definition"],
        )
        db.add(calendar)
        await db.flush()
        for table in tables:
            table.table_type = "calendar"
            table.calendar_table_id = calendar_id
        await db.delete(removed)
        await db.commit()
        await db.refresh(calendar)
        return CalendarTableResponse.model_validate(calendar)
    raise HTTPException(status_code=500, detail="DB session exhausted")
