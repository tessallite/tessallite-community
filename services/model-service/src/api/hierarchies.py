"""
Hierarchy CRUD, level CRUD, and reorder routes.
"""
from __future__ import annotations

from shared.auth.project_access import load_scoped_record
from src.api._source_types import TABLE_CONNECTOR, column_type, effective_column_type, table_connector
from shared.semantic.hierarchy_resolver import effective_member_caption, effective_member_caption_sql

from typing import Annotated, Any, NamedTuple

import asyncio
import hashlib
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from uuid import UUID, uuid4

import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from shared.typed_member_ref import (
    JSON_NULL_MEMBER,
    decode_member_source_value,
    decode_member_key_token,
    serialize_jsonb_value,
)
from shared.type_family import (
    BOOLEAN, DATETIME, NUMERIC, TEXT, parse_scalar_type, resolve_source_scalar_type, type_family,
)
from src.auth.forwarding import forward_token as _extract_bearer, forward_user_token
from shared.security.execute_contract import (
    RowSecurityDeniedError,
    execute_response_denied_all,
)
from sqlalchemy import String, and_, cast, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

import sqlglot
from sqlglot import exp

from shared.config.settings import get_settings
from shared.connector_qualify import (
    canonical_timestamp_type,
    is_date_anchor_type,
    normalize_type_token,
    quote_identifier,
    safe_ident,
)
from shared.semantic.calc_dimension_validator import (
    CalcDimensionValidationError,
    validate_calc_expression,
)
from shared.semantic.graph_order import is_fact_table
from shared.schemas.measure_formats import (
    are_valid_time_calcs,
    is_valid_dimension_kind,
    is_valid_time_unit,
)
from shared.schemas.connection_type import normalize_connection_type
from shared.schema_drift.remediation import calendar_companion_spine
from shared.semantic.model_table_alias import ModelTableAliasError, validate_alias_identity
from shared.semantic.calendar_key_expressions import (
    calendar_component_sql,
    cast_calendar_key,
    matches_calendar_key,
)
from shared.semantic.calendar_dialects import (
    CALENDAR_COLUMN_SETS,
    EXPRESSION_CAPABLE_CALENDAR_TYPES,
    TABLE_BOUND_CALENDAR_TYPES,
    _get_dialect_config as _get_calendar_dialect_config,
)
from shared.semantic.calendar_types import (
    CALENDAR_TYPES,
    normalize_calendar_type,
)
from shared.semantic.fiscal_calendar_probe import build_fiscal_calendar_mapping_probe
from shared.semantic.period_key_encoding import compatibility_error as _key_encoding_error
from shared.semantic.time_variants_sql import _TIME_GRAIN_RANK
from shared.semantic.uda_expansion import uda_table_names
from shared.db.calendar_caption_provenance import (
    calendar_history_caption_ids,
    calendar_level_key as _calendar_level_key,
)
from shared.db.models import (
    CalendarHistoryProvenance,
    CalendarTable,
    DataSource,
    Dimension,
    FactGroupDimensionBinding,
    HierarchyDefinition,
    HierarchyLevel,
    HierarchyLevelAttribute,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    ProjectConnection,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
)
from shared.db.session import get_tenant_db
from shared.schemas.domains.hierarchies import (
    COMPARISON_ROLE, SegmentConfigError, declared_period_date, level_attributes_error,
    validate_segment_config, week_level_detail,
)
from shared.schemas.pydantic_models import (
    HierarchyAttributeRef,
    HierarchyBatchDateRequest,
    HierarchyBatchDateResponse,
    HierarchyBatchDateSkipped,
    HierarchyCreate,
    HierarchyDetailResponse,
    HierarchyGenerateDateRequest,
    HierarchyGenerateSegmentRequest,
    HierarchyGeneratedResponse,
    HierarchyLevelAttributeResponse,
    HierarchyLevelCreate,
    HierarchyLevelResponse,
    HierarchyLevelUpdate,
    HierarchyPreviewLevelSummary,
    HierarchyPreviewMember,
    HierarchyPreviewResponse,
    HierarchyPreviewWarning,
    HierarchyReorderRequest,
    HierarchySummaryResponse,
    HierarchyUpdate,
    UnassignedDateColumn,
)
from src.api._validator_unavailable import router_refusal_text
from src.api._model_lock import acquire_model_definition_lock
from src.auth.middleware import CurrentUser, enforce_model_scope, get_current_user
from src.auth.rbac import require_role, role_can_author
from src.api._field_surface import (
    catalogue_snapshot, catalogue_surface, requested_query_scope,
)
from src.api._persona_scope import resolve_effective_persona

from shared.connector_qualify import CONNECTOR_TO_SQLGLOT as _CONNECTOR_TO_SQLGLOT


# ---------------------------------------------------------------------------
# Register missing sqlglot dialect generators (sqlglot 30.x gaps)
# ---------------------------------------------------------------------------
from shared.sqlglot_compat import (
    UnsupportedByteLiteralError,
    refuse_authored_byte_literals,
    register_bigquery_patches,
    rewrite_week_to_iso_week,
)
from shared.semantic.join_keyword import edge_cardinality, split_join_token
from shared.db.transaction_release import release_task_sessions
from src.api._scope import ensure_calendar_table_in_model, ensure_model_in_project, scoped_select
from src.api._name_resolver import resolve_unique_name
from src.api._uda_refs import uda_dependents

# A calendar dimension-alias join runs owning-table -> calendar alias: many
# rows to one calendar day. Derived ONCE through the shared classifier so the
# orientation and the cardinality can never disagree, and so this write path
# cannot re-introduce a cardinality token into ``Join.join_type``
# (join-orientation contract, invariant 3).
_CALENDAR_ALIAS_JOIN_TYPE, _CALENDAR_ALIAS_CARDINALITY = split_join_token("many_to_one")
register_bigquery_patches()


def _transpile_uda_expression(
    expression: str,
    connector: str,
    *,
    table_alias: str | None = None,
) -> str:
    """Parse a canonical PostgreSQL UDA expression and transpile to *connector*'s dialect.

    When *table_alias* is provided, all bare column references in the
    expression are qualified with the alias so the SQL is unambiguous
    regardless of how the FROM clause is structured.
    """
    target = _CONNECTOR_TO_SQLGLOT.get(connector, "postgres")
    try:
        tree = sqlglot.parse_one(expression, read="postgres")
    except (sqlglot.errors.ParseError, sqlglot.errors.TokenError) as exc:
        try:
            refuse_authored_byte_literals(unparsed_sql=expression)
        except UnsupportedByteLiteralError as byte_exc:
            raise HTTPException(status_code=422, detail=str(byte_exc)) from exc
        raise
    try:
        refuse_authored_byte_literals(tree)
    except UnsupportedByteLiteralError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if table_alias:
        def _qualify(node):
            if isinstance(node, exp.Column) and not node.table:
                return exp.column(node.name, table=table_alias, quoted=True)
            return node
        tree = tree.transform(_qualify)
    if target != "postgres":
        # PostgreSQL's WEEK extract is ISO-8601, while BigQuery and Snowflake
        # give WEEK different semantics.  Use the shared calendar dialect
        # helper for the target-specific ISO expression before the final
        # SQLGlot render.  The replacement is structural, so nested WEEK
        # expressions receive the same treatment and no connector SQL is
        # handwritten in this producer.
        try:
            dialect_config = _get_calendar_dialect_config(connector)
        except ValueError:
            dialect_config = None
        if dialect_config is not None:
            operand_placeholder = "__tessallite_iso_week_operand__"

            def _rewrite_iso_week(node):
                if not isinstance(node, exp.Extract):
                    return node
                part = node.this
                if not isinstance(part, exp.Var) or (part.this or "").upper() != "WEEK":
                    return node
                tree_operand = node.expression

                def _replace_operand_placeholder(replacement_node):
                    if (
                        isinstance(replacement_node, exp.Column)
                        and replacement_node.name == operand_placeholder
                    ):
                        return tree_operand.copy()
                    return replacement_node

                rendered = dialect_config.iso_week_expr(
                    operand_placeholder, connector,
                )
                replacement = sqlglot.parse_one(rendered, read=target)
                return replacement.transform(_replace_operand_placeholder)

            tree = tree.transform(_rewrite_iso_week)
        # ISO year and weekday parts the target has no name for (Bug-9400,
        # Bug-12155): rendered explicitly, never through an import side effect.
        tree = rewrite_week_to_iso_week(tree, target)
    return tree.sql(dialect=target)


router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}",
    tags=["hierarchies"],
)

ALLOWED_HIERARCHY_TYPES = {"explicit", "date_embedded", "segment"}
ALLOWED_ATTRIBUTE_SOURCES = {"physical_column", "user_defined_attribute"}
_DATE_COMPONENT_TO_TIME_UNIT: dict[str, str] = {
    "year": "year",
    "half_year": "half",
    "quarter": "quarter",
    "month": "month",
    "week": "week",
    "day": "day",
}


def _generated_period_key_encoding(component: str, calendar_type: str | None) -> str | None:
    """Only Gregorian generated year/month keys have the declared encodings."""
    if (normalize_calendar_type(calendar_type) or "standard") != "standard":
        return None
    return {"year": "year_integer", "month": "month_integer"}.get(component)


_DEFAULT_TIME_CALCS: list[str] = [
    "lag", "parallel_period", "period_to_date", "moving_window",
]
DATE_HIERARCHY_TEMPLATES: dict[str, list[tuple[str, str]]] = {
    "y_m_d": [("year", "Year"), ("month", "Month"), ("day", "Day")],
    "y_q_m_d": [("year", "Year"), ("quarter", "Quarter"), ("month", "Month"), ("day", "Day")],
    "y_h_q_m_d": [
        ("year", "Year"),
        ("half_year", "Half-Year"),
        ("quarter", "Quarter"),
        ("month", "Month"),
        ("day", "Day"),
    ],
    "y_w_d": [("year", "Year"), ("week", "Week"), ("day", "Day")],
    "y_m_w_d": [("year", "Year"), ("month", "Month"), ("week", "Week"), ("day", "Day")],
}


def _date_hierarchy_components(
    template: str, calendar_type: str | None, *, field: str = "template",
) -> list[tuple[str, str]]:
    components = DATE_HIERARCHY_TEMPLATES[template]
    if calendar_type == "iso_week":
        if template == "y_w_d":
            return CALENDAR_HIERARCHY_TEMPLATES["iso_week"]
        raise _validation_error(
            "An ISO week hierarchy must use ISO Year, ISO Week and Day (y_w_d).",
            field=field, code="C1",
        )
    if any(component == "week" for component, _ in components):
        raise _validation_error(
            "ISO weeks require an ISO week calendar and the ISO Year, ISO Week and Day template (y_w_d).",
            field=field, code="C1",
        )
    return components

# Bug-7203/7204: calendar-type-specific hierarchy level templates.
# Each entry maps a calendar type to its default hierarchy levels as a list of
# (component, level_display_name) tuples.  For expression-capable types the
# component drives the _date_component_expression UDA generator.  For
# table-bound types the component names match the physical column names on the
# calendar table (from CALENDAR_COLUMN_SETS in calendar_dialects.py), and levels
# are built from those columns directly.
#
# These templates implement the spec in architecture_multi-calendar.md
# "Hierarchy Pre-Population by Calendar Type".
CALENDAR_HIERARCHY_TEMPLATES: dict[str, list[tuple[str, str]]] = {
    "standard": [
        ("year", "Year"), ("half_year", "Half-Year"), ("quarter", "Quarter"),
        ("month", "Month"), ("day", "Day"),
    ],
    "fiscal": [
        ("year", "Fiscal Year"), ("half_year", "Fiscal Half"),
        ("quarter", "Fiscal Quarter"), ("month", "Fiscal Period"), ("day", "Day"),
    ],
    "iso_week": [
        ("year", "ISO Year"), ("week", "ISO Week"), ("day", "Day"),
    ],
    "thai_buddhist": [
        ("year", "Thai Year"), ("quarter", "Quarter"),
        ("month", "Month"), ("day", "Day"),
    ],
    "retail_445": [
        ("retail_year", "Retail Year"), ("retail_quarter", "Retail Quarter"),
        ("retail_period", "Retail Period"), ("retail_week", "Retail Week"),
    ],
    "hijri": [
        ("hijri_year", "Hijri Year"), ("hijri_month", "Hijri Month"),
        ("hijri_day", "Hijri Day"),
    ],
}

# Bug-7204: for table-bound calendar types, map each hierarchy component to
# the physical column name on the calendar table and a time_unit value.
# These are used to build hierarchy levels from actual calendar table columns
# rather than from EXTRACT-based UDA expressions.
_TABLE_BOUND_COMPONENT_TO_COLUMN: dict[str, dict[str, str]] = {
    # Fiscal calendars use these slots except that the month slot supplies the
    # fiscal period. Their separate year label is a display attribute.
    "year": {"column": "year_no", "time_unit": "year"},
    "half_year": {"column": "half_no", "time_unit": "half"},
    "quarter": {"column": "quarter_no", "time_unit": "quarter"},
    "month": {"column": "month_no", "time_unit": "month"},
    "day": {"column": "day_no", "time_unit": "day"},
    "week": {"column": "week_no", "time_unit": "week"},
    "retail_year": {"column": "retail_year", "time_unit": "year"},
    "retail_quarter": {"column": "retail_quarter", "time_unit": "quarter"},
    "retail_period": {"column": "retail_period", "time_unit": "month"},
    "retail_week": {"column": "retail_week", "time_unit": "week"},
    "hijri_year": {"column": "hijri_year", "time_unit": "year"},
    "hijri_month": {"column": "hijri_month", "time_unit": "month"},
    "hijri_day": {"column": "hijri_day", "time_unit": "day"},
}
_TIME_UNIT_TO_DATE_COMPONENT = {unit: component for component, unit in _DATE_COMPONENT_TO_TIME_UNIT.items()}


def _component_time_unit(component: str) -> str | None:
    return (_TABLE_BOUND_COMPONENT_TO_COLUMN.get(component) or {}).get(
        "time_unit", _DATE_COMPONENT_TO_TIME_UNIT.get(component),
    )


def _calendar_levels(
    calendar_type: str, grain: str | None, *, field: str,
) -> tuple[str, list[tuple[str, str]]]:
    """The template and levels generated for a registered calendar.

    Without a grain, every level of the calendar; with one, the calendar's own
    levels of that grain's time units, so the calendar's period math and level
    names stay. A grain needing a level the calendar does not have is refused
    (C1): an ISO week never goes under a calendar year, nor a month under an ISO
    year.
    """
    levels = CALENDAR_HIERARCHY_TEMPLATES[calendar_type]
    if grain is None:
        return calendar_type, levels
    by_unit = {_component_time_unit(component): (component, label) for component, label in levels}
    units = [_DATE_COMPONENT_TO_TIME_UNIT[component] for component, _ in DATE_HIERARCHY_TEMPLATES[grain]]
    missing = [unit for unit in units if unit not in by_unit]
    if missing:
        raise _validation_error(
            f"The {calendar_type} calendar has no {' or '.join(missing)} level. Choose a grain made of "
            f"its levels ({', '.join(label for _, label in levels)}), or no grain to use all of them.",
            field=field, code="C1",
        )
    return grain, [by_unit[unit] for unit in units]


settings = get_settings()
_logger = logging.getLogger(__name__)

# The caption column Tessallite generates in fiscal/retail calendars and adds
# to the calendar's model tables (``calendar.py`` ``_CALENDAR_YEAR_LABEL_COLUMN``,
# ``_ensure_calendar_year_label_column``); looked up only inside such a table.
_GENERATED_YEAR_LABEL_COLUMN = "year_label"


async def _introspect_batch_via_router(
    model_id: str,
    queries: list[tuple[str, str]],
    bearer: str,
    timeout_s: float = 60.0,
    *,
    source_id: str | None = None,
) -> dict[str, tuple[list[dict], list[str], str | None]]:
    """Execute a batch of raw SQL queries via the query-router.

    *queries* is a list of ``(key, sql)`` tuples. Returns a dict
    keyed by *key*, with ``(rows, columns, error_or_none)`` values.
    """
    if not queries:
        return {}
    from shared.middleware.internal_bypass import internal_request_headers

    url = f"{settings.QUERY_ROUTER_URL}/api/v1/introspect/batch"
    # Bug-13236: the router waits on the source; end this task's read-only
    # metadata transactions first so they hold no locks meanwhile.
    await release_task_sessions()
    headers = {"Authorization": f"Bearer {bearer}", **internal_request_headers()}
    body = {
        "model_id": model_id,
        "queries": [{"key": k, "raw_sql": s} for k, s in queries],
    }
    if source_id is not None:
        body["source_id"] = source_id
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.post(url, json=body, headers=headers)
        if resp.status_code >= 400:
            detail = router_refusal_text(resp)
            raise HTTPException(status_code=resp.status_code, detail=detail)
        data = resp.json()
        out: dict[str, tuple[list[dict], list[str], str | None]] = {}
        for item in data.get("results", []):
            out[item["key"]] = (item["rows"], item["columns"], item.get("error"))
        return out


def _hierarchy_wire_type(value: Any) -> str | None:
    """Explicit type tag for values whose JSON encoding loses scalar type."""
    if value is JSON_NULL_MEMBER or isinstance(value, (dict, list)):
        return "jsonb"
    for scalar, tag in ((Decimal, "decimal"), (datetime, "timestamp"),
                        (date, "date"), (time, "time"), (UUID, "uuid")):
        if isinstance(value, scalar):
            return tag
    return None


def _hierarchy_wire_value(value: Any) -> Any:
    """Keep structured decimals and JSON null lossless in the preview JSON."""
    return serialize_jsonb_value(value) if _hierarchy_wire_type(value) == "jsonb" else value


# Internal sidecar: a source column name can never collide with this key.
_PREVIEW_CAPTION = object()


async def _execute_via_router(
    model_id: str,
    sql: str,
    bearer: str,
    *,
    persona_id: str | None = None,
    timeout_s: float = 60.0,
    with_binding: bool = False,
    query_scope: dict | None = None,
    caption_columns: tuple[str | None, str, str] | None = None,
) -> list[dict] | tuple[list[dict], tuple[str | None, int | None, str | None]]:
    """Bug-9895: run one hierarchy-preview derivation on the PERSONA MODEL QUERY.

    The preview used to build ``SELECT DISTINCT <key> FROM <physical table>``
    with the compiled row-security predicate spliced into its ``WHERE`` and run
    it through ``/introspect/batch``, which applies no persona, no
    column-level security and no row-level security (persona-layering rule 4,
    audit row A37). It now posts the derivation to the query-router
    ``/execute`` path with the CALLER'S OWN bearer, so binding, the persona
    allow-list, persona default filters, column-level security and row-level
    security are applied by the one authority that applies them to every other
    query — the "equivalent by construction" shape of the rule, the same
    re-entry KPI evaluation uses (``api/kpis.py::_execute_via_router``).

    Unlike the KPI bridge this hop carries NO internal service scope: the
    caller's own privileges are the only privileges in play, which is what
    lets a viewer enumerate hierarchy members again (Bug-9900 closed the
    ``/introspect/batch`` route at modeller).
    """
    url = f"{settings.QUERY_ROUTER_URL}/api/v1/execute"
    # Bug-13236: the router waits on the source; end this task's read-only
    # metadata transactions first so they hold no locks meanwhile.
    await release_task_sessions()
    body: dict = {
        "model_id": model_id,
        "raw_query": sql,
        "protocol": "jdbc",
        # Bug-8070 discipline: declare the origin so hierarchy-preview traffic
        # is separable from BI-client traffic in the query log.
        "client_kind": "hierarchy_preview",
    }
    if persona_id is not None:
        body["persona_id"] = persona_id
    query_scope = query_scope or {}
    body.update({
        key: value for key, value in query_scope.items()
        if not key.startswith("_") and key != "expected_deployed_version_id"
    })
    if caption_columns is not None:
        # Caption casts keep the source's formatting, not a working area's.
        body["force_route"] = "source"
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.post(
            url, json=body, headers={"Authorization": f"Bearer {bearer}"},
        )
        if resp.status_code >= 400:
            detail = router_refusal_text(resp)
            raise HTTPException(status_code=resp.status_code, detail=detail)
        payload = resp.json()
        expected = query_scope.get("expected_deployed_version_id")
        if expected and payload.get("executed_deployed_version_id") != expected:
            raise HTTPException(status_code=409, detail="Deployed model changed; reload its field surface")
        # Bug-9920: an /execute client MUST tell "matched nothing" apart from
        # "row security denied every row" (shared/security/execute_contract.py).
        # Without this the preview reports an empty member list to a persona
        # that is simply not permitted to see any member -- the swallowed-denial
        # class of Bug-9880, on the hierarchy surface. The rows are already
        # empty in that case; what was missing is SAYING SO.
        if execute_response_denied_all(payload):
            raise RowSecurityDeniedError(
                "row security denies every row of this model for the caller, "
                "so no hierarchy member can be previewed"
            )
        types = payload.get("column_types") or {}
        rows = [
            {name: decode_member_source_value(value, types.get(name))
             for name, value in row.items()}
            for row in (payload.get("rows") or [])
        ]
        if caption_columns is not None:
            _display, _key, alias = caption_columns
            for row in rows:
                row[_PREVIEW_CAPTION] = row.pop(alias)
        if with_binding:
            return rows, (
                payload.get("executed_deployed_version_id"),
                payload.get("executed_deploy_epoch"),
                payload.get("receipt_id"),
            )
        return rows


async def _resolve_level_dimension_name(
    db, *, model_id: UUID, attribute_id: UUID, source: str,
) -> str | None:
    """Bug-9895: the MODEL DIMENSION a hierarchy level's key attribute is
    exposed as, or ``None`` when the attribute is not published as one.

    The preview is expressed over the persona model query, so a level is
    addressed by the name the binder resolves — never by its physical column.
    A level with no dimension cannot be expressed that way and is reported as
    a preview warning rather than silently falling back to a physical scan.
    """
    stmt = select(Dimension.name).where(
        Dimension.model_id == model_id,
        Dimension.is_invalid.is_(False),
    )
    if source == "physical_column":
        stmt = stmt.where(Dimension.source_column_id == attribute_id)
    else:
        stmt = stmt.where(Dimension.user_defined_attribute_id == attribute_id)
    return (await db.execute(stmt.order_by(Dimension.name).limit(1))).scalars().first()


async def _resolve_level_caption_dimension_name(
    db, *, model_id: UUID, level: HierarchyLevel,
) -> str | None:
    """Dimension name of a level's DISPLAY attribute (Bug-3617), or ``None``.

    When present it is selected alongside the key so ``MEMBER_CAPTION`` can
    differ from ``MEMBER_KEY`` on the XMLA wire.
    """
    row = (
        await db.execute(
            select(HierarchyLevelAttribute)
            .where(
                HierarchyLevelAttribute.level_id == level.id,
                HierarchyLevelAttribute.role == "display",
            )
            .order_by(HierarchyLevelAttribute.id)
        )
    ).scalars().first()
    if row is None:
        return None
    return await _resolve_level_dimension_name(
        db, model_id=model_id, attribute_id=row.attribute_id,
        source=row.attribute_source,
    )


def _preview_column_alias(dimensions: list[str], alias: str = "__member_caption") -> str:
    while alias in dimensions:
        alias += "_"
    return alias


def _preview_thrift_timestamp_keys(
    filters: list[tuple[str, str]],
    dimension_types: dict[str, str | None],
    dimension_connectors: dict[str, str | None],
    *,
    typed_keys: bool,
) -> dict[tuple[str, str], datetime]:
    """Select the coordinates whose actual Spark/Hive result must be checked.

    Both engines use the same connection and report TIMESTAMP in metadata.
    Their returned values distinguish instants from wall-clock timestamps.
    Compare those values before publishing a coordinate selected by a
    source's implicit string-to-timestamp conversion.
    """
    keys = {}
    for dim, token in filters:
        if normalize_connection_type(dimension_connectors.get(dim)) != "hadoop_spark":
            continue
        data_type = dimension_types.get(dim)
        if not data_type:
            continue
        declared = resolve_source_scalar_type(data_type, "hadoop_spark")
        if canonical_timestamp_type(declared, "hadoop_spark") != "TIMESTAMPTZ":
            continue
        value = decode_member_key_token(token)
        if not typed_keys and value == token:
            if "T" not in token and " " not in token:
                continue
            try:
                value = datetime.fromisoformat(token)
            except ValueError:
                continue
        if isinstance(value, datetime):
            keys[dim, token] = value
    return keys


def _preview_member_sql(
    model_slug: str,
    *,
    key_dimensions: list[str],
    caption_dimension: str | None,
    filters: list[tuple[str, str]],
    limit: int,
    dimension_types: dict[str, str | None] | None = None,
    dimension_connectors: dict[str, str | None] | None = None,
    typed_keys: bool = False,
    member_key: str | None = None,
    ordinal_alias: str | None = None,
    verified_timestamp_keys: dict[tuple[str, str], datetime] | None = None,
) -> str:
    """Render source captions over the persona-bound grouped member values.

    Bug-9895: the FROM is the MODEL, not a physical table, so the query-router
    binds it into the persona model query and layers this projection over it.
    Parent and ancestor URL tokens are decoded once and compared using the
    declared key type. JSONB string and numeric keys remain distinct. Legacy
    text parameters retain their existing spelling. sqlglot quotes literals.
    Caption functions stay outside that ordinary grouped read so restricted
    personas use the same source formatting as unrestricted callers.
    """
    captured_keys = verified_timestamp_keys or {}
    select_dims = list(dict.fromkeys([*key_dimensions, *(dim for dim, _ in captured_keys)]))
    if caption_dimension is not None and caption_dimension not in select_dims:
        select_dims.append(caption_dimension)
    cols = ", ".join(safe_ident(d) for d in select_dims)
    key = key_dimensions[-1]
    caption = caption_dimension or key
    types = dimension_types or {}
    connectors = dimension_connectors or {}
    expression = effective_member_caption_sql(
        safe_ident(caption), safe_ident(key),
        caption_data_type=types.get(caption), key_data_type=types.get(key),
    )
    alias = _preview_column_alias(select_dims)

    def predicate(dim: str, token: str) -> str:
        coordinate = (dim, token)
        value = captured_keys[coordinate] if coordinate in captured_keys else decode_member_key_token(token)
        column = safe_ident(dim)
        if value is None:
            return f"{column} IS NULL"
        declared_type = types.get(dim)
        type_token = normalize_type_token(declared_type)
        typed = typed_keys or value != token
        if type_token == "JSONB":
            # Legacy callers send the JSON document's text. Typed callers
            # send a native value, including unquoted string tokens.
            if isinstance(value, (date, time, UUID)):
                return "FALSE"
            json_text = serialize_jsonb_value(value) if typed else token
            literal = exp.Cast(
                this=exp.Literal.string(json_text),
                to=exp.DataType.build("jsonb"),
            ).sql(dialect="postgres")
            return f"{column} = {literal}"
        if typed:
            # Declared key types apply to each coordinate segment, including
            # text tokens that a source could coerce to another scalar type.
            family = type_family(declared_type)
            if type_token == "UUID":
                compatible = isinstance(value, UUID)
            elif family == DATETIME:
                connector = normalize_connection_type(connectors.get(dim))
                scalar_type = resolve_source_scalar_type(declared_type, connector)
                declaration = canonical_timestamp_type(scalar_type, connector or "postgresql")
                parsed = parse_scalar_type(declaration)
                kind = parsed.this if parsed else None
                if kind == exp.DType.DATE:
                    compatible = type(value) is date
                elif kind in {exp.DType.TIME, exp.DType.TIMETZ}:
                    compatible = type(value) is time and (
                        (value.utcoffset() is not None) == (kind == exp.DType.TIMETZ)
                    )
                else:
                    # An implicit source conversion can discard or supply a
                    # zone. Compare awareness before rendering the literal.
                    aware = kind == exp.DType.TIMESTAMPTZ
                    compatible = type(value) is datetime and kind in {
                        exp.DType.TIMESTAMP, exp.DType.TIMESTAMPTZ,
                    } and (
                        coordinate in captured_keys
                        or (value.utcoffset() is not None) == aware
                    )
            elif family == BOOLEAN:
                compatible = type(value) is bool
            elif family == NUMERIC:
                compatible = type(value) in (int, float, Decimal)
            elif family == TEXT:
                compatible = isinstance(value, str)
            else:
                compatible = not isinstance(value, (list, dict)) and value is not JSON_NULL_MEMBER
            if not compatible:
                return "FALSE"
        if not isinstance(value, str):
            scalar = value.isoformat() if isinstance(value, (date, datetime, time)) else str(value) if isinstance(value, UUID) else value
            literal = exp.convert(scalar).sql(dialect="postgres")
            return f"{column} = {literal}"
        if not typed:
            column = f"CAST({column} AS VARCHAR)"
        literal = exp.Literal.string(value).sql(dialect="postgres")
        return f"{column} = {literal}"

    sql = f"SELECT {cols} FROM {safe_ident(model_slug)}"
    if filters:
        preds = " AND ".join(predicate(dim, token) for dim, token in filters)
        sql += f" WHERE {preds}"
    sql += f" GROUP BY {cols}"
    sql = (
        f"SELECT DISTINCT {cols}, {expression} AS {safe_ident(alias)} "
        f"FROM ({sql}) AS {safe_ident('member_values')}"
    )
    if member_key is not None:
        # Rank inside the same parent and source ordering as a sibling preview.
        # Return only the requested coordinate, even beyond the preview cap.
        assert ordinal_alias is not None
        ordinal = safe_ident(ordinal_alias)
        ranked = (
            f"SELECT {cols}, {safe_ident(alias)}, "
            f"ROW_NUMBER() OVER (ORDER BY {safe_ident(key)}) - 1 AS {ordinal} "
            f"FROM ({sql}) AS {safe_ident('member_siblings')}"
        )
        # Two matches suffice to detect inconsistent metadata for one key.
        return (
            f"SELECT {cols}, {safe_ident(alias)}, {ordinal} "
            f"FROM ({ranked}) AS {safe_ident('ranked_members')} "
            f"WHERE {predicate(key, member_key)} LIMIT 2"
        )
    # Order by the KEY columns only; the caption rides along.
    sql += " ORDER BY " + ", ".join(str(i + 1) for i in range(len(key_dimensions)))
    return f"{sql} LIMIT {int(limit)}"


def _preview_level_count_sql(model_slug: str, *, dimension: str, limit: int) -> str:
    """Bounded distinct-member probe for one level's ``estimated_members``.

    Bug-9895: a PROJECTION, not an aggregate. ``COUNT(DISTINCT <dim>)`` binds
    the level's dimension as a MEASURE, so the persona gate denies it for every
    persona whose ``included_measure_ids`` does not list that dimension
    (``[PERSONA_DENY] reason=measure_not_included``) and the level count is
    lost for exactly the restricted personas the preview now serves. Counting
    the rows of the same bounded ``SELECT DISTINCT`` the members use keeps the
    probe on the persona's own projection surface, so it answers for every
    persona. The value stays what its field name says — an estimate bounded by
    the caller's ``sample_size``.
    """
    return (
        f"SELECT DISTINCT {safe_ident(dimension)} FROM {safe_ident(model_slug)} "
        f"LIMIT {int(limit)}"
    )


def _validation_error(
    message: str, *, field: str, code: str, status_code: int = status.HTTP_422_UNPROCESSABLE_CONTENT,
) -> HTTPException:
    """A refused request: 422 for an invalid request, 409 when it clashes with
    an object the model already holds."""
    return HTTPException(
        status_code=status_code,
        detail={"error": "validation_error", "message": message, "field": field, "code": code},
    )


def _not_found(message: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=message)


def _validated_segment_config(config: dict[str, Any]) -> dict[str, Any]:
    try:
        return validate_segment_config(config)
    except SegmentConfigError as exc:
        raise _validation_error(
            str(exc), field=exc.field or "segment_config", code=exc.code,
        ) from exc


def _require_time_kind_for_default(dimension_kind: str | None) -> None:
    """Only a time hierarchy can be the model's default time hierarchy."""
    if str(dimension_kind or "").strip().lower() != "time":
        raise _validation_error(
            "Only a time hierarchy can be the model's default time hierarchy. "
            "Set the hierarchy's kind to Time first.",
            field="is_default_time",
            code="H8",
        )


async def _clear_other_default_time(
    db, *, model_id: UUID, keep_id: UUID | None,
) -> None:
    """A model has one default time hierarchy: choosing one clears the others.

    Run before the chosen hierarchy's own flag is set, so the two rows never
    hold the flag at the same moment.
    """
    stmt = (
        update(HierarchyDefinition)
        .where(
            HierarchyDefinition.model_id == model_id,
            HierarchyDefinition.is_default_time.is_(True),
        )
        .values(is_default_time=False)
    )
    if keep_id is not None:
        stmt = stmt.where(HierarchyDefinition.id != keep_id)
    await db.execute(stmt)


# F-016-04: hierarchies now accept the full 6-type calendar vocabulary
# (was the 4-token {standard, fiscal, hijri, iso}). ``iso`` is normalised to
# ``iso_week`` before validation so the hierarchy side and the calendar-table
# side share one enum.
_VALID_CALENDAR_TYPES = CALENDAR_TYPES


def _validate_calendar_fields(
    calendar_type: str | None, fiscal_year_start_month: int | None
) -> None:
    # F-016-18: calendar-field validations carry calendar-specific codes (C1 /
    # C2). They previously reused H3 / H4, which the spec's code contract
    # (architecture_hierarchies.md, "Rules the model service
    # enforces") assigns to "level must
    # have exactly one key attribute" (H3) and "key reuse" (H4) — so a client
    # keying behaviour off ``code`` got mismatched meanings.
    calendar_type = normalize_calendar_type(calendar_type)
    if calendar_type is not None and calendar_type not in _VALID_CALENDAR_TYPES:
        raise _validation_error(
            f"calendar_type must be one of {sorted(_VALID_CALENDAR_TYPES)}.",
            field="calendar_type",
            code="C1",
        )
    if calendar_type == "fiscal":
        if fiscal_year_start_month is None:
            raise _validation_error(
                "fiscal_year_start_month is required when calendar_type is 'fiscal'.",
                field="fiscal_year_start_month",
                code="C2",
            )
        if not 1 <= fiscal_year_start_month <= 12:
            raise _validation_error(
                "fiscal_year_start_month must be between 1 and 12.",
                field="fiscal_year_start_month",
                code="C2",
            )
    elif fiscal_year_start_month is not None:
        raise _validation_error(
            "fiscal_year_start_month is only valid when calendar_type is 'fiscal'.",
            field="fiscal_year_start_month",
            code="C2",
        )




def _normalize_source(source: str, *, field: str) -> str:
    out = (source or "").strip()
    if out not in ALLOWED_ATTRIBUTE_SOURCES:
        raise _validation_error(
            f"Unsupported attribute source '{source}'",
            field=field,
            code="H3",
        )
    return out


def _normalize_hierarchy_type(raw_type: str) -> str:
    out = (raw_type or "").strip()
    if out not in ALLOWED_HIERARCHY_TYPES:
        raise _validation_error(
            f"Unsupported hierarchy type '{raw_type}'",
            field="type",
            code="D2",
        )
    return out


def _is_period_date_type(data_type: str | None) -> bool:
    """A calendar date or timestamp, by its declared type: the one shared
    classifier (``shared.connector_qualify.is_date_anchor_type``). Not a time
    of day, not an integer period key, and never decided from a name."""
    return is_date_anchor_type(data_type)


async def _require_period_date(db, *, project_id: UUID, model_id: UUID, date_config) -> None:
    """A declared period date is a date column or calculated field in this model."""
    try:
        reference = declared_period_date(date_config)
    except ValueError as exc:
        raise _validation_error(
            str(exc),
            field="date_config",
            code="D1",
        ) from exc
    if reference is None:
        return
    attribute_id, source = reference
    resolved = await _resolve_attribute(
        db, project_id=project_id, model_id=model_id, attribute_id=attribute_id, source=source,
    )
    if not _is_period_date_type(resolved.ref.data_type):
        raise _validation_error(
            "The period date must be a date. "
            f"'{resolved.ref.name}' is {resolved.ref.data_type}.",
            field="date_config",
            code="D1",
        )


@dataclass
class _ResolvedAttribute:
    ref: HierarchyAttributeRef
    table: ModelTable


@dataclass
class _ResolvedSqlAttribute:
    resolved: _ResolvedAttribute
    expression: str
    referenced_column_ids: list[UUID]


def _slugify_name(raw: str) -> str:
    lowered = (raw or "").strip().lower()
    out = "".join(ch if ch.isalnum() else "_" for ch in lowered)
    while "__" in out:
        out = out.replace("__", "_")
    return out.strip("_") or "attribute"


# Persisted name columns for auto-generated calendar aliases, hierarchies,
# UDAs and dimensions are all varchar(255). Auto-generation derives these
# from user-facing labels, so a pathological label (or a regression that lets
# a name grow) must never raise asyncpg StringDataRightTruncationError on the
# INSERT. This is a backstop only — the primary defence is deriving names from
# stable base columns and never re-consuming generated calendar-internal
# attributes (see _get_unassigned_date_cols).
_NAME_COLUMN_LIMIT = 255


def _clamp_to_limit(value: str | None, limit: int = _NAME_COLUMN_LIMIT) -> str | None:
    """Clamp *value* to *limit* characters.

    When truncation is required, a deterministic hash of the full value is
    appended so distinct over-long inputs keep distinct clamped outputs
    (uniqueness preserved for the model-scoped unique constraints on alias,
    hierarchy name, UDA name and dimension name).

    Bug-6706: the original 8-hex SHA-1 suffix gave only 32 bits of collision
    resistance — brute-forceable and likely to collide on large models with
    many auto-generated names. Upgraded to 16 hex chars of SHA-256 (64-bit
    collision resistance), which is practical for model-scoped uniqueness
    constraints and infeasible to brute-force.
    """
    if value is None or len(value) <= limit:
        return value
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    keep = limit - len(digest) - 1
    if keep < 1:
        return digest[:limit]
    return f"{value[:keep]}_{digest}"


def _calendar_hier_label(display_name: str | None, column_name: str) -> str:
    """The clamped '<label> Calendar' name used for an auto-generated date
    hierarchy and its calendar-alias display_name.

    The explicit batch-date setup uses this varchar(255)-safe name so a
    repeated selection recognizes its existing hierarchy.
    """
    return _clamp_to_limit(f"{display_name or column_name} Calendar")


@asynccontextmanager
async def _date_generation_name_conflicts(db):
    """Translate the database uniqueness backstop and roll back the whole write."""
    try:
        yield
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise
        await db.rollback()
        raise _validation_error(
            "A name used to generate the date hierarchy already exists. Rename the conflicting "
            "hierarchy, attribute or date, then retry.",
            field="name", code="H1", status_code=status.HTTP_409_CONFLICT,
        ) from exc


async def _next_calendar_alias(db, model_id: UUID, col_name: str, used: set[str]) -> str:
    """Return '{col_slug}_calendar', auto-sequenced if already taken in model or used set."""
    existing = set(
        (
            await db.execute(select(ModelTable.alias).where(ModelTable.model_id == model_id))
        ).scalars().all()
    ) | used
    # Clamp the base leaving headroom for the "_<n>" uniqueness suffix so the
    # persisted alias (varchar(255)) can never overflow even for a very long
    # column name.
    base = _clamp_to_limit(f"{_slugify_name(col_name)}_calendar", _NAME_COLUMN_LIMIT - 8)
    if base not in existing:
        return base
    n = 2
    while f"{base}_{n}" in existing:
        n += 1
    return f"{base}_{n}"


def _date_component_expression(
    source_expr: str, component: str, calendar: str = "standard", fiscal_start: int = 1,
) -> str:
    try:
        return calendar_component_sql(source_expr, component, calendar, fiscal_start)
    except KeyError:
        raise _validation_error(
            f"Unsupported date hierarchy component '{component}'",
            field="template",
            code="D2",
        ) from None


def _calendar_component_expression(
    source_expr: str,
    component: str,
    calendar_type: str | None = None,
    fiscal_year_start_month: int | None = None,
) -> str:
    """Generate period math aligned with calendar tables and time variants."""
    cal = normalize_calendar_type(calendar_type) or "standard"
    if cal in TABLE_BOUND_CALENDAR_TYPES:
        raise _validation_error(
            f"Calendar type '{cal}' is table-bound: its date-hierarchy level "
            f"keys must come from the bound calendar table's period columns, not "
            f"a Gregorian expression on the fact date. Bind the calendar and use "
            f"calendar auto-create instead of an expression-based date hierarchy.",
            field="calendar_type",
            code="C1",
        )
    return _date_component_expression(source_expr, component, cal, fiscal_year_start_month or 1)


def _can_reuse_generated_uda(
    attribute: UserDefinedAttribute, expression: str, output_data_type: str,
) -> bool:
    if not attribute.validated or attribute.output_data_type != output_data_type:
        return False
    if output_data_type == "integer":
        return matches_calendar_key(attribute.expression, expression)
    return attribute.expression == expression


async def _resolve_generated_uda_names(
    db,
    *,
    model_id: UUID,
    table_id: UUID,
    name_expr_pairs: list[tuple[str, str]],
    output_data_type: str,
) -> dict[str, UserDefinedAttribute]:
    """Reject name conflicts and return the existing rows generation may reuse."""
    if not name_expr_pairs:
        return {}
    columns = (await db.execute(
        select(ModelColumn.model_table_id, ModelColumn.column_name)
        .where(ModelColumn.model_table_id == table_id)
    )).all()
    attributes = (await db.execute(
        select(UserDefinedAttribute).where(
            UserDefinedAttribute.model_id == model_id,
            UserDefinedAttribute.table_id == table_id,
        )
    )).scalars().all()
    physical, existing = uda_table_names(table_id, attributes, columns)

    seen: set[str] = set()
    reusable: dict[str, UserDefinedAttribute] = {}
    for name, expression in name_expr_pairs:
        name = name.strip()
        key = name.lower()
        if not key or key in seen:
            raise _validation_error(
                f"Generated attribute name '{name}' is duplicated." if key
                else "Generated attribute name cannot be empty.",
                field="name", code="H1",
            )
        seen.add(key)
        matches = existing.get(key, [])
        if key in physical or (matches and (
            len(matches) != 1 or not _can_reuse_generated_uda(matches[0], expression, output_data_type)
        )):
            raise _validation_error(
                f"Generated attribute name '{name}' conflicts with an existing table attribute.",
                field="name", code="H1", status_code=status.HTTP_409_CONFLICT,
            )
        if matches:
            reusable[key] = matches[0]
    return reusable


async def _resolve_sql_attribute(
    db,
    *,
    project_id: UUID,
    model_id: UUID,
    attribute_id: UUID,
    source: str,
    require_dimension_table: bool = False,
    connector: str = "postgresql",
    table_alias: str | None = None,
) -> _ResolvedSqlAttribute:
    resolved = await _resolve_attribute(
        db,
        project_id=project_id, model_id=model_id,
        attribute_id=attribute_id,
        source=source,
        require_dimension_table=require_dimension_table,
    )

    if source == "physical_column":
        col_ref = quote_identifier(connector, resolved.ref.name)
        if table_alias:
            col_ref = f"{quote_identifier(connector, table_alias)}.{col_ref}"
        return _ResolvedSqlAttribute(
            resolved=resolved,
            expression=col_ref,
            referenced_column_ids=[resolved.ref.id],
        )

    uda = await load_scoped_record(db, UserDefinedAttribute, attribute_id, model_id=model_id)
    if uda is None:
        raise _not_found("Attribute not found")
    refs_result = await db.execute(
        select(UserDefinedAttributeColumnRef.column_id).where(
            UserDefinedAttributeColumnRef.attribute_id == uda.id
        )
    )
    ref_col_ids = [row[0] for row in refs_result.fetchall() if row[0] is not None]
    transpiled = _transpile_uda_expression(
        uda.expression, connector, table_alias=table_alias,
    )
    return _ResolvedSqlAttribute(
        resolved=resolved,
        expression=f"({transpiled})",
        referenced_column_ids=ref_col_ids,
    )


async def _create_generated_uda(
    db,
    *,
    model_id: UUID,
    table_id: UUID,
    name: str,
    expression: str,
    output_data_type: str,
    referenced_column_ids: list[UUID],
    description: str | None = None,
    reusable: UserDefinedAttribute | None = None,
    history_capture: dict | None = None,
) -> UserDefinedAttribute:
    if reusable is not None:
        return reusable

    stored_expression = cast_calendar_key(expression) if output_data_type == "integer" else expression
    uda = UserDefinedAttribute(
        model_id=model_id,
        table_id=table_id,
        name=name,
        expression=stored_expression,
        output_data_type=output_data_type,
        description=description,
        validated=True,
        validation_error=None,
        is_generated=True,
    )
    db.add(uda)
    await db.flush()
    if history_capture is not None:
        history_capture.setdefault("generated_uda_ids", []).append(uda.id)
    for col_id in set(referenced_column_ids):
        db.add(
            UserDefinedAttributeColumnRef(
                attribute_id=uda.id,
                column_id=col_id,
            )
        )
    return uda


async def _publish_level_dimension(
    db,
    *,
    model_id: UUID,
    table_id: UUID,
    name: str,
    display_name: str | None,
    time_grain: str | None,
    description: str,
    key_id: UUID,
    key_source: str,
) -> Dimension | None:
    """Publish a generated level key as a time dimension, once per attribute.

    The key itself decides whether it is already published, never the generated
    name: same-named dates on two tables are different columns (constitution
    1.6a). When another field holds the name, the table's name is prefixed, as
    for table attributes. Returns the new dimension, or None when the key was
    already published.
    """
    backing = (
        Dimension.source_column_id if key_source == "physical_column" else Dimension.user_defined_attribute_id
    )
    if await db.scalar(
        select(Dimension.id).where(Dimension.model_id == model_id, backing == key_id).limit(1)
    ) is not None:
        return None
    taken = {
        str(field).lower()
        for field in (await db.scalars(
            select(Dimension.name).where(Dimension.model_id == model_id)
            .union_all(select(Measure.name).where(Measure.model_id == model_id))
        )).all()
    }
    if name.lower() in taken:
        table = await load_scoped_record(db, ModelTable, table_id, model_id=model_id)
        name = _clamp_to_limit(resolve_unique_name(
            name, _slugify_name(table.alias or ""), _slugify_name(table.physical_name or ""), taken,
        ))
    dimension = Dimension(
        id=uuid4(),
        model_id=model_id,
        name=name,
        display_name=display_name,
        source_column_id=key_id if key_source == "physical_column" else None,
        user_defined_attribute_id=key_id if key_source == "user_defined_attribute" else None,
        is_time_dim=True,
        time_grain=time_grain,
        description=description,
    )
    db.add(dimension)
    return dimension


async def _resolve_attribute(
    db,
    *,
    project_id: UUID,
    model_id: UUID,
    attribute_id: UUID,
    source: str,
    require_dimension_table: bool = False,
) -> _ResolvedAttribute:
    source = _normalize_source(source, field="attribute_source")
    if source == "physical_column":
        col = await db.scalar(
            scoped_select(ModelColumn, model_id=model_id, project_id=project_id)
            .where(ModelColumn.id == attribute_id)
        )
        if col is None:
            raise _not_found("Attribute not found")
        table = await load_scoped_record(db, ModelTable, col.model_table_id, model_id=model_id)
        if table is None:
            raise _not_found("Attribute not found")
        data_type = await column_type(db, col)
        name = col.column_name
        table_name = table.alias or table.display_name or table.physical_name
    else:
        uda = await load_scoped_record(db, UserDefinedAttribute, attribute_id, model_id=model_id)
        if uda is None:
            raise _not_found("Attribute not found")
        table = await load_scoped_record(db, ModelTable, uda.table_id, model_id=model_id)
        if table is None:
            raise _not_found("Attribute not found")
        data_type = uda.output_data_type
        name = uda.name
        table_name = table.alias or table.display_name or table.physical_name

    if require_dimension_table and is_fact_table(table):
        raise _validation_error(
            f"Attribute '{name}' belongs to a fact table. Hierarchy levels can only use dimension table attributes.",
            field="key_attribute_id",
            code="H7",
        )

    return _ResolvedAttribute(
        ref=HierarchyAttributeRef(
            id=attribute_id,
            name=name,
            table_id=table.id,
            table_name=table_name,
            data_type=data_type,
            source=source,
        ),
        table=table,
    )


def _check_key_encoding(
    hierarchy: HierarchyDefinition, encoding: str | None, *, time_unit, key_data_type,
) -> None:
    """Bug-10719: a declared key encoding must fit its level and hierarchy."""
    if encoding is None:
        return
    reason = _key_encoding_error(
        encoding,
        time_unit=time_unit,
        key_data_type=key_data_type,
        hierarchy_kind=hierarchy.dimension_kind,
        calendar_type=hierarchy.calendar_type,
        date_config=hierarchy.date_config,
    )
    if reason:
        raise _validation_error(reason, field="key_encoding", code="D2")


async def _checked_level_attributes(
    db, *, project_id: UUID, model_id: UUID, key_table_id: UUID, attributes,
) -> list[tuple[UUID, str, str]]:
    """A level's attributes as ``(attribute_id, source, role)``, checked (H3).

    Each role is known and each attribute takes one role on the level. A level
    has at most one comparison value; it is an attribute of the key's table
    and backs a field of the model, so the time comparison reads it through
    the persona's model query. The level dialog offers exactly these
    attributes. Refused here, before any row is written, with a message that
    names the attribute.
    """
    checked: list[tuple[UUID, str, str]] = []
    resolved_attributes: list[dict] = []
    for attr in attributes:
        source = _normalize_source(attr.attribute_source, field="attribute_source")
        resolved = await _resolve_attribute(
            db,
            project_id=project_id, model_id=model_id,
            attribute_id=attr.attribute_id,
            source=source,
            require_dimension_table=False,
        )
        published = None
        if attr.role == COMPARISON_ROLE:
            backing = (
                Dimension.source_column_id if source == "physical_column"
                else Dimension.user_defined_attribute_id
            )
            published = await db.scalar(
                select(Dimension.id)
                .where(Dimension.model_id == model_id, backing == attr.attribute_id)
                .limit(1)
            )
        resolved_attributes.append({
            "attribute_id": attr.attribute_id, "role": attr.role,
            "name": resolved.ref.name, "table_id": resolved.table.id,
            "published": published is not None,
        })
        checked.append((attr.attribute_id, source, attr.role))
    reason = level_attributes_error(resolved_attributes, key_table_id=key_table_id)
    if reason:
        raise _validation_error(reason, field="attributes", code="H3")
    return checked


async def _load_hierarchy_or_404(db, model_id: UUID, hierarchy_id: UUID) -> HierarchyDefinition:
    h = await load_scoped_record(db, HierarchyDefinition, hierarchy_id, model_id=model_id)
    if h is None:
        raise _not_found("Hierarchy not found")
    return h


async def _load_level_or_404(
    db,
    *,
    hierarchy_id: UUID,
    level_id: UUID,
) -> HierarchyLevel:
    level = await load_scoped_record(db, HierarchyLevel, level_id, hierarchy_id=hierarchy_id)
    if level is None:
        raise _not_found("Hierarchy level not found")
    return level


async def _levels_for_hierarchy(db, hierarchy_id: UUID) -> list[HierarchyLevel]:
    result = await db.execute(
        select(HierarchyLevel)
        .where(HierarchyLevel.hierarchy_id == hierarchy_id)
        .order_by(HierarchyLevel.ordinal)
    )
    return list(result.scalars().all())


async def _referenced_uda_ids(
    db, *, model_id: UUID, uda_ids: list[UUID], outside_hierarchy_id: UUID | None = None,
) -> set[UUID]:
    """The given attributes that a hierarchy level, level attribute, measure or
    another calculated field uses.

    Their companion dimension is not a use. ``outside_hierarchy_id`` leaves out
    the uses by that hierarchy's own levels.
    """
    if not uda_ids:
        return set()
    level_keys = select(HierarchyLevel.key_attribute_id).where(
        HierarchyLevel.key_attribute_source == "user_defined_attribute",
        HierarchyLevel.key_attribute_id.in_(uda_ids),
    )
    level_attrs = select(HierarchyLevelAttribute.attribute_id).where(
        HierarchyLevelAttribute.attribute_source == "user_defined_attribute",
        HierarchyLevelAttribute.attribute_id.in_(uda_ids),
    )
    if outside_hierarchy_id is not None:
        level_keys = level_keys.where(HierarchyLevel.hierarchy_id != outside_hierarchy_id)
        level_attrs = level_attrs.join(
            HierarchyLevel, HierarchyLevel.id == HierarchyLevelAttribute.level_id,
        ).where(HierarchyLevel.hierarchy_id != outside_hierarchy_id)
    level_keys = await db.execute(level_keys)
    level_attrs = await db.execute(level_attrs)
    measure_refs = await db.execute(
        select(Measure.user_defined_attribute_id).where(
            Measure.model_id == model_id,
            Measure.user_defined_attribute_id.in_(uda_ids),
        )
    )
    referenced = {
        row[0]
        for result in (level_keys, level_attrs, measure_refs)
        for row in result.fetchall()
        if row[0] is not None
    }
    for uda_id in uda_ids:
        if uda_id in referenced:
            continue
        attribute = await load_scoped_record(db, UserDefinedAttribute, uda_id, model_id=model_id)
        if attribute is not None and await uda_dependents(
            db, table_id=attribute.table_id, name=attribute.name, exclude_id=attribute.id,
        ):
            referenced.add(uda_id)
    return referenced


async def _delete_unreferenced_generated_udas(
    db,
    *,
    model_id: UUID,
    candidate_uda_ids: list[UUID],
) -> list[UUID]:
    """Delete each candidate UDA only when nothing references it any more.

    Generated date hierarchies share level-key UDAs between hierarchies built on
    the same column. The old
    delete path removed every level-key UDA unconditionally, so deleting one
    hierarchy hard-deleted UDAs that a sibling hierarchy's level still keyed on,
    leaving dangling ``key_attribute_id`` references (F-016-07).

    MUST be called AFTER the target hierarchy/levels are deleted and flushed so
    the surviving-reference query reflects post-deletion state. A UDA is kept if
    any surviving ``HierarchyLevel``, ``HierarchyLevelAttribute`` or ``Measure``
    still references it. The UDA's companion generated ``Dimension`` (one per UDA,
    shared across sibling hierarchies built on the same column) is NOT a pin — it
    is deleted alongside the UDA so a kept UDA keeps its dimension and a removed
    UDA removes it. Returns the UDA ids actually deleted.
    """
    if not candidate_uda_ids:
        return []

    # A legacy level can name another model's attribute; using it does not own it.
    owned = set((await db.execute(
        select(UserDefinedAttribute.id).where(
            UserDefinedAttribute.model_id == model_id,
            UserDefinedAttribute.id.in_(candidate_uda_ids),
        )
    )).scalars().all())
    candidates = [uid for uid in dict.fromkeys(candidate_uda_ids) if uid in owned]
    referenced = await _referenced_uda_ids(db, model_id=model_id, uda_ids=candidates)
    deletable = [uid for uid in candidates if uid not in referenced]
    if not deletable:
        return []

    from src.api.dimensions import assert_dimensions_deletable

    dimension_scope = (
        Dimension.model_id == model_id,
        Dimension.user_defined_attribute_id.in_(deletable),
    )
    names = (await db.execute(select(Dimension.name).where(*dimension_scope))).scalars().all()
    await assert_dimensions_deletable(db, model_id, set(names))
    # Remove the companion virtual dimensions, the column refs, then the UDAs.
    await db.execute(delete(Dimension).where(*dimension_scope))
    await db.execute(
        delete(UserDefinedAttributeColumnRef).where(
            UserDefinedAttributeColumnRef.attribute_id.in_(deletable)
        )
    )
    await db.execute(
        delete(UserDefinedAttribute).where(UserDefinedAttribute.id.in_(deletable))
    )
    return deletable


def _calendar_instance_clause(model_id: UUID):
    """SQL boolean: the enclosing query's ``ModelTable`` row is a calendar
    instance in *model_id* — the single source of truth for "calendar-internal"
    used by the unassigned-date scan and the
    hierarchy-delete companion-alias collector (Bug-6683).

    Three shapes qualify:
      * marked alias (``calendar_table_id`` set) — normal auto-create output;
      * calendar spine (``table_type == 'calendar'``) — the registered
        calendar source table, whose backlink can be NULL when unbound;
      * unmarked alias — batch-date against an UNBOUND spine creates
        ``dim_detail`` aliases with ``calendar_table_id = NULL``; they are
        identified by sharing a spine's SOURCE-SCOPED physical_name
        (correlated EXISTS, so a same-named table in a different source does
        NOT qualify).
    """
    spine = aliased(ModelTable)
    return or_(
        ModelTable.calendar_table_id.is_not(None),
        ModelTable.table_type == "calendar",
        select(spine.id)
        .where(
            spine.model_id == model_id,
            spine.table_type == "calendar",
            spine.source_id == ModelTable.source_id,
            spine.physical_name == ModelTable.physical_name,
        )
        .exists(),
    )


async def _collect_companion_alias_table_ids(
    db, *, model_id: UUID, levels: list[HierarchyLevel]
) -> set[UUID]:
    """Return the ids of dedicated calendar-alias ModelTables that hold this
    hierarchy's level-key UDAs.

    Explicitly chosen table-bound date hierarchies (batch-date) materialise a
    companion ``dim_detail`` alias ModelTable — one per fact date column — that
    carries a calendar date-key column + the level UDAs, joined many-to-one to
    the fact column (``batch-date``). Candidates are DEDICATED companion aliases only:
    ``table_type == 'dim_detail'`` rows that are calendar instances per
    ``_calendar_instance_clause`` — i.e. marked aliases (calendar_table_id
    set) and UNMARKED aliases created by batch-date against an unbound
    calendar (calendar_table_id NULL, spine physical_name match), which the
    previous marker-only predicate leaked on delete, leaving the alias + join
    behind so recreate cycles accumulated ``_2``-suffixed aliases (Bug-6683
    external review).

    Calendar SPINE registrations (``table_type == 'calendar'``) are explicitly
    NOT candidates: a spine is the model's calendar registration, never a
    per-fact-column companion, and deleting a user hierarchy that happens to
    key on a spine-hosted UDA must not tear the registration down (Bug-6683
    round-4 external review; this also tightens the pre-existing
    collectability of bound spines under the old marker-only predicate). The
    fact/dimension tables a *user* hierarchy keys on never match the clause,
    so they are never collected here; the reference scan in
    ``_delete_orphaned_companion_aliases`` remains the deletion safety net.
    """
    uda_ids = [
        lvl.key_attribute_id
        for lvl in levels
        if lvl.key_attribute_source == "user_defined_attribute" and lvl.key_attribute_id
    ]
    if not uda_ids:
        return set()
    rows = await db.execute(
        select(ModelTable.id)
        .join(UserDefinedAttribute, UserDefinedAttribute.table_id == ModelTable.id)
        .where(
            ModelTable.model_id == model_id,
            ModelTable.table_type == "dim_detail",
            _calendar_instance_clause(model_id),
            UserDefinedAttribute.id.in_(uda_ids),
        )
    )
    return {r[0] for r in rows.fetchall()}


async def _delete_orphaned_companion_aliases(
    db, *, model_id: UUID, candidate_table_ids: set[UUID]
) -> list[UUID]:
    """Delete each candidate calendar-alias ModelTable that nothing references
    any more (F-016-13).

    MUST run AFTER the hierarchy, its levels and its unreferenced generated
    UDAs are deleted and flushed. An alias is kept if any surviving
    ``HierarchyLevel`` / ``HierarchyLevelAttribute`` keys on a UDA that still
    lives on it, any ``Dimension`` uses such a UDA, a physical column on the
    alias or the alias in a calculation, or a ``Measure``'s source column or
    calendar/date binding still points at the alias.
    Deleting the ModelTable cascades its ModelColumns/UDAs; the companion
    ``Join`` rows are removed explicitly first (no ON DELETE cascade).
    """
    if not candidate_table_ids:
        return []

    # Saved lineage can omit live dependencies in legacy calculations.
    # Ordinary source queries can resolve an input by column name through a join.
    expressions = (await db.execute(
        select(Dimension.calc_expression).where(
            Dimension.model_id == model_id, Dimension.calc_expression.is_not(None),
        ).distinct()
    )).scalars().all()
    calculation_columns: set[str] = set()
    calculation_aliases: set[str] = set()
    for expression in expressions:
        if not expression:
            continue
        try:
            refs = validate_calc_expression(expression).column_refs
        except CalcDimensionValidationError:
            return []  # The calculation's dependencies cannot be ruled out.
        calculation_columns.update(ref.column.lower() for ref in refs)
        calculation_aliases.update(ref.table.lower() for ref in refs if ref.table)

    deleted: list[UUID] = []
    for table_id in candidate_table_ids:
        # UDAs that still live on this alias table.
        surviving_uda_ids = {
            r[0]
            for r in (
                await db.execute(
                    select(UserDefinedAttribute.id).where(
                        UserDefinedAttribute.table_id == table_id
                    )
                )
            ).fetchall()
        }
        if surviving_uda_ids:
            # Any surviving hierarchy level/level-attribute still keying on one
            # of them pins the whole alias.
            lvl_ref = (
                await db.execute(
                    select(HierarchyLevel.id)
                    .where(
                        HierarchyLevel.key_attribute_source == "user_defined_attribute",
                        HierarchyLevel.key_attribute_id.in_(surviving_uda_ids),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if lvl_ref is not None:
                continue
            lvl_attr_ref = (
                await db.execute(
                    select(HierarchyLevelAttribute.id)
                    .where(
                        HierarchyLevelAttribute.attribute_source == "user_defined_attribute",
                        HierarchyLevelAttribute.attribute_id.in_(surviving_uda_ids),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if lvl_attr_ref is not None:
                continue
            dim_ref = (
                await db.execute(
                    select(Dimension.id)
                    .where(
                        Dimension.model_id == model_id,
                        Dimension.user_defined_attribute_id.in_(surviving_uda_ids),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if dim_ref is not None:
                continue
            meas_ref = (
                await db.execute(
                    select(Measure.id)
                    .where(
                        Measure.model_id == model_id,
                        Measure.user_defined_attribute_id.in_(surviving_uda_ids),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if meas_ref is not None:
                continue

        alias_column_ids = select(ModelColumn.id).where(ModelColumn.model_table_id == table_id)
        dimension_ref = (
            await db.execute(
                select(Dimension.id).where(
                    Dimension.model_id == model_id,
                    or_(
                        Dimension.source_column_id.in_(alias_column_ids),
                        Dimension.calc_expression_tables.contains([str(table_id)]),
                    ),
                ).limit(1)
            )
        ).scalar_one_or_none()
        if dimension_ref is not None:
            continue

        measure_ref = (
            await db.execute(
                select(Measure.id)
                .where(
                    Measure.model_id == model_id,
                    or_(
                        Measure.source_column_id.in_(alias_column_ids),
                        Measure.calendar_model_table_id == table_id,
                        Measure.resolved_date_col_id.in_(alias_column_ids),
                        Measure.date_dimension_column_id.in_(alias_column_ids),
                        Measure.date_dimension_uda_id.in_(
                            select(UserDefinedAttribute.id).where(
                                UserDefinedAttribute.table_id == table_id
                            )
                        ),
                    ),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if measure_ref is not None:
            continue

        alias_tbl = await load_scoped_record(db, ModelTable, table_id, model_id=model_id)
        if alias_tbl is None or (alias_tbl.alias or "").lower() in calculation_aliases:
            continue
        if calculation_columns:
            alias_columns = (await db.execute(
                select(ModelColumn.column_name).where(ModelColumn.model_table_id == table_id)
            )).scalars().all()
            if any(name.lower() in calculation_columns for name in alias_columns):
                continue

        # Orphan: remove its joins, then the table (cascades columns + UDAs).
        await db.execute(
            delete(Join).where(
                Join.model_id == model_id,
                or_(
                    Join.left_table_id == table_id,
                    Join.right_table_id == table_id,
                ),
            )
        )
        await db.delete(alias_tbl)
        deleted.append(table_id)
    if deleted:
        await db.flush()
    return deleted


async def _collect_level_uda_ids(db, levels: list[HierarchyLevel], *, model_id: UUID) -> list[UUID]:
    """This model's generated UDA ids keyed by, or attached to, the given levels (deduplicated).

    Bug-10894: only attributes the product generated for a hierarchy are
    cleanup candidates. A modeller's own calculated field used as a level key
    is part of the model, not of the hierarchy: deleting the hierarchy removed
    it and its dimension, and Undo could then not restore the level.
    """
    ids: list[UUID] = [
        lvl.key_attribute_id
        for lvl in levels
        if lvl.key_attribute_source == "user_defined_attribute"
    ]
    level_ids = [lvl.id for lvl in levels]
    if level_ids:
        attr_rows = await db.execute(
            select(HierarchyLevelAttribute.attribute_id).where(
                HierarchyLevelAttribute.level_id.in_(level_ids),
                HierarchyLevelAttribute.attribute_source == "user_defined_attribute",
            )
        )
        ids.extend(r[0] for r in attr_rows.fetchall() if r[0] is not None)
    ids = list(dict.fromkeys(ids))
    if not ids:
        return []
    generated = await db.execute(
        select(UserDefinedAttribute.id).where(
            UserDefinedAttribute.model_id == model_id,
            UserDefinedAttribute.id.in_(ids),
            UserDefinedAttribute.is_generated.is_(True),
        )
    )
    kept = {row[0] for row in generated.fetchall()}
    return [uda_id for uda_id in ids if uda_id in kept]


async def _build_join_graph(db, model_id: UUID) -> dict[UUID, set[UUID]]:
    result = await db.execute(select(Join).where(Join.model_id == model_id))
    graph: dict[UUID, set[UUID]] = defaultdict(set)
    for j in result.scalars().all():
        graph[j.left_table_id].add(j.right_table_id)
        graph[j.right_table_id].add(j.left_table_id)
    return graph


def _has_table_path(graph: dict[UUID, set[UUID]], start: UUID, end: UUID) -> bool:
    if start == end:
        return True
    queue: deque[UUID] = deque([start])
    seen: set[UUID] = {start}
    while queue:
        cur = queue.popleft()
        for nxt in graph.get(cur, set()):
            if nxt in seen:
                continue
            if nxt == end:
                return True
            seen.add(nxt)
            queue.append(nxt)
    return False


def _time_level_order_detail(levels: list[HierarchyLevel]) -> dict[str, Any] | None:
    previous = None
    previous_rank = None
    for level in levels:
        rank = _TIME_GRAIN_RANK.get(getattr(level, "time_unit", None))
        if rank is None:
            continue
        if previous_rank is not None and rank > previous_rank:
            return {
                "reason": (
                    f"Time levels must go from coarser to finer. "
                    f"Move '{level.name}' before '{previous.name}'."
                ),
                "reason_key": "hierarchies.healthIssue.timeLevelOrderReason",
                "reason_params": {"level": level.name, "beforeLevel": previous.name},
            }
        previous, previous_rank = level, rank
    return None


def _week_level_detail(calendar_type: str | None, levels: list[HierarchyLevel]) -> dict[str, Any] | None:
    return week_level_detail(calendar_type, [(getattr(level, "time_unit", None), level.name) for level in levels])


async def _validate_hierarchy_levels(db, hierarchy: HierarchyDefinition, *, project_id: UUID) -> None:
    levels = await _levels_for_hierarchy(db, hierarchy.id)
    if not levels:
        return

    expected = list(range(len(levels)))
    found = [lvl.ordinal for lvl in levels]
    if found != expected:
        raise _validation_error(
            "Level ordinals must be contiguous integers starting from 0.",
            field="ordinal",
            code="H5",
        )

    if hierarchy.dimension_kind == "time" and (detail := _time_level_order_detail(levels)):
        raise _validation_error(detail["reason"], field="levels", code="H5")
    if hierarchy.dimension_kind == "time" and (detail := _week_level_detail(hierarchy.calendar_type, levels)):
        raise _validation_error(detail["reason"], field="levels", code="C1")

    model_id = hierarchy.model_id
    resolved: list[_ResolvedAttribute] = []
    for lvl in levels:
        resolved_attr = await _resolve_attribute(
            db,
            project_id=project_id, model_id=model_id,
            attribute_id=lvl.key_attribute_id,
            source=lvl.key_attribute_source,
        )
        resolved.append(resolved_attr)

    graph = await _build_join_graph(db, model_id)
    for idx in range(len(resolved) - 1):
        left = resolved[idx]
        right = resolved[idx + 1]
        if left.table.id == right.table.id:
            continue
        if not _has_table_path(graph, left.table.id, right.table.id):
            raise _validation_error(
                (
                    "No join path between table "
                    f"'{left.table.alias or left.table.physical_name}' (level '{levels[idx].name}') and "
                    f"table '{right.table.alias or right.table.physical_name}' (level '{levels[idx + 1].name}'). "
                    "Define a join first."
                ),
                field="levels",
                code="J1",
            )


async def _level_attributes_response(db, level: HierarchyLevel, model_id: UUID, *, project_id: UUID) -> list[HierarchyLevelAttributeResponse]:
    result = await db.execute(
        select(HierarchyLevelAttribute)
        .where(HierarchyLevelAttribute.level_id == level.id)
        .order_by(HierarchyLevelAttribute.id)
    )
    attrs = []
    for item in result.scalars().all():
        resolved = await _resolve_attribute(
            db,
            project_id=project_id, model_id=model_id,
            attribute_id=item.attribute_id,
            source=item.attribute_source,
        )
        attrs.append(
            HierarchyLevelAttributeResponse(
                id=item.id,
                attribute=resolved.ref,
                role=item.role,
            )
        )
    return attrs


async def _level_response(db, level: HierarchyLevel, model_id: UUID, *, project_id: UUID) -> HierarchyLevelResponse:
    key_attr = await _resolve_attribute(
        db,
        project_id=project_id, model_id=model_id,
        attribute_id=level.key_attribute_id,
        source=level.key_attribute_source,
    )
    attrs = await _level_attributes_response(db, level, model_id, project_id=project_id)
    return HierarchyLevelResponse(
        id=level.id,
        name=level.name,
        ordinal=level.ordinal,
        key_attribute=key_attr.ref,
        attributes=attrs,
        description=level.description,
        time_unit=level.time_unit,
        allowed_time_calcs=list(level.allowed_time_calcs or []),
        key_encoding=level.key_encoding,
    )


async def _hierarchy_details_batch(
    db,
    hierarchies: list[HierarchyDefinition],
    model_id: UUID,
) -> list[HierarchyDetailResponse]:
    """Build hierarchy details from one model-scoped metadata batch.

    The model editor opens a whole catalogue, so resolving each hierarchy with
    ``_hierarchy_detail`` turns one request into a hierarchy/level/attribute
    fan-out.  Keep the endpoint's response contract, but load each metadata
    relation once and resolve references from in-memory maps.  The fixed set of
    statements is intentional: it remains bounded when a model has hundreds
    of hierarchies and also avoids ``Session.get`` calls hidden inside a loop.
    """
    hierarchy_ids = [hierarchy.id for hierarchy in hierarchies]
    levels_result = await db.execute(
        select(HierarchyLevel)
        .where(HierarchyLevel.hierarchy_id.in_(hierarchy_ids))
        .order_by(HierarchyLevel.hierarchy_id, HierarchyLevel.ordinal)
    )
    all_levels = list(levels_result.scalars().all())
    levels_by_hierarchy: dict[UUID, list[HierarchyLevel]] = defaultdict(list)
    for level in all_levels:
        levels_by_hierarchy[level.hierarchy_id].append(level)

    level_ids = [level.id for level in all_levels]
    attributes_result = await db.execute(
        select(HierarchyLevelAttribute)
        .where(HierarchyLevelAttribute.level_id.in_(level_ids))
        .order_by(HierarchyLevelAttribute.level_id, HierarchyLevelAttribute.id)
    )
    attrs_by_level: dict[UUID, list[HierarchyLevelAttribute]] = defaultdict(list)
    all_attributes = list(attributes_result.scalars().all())
    for item in all_attributes:
        attrs_by_level[item.level_id].append(item)

    # Keep all three catalogue reads unconditional.  Besides making the query
    # budget explicit, this means a model containing only physical columns or
    # only UDAs has the same bounded request shape as a mixed model.
    physical_ids = {
        level.key_attribute_id
        for level in all_levels
        if _normalize_source(level.key_attribute_source, field="key_attribute_source")
        == "physical_column"
    }
    uda_ids = {
        level.key_attribute_id
        for level in all_levels
        if _normalize_source(level.key_attribute_source, field="key_attribute_source")
        == "user_defined_attribute"
    }
    for item in all_attributes:
        source = _normalize_source(item.attribute_source, field="attribute_source")
        if source == "physical_column":
            physical_ids.add(item.attribute_id)
        else:
            uda_ids.add(item.attribute_id)

    columns_result = await db.execute(
        select(ModelColumn).where(ModelColumn.id.in_(physical_ids))
    )
    columns_by_id = {column.id: column for column in columns_result.scalars().all()}
    udas_result = await db.execute(
        select(UserDefinedAttribute).where(
            UserDefinedAttribute.model_id == model_id,
            UserDefinedAttribute.id.in_(uda_ids),
        )
    )
    udas_by_id = {uda.id: uda for uda in udas_result.scalars().all()}
    table_ids = {
        column.model_table_id for column in columns_by_id.values()
    } | {
        uda.table_id for uda in udas_by_id.values()
    }
    tables_result = await db.execute(
        select(ModelTable).options(TABLE_CONNECTOR).where(
            ModelTable.model_id == model_id,
            ModelTable.id.in_(table_ids),
        )
    )
    tables_by_id = {table.id: table for table in tables_result.scalars().all()}

    def resolve(attribute_id: UUID, source: str) -> HierarchyAttributeRef | None:
        source = _normalize_source(source, field="attribute_source")
        if source == "physical_column":
            column = columns_by_id.get(attribute_id)
            if column is None:
                return None
            table = tables_by_id.get(column.model_table_id)
            name = column.column_name
            data_type = effective_column_type(table, column) if table else None
        else:
            uda = udas_by_id.get(attribute_id)
            if uda is None:
                return None
            table = tables_by_id.get(uda.table_id)
            name = uda.name
            data_type = uda.output_data_type
        if table is None:
            return None
        return HierarchyAttributeRef(
            id=attribute_id,
            name=name,
            table_id=table.id,
            table_name=table.alias or table.display_name or table.physical_name,
            data_type=data_type,
            source=source,
        )

    details: list[HierarchyDetailResponse] = []
    for hierarchy in hierarchies:
        level_items: list[HierarchyLevelResponse] = []
        for level in levels_by_hierarchy.get(hierarchy.id, []):
            key_attr = resolve(level.key_attribute_id, level.key_attribute_source)
            if key_attr is None:
                _logger.warning(
                    "Draft hierarchy %s: skipped level %s with missing key %s",
                    hierarchy.id, level.id, level.key_attribute_id,
                )
                continue
            attr_items = []
            for item in attrs_by_level.get(level.id, []):
                attribute = resolve(item.attribute_id, item.attribute_source)
                if attribute is None:
                    _logger.warning(
                        "Draft hierarchy %s: skipped missing attribute %s on level %s",
                        hierarchy.id, item.attribute_id, level.id,
                    )
                    continue
                attr_items.append(HierarchyLevelAttributeResponse(id=item.id, attribute=attribute, role=item.role))
            level_items.append(
                HierarchyLevelResponse(
                    id=level.id,
                    name=level.name,
                    ordinal=level.ordinal,
                    key_attribute=key_attr,
                    attributes=attr_items,
                    description=level.description,
                    time_unit=level.time_unit,
                    allowed_time_calcs=list(level.allowed_time_calcs or []),
                    key_encoding=level.key_encoding,
                )
            )
        details.append(
            HierarchyDetailResponse(
                id=hierarchy.id,
                model_id=hierarchy.model_id,
                name=hierarchy.name,
                type=hierarchy.type,
                dimension_kind=hierarchy.dimension_kind,
                description=hierarchy.description,
                segment_config=hierarchy.segment_config,
                date_config=hierarchy.date_config,
                calendar_type=hierarchy.calendar_type,
                fiscal_year_start_month=hierarchy.fiscal_year_start_month,
                is_default_time=bool(hierarchy.is_default_time),
                levels=level_items,
                created_at=hierarchy.created_at,
                updated_at=hierarchy.updated_at,
            )
        )
    return details


async def _hierarchy_detail(
    db,
    hierarchy: HierarchyDefinition,
    *, project_id: UUID,
) -> HierarchyDetailResponse:
    levels = await _levels_for_hierarchy(db, hierarchy.id)
    level_items = [await _level_response(db, lvl, hierarchy.model_id, project_id=project_id) for lvl in levels]
    return HierarchyDetailResponse(
        id=hierarchy.id,
        model_id=hierarchy.model_id,
        name=hierarchy.name,
        type=hierarchy.type,
        dimension_kind=hierarchy.dimension_kind,
        description=hierarchy.description,
        segment_config=hierarchy.segment_config,
        date_config=hierarchy.date_config,
        calendar_type=hierarchy.calendar_type,
        fiscal_year_start_month=hierarchy.fiscal_year_start_month,
        is_default_time=bool(hierarchy.is_default_time),
        levels=level_items,
        created_at=hierarchy.created_at,
        updated_at=hierarchy.updated_at,
    )


async def _reindex_levels(db, hierarchy_id: UUID, *, levels: list[HierarchyLevel] | None = None) -> None:
    if levels is None:
        levels = await _levels_for_hierarchy(db, hierarchy_id)
    for idx, lvl in enumerate(levels):
        lvl.ordinal = 10000 + idx
    await db.flush()
    for idx, lvl in enumerate(levels):
        lvl.ordinal = idx
    await db.flush()


async def _generated_ref(
    db,
    *,
    project_id: UUID,
    model_id: UUID,
    uda: UserDefinedAttribute,
) -> HierarchyAttributeRef:
    resolved = await _resolve_attribute(
        db,
        project_id=project_id, model_id=model_id,
        attribute_id=uda.id,
        source="user_defined_attribute",
    )
    return resolved.ref


@router.post(
    "/hierarchies",
    response_model=HierarchyDetailResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_hierarchy(
    project_id: UUID,
    model_id: UUID,
    body: HierarchyCreate,
    current_user: CurrentUser = Depends(get_current_user),
) -> HierarchyDetailResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        if not is_valid_dimension_kind(body.dimension_kind):
            raise _validation_error(
                f"Unsupported dimension_kind '{body.dimension_kind}'.",
                field="dimension_kind",
                code="D2",
            )
        _validate_calendar_fields(body.calendar_type, body.fiscal_year_start_month)
        segment_config = (
            _validated_segment_config(body.segment_config) if body.segment_config is not None else None
        )
        await _require_period_date(db, project_id=project_id, model_id=model_id, date_config=body.date_config)
        if body.is_default_time:
            _require_time_kind_for_default(body.dimension_kind)
            await _clear_other_default_time(db, model_id=model_id, keep_id=None)
        hierarchy = HierarchyDefinition(
            model_id=model_id,
            name=body.name,
            type=_normalize_hierarchy_type(body.type),
            dimension_kind=body.dimension_kind,
            description=body.description,
            segment_config=segment_config,
            date_config=body.date_config,
            calendar_type=normalize_calendar_type(body.calendar_type),
            fiscal_year_start_month=body.fiscal_year_start_month,
            is_default_time=bool(body.is_default_time),
        )
        db.add(hierarchy)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise _validation_error(
                f"A hierarchy named '{body.name}' already exists in this model.",
                field="name",
                code="H1",
            )
        await db.refresh(hierarchy)
        return await _hierarchy_detail(db, hierarchy, project_id=project_id)


@router.get("/hierarchies", response_model=list[HierarchySummaryResponse])
async def list_hierarchies(
    project_id: UUID,
    model_id: UUID,
    persona_id: UUID | None = Query(default=None),
    deployed_only: bool = Query(default=False),
    current_user: CurrentUser = Depends(get_current_user),
    _: None = require_role("viewer"),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> list[HierarchySummaryResponse]:
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        surface = await catalogue_surface(
            db, current_user, project_id, model_id, persona_id=persona_id,
            deployed_only=deployed_only, query_scope=query_scope,
        )
        if surface is not None:
            deployed_catalogue = await catalogue_snapshot(db, model_id, "hierarchies", surface)
            rows = sorted(
                (deployed_catalogue.rows[field_id] for field_id in surface["hierarchies"]
                 if field_id in deployed_catalogue.rows),
                key=lambda row: str(row.get("name") or ""),
            )
            return [
                HierarchySummaryResponse(
                    id=row.get("id"),
                    model_id=row.get("model_id"),
                    name=row.get("name") or "",
                    type=row.get("type") or "explicit",
                    dimension_kind=row.get("dimension_kind"),
                    description=row.get("description"),
                    calendar_type=row.get("calendar_type"),
                    fiscal_year_start_month=row.get("fiscal_year_start_month"),
                    is_default_time=bool(row.get("is_default_time")),
                    level_count=len(row.get("levels") or []),
                    level_names=[
                        str(level.get("name") or "")
                        for level in (row.get("levels") or [])
                    ],
                    created_at=deployed_catalogue.published_at,
                    updated_at=deployed_catalogue.published_at,
                )
                for row in rows
            ]
        hierarchies = (await db.execute(
            select(HierarchyDefinition)
            .where(HierarchyDefinition.model_id == model_id)
            .order_by(HierarchyDefinition.name)
        )).scalars().all()
        hierarchy_ids = [h.id for h in hierarchies]

        levels_by_hierarchy: dict[UUID, list] = {hid: [] for hid in hierarchy_ids}
        if hierarchy_ids:
            all_levels = (
                await db.execute(
                    select(HierarchyLevel.id, HierarchyLevel.name, HierarchyLevel.ordinal,
                           HierarchyLevel.key_attribute_id, HierarchyLevel.hierarchy_id)
                    .where(HierarchyLevel.hierarchy_id.in_(hierarchy_ids))
                    .order_by(HierarchyLevel.hierarchy_id, HierarchyLevel.ordinal)
                )
            ).all()
            for lv in all_levels:
                levels_by_hierarchy[lv.hierarchy_id].append(lv)

        items = []
        for h in hierarchies:
            levels_result = levels_by_hierarchy.get(h.id, [])
            response = HierarchySummaryResponse(
                    id=h.id,
                    model_id=h.model_id,
                    name=h.name,
                    type=h.type,
                    dimension_kind=h.dimension_kind,
                    description=h.description,
                    calendar_type=h.calendar_type,
                    fiscal_year_start_month=h.fiscal_year_start_month,
                    is_default_time=bool(h.is_default_time),
                    level_count=len(levels_result),
                    level_names=[lv.name for lv in levels_result],
                    created_at=h.created_at,
                    updated_at=h.updated_at,
                )
            items.append(response)
        return items


@router.get("/hierarchies/with-levels", response_model=list[HierarchyDetailResponse])
async def list_hierarchies_with_levels(
    project_id: UUID,
    model_id: UUID,
    persona_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    reader_role: str | None = require_role("viewer"),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
    deployed_only: Annotated[bool, Query()] = False,
) -> list[HierarchyDetailResponse]:
    """Return one model-scoped hierarchy/level catalogue for editor opens.

    The canvas needs level attributes to build persona bindings. Keeping this
    contract model-scoped avoids turning one model open into one request per
    hierarchy while retaining the same persona filtering as the summary and
    detail routes.
    """
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        surface = await catalogue_surface(
            db, current_user, project_id, model_id, persona_id=persona_id,
            deployed_only=deployed_only, query_scope=query_scope,
        )
        if surface is not None:
            from src.deployed_metadata import snapshot_hierarchy_detail

            catalogue = await catalogue_snapshot(db, model_id, "hierarchies", surface)
            rows = [
                catalogue.rows[field_id] for field_id in surface["hierarchies"]
                if field_id in catalogue.rows
            ]
            return [
                snapshot_hierarchy_detail(row, catalogue, surface=surface, can_author=role_can_author(reader_role))
                for row in sorted(rows, key=lambda row: row.get("name") or "")
            ]
        stmt = select(HierarchyDefinition).where(
            HierarchyDefinition.model_id == model_id,
        )
        hierarchies = (await db.execute(stmt.order_by(HierarchyDefinition.name))).scalars().all()
        return await _hierarchy_details_batch(db, list(hierarchies), model_id)


@router.get("/hierarchies/{hierarchy_id}", response_model=HierarchyDetailResponse)
async def get_hierarchy(
    project_id: UUID,
    model_id: UUID,
    hierarchy_id: UUID,
    persona_id: UUID | None = Query(default=None),
    deployed_only: bool = Query(default=False),
    current_user: CurrentUser = Depends(get_current_user),
    reader_role: str | None = require_role("viewer"),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> HierarchyDetailResponse:
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        surface = await catalogue_surface(
            db, current_user, project_id, model_id, persona_id=persona_id,
            deployed_only=deployed_only, query_scope=query_scope,
        )
        if surface is not None:
            from src.deployed_metadata import snapshot_hierarchy_detail

            catalogue = await catalogue_snapshot(db, model_id, "hierarchies", surface)
            row = catalogue.rows.get(str(hierarchy_id))
            if row is None or str(hierarchy_id) not in surface["hierarchies"]:
                raise HTTPException(status_code=404, detail="Hierarchy not found")
            return snapshot_hierarchy_detail(row, catalogue, surface=surface, can_author=role_can_author(reader_role))
        hierarchy = await _load_hierarchy_or_404(db, model_id, hierarchy_id)
        return await _hierarchy_detail(db, hierarchy, project_id=project_id)


def _generation_calendar(calendar_type: str | None, fiscal_year_start_month: int | None) -> tuple[str, int]:
    """The calendar and fiscal start the date generator computes level keys with."""
    calendar = normalize_calendar_type(calendar_type) or "standard"
    return calendar, (fiscal_year_start_month or 1) if calendar == "fiscal" else 1


async def _follow_calendar_change(
    db, hierarchy: HierarchyDefinition, *, project_id: UUID, date_config, old: tuple[str, int], new: tuple[str, int],
) -> None:
    """Rewrite the generated level keys of a date hierarchy for its new calendar (C1).

    Generation computes each level key from the date with the hierarchy's
    calendar, so a calendar change rewrites those keys in place. The change is
    refused when a key cannot follow it: a hierarchy generated from a
    registered calendar that does not have the new calendar (the registration
    owns the calendar), a level the calendar table supplies, a calendar whose periods cannot be
    computed from a date, an ISO week calendar without ISO Year, ISO Week and
    Day, a key another hierarchy, a measure or a calculated field also uses, a
    modeller's own calculated field, or a key generated for another date or
    calendar. Other
    keys the modeller chose stay as declared.
    """
    config = date_config if isinstance(date_config, dict) else {}
    registration = None
    if (registration_ref := config.get("calendar_table_id")) is not None:
        try:
            registration = await ensure_calendar_table_in_model(
                db, calendar_table_id=registration_ref, model_id=hierarchy.model_id,
                project_id=project_id, required=True,
            )
        except HTTPException as exc:
            if exc.status_code != status.HTTP_422_UNPROCESSABLE_CONTENT:
                raise
            raise _validation_error(
                f"The calendar registration for '{hierarchy.name}' is unavailable. "
                "Generate a new hierarchy from an available calendar.",
                field="calendar_type", code="C1",
            ) from exc
    if registration is not None and new != _generation_calendar(
        registration.calendar_type, registration.fiscal_year_start_month,
    ):
        raise _validation_error(
            f"'{hierarchy.name}' was generated from the calendar '{registration.table_name}', which decides "
            "its calendar type and fiscal start. Change them on that calendar in Calendar tables, or "
            "generate a new hierarchy for the new calendar.",
            field="calendar_type", code="C1",
        )
    levels = await _levels_for_hierarchy(db, hierarchy.id)
    owned = {key.get("id"): key for key in config.get("generated_level_keys") or [] if isinstance(key, dict)}
    if any(
        level.key_attribute_source == "physical_column" and owned.get(str(level.id)) == _calendar_level_key(level)
        for level in levels
    ):
        raise _validation_error(
            f"The levels of '{hierarchy.name}' come from its calendar table. Change the calendar "
            "type or fiscal start of that calendar in Calendar tables.",
            field="calendar_type", code="C1",
        )
    reference = declared_period_date(config)
    if reference is None:
        return
    period_date = None
    rewrites: list[tuple[HierarchyLevel, UserDefinedAttribute, str]] = []
    generated = False
    for level in levels:
        component = _TIME_UNIT_TO_DATE_COMPONENT.get(level.time_unit)
        if level.key_attribute_source != "user_defined_attribute" or component is None:
            continue
        key = await load_scoped_record(db, UserDefinedAttribute, level.key_attribute_id, model_id=hierarchy.model_id)
        if key is None:
            continue
        if period_date is None:
            period_date = await _resolve_sql_attribute(
                db, project_id=project_id, model_id=hierarchy.model_id, attribute_id=reference[0], source=reference[1],
                connector="postgresql",
            )
        matches_old = (
            old[0] not in TABLE_BOUND_CALENDAR_TYPES
            and key.table_id == period_date.resolved.table.id
            and matches_calendar_key(key.expression, _calendar_component_expression(period_date.expression, component, *old))
        )
        if not matches_old:
            if key.is_generated:
                raise _validation_error(
                    f"Level '{level.name}' is keyed on an attribute generated for another date or calendar. "
                    "Generate the hierarchy again for the new calendar.",
                    field="calendar_type", code="C1",
                )
            continue
        generated = True
        expression = _calendar_component_expression(period_date.expression, component, *new)
        if matches_calendar_key(key.expression, expression):
            continue
        if not key.is_generated:
            raise _validation_error(
                f"Level '{level.name}' is keyed on your calculated field '{key.name}', which the new "
                "calendar would change. Generate a new hierarchy for the new calendar instead.",
                field="calendar_type", code="C1",
            )
        rewrites.append((level, key, expression))
    if generated and new[0] == "iso_week" and [level.time_unit for level in levels] != [
        _DATE_COMPONENT_TO_TIME_UNIT[component] for component, _ in CALENDAR_HIERARCHY_TEMPLATES["iso_week"]
    ]:
        raise _validation_error(
            "An ISO week hierarchy must use ISO Year, ISO Week and Day (y_w_d).",
            field="calendar_type", code="C1",
        )
    shared = await _referenced_uda_ids(
        db, model_id=hierarchy.model_id, uda_ids=[key.id for _, key, _ in rewrites],
        outside_hierarchy_id=hierarchy.id,
    )
    if shared:
        names = ", ".join(f"'{level.name}'" for level, key, _ in rewrites if key.id in shared)
        raise _validation_error(
            f"Levels {names} share their generated keys with another hierarchy, a measure or a calculated field, "
            "which the new calendar would change too. Generate a new hierarchy for the new calendar instead.",
            field="calendar_type", code="C1",
        )
    for _, key, expression in rewrites:
        key.expression = cast_calendar_key(expression)


@router.put(
    "/hierarchies/{hierarchy_id}",
    response_model=HierarchyDetailResponse,
    dependencies=[require_role("modeler")],
)
async def update_hierarchy(
    project_id: UUID,
    model_id: UUID,
    hierarchy_id: UUID,
    body: HierarchyUpdate,
    request: Request = None,
    current_user: CurrentUser = Depends(get_current_user),
) -> HierarchyDetailResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        hierarchy = await _load_hierarchy_or_404(db, model_id, hierarchy_id)
        updates = body.model_dump(exclude_unset=True)
        if updates.get("segment_config") is not None:
            updates["segment_config"] = _validated_segment_config(updates["segment_config"])
        if "date_config" in updates:
            new_date_config = updates["date_config"]
            await _require_period_date(
                db, project_id=project_id, model_id=model_id, date_config=new_date_config,
            )
            old_config = hierarchy.date_config if isinstance(hierarchy.date_config, dict) else {}
            new_config = new_date_config or {}
            if old_config.get("calendar_table_id") != new_config.get("calendar_table_id"):
                raise _validation_error(
                    "Change the registered calendar in Calendar tables, or generate a hierarchy "
                    "for a different calendar.",
                    field="date_config", code="C1",
                )
            if old_config.get("template") and (
                old_config["template"] != new_config.get("template")
                or declared_period_date(old_config) != declared_period_date(new_config)
            ):
                # When every level reads a calendar table column, the keys do
                # not depend on the period date, so that date may move to the
                # fact date the calendar joins. Keys computed from the period
                # date stay bound to the date they were computed from.
                table_bound_calendar = False
                if old_config.get("calendar_table_id") and old_config["template"] == new_config.get("template"):
                    levels = await _levels_for_hierarchy(db, hierarchy.id)
                    table_bound_calendar = bool(levels) and all(
                        level.key_attribute_source == "physical_column" for level in levels
                    )
                if not table_bound_calendar:
                    raise _validation_error(
                        "This hierarchy's keys were generated from its period date and template. "
                        "Generate a new hierarchy to choose a different date or template.",
                        field="date_config", code="C1",
                    )
            # Bug-11013: moving the hierarchy to another date takes its levels
            # away from the time variants that work from the old one. The
            # modeller confirms what happens to them first (the same confirm
            # step as a change of a measure's Default date dimension).
            from src.api._default_date_dimension import hierarchy_date_change_warning
            from src.dependencies.guard import confirm_impact_change
            _date_warning = await hierarchy_date_change_warning(
                db, model_id, hierarchy=hierarchy,
                new_date_config=new_date_config,
            )
            if _date_warning:
                confirm_impact_change(
                    request,
                    (current_user.tenant_id, str(project_id), str(model_id), "hierarchies",
                     str(hierarchy_id), updates["date_config"]),
                    _date_warning["message"],
                    affected_variants=_date_warning["variants"],
                )
        encoding_basis = (
            hierarchy.date_config, hierarchy.calendar_type, hierarchy.dimension_kind,
        )
        if "type" in updates:
            hierarchy.type = _normalize_hierarchy_type(updates["type"])
        if "dimension_kind" in updates:
            if not is_valid_dimension_kind(updates["dimension_kind"]):
                raise _validation_error(
                    f"Unsupported dimension_kind '{updates['dimension_kind']}'.",
                    field="dimension_kind",
                    code="D2",
                )
            hierarchy.dimension_kind = updates["dimension_kind"]
        if "name" in updates:
            hierarchy.name = updates["name"]
        if "description" in updates:
            hierarchy.description = updates["description"]
        if "segment_config" in updates:
            hierarchy.segment_config = updates["segment_config"]
        if "date_config" in updates:
            hierarchy.date_config = updates["date_config"]
        if "calendar_type" in updates or "fiscal_year_start_month" in updates:
            cal_type = normalize_calendar_type(
                updates.get("calendar_type", hierarchy.calendar_type)
            )
            fiscal_month = updates.get("fiscal_year_start_month", hierarchy.fiscal_year_start_month)
            _validate_calendar_fields(cal_type, fiscal_month)
            old_calendar = _generation_calendar(hierarchy.calendar_type, hierarchy.fiscal_year_start_month)
            new_calendar = _generation_calendar(cal_type, fiscal_month)
            if new_calendar != old_calendar:
                # The level keys are computed from the stored date; a new date
                # would need new keys, not rewritten ones.
                if "date_config" in updates and (
                    declared_period_date(updates["date_config"]) != declared_period_date(encoding_basis[0])
                ):
                    raise _validation_error(
                        "Change the date or the calendar of a hierarchy, not both at once: its levels are "
                        "calculated from its date. Generate a new hierarchy for the new date and calendar.",
                        field="calendar_type", code="C1",
                    )
                await _follow_calendar_change(
                    db, hierarchy, project_id=project_id, date_config=encoding_basis[0],
                    old=old_calendar, new=new_calendar,
                )
            hierarchy.calendar_type = cal_type
            hierarchy.fiscal_year_start_month = fiscal_month
        if updates.get("is_default_time") is True:
            _require_time_kind_for_default(hierarchy.dimension_kind)
            await _clear_other_default_time(
                db, model_id=model_id, keep_id=hierarchy.id,
            )
            hierarchy.is_default_time = True
        elif updates.get("is_default_time") is False:
            hierarchy.is_default_time = False
        elif (
            hierarchy.is_default_time
            and str(hierarchy.dimension_kind or "").strip().lower() != "time"
        ):
            # No longer a time hierarchy: it cannot stay the default one.
            hierarchy.is_default_time = False
        if encoding_basis != (
            hierarchy.date_config, hierarchy.calendar_type, hierarchy.dimension_kind,
        ):
            # Bug-10719: a key encoding declares the period of THIS hierarchy's
            # date and calendar; changing either withdraws the declaration.
            await db.execute(
                update(HierarchyLevel)
                .where(HierarchyLevel.hierarchy_id == hierarchy.id)
                .values(key_encoding=None)
            )
        if hierarchy.dimension_kind == "time" and (
            encoding_basis[2] != "time" or encoding_basis[1] != hierarchy.calendar_type
        ):
            levels = await _levels_for_hierarchy(db, hierarchy.id)
            if encoding_basis[2] != "time" and (detail := _time_level_order_detail(levels)):
                raise _validation_error(detail["reason"], field="levels", code="H5")
            if detail := _week_level_detail(hierarchy.calendar_type, levels):
                raise _validation_error(detail["reason"], field="levels", code="C1")
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise _validation_error(
                f"A hierarchy named '{hierarchy.name}' already exists in this model.",
                field="name",
                code="H1",
            )
        await db.refresh(hierarchy)
        return await _hierarchy_detail(db, hierarchy, project_id=project_id)


@router.delete(
    "/hierarchies/{hierarchy_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_hierarchy(
    project_id: UUID,
    model_id: UUID,
    hierarchy_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
) -> None:
    from src.api.personas import strip_id_from_personas

    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        hierarchy = await _load_hierarchy_or_404(db, model_id, hierarchy_id)

        levels = await _levels_for_hierarchy(db, hierarchy_id)
        candidate_uda_ids = await _collect_level_uda_ids(db, levels, model_id=model_id)
        # F-016-13: capture the companion calendar-alias table(s) this hierarchy
        # was generated onto BEFORE deletion (the level UDAs still resolve).
        companion_alias_ids = await _collect_companion_alias_table_ids(
            db, model_id=model_id, levels=levels
        )

        await strip_id_from_personas(
            db, actor_email=current_user.email, model_id=model_id, object_id=hierarchy_id, object_class="hierarchy"
        )
        # Delete the hierarchy (cascades its levels + level attributes) and flush
        # so the reference scan in _delete_unreferenced_generated_udas sees the
        # post-deletion state — a UDA shared with a sibling hierarchy survives.
        await db.delete(hierarchy)
        await db.flush()

        await _delete_unreferenced_generated_udas(
            db, model_id=model_id, candidate_uda_ids=candidate_uda_ids
        )

        # F-016-13: drop the companion alias table + its join when the hierarchy
        # was generated onto a dedicated calendar alias and nothing else
        # references it any more (re-running batch-date otherwise accumulated
        # ``order_date_calendar_2`` clutter each cycle).
        await _delete_orphaned_companion_aliases(
            db, model_id=model_id, candidate_table_ids=companion_alias_ids
        )

        await db.commit()


@router.post(
    "/hierarchies/{hierarchy_id}/levels",
    response_model=HierarchyLevelResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_hierarchy_level(
    project_id: UUID,
    model_id: UUID,
    hierarchy_id: UUID,
    body: HierarchyLevelCreate,
    current_user: CurrentUser = Depends(get_current_user),
) -> HierarchyLevelResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        hierarchy = await _load_hierarchy_or_404(db, model_id, hierarchy_id)
        existing_levels = await _levels_for_hierarchy(db, hierarchy_id)
        if body.ordinal > len(existing_levels):
            raise _validation_error(
                f"Invalid ordinal {body.ordinal}. Must be between 0 and {len(existing_levels)}.",
                field="ordinal",
                code="H5",
            )

        key_source = _normalize_source(body.key_attribute_source, field="key_attribute_source")
        key_attr = await _resolve_attribute(
            db,
            project_id=project_id, model_id=model_id,
            attribute_id=body.key_attribute_id,
            source=key_source,
        )
        _check_key_encoding(
            hierarchy, body.key_encoding,
            time_unit=body.time_unit, key_data_type=key_attr.ref.data_type,
        )
        level_attributes = await _checked_level_attributes(
            db, project_id=project_id, model_id=model_id, key_table_id=key_attr.table.id,
            attributes=body.attributes,
        )

        if not is_valid_time_unit(body.time_unit):
            raise _validation_error(
                f"Unsupported time_unit '{body.time_unit}'.",
                field="time_unit",
                code="D2",
            )
        if not are_valid_time_calcs(body.allowed_time_calcs):
            raise _validation_error(
                f"Unknown token in allowed_time_calcs: {body.allowed_time_calcs}.",
                field="allowed_time_calcs",
                code="D2",
            )
        level = HierarchyLevel(
            hierarchy_id=hierarchy_id,
            name=body.name,
            ordinal=len(existing_levels),
            key_attribute_id=body.key_attribute_id,
            key_attribute_source=key_source,
            description=body.description,
            time_unit=body.time_unit,
            allowed_time_calcs=list(body.allowed_time_calcs or []),
            key_encoding=body.key_encoding,
        )
        db.add(level)
        await db.flush()

        for attribute_id, attribute_source, role in level_attributes:
            db.add(
                HierarchyLevelAttribute(
                    level_id=level.id,
                    attribute_id=attribute_id,
                    attribute_source=attribute_source,
                    role=role,
                )
            )

        existing_levels.insert(body.ordinal, level)
        try:
            await _reindex_levels(db, hierarchy_id, levels=existing_levels)
            await _validate_hierarchy_levels(db, hierarchy, project_id=project_id)
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise _validation_error(
                f"Level '{body.name}' or key attribute already exists in this hierarchy.",
                field="name",
                code="H6",
            )
        await db.refresh(level)
        return await _level_response(db, level, model_id, project_id=project_id)


@router.get("/hierarchies/{hierarchy_id}/levels", response_model=list[HierarchyLevelResponse])
async def list_hierarchy_levels(
    project_id: UUID,
    model_id: UUID,
    hierarchy_id: UUID,
    persona_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    reader_role: str | None = require_role("viewer"),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> list[HierarchyLevelResponse]:
    hierarchy = await get_hierarchy(
        project_id=project_id, model_id=model_id, hierarchy_id=hierarchy_id,
        persona_id=persona_id, deployed_only=False, current_user=current_user, query_scope=query_scope,
        reader_role=reader_role,
    )
    return hierarchy.levels


@router.put(
    "/hierarchies/{hierarchy_id}/levels/reorder",
    response_model=list[HierarchyLevelResponse],
    dependencies=[require_role("modeler")],
)
async def reorder_hierarchy_levels(
    project_id: UUID,
    model_id: UUID,
    hierarchy_id: UUID,
    body: HierarchyReorderRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> list[HierarchyLevelResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        hierarchy = await _load_hierarchy_or_404(db, model_id, hierarchy_id)
        levels = await _levels_for_hierarchy(db, hierarchy_id)
        existing_ids = {lvl.id for lvl in levels}
        requested_ids = list(body.level_ids_in_order)
        if existing_ids != set(requested_ids) or len(requested_ids) != len(existing_ids):
            raise _validation_error(
                "level_ids_in_order must include each hierarchy level exactly once.",
                field="level_ids_in_order",
                code="H5",
            )
        by_id = {lvl.id: lvl for lvl in levels}
        await _reindex_levels(db, hierarchy_id, levels=[by_id[lvl_id] for lvl_id in requested_ids])
        await _validate_hierarchy_levels(db, hierarchy, project_id=project_id)
        await db.commit()
        updated = await _levels_for_hierarchy(db, hierarchy_id)
        return [await _level_response(db, level, model_id, project_id=project_id) for level in updated]


@router.put(
    "/hierarchies/{hierarchy_id}/levels/{level_id}",
    response_model=HierarchyLevelResponse,
    dependencies=[require_role("modeler")],
)
async def update_hierarchy_level(
    project_id: UUID,
    model_id: UUID,
    hierarchy_id: UUID,
    level_id: UUID,
    body: HierarchyLevelUpdate,
    current_user: CurrentUser = Depends(get_current_user),
) -> HierarchyLevelResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        hierarchy = await _load_hierarchy_or_404(db, model_id, hierarchy_id)
        level = await _load_level_or_404(db, hierarchy_id=hierarchy_id, level_id=level_id)
        updates = body.model_dump(exclude_unset=True)
        encoding_basis = (level.key_attribute_id, level.key_attribute_source, level.time_unit)
        stored_key_encoding = level.key_encoding

        key_changed = "key_attribute_id" in updates or "key_attribute_source" in updates
        if key_changed:
            key_attr_id = updates.get("key_attribute_id", level.key_attribute_id)
            key_source = updates.get("key_attribute_source", level.key_attribute_source)
            key_source = _normalize_source(key_source, field="key_attribute_source")
            await _resolve_attribute(
                db,
                project_id=project_id, model_id=model_id,
                attribute_id=key_attr_id,
                source=key_source,
            )
            level.key_attribute_id = key_attr_id
            level.key_attribute_source = key_source

        if "name" in updates:
            level.name = updates["name"]
        if "description" in updates:
            level.description = updates["description"]
        if "time_unit" in updates:
            if not is_valid_time_unit(updates["time_unit"]):
                raise _validation_error(
                    f"Unsupported time_unit '{updates['time_unit']}'.",
                    field="time_unit",
                    code="D2",
                )
            level.time_unit = updates["time_unit"]
        if "allowed_time_calcs" in updates:
            calcs = updates["allowed_time_calcs"] or []
            if not are_valid_time_calcs(calcs):
                raise _validation_error(
                    f"Unknown token in allowed_time_calcs: {calcs}.",
                    field="allowed_time_calcs",
                    code="D2",
                )
            level.allowed_time_calcs = list(calcs)

        # Bug-10719: a new key or unit withdraws the old declaration unless
        # this request declares one again; a declaration is always revalidated.
        if "key_encoding" in updates:
            level.key_encoding = updates["key_encoding"]
        else:
            _clear_changed_key_encoding(level, encoding_basis)
        # Bug-10862: validate the declaration when this request declares or
        # changes it (or changes the key or unit it rests on). A stored
        # declaration that has gone stale is reported by hierarchy health and
        # must not block an unrelated edit such as a new description.
        declaration_changed = (
            level.key_encoding != stored_key_encoding
            or encoding_basis != (level.key_attribute_id, level.key_attribute_source, level.time_unit)
        )
        if level.key_encoding is not None and declaration_changed:
            key_attr = await _resolve_attribute(
                db,
                project_id=project_id, model_id=model_id,
                attribute_id=level.key_attribute_id,
                source=level.key_attribute_source,
            )
            _check_key_encoding(
                hierarchy, level.key_encoding,
                time_unit=level.time_unit, key_data_type=key_attr.ref.data_type,
            )

        ordered_levels = None
        if "ordinal" in updates and updates["ordinal"] != level.ordinal:
            target = updates["ordinal"]
            ordered_levels = await _levels_for_hierarchy(db, hierarchy_id)
            level_count = len(ordered_levels)
            if target < 0 or target >= level_count:
                raise _validation_error(
                    f"Invalid ordinal {target}. Must be between 0 and {level_count - 1}.",
                    field="ordinal",
                    code="H5",
                )
            ordered_levels.remove(level)
            ordered_levels.insert(target, level)

        if "attributes" in updates or key_changed:
            # A comparison value stays on the key's table: check the attributes
            # this request sends, or the stored ones when only the key moves.
            key_attr = await _resolve_attribute(
                db,
                project_id=project_id, model_id=model_id,
                attribute_id=level.key_attribute_id,
                source=level.key_attribute_source,
            )
            if "attributes" in updates:
                proposed = body.attributes or []
            else:
                proposed = list((await db.execute(
                    select(HierarchyLevelAttribute)
                    .where(HierarchyLevelAttribute.level_id == level.id)
                )).scalars().all())
            level_attributes = await _checked_level_attributes(
                db, project_id=project_id, model_id=model_id, key_table_id=key_attr.table.id,
                attributes=proposed,
            )
        if "attributes" in updates:
            replaced = (await db.execute(
                delete(HierarchyLevelAttribute).where(HierarchyLevelAttribute.level_id == level.id)
                .returning(HierarchyLevelAttribute.id)
            )).scalars().all()
            _forget_generated_ownership(hierarchy, attribute_row_ids=replaced)
            for attribute_id, attribute_source, role in level_attributes:
                db.add(
                    HierarchyLevelAttribute(
                        level_id=level.id,
                        attribute_id=attribute_id,
                        attribute_source=attribute_source,
                        role=role,
                    )
                )

        try:
            await _reindex_levels(db, hierarchy_id, levels=ordered_levels)
            await _validate_hierarchy_levels(db, hierarchy, project_id=project_id)
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise _validation_error(
                f"Level '{level.name}' or key attribute already exists in this hierarchy.",
                field="name",
                code="H6",
            )
        await db.refresh(level)
        return await _level_response(db, level, model_id, project_id=project_id)


@router.delete(
    "/hierarchies/{hierarchy_id}/levels/{level_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_hierarchy_level(
    project_id: UUID,
    model_id: UUID,
    hierarchy_id: UUID,
    level_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        hierarchy = await _load_hierarchy_or_404(db, model_id, hierarchy_id)
        levels = await _levels_for_hierarchy(db, hierarchy_id)
        if len(levels) <= 2:
            raise _validation_error(
                "A hierarchy must have at least two levels (root and leaf).",
                field="levels",
                code="H2",
            )
        level = await _load_level_or_404(db, hierarchy_id=hierarchy_id, level_id=level_id)

        # Candidate UDAs of this level (its key + any UDA-keyed level attributes).
        candidate_uda_ids = await _collect_level_uda_ids(db, [level], model_id=model_id)
        attribute_row_ids = (await db.scalars(
            select(HierarchyLevelAttribute.id).where(HierarchyLevelAttribute.level_id == level.id)
        )).all()

        # Delete the level (cascades its level attributes) and flush before the
        # reference scan so a UDA shared with another level/hierarchy survives
        # (F-016-07).
        await db.delete(level)
        _forget_generated_ownership(hierarchy, level_ids=[level.id], attribute_row_ids=attribute_row_ids)
        await db.flush()

        await _delete_unreferenced_generated_udas(
            db, model_id=model_id, candidate_uda_ids=candidate_uda_ids
        )

        await _reindex_levels(db, hierarchy_id)
        await _validate_hierarchy_levels(db, hierarchy, project_id=project_id)
        await db.commit()


@router.post(
    "/hierarchies/generate-date",
    response_model=HierarchyGeneratedResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def generate_date_hierarchy(
    project_id: UUID,
    model_id: UUID,
    body: HierarchyGenerateDateRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> HierarchyGeneratedResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        source_kind = _normalize_source(body.source_attribute_source, field="source_attribute_source")
        # Generated UDA expressions are stored canonical (PostgreSQL); the source
        # dialect is applied only at execution time. Resolve in postgres so the
        # stored expression never carries source-dialect identifier quoting.
        source_sql = await _resolve_sql_attribute(
            db,
            project_id=project_id, model_id=model_id,
            attribute_id=body.source_attribute_id,
            source=source_kind,
            connector="postgresql",
        )

        if not _is_period_date_type(source_sql.resolved.ref.data_type):
            raise _validation_error(
                (
                    "Date hierarchy source attribute must be a date/time type, "
                    f"got '{source_sql.resolved.ref.data_type}'."
                ),
                field="source_attribute_id",
                code="D1",
            )

        template = (body.template or "").strip().lower()
        if template not in DATE_HIERARCHY_TEMPLATES:
            raise _validation_error(
                (
                    "Unsupported date hierarchy template. Expected one of: "
                    + ", ".join(sorted(DATE_HIERARCHY_TEMPLATES))
                ),
                field="template",
                code="D2",
            )

        # F-016-04: validate the calendar_type a generated date hierarchy
        # carries (was stored unchecked), and normalise the legacy ``iso``
        # token to ``iso_week`` so the generated hierarchy aligns with any
        # ISO-week calendar table.
        _validate_calendar_fields(body.calendar_type, body.fiscal_year_start_month)
        components = _date_hierarchy_components(template, normalize_calendar_type(body.calendar_type))

        base_name = _slugify_name(source_sql.resolved.ref.name)
        canonical_col_expr = source_sql.expression
        # Clamp generated UDA/dimension names to varchar(255): base_name derives
        # from a user attribute name that may itself be up to 255 chars, so
        # "<base>_<component>" can overflow UserDefinedAttribute.name /
        # Dimension.name and raise an unhandled StringDataRightTruncationError
        # (the IntegrityError guard below does not catch DataError). Same #3
        # backstop as _create_date_hierarchy_for_alias.
        generated_names = [
            _clamp_to_limit(f"{base_name}_{component}") for component, _ in components
        ]
        # F-016-01: apply the hierarchy's calendar type/fiscal start to the
        # level-key expressions so a fiscal/ISO/Thai date hierarchy buckets the
        # way its calendar counts, not Gregorian.
        gen_expressions = [
            _calendar_component_expression(
                canonical_col_expr,
                component,
                calendar_type=normalize_calendar_type(body.calendar_type),
                fiscal_year_start_month=body.fiscal_year_start_month,
            )
            for component, _ in components
        ]
        reusable = await _resolve_generated_uda_names(
            db,
            model_id=model_id,
            table_id=source_sql.resolved.table.id,
            name_expr_pairs=list(zip(generated_names, gen_expressions)),
            output_data_type="integer",
        )

        hierarchy = HierarchyDefinition(
            model_id=model_id,
            name=body.name,
            type="date_embedded",
            dimension_kind="time",
            description=body.description,
            calendar_type=normalize_calendar_type(body.calendar_type),
            fiscal_year_start_month=body.fiscal_year_start_month,
            date_config={
                "template": template,
                "source_attribute_id": str(body.source_attribute_id),
                "source_attribute_source": source_kind,
            },
        )
        db.add(hierarchy)
        generated_attrs: list[HierarchyAttributeRef] = []
        async with _date_generation_name_conflicts(db):
            await db.flush()
            for ordinal, (component, level_name) in enumerate(components):
                gen_name = generated_names[ordinal]
                output_type = "integer"
                uda = await _create_generated_uda(
                    db,
                    model_id=model_id,
                    table_id=source_sql.resolved.table.id,
                    name=gen_name,
                    expression=gen_expressions[ordinal],
                    output_data_type=output_type,
                    referenced_column_ids=source_sql.referenced_column_ids,
                    description=f"Auto-generated for hierarchy '{body.name}' ({component})",
                    reusable=reusable.get(gen_name.lower()),
                )
                key_attribute_id = uda.id
                key_attribute_source = "user_defined_attribute"
                generated_attrs.append(await _generated_ref(db, project_id=project_id, model_id=model_id, uda=uda))

                db.add(
                    HierarchyLevel(
                        hierarchy_id=hierarchy.id,
                        name=level_name,
                        ordinal=ordinal,
                        key_attribute_id=key_attribute_id,
                        key_attribute_source=key_attribute_source,
                        description=None,
                        time_unit=_DATE_COMPONENT_TO_TIME_UNIT.get(component),
                        allowed_time_calcs=list(_DEFAULT_TIME_CALCS),
                        key_encoding=_generated_period_key_encoding(component, body.calendar_type),
                    )
                )

                await _publish_level_dimension(
                    db,
                    model_id=model_id,
                    table_id=source_sql.resolved.table.id,
                    name=gen_name,
                    display_name=_clamp_to_limit(f"{level_name} ({body.name})"),
                    time_grain=_DATE_COMPONENT_TO_TIME_UNIT.get(component),
                    description=f"Auto-generated for hierarchy '{body.name}' ({component})",
                    key_id=uda.id,
                    key_source="user_defined_attribute",
                )
            await db.flush()
            await _validate_hierarchy_levels(db, hierarchy, project_id=project_id)
            await db.commit()

        await db.refresh(hierarchy)
        detail = await _hierarchy_detail(db, hierarchy, project_id=project_id)
        return HierarchyGeneratedResponse(
            hierarchy=detail,
            generated_attributes=generated_attrs,
        )


@router.post(
    "/hierarchies/generate-segment",
    response_model=HierarchyGeneratedResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def generate_segment_hierarchy(
    project_id: UUID,
    model_id: UUID,
    body: HierarchyGenerateSegmentRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> HierarchyGeneratedResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        source_kind = _normalize_source(body.source_attribute_source, field="source_attribute_source")
        # Stored canonical (PostgreSQL); source dialect applied at execution time.
        source_sql = await _resolve_sql_attribute(
            db,
            project_id=project_id, model_id=model_id,
            attribute_id=body.source_attribute_id,
            source=source_kind,
            connector="postgresql",
        )

        config = _validated_segment_config({
            "mode": body.mode, "delimiter": body.delimiter, "segments": body.segments,
        })
        segment_config = {
            "mode": config["mode"],
            "source_attribute_id": str(body.source_attribute_id),
            "source_attribute_source": source_kind,
        }
        canonical_col_expr = source_sql.expression
        source_text_expr = f"CAST({canonical_col_expr} AS TEXT)"

        if config["mode"] == "delimiter":
            delimiter = config["delimiter"]
            if len(body.levels) < 2:
                raise _validation_error(
                    "Segment hierarchy must include at least two levels.",
                    field="levels",
                    code="H2",
                )
            level_names = [item.name for item in body.levels]
            escaped_delim = delimiter.replace("'", "''")
            expressions = [
                f"SPLIT_PART({source_text_expr}, '{escaped_delim}', {idx + 1})"
                for idx in range(len(level_names))
            ]
            segment_config.update(delimiter=delimiter, levels=level_names)
        else:
            level_names = [seg.name for seg in body.segments]
            expressions = [
                f"SUBSTRING({source_text_expr}, {seg.start}, {seg.length})"
                for seg in body.segments
            ]
            segment_config["segments"] = config["segments"]

        base_name = _slugify_name(source_sql.resolved.ref.name)
        # Clamp generated UDA/dimension names to varchar(255) (same #3 backstop
        # as the date-generate path): base_name derives from a user attribute
        # name of up to 255 chars, so "<base>_seg_<n>" can overflow
        # UserDefinedAttribute.name / Dimension.name.
        generated_names = [
            _clamp_to_limit(f"{base_name}_seg_{idx + 1}") for idx in range(len(level_names))
        ]
        reusable = await _resolve_generated_uda_names(
            db,
            model_id=model_id,
            table_id=source_sql.resolved.table.id,
            name_expr_pairs=list(zip(generated_names, expressions)),
            output_data_type="varchar",
        )

        hierarchy = HierarchyDefinition(
            model_id=model_id,
            name=body.name,
            type="segment",
            description=body.description,
            segment_config=segment_config,
        )
        db.add(hierarchy)

        generated_attrs: list[HierarchyAttributeRef] = []
        try:
            await db.flush()
            for ordinal, level_name in enumerate(level_names):
                uda = await _create_generated_uda(
                    db,
                    model_id=model_id,
                    table_id=source_sql.resolved.table.id,
                    name=generated_names[ordinal],
                    expression=expressions[ordinal],
                    output_data_type="varchar",
                    referenced_column_ids=source_sql.referenced_column_ids,
                    description=f"Auto-generated for hierarchy '{body.name}' segment level {ordinal + 1}",
                    reusable=reusable.get(generated_names[ordinal].lower()),
                )
                generated_attrs.append(await _generated_ref(db, project_id=project_id, model_id=model_id, uda=uda))
                db.add(
                    HierarchyLevel(
                        hierarchy_id=hierarchy.id,
                        name=level_name,
                        ordinal=ordinal,
                        key_attribute_id=uda.id,
                        key_attribute_source="user_defined_attribute",
                        description=None,
                    )
                )
            await db.flush()
            await _validate_hierarchy_levels(db, hierarchy, project_id=project_id)
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise _validation_error(
                (
                    f"Failed to generate segment hierarchy '{body.name}'. "
                    "Name collisions or duplicate generated attributes were detected."
                ),
                field="name",
                code="H1",
            )

        await db.refresh(hierarchy)
        detail = await _hierarchy_detail(db, hierarchy, project_id=project_id)
        return HierarchyGeneratedResponse(
            hierarchy=detail,
            generated_attributes=generated_attrs,
        )


@router.get("/hierarchies/{hierarchy_id}/preview", response_model=HierarchyPreviewResponse)
async def preview_hierarchy(
    request: Request,
    project_id: UUID,
    model_id: UUID,
    hierarchy_id: UUID,
    sample_size: int = Query(default=100, ge=10, le=settings.MEMBER_DISCOVERY_LIMIT),
    expand_level: int | None = Query(default=None, ge=0),
    parent_key: str | None = Query(default=None),
    ancestor_keys: list[str] | None = Query(default=None),
    typed_keys: bool = Query(default=False),
    persona_id: UUID | None = Query(default=None),
    include_key_path: bool = Query(default=False),
    include_level_counts: bool = Query(default=True),
    deployed_only: bool = Query(default=False),
    member_path: Annotated[list[str] | None, Query()] = None,
    current_user: CurrentUser = Depends(get_current_user),
    _: None = require_role("viewer"),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> HierarchyPreviewResponse:
    """Sample the members of one hierarchy level for the CALLING persona.

    Bug-9895 (persona-layering rule 4, audit row A37): the preview is a DATA
    surface and is now expressed as a derivation over the persona model query.
    Every member, level-count and drill query is
    ``SELECT DISTINCT <level dimensions> FROM <model> ...`` posted to the
    query-router ``/execute`` path with the caller's own bearer, so the
    allow-list, persona default filters, column-level security and row-level
    security are applied by the one authority that applies them to every other
    query. It no longer builds a physical-table scan with the compiled
    row-security predicate spliced into its ``WHERE``, and it no longer uses
    ``/introspect/batch`` — which is why a VIEWER can enumerate hierarchy
    members again after Bug-9900 closed that route at modeller.

    Bug-9871: ``ancestor_keys`` are the keys of the levels ABOVE the parent,
    root first (for a drill under [2025].[9] into Day: parent_key="9",
    ancestor_keys=["2025"]). The drill is bounded by the full path, so a level
    whose keys repeat under different ancestors returns only the requested
    branch. Ignored, with a warning, when its length does not match the
    parent's depth.

    ``typed_keys=true`` declares ordinary string tokens to be text keys.
    Versioned tokens always carry their explicit type. Without this flag,
    ordinary parent/ancestor text keeps the legacy source-text comparison.

    ``member_path`` selects one typed coordinate through ``expand_level``.
    It returns the source key path and the member's position among the
    parent's visible children, even when the preview page omits the member.

    ``include_level_counts`` (default on, so the REST contract is unchanged)
    runs one bounded distinct probe per level to refine
    ``levels_summary.estimated_members`` beyond the stored table row estimate.
    When the probe fills its sample, that value is a lower bound.
    The XMLA member path reads only ``members``, so the gateway turns it off
    and spends nothing on counts nobody reads.
    """
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    bearer = _extract_bearer(request)

    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)

        surface = await catalogue_surface(
            db, current_user, project_id, model_id, persona_id=persona_id,
            deployed_only=deployed_only, query_scope=query_scope,
        )
        deployed_catalogue = None
        snapshot_levels = {}
        allowed_dimension_ids: set[str] = set()
        if surface is not None:
            from src.deployed_metadata import snapshot_dimension_name, snapshot_orm_rows

            deployed_catalogue = await catalogue_snapshot(db, model_id, "hierarchies", surface)
            snapshot_row = deployed_catalogue.rows.get(str(hierarchy_id))
            if snapshot_row is None or str(hierarchy_id) not in surface["hierarchies"]:
                raise HTTPException(status_code=404, detail="Hierarchy not found")
            hierarchy = snapshot_orm_rows(
                HierarchyDefinition, {str(hierarchy_id): snapshot_row},
            )[0]
            snapshot_levels = {
                str(row["id"]): row for row in snapshot_row.get("levels", [])
            }
            levels = sorted(
                snapshot_orm_rows(HierarchyLevel, snapshot_levels),
                key=lambda level: level.ordinal,
            )
            router_persona_id = surface["persona_id"]
            allowed_dimension_ids = set(surface["dimensions"])
            query_scope = {
                **(query_scope or {}),
                "expected_deployed_version_id": surface["deployed_version_id"],
            }
        else:
            hierarchy = await _load_hierarchy_or_404(db, model_id, hierarchy_id)
            levels = await _levels_for_hierarchy(db, hierarchy_id)
            persona = await resolve_effective_persona(
                db, current_user=current_user, model_id=model_id,
                requested_persona_id=persona_id,
            )
            router_persona_id = str(persona.id) if persona else None

        if len(levels) < 2:
            raise _validation_error(
                "A hierarchy must have at least two levels (root and leaf).",
                field="hierarchy_id",
                code="H2",
            )

        target_level = expand_level if expand_level is not None else 0
        if target_level < 0 or target_level >= len(levels):
            raise _validation_error(
                f"expand_level must be between 0 and {len(levels) - 1}.",
                field="expand_level",
                code="H5",
            )
        if member_path is not None:
            if len(member_path) != target_level + 1 or parent_key is not None or ancestor_keys:
                raise _validation_error(
                    "A member coordinate must name exactly one key per level through expand_level.",
                    field="member_path", code="H5",
                )
            typed_keys = True
            parent_key = member_path[-2] if target_level else None
            ancestor_keys = member_path[:-2]
        if target_level > 0 and not typed_keys and parent_key is not None and parent_key.strip() == "":
            parent_key = None

        warnings: list[HierarchyPreviewWarning] = []
        level_dims: list[str | None] = []
        dimension_types: dict[str, str | None] = {}
        dimension_connectors: dict[str, str | None] = {}
        draft_source_ids: dict[str, UUID] = {}
        level_summaries: list[HierarchyPreviewLevelSummary] = []

        for lvl in levels:
            dim_name: str | None = None
            estimate: int | None = None
            try:
                if deployed_catalogue is not None:
                    dim_name = snapshot_dimension_name(
                        deployed_catalogue.snapshot, attribute_id=lvl.key_attribute_id,
                        source=lvl.key_attribute_source,
                        allowed_dimension_ids=allowed_dimension_ids,
                    )
                    if dim_name is None:
                        # The router proves the complete hierarchy separately
                        # from the flat catalogue. Use its logical level when
                        # no standalone alias is admitted for the key.
                        dim_name = f"{hierarchy.name}.{lvl.name}"
                else:
                    resolved = await _resolve_attribute(
                        db,
                        project_id=project_id, model_id=model_id,
                        attribute_id=lvl.key_attribute_id,
                        source=lvl.key_attribute_source,
                    )
                    estimate = resolved.table.row_count_estimate
                    dim_name = await _resolve_level_dimension_name(
                        db, model_id=model_id,
                        attribute_id=lvl.key_attribute_id,
                        source=lvl.key_attribute_source,
                    )
                if dim_name is None:
                    warnings.append(
                        HierarchyPreviewWarning(
                            level_name=lvl.name,
                            type="level_not_published_as_dimension",
                            message=(
                                f"Level '{lvl.name}' has no model dimension, so its "
                                "members cannot be read through the model query. "
                                "Publish the level's attribute as a dimension."
                            ),
                        )
                    )
            except HTTPException as exc:
                if exc.status_code == status.HTTP_404_NOT_FOUND:
                    warnings.append(
                        HierarchyPreviewWarning(
                            level_name=lvl.name,
                            type="invalid_level_attribute",
                            message=(
                                "This hierarchy references a missing attribute. "
                                "Update the level key attribute and retry preview."
                            ),
                        )
                    )
                else:
                    raise
            if dim_name is not None:
                if deployed_catalogue is not None:
                    family = "columns" if lvl.key_attribute_source == "physical_column" else "user_defined_attributes"
                    attribute = next((row for row in deployed_catalogue.snapshot.get(family, [])
                                      if str(row.get("id")) == str(lvl.key_attribute_id)), {})
                    dimension_types[dim_name] = attribute.get("data_type") or attribute.get("output_data_type")
                    table_id = str(attribute.get("model_table_id" if family == "columns" else "table_id"))
                    dimension_connectors[dim_name] = deployed_catalogue.table_connectors.get(table_id)
                else:
                    dimension_types[dim_name] = resolved.ref.data_type
                    if type_family(resolved.ref.data_type) == DATETIME:
                        draft_source_ids[dim_name] = resolved.table.source_id
            level_dims.append(dim_name)
            if estimate is not None and estimate > 50000:
                warnings.append(
                    HierarchyPreviewWarning(
                        level_name=lvl.name,
                        type="high_cardinality",
                        message=f"Level '{lvl.name}' may be high-cardinality (estimated rows: {estimate}).",
                    )
                )
            level_summaries.append(
                HierarchyPreviewLevelSummary(
                    ordinal=lvl.ordinal,
                    name=lvl.name,
                    estimated_members=int(estimate) if estimate is not None else None,
                )
            )

        if level_dims[target_level] is None:
            return HierarchyPreviewResponse(
                hierarchy_id=hierarchy.id,
                hierarchy_name=hierarchy.name,
                sample_size=sample_size,
                warnings=warnings,
                levels_summary=level_summaries,
                members=[],
            )

        # Bug-3617 (Phase 0.5a/b): each entry is (key, caption, key_path);
        # caption defaults to the key when the level has no display attribute,
        # key_path is the ancestor-first tuple when include_key_path resolved
        # one (parent-less whole-level enumeration), else None.
        sampled_members: list[tuple[Any, str, list[Any] | None, int | None]] = []

        # Bug-9871: bound the drill by the ancestors above the parent as well.
        member_filters: list[tuple[str, str]] = []
        if target_level > 0 and parent_key is not None:
            if target_level > 1 and ancestor_keys:
                if len(ancestor_keys) != target_level - 1:
                    warnings.append(
                        HierarchyPreviewWarning(
                            level_name=levels[target_level].name,
                            type="ancestor_keys_mismatch",
                            message=(
                                f"ancestor_keys carries {len(ancestor_keys)} key(s) but the "
                                f"parent level sits at depth {target_level - 1}; the drill "
                                "is bounded by the parent key only."
                            ),
                        )
                    )
                else:
                    for anc_idx, anc_key in enumerate(ancestor_keys):
                        anc_dim = level_dims[anc_idx]
                        if anc_dim is None:
                            warnings.append(
                                HierarchyPreviewWarning(
                                    level_name=levels[anc_idx].name,
                                    type="ancestor_bound_unsupported",
                                    message=(
                                        "This ancestor level has no model dimension, so it "
                                        "cannot bound the drill; members under other "
                                        "ancestors may be included."
                                    ),
                                )
                            )
                            continue
                        member_filters.append((anc_dim, anc_key))
            parent_dim = level_dims[target_level - 1]
            if parent_dim is None:
                warnings.append(
                    HierarchyPreviewWarning(
                        level_name=levels[target_level].name,
                        type="invalid_level_attribute",
                        message=(
                            "Parent level attribute is missing. "
                            "Update hierarchy level keys and retry preview."
                        ),
                    )
                )
            else:
                member_filters.append((parent_dim, parent_key))

        filtered_dimensions = {dim for dim, _ in member_filters}
        if member_path is not None:
            filtered_dimensions.add(level_dims[target_level])
        source_ids = {draft_source_ids[dim] for dim in filtered_dimensions if dim in draft_source_ids}
        if source_ids:
            rows = (await db.execute(
                select(DataSource.id, ProjectConnection.connection_type)
                .join(ProjectConnection, ProjectConnection.id == DataSource.project_connection_id)
                .where(
                    DataSource.id.in_(source_ids), DataSource.model_id == model_id,
                    ProjectConnection.project_id == project_id,
                )
            )).all()
            sources = dict(rows)
            dimension_connectors.update({
                dim: sources[source_id] for dim, source_id in draft_source_ids.items()
                if source_id in sources
            })

        # Bug-3617 (Phase 0.5b): for a parent-less enumeration below the root,
        # select the whole ancestor key tuple per member so the caller can build
        # the canonical composite member unique name without a drill per member.
        # The model query resolves the joins, so — unlike the physical-scan
        # builder this replaced — the levels need not share one table.
        ancestor_path_mode = member_path is not None or (
            include_key_path
            and target_level > 0
            and parent_key is None
            and all(level_dims[i] is not None for i in range(target_level + 1))
        )
        if member_path is not None and any(dim is None for dim in level_dims[:target_level + 1]):
            raise _validation_error(
                "The full member coordinate is unavailable.",
                field="member_path", code="H5",
            )
        key_dims = (
            [level_dims[i] for i in range(target_level + 1)]
            if ancestor_path_mode
            else [level_dims[target_level]]
        )
        if deployed_catalogue is not None:
            display_attrs = sorted(
                (attr for attr in snapshot_levels[str(levels[target_level].id)].get("attributes", [])
                 if attr.get("role") == "display"),
                key=lambda attr: str(attr.get("id", "")),
            )
            caption_dim = (
                snapshot_dimension_name(
                    deployed_catalogue.snapshot,
                    attribute_id=display_attrs[0]["attribute_id"],
                    source=display_attrs[0]["attribute_source"],
                    allowed_dimension_ids=allowed_dimension_ids,
                ) if display_attrs else None
            )
        else:
            caption_dim = await _resolve_level_caption_dimension_name(
                db, model_id=model_id, level=levels[target_level],
            )

        verified_timestamp_keys = _preview_thrift_timestamp_keys(
            [*member_filters, (key_dims[-1], member_path[-1])] if member_path is not None else member_filters,
            dimension_types, dimension_connectors, typed_keys=typed_keys,
        )
        projected_dims = [*key_dims, *(dim for dim, _ in verified_timestamp_keys)]
        ordinal_alias = (
            _preview_column_alias([*projected_dims, caption_dim], "__member_ordinal")
            if member_path is not None else None
        )

        count_sqls = {
            idx: _preview_level_count_sql(
                model.slug, dimension=dim, limit=sample_size,
            )
            for idx, dim in enumerate(level_dims)
            if dim is not None
        } if include_level_counts else {}
        async def _run(sql: str, *, caption_columns=None) -> list[dict]:
            return await _execute_via_router(
                str(model_id), sql, bearer, persona_id=router_persona_id,
                **({"query_scope": query_scope} if query_scope else {}),
                **({"caption_columns": caption_columns} if caption_columns is not None else {}),
            )

        async def _sample_with_caption(display: str | None) -> list[dict]:
            rows = await _run(
                _preview_member_sql(
                    model.slug, key_dimensions=key_dims, caption_dimension=display,
                    filters=member_filters, limit=sample_size, dimension_types=dimension_types,
                    dimension_connectors=dimension_connectors,
                    typed_keys=typed_keys, member_key=member_path[-1] if member_path is not None else None,
                    ordinal_alias=ordinal_alias,
                    verified_timestamp_keys=verified_timestamp_keys,
                ),
                caption_columns=(
                    display, key_dims[-1],
                    _preview_column_alias([*projected_dims, display]),
                ),
            )
            return [
                row for row in rows
                if all(row.get(dim) == key for (dim, _), key in verified_timestamp_keys.items())
            ]

        async def _sample() -> list[dict]:
            try:
                return await _sample_with_caption(caption_dim)
            except HTTPException as exc:
                if caption_dim is None or exc.status_code != 403:
                    raise
                # The display field is optional. Rebind the key-only query
                # through the same owner; a forbidden key still refuses.
                return await _sample_with_caption(None)

        count_keys = list(count_sqls)
        results = await asyncio.gather(
            _sample(),
            *(_run(count_sqls[k]) for k in count_keys),
            return_exceptions=True,
        )
        sample_result, count_results = results[0], results[1:]

        if isinstance(sample_result, BaseException):
            # A typed authorization / row-security failure is the router's
            # verdict on this caller and must reach the client unchanged
            # (F-007-16 / Bug-9021 keeps the 422 contract now that the router,
            # not this endpoint, compiles the predicate). Anything else is
            # reported the way a failed sample always was: a warning on a 200.
            if (
                isinstance(sample_result, HTTPException)
                and sample_result.status_code in (401, 403, 409, 422)
            ):
                raise sample_result
            if isinstance(sample_result, RowSecurityDeniedError):
                # Bug-9920: row security denied EVERY row. The member list is
                # empty either way, so the only thing that distinguishes a
                # governed denial from "this level has no members" is saying
                # which one it is. Reported as a typed warning on the 200 --
                # the same shape the KPI path uses when it marks a result
                # restricted, rather than an error the caller cannot act on.
                warnings.append(
                    HierarchyPreviewWarning(
                        level_name=levels[target_level].name,
                        type="row_security_denied_all",
                        message=(
                            "Row security denies every row of this model for "
                            "you, so no member of this level can be shown."
                        ),
                    )
                )
                sample_result = []
            else:
                warnings.append(
                    HierarchyPreviewWarning(
                        level_name=levels[target_level].name,
                        type="preview_query_failed",
                        message=f"Failed to sample hierarchy members: {sample_result}",
                    )
                )
        if not isinstance(sample_result, BaseException):
            for row in sample_result:
                if member_path is not None:
                    path = [row[d] for d in key_dims]
                    key = path[-1]
                elif ancestor_path_mode:
                    path = [row.get(d) for d in key_dims]
                    key = path[-1]
                else:
                    val = row.get(key_dims[0])
                    key = val
                    path = None
                cap = row.get(caption_dim) if caption_dim is not None else None
                ordinal = row[ordinal_alias] if ordinal_alias is not None else None
                sampled_members.append((
                    key, row.get(_PREVIEW_CAPTION, effective_member_caption(cap, _hierarchy_wire_value(key))),
                    path, ordinal,
                ))

        for idx, count_rows in zip(count_keys, count_results):
            # Level counts are estimates: a failure leaves the metadata
            # row_count_estimate in place rather than failing the preview.
            if isinstance(count_rows, BaseException):
                continue
            summary = level_summaries[idx]
            summary.estimated_members = min(len(count_rows), sample_size)
            if len(count_rows) >= sample_size:
                summary.estimated_members_is_lower_bound = True
                warnings.append(HierarchyPreviewWarning(
                    level_name=summary.name,
                    type="level_member_count_capped",
                    message=f"At least {sample_size} members were found for level '{summary.name}'.",
                ))

        members = [
            HierarchyPreviewMember(
                level_ordinal=levels[target_level].ordinal,
                level_name=levels[target_level].name,
                key_value="" if value is None else str(_hierarchy_wire_value(value)),
                value=_hierarchy_wire_value(value),
                value_type=_hierarchy_wire_type(value),
                value_present=True,
                caption=caption,
                member_ordinal=ordinal,
                key_path=["" if item is None else str(_hierarchy_wire_value(item))
                          for item in key_path] if key_path is not None else None,
                value_path=([_hierarchy_wire_value(item) for item in key_path]
                            if key_path is not None else None),
                value_path_types=([_hierarchy_wire_type(item)
                                   for item in key_path] if key_path is not None else None),
                parent_value=(_hierarchy_wire_value(key_path[-2])
                              if key_path is not None and len(key_path) > 1 else None),
                parent_value_present=key_path is not None,
                attributes={},
                parent_key=parent_key,
                children_loaded=False,
                child_count_estimate=None,
            )
            for value, caption, key_path, ordinal in sampled_members
        ]

        return HierarchyPreviewResponse(
            hierarchy_id=hierarchy.id,
            hierarchy_name=hierarchy.name,
            sample_size=sample_size,
            warnings=warnings,
            levels_summary=level_summaries,
            members=members,
        )


# ---------------------------------------------------------------------------
# Batch date hierarchy helpers
# ---------------------------------------------------------------------------

class _UnassignedDateAttr:
    """Lightweight carrier for both physical columns and UDAs."""

    __slots__ = ("id", "column_name", "display_name", "data_type",
                 "table_id", "table_alias", "is_uda")

    def __init__(
        self, *, id, column_name, display_name, data_type,
        table_id, table_alias, is_uda=False,
    ):
        self.id = id
        self.column_name = column_name
        self.display_name = display_name
        self.data_type = data_type
        self.table_id = table_id
        self.table_alias = table_alias
        self.is_uda = is_uda


class CalendarJoinEndpoint(NamedTuple):
    calendar_table_id: Any
    calendar_column_id: Any
    source_column_id: Any
    to_one_cardinality: str


def _calendar_join_endpoints(join):
    """Pair calendar and source endpoints in each stored join direction."""
    value = join.get if isinstance(join, dict) else lambda field: getattr(join, field)
    return (
        CalendarJoinEndpoint(
            value("right_table_id"), value("right_column_id"), value("left_column_id"), "many_to_one",
        ),
        CalendarJoinEndpoint(
            value("left_table_id"), value("left_column_id"), value("right_column_id"), "one_to_many",
        ),
    )


def eligible_calendar_join_endpoints(join):
    """Yield directions whose declared cardinality makes the calendar side unique."""
    cardinality = edge_cardinality(join)
    return (
        endpoint for endpoint in _calendar_join_endpoints(join)
        if cardinality in (endpoint.to_one_cardinality, "one_to_one")
    )


async def find_joined_calendar_columns(
    db, model_id: UUID, source_column_id: UUID, *criteria, preferred_table_id: UUID | None = None,
) -> tuple[ModelTable, ModelColumn] | None:
    """Find a reusable calendar occurrence on the given source column."""
    candidates = select(ModelTable, ModelColumn, Join).select_from(ModelTable).join(
        ModelColumn, ModelColumn.model_table_id == ModelTable.id,
    ).join(Join, or_(*(
        and_(
            endpoint.calendar_table_id == ModelTable.id,
            endpoint.calendar_column_id == ModelColumn.id,
            endpoint.source_column_id == source_column_id,
        )
        for endpoint in _calendar_join_endpoints(Join)
    ))).where(
        Join.model_id == model_id, ModelTable.model_id == model_id,
        ModelColumn.drift_removed.is_(False), *criteria,
    )
    if preferred_table_id is not None:
        candidates = candidates.order_by((ModelTable.id == preferred_table_id).desc())
    candidates = candidates.order_by(ModelTable.id, Join.id)
    for table, column, join in await db.execute(candidates):
        if any(
            (endpoint.calendar_table_id, endpoint.calendar_column_id, endpoint.source_column_id)
            == (table.id, column.id, source_column_id)
            for endpoint in eligible_calendar_join_endpoints(join)
        ):
            return table, column
    return None


async def _adopt_calendar_occurrence(db, *, spine, alias, history_capture=None):
    """Give a joined occurrence its own hierarchy without losing physical lineage."""
    if alias.id == spine.id:
        return
    if getattr(alias, "alias_of_table_id", None) is not None:
        from src.dependencies.guard import assert_no_declaration_table_references

        if alias.alias_of_table_id != spine.id:
            raise HTTPException(status_code=409, detail="The joined alias belongs to another calendar.")
        await assert_no_declaration_table_references(
            db, model_id=spine.model_id, table_ids=[alias.id],
            operation="use this calendar alias for a date hierarchy",
        )
        if history_capture is not None:
            for record in history_capture["reused_model_tables"]:
                if record["id"] == str(alias.id):
                    record["alias_of_table_id"] = str(spine.id)
        # Direct table aliases are join-only. The companion owns its semantic
        # definitions, while each copied column still belongs to the spine.
        alias.alias_of_table_id = None
        alias.table_type = "dim_detail"


def _copy_calendar_column(source: ModelColumn, table_id: UUID) -> ModelColumn:
    return ModelColumn(
        model_table_id=table_id,
        alias_of_column_id=source.id,
        description=source.description,
        column_name=source.column_name,
        display_name=source.display_name or source.column_name,
        data_type=source.data_type,
        is_nullable=source.is_nullable,
        is_hidden=source.is_hidden,
        hidden_reason=source.hidden_reason,
    )


async def _get_unassigned_date_cols(
    db,
    model_id: UUID,
    *,
    selected_ids: set[UUID] | None = None,
    calendar_registration_id: UUID | None = None,
) -> list[_UnassignedDateAttr]:
    # A bare calendar join is useful input for Date intelligence. Only an
    # actual hierarchy anchored on the date (or the joined occurrence's key)
    # completes setup. Check identities so renaming the hierarchy is safe.
    date_config = HierarchyDefinition.date_config
    anchor_id = date_config["source_attribute_id"].as_string()
    anchor_kind = func.coalesce(date_config["source_attribute_source"].as_string(), "physical_column")
    joined_hierarchy = (
        select(Join.id)
        .join(ModelTable, or_(
            and_(Join.right_table_id == ModelTable.id, Join.left_column_id == ModelColumn.id,
                 cast(Join.right_column_id, String) == anchor_id),
            and_(Join.left_table_id == ModelTable.id, Join.right_column_id == ModelColumn.id,
                 cast(Join.left_column_id, String) == anchor_id),
        ))
        .where(Join.model_id == model_id, _calendar_instance_clause(model_id))
        .correlate(ModelColumn, HierarchyDefinition)
        .exists()
    )
    physical_assignment = (
        select(HierarchyDefinition.id)
        .where(
            HierarchyDefinition.model_id == model_id,
            anchor_kind == "physical_column",
            or_(anchor_id == cast(ModelColumn.id, String), joined_hierarchy),
        )
        .correlate(ModelColumn)
    )
    calculated_assignment = (
        select(HierarchyDefinition.id)
        .where(
            HierarchyDefinition.model_id == model_id,
            anchor_kind == "user_defined_attribute",
            anchor_id == cast(UserDefinedAttribute.id, String),
        )
        .correlate(UserDefinedAttribute)
    )
    if calendar_registration_id is not None and selected_ids:
        registration = date_config["calendar_table_id"].as_string()
        differs = registration != str(calendar_registration_id)
        conflict = await db.scalar(
            select(ModelColumn.column_name)
            .where(ModelColumn.id.in_(selected_ids), physical_assignment.where(differs).exists())
            .union_all(
                select(UserDefinedAttribute.name)
                .where(UserDefinedAttribute.id.in_(selected_ids), calculated_assignment.where(differs).exists())
            )
            .limit(1)
        )
        if conflict is not None:
            raise _validation_error(
                f"Date '{conflict}' already has a hierarchy for a different registered calendar. "
                "Choose the original calendar, or remove that hierarchy before generating another.",
                field="column_ids", code="H1", status_code=status.HTTP_409_CONFLICT,
            )

    # Physical columns with date/time types.
    # Exclude columns that live on any calendar instance (the three shapes in
    # _calendar_instance_clause). A calendar's own date columns are the date
    # spine itself, never a fact date column that needs its own auto-calendar;
    # re-consuming them is what compounded names past varchar(255) (Bug-6683).
    # Excluding them keeps repeated auto-creates idempotent and bounded.
    phys_result = await db.execute(
        select(ModelColumn, ModelTable).options(TABLE_CONNECTOR)
        .join(ModelTable, ModelTable.id == ModelColumn.model_table_id)
        .where(
            ModelTable.model_id == model_id,
            ~_calendar_instance_clause(model_id),
            ModelColumn.drift_removed.is_(False),
            ~physical_assignment.exists(),
        )
    )
    rows: list[_UnassignedDateAttr] = []
    for col, tbl in phys_result.fetchall():
        kind = effective_column_type(tbl, col)
        if not is_date_anchor_type(kind):
            continue
        rows.append(_UnassignedDateAttr(
            id=col.id, column_name=col.column_name,
            display_name=col.display_name, data_type=kind,
            table_id=tbl.id, table_alias=tbl.alias,
        ))

    # UDAs with date/time output types.
    #
    # Bug-6683 root fix: NEVER treat a generated hierarchy-component UDA
    # (``is_generated`` = True) as an unassigned date column. The date-hierarchy
    # generator (``generate-date`` / ``_create_date_hierarchy_for_alias``) emits
    # a date-typed ``*_day`` component UDA whose description is
    # "Auto-generated for hierarchy '<name>' (day)". ``generate-date`` places it
    # on the *fact* table (calendar_table_id IS NULL), so the calendar-alias
    # exclusion below does not catch it. Consuming it made calendar auto-create
    # wrap that description into a new "<...> Calendar" hierarchy, whose own
    # generated day UDA was wrapped again on the next auto-create, compounding
    # names ("Auto generated for hierarchy Auto generated for hierarchy ...")
    # until the varchar(255) alias/display_name/name columns overflowed. A
    # generated component UDA is an internal artifact of an EXISTING date
    # hierarchy and must never seed its own auto-calendar, so excluding
    # ``is_generated`` makes repeated auto-creates fully idempotent and
    # bounded.
    #
    # The calendar-instance exclusion is retained as defence in depth: it also
    # excludes any manually-authored (non-generated) date UDA that a user
    # attaches to a calendar instance table.
    uda_result = await db.execute(
        select(UserDefinedAttribute, ModelTable)
        .join(ModelTable, ModelTable.id == UserDefinedAttribute.table_id)
        .where(
            UserDefinedAttribute.model_id == model_id,
            UserDefinedAttribute.is_generated.is_(False),
            ~_calendar_instance_clause(model_id),
            ~calculated_assignment.exists(),
        )
    )
    existing_ids = {r.id for r in rows}
    for uda, tbl in uda_result.fetchall():
        if uda.id in existing_ids or not is_date_anchor_type(uda.output_data_type):
            continue
        rows.append(_UnassignedDateAttr(
            id=uda.id, column_name=uda.name,
            display_name=uda.description or uda.name, data_type=uda.output_data_type,
            table_id=tbl.id, table_alias=tbl.alias,
            is_uda=True,
        ))

    return rows


async def _create_date_hierarchy_for_alias(
    db,
    *,
    model_id: UUID,
    table_id: UUID,
    date_key_col_id: UUID,
    date_key_col_name: str,
    grain: str | None,
    name: str,
    date_source: _ResolvedSqlAttribute | None = None,
    calendar_type: str | None = None,
    fiscal_year_start_month: int | None = None,
    column_id_map: dict[str, UUID] | None = None,
    caption_source_table_id: UUID | None = None,
    caption_column_name: str | None = None,
    calendar_table_id: UUID | None = None,
    history_capture: dict | None = None,
) -> HierarchyDefinition:
    """Create a date hierarchy with UDA levels on a table.

    Bug-7203: ``calendar_type`` and ``fiscal_year_start_month`` are propagated
    onto the generated HierarchyDefinition so the query-time path
    (_resolve_hierarchy_calendar_rules) and time-variant SQL use the correct
    calendar boundaries rather than defaulting to Gregorian.

    When ``column_id_map`` is provided, hierarchy levels are keyed on the physical
    calendar table columns (e.g. retail_year, retail_quarter) instead of
    EXTRACT-based UDA expressions. ``column_id_map`` maps component names
    (e.g. 'retail_year') to the ModelColumn.id on the alias.

    Parameters
    ----------
    grain:
        The requested date template, or None for every level of a registered
        calendar. An unregistered date spine needs one.
    calendar_type:
        The calendar type (standard, fiscal, iso_week, retail_445, hijri,
        thai_buddhist). When set, the levels come from the calendar's own
        template in CALENDAR_HIERARCHY_TEMPLATES, narrowed to the grain.
    fiscal_year_start_month:
        Fiscal year start month (1-12). Propagated to the hierarchy for
        query-time fiscal offset computation.
    column_id_map:
        For table-bound types: maps component name to a ModelColumn.id on
        the calendar alias. When provided, levels reference these physical
        columns directly instead of creating UDA expressions.
    """
    # The hierarchy records the template it was built from: the grain, or the
    # calendar type when the calendar's every level was generated.
    if calendar_type and calendar_type in CALENDAR_HIERARCHY_TEMPLATES:
        template, components = _calendar_levels(calendar_type, grain, field="grain")
    else:
        template = grain
        components = _date_hierarchy_components(grain, calendar_type, field="grain")

    # Stored canonical (PostgreSQL); source dialect applied at execution time.
    expr = date_source.expression if date_source else quote_identifier("postgresql", date_key_col_name)

    mapped_levels: list[tuple[str, str, str | None, UUID]] = []
    if column_id_map is not None:
        missing_levels = []
        for component, level_name in components:
            meta = _TABLE_BOUND_COMPONENT_TO_COLUMN.get(component, {})
            role = "half" if component == "half_year" else component
            slot = CALENDAR_COLUMN_SETS.get(calendar_type, {}).get(
                f"{role}_column", meta.get("column", component),
            )
            col_id = column_id_map.get(component) or column_id_map.get(slot)
            if col_id is not None:
                mapped_levels.append((component, level_name, meta.get("time_unit"), col_id))
            else:
                missing_levels.append(level_name)
        if grain is not None and missing_levels:
            raise _validation_error(
                f"The selected grain requires mapped columns for {', '.join(missing_levels)}. "
                "Bind those columns in Calendar tables, or choose a grain with available levels.",
                field="grain", code="C1",
            )
        if detail := week_level_detail(calendar_type, [
            (unit, level_name) for _, level_name, unit, _ in mapped_levels
        ]):
            raise _validation_error(detail["reason"], field="calendar_table_id", code="C1")
        if len({col_id for _, _, _, col_id in mapped_levels}) < len(mapped_levels):
            raise _validation_error(
                "Map each hierarchy level to a different calendar column in Calendar tables.",
                field="calendar_table_id", code="H6",
            )
        if len(mapped_levels) < 2:
            raise _validation_error(
                "The calendar needs at least two mapped hierarchy levels. "
                "Bind at least two period columns available on the calendar table.",
                field="calendar_table_id", code="H2",
            )

    hierarchy = HierarchyDefinition(
        model_id=model_id,
        name=name,
        type="date_embedded",
        dimension_kind="time",
        date_config={
            "template": template,
            "source_attribute_id": str(date_key_col_id),
            "source_attribute_source": date_source.resolved.ref.source if date_source else "physical_column",
            **({"calendar_table_id": str(calendar_table_id)} if calendar_table_id else {}),
        },
        calendar_type=calendar_type,
        fiscal_year_start_month=fiscal_year_start_month,
    )
    db.add(hierarchy)
    await db.flush()
    if history_capture is not None:
        history_capture.setdefault("generated_hierarchy_ids", []).append(hierarchy.id)
    generated_dimension_ids: list[str] = []
    generated_levels: list[HierarchyLevel] = []

    async def publish_dimension(gen_name, level_name, component, time_grain, key_id, key_source) -> None:
        dimension = await _publish_level_dimension(
            db, model_id=model_id, table_id=table_id, name=gen_name,
            display_name=_clamp_to_limit(f"{level_name} ({name})"), time_grain=time_grain,
            description=f"Auto-generated for hierarchy '{name}' ({component})",
            key_id=key_id, key_source=key_source,
        )
        if dimension is None:
            return
        generated_dimension_ids.append(str(dimension.id))
        if history_capture is not None:
            history_capture.setdefault("generated_dimension_objects", []).append(dimension)

    # Bug-7204: for table-bound types with column_id_map, build levels directly
    # from physical calendar columns instead of UDA expressions.
    if column_id_map is not None:
        caption_levels: list[HierarchyLevel] = []

        for component, level_name, time_unit, col_id in mapped_levels:
            gen_name = _clamp_to_limit(f"{_slugify_name(name)}_{component}")
            key_id, key_source = col_id, "physical_column"
            if calendar_type == "fiscal" and time_unit == "day":
                column = await db.get(ModelColumn, col_id)
                if is_date_anchor_type(await column_type(db, column)):
                    uda = await _create_fiscal_day_key(
                        db, model_id=model_id, column=column, name=gen_name,
                        history_capture=history_capture,
                    )
                    key_id, key_source = uda.id, "user_defined_attribute"
            generated_level = HierarchyLevel(
                id=uuid4(),
                hierarchy_id=hierarchy.id,
                name=level_name,
                ordinal=len(generated_levels),
                key_attribute_id=key_id,
                key_attribute_source=key_source,
                description=None,
                time_unit=time_unit,
                allowed_time_calcs=list(_DEFAULT_TIME_CALCS),
            )
            db.add(generated_level)
            generated_levels.append(generated_level)
            if component in {"year", "retail_year"}:
                caption_levels.append(generated_level)

            await publish_dimension(gen_name, level_name, component, time_unit, key_id, key_source)

        # A caption is optional during the normal pre-rebuild window.  Do not
        # advertise a display column until the source calendar alias really
        # exposes it; XMLA/Power BI then naturally falls back to the key.  The
        # lookup is deliberately after level creation so an older caller's
        # key-only path remains usable even when no optional metadata row exists.
        if (
            caption_source_table_id is not None
            and calendar_type in {"fiscal", "retail_445"}
        ):
            try:
                # Bug-10629: the caption column is the bind choice, or the
                # one already declared for this calendar; never a column
                # adopted for being named ``year_label``.
                if caption_column_name is None:
                    caption_column_name = await _calendar_year_caption_column_name(
                        db, model_id=model_id,
                        calendar_table_id=calendar_table_id,
                    )
                label_result = None
                if caption_column_name:
                    label_result = await db.execute(
                        select(ModelColumn)
                        .where(
                            ModelColumn.model_table_id == caption_source_table_id,
                            ModelColumn.column_name == caption_column_name,
                        )
                        .limit(1)
                    )
            except StopAsyncIteration:
                # Test doubles and legacy metadata adapters can have no answer
                # for this optional probe.  Treat that exactly like an old
                # calendar: year_no remains the key and caption.
                label_result = None
            source_year_label = (
                label_result.scalar_one_or_none() if label_result is not None else None
            )
            if source_year_label is not None:
                # The alias may already carry the column (copied with the
                # calendar's columns); reuse it rather than add a duplicate.
                alias_year_label = (
                    await db.execute(
                        select(ModelColumn).where(
                            ModelColumn.model_table_id == table_id,
                            ModelColumn.column_name == source_year_label.column_name,
                        ).limit(1)
                    )
                ).scalar_one_or_none()
                if alias_year_label is None:
                    alias_year_label = _copy_calendar_column(source_year_label, table_id)
                    alias_year_label.display_name = source_year_label.display_name or "Year Label"
                    db.add(alias_year_label)
                    await db.flush()
                # Bug-10627 / Bug-10630: the caption is the year LEVEL's
                # display attribute; a flat dimension carries no display column.
                for level in caption_levels:
                    await _declare_year_level_caption(
                        db, level=level, label_column_id=alias_year_label.id,
                        history_capture=history_capture,
                    )

        _record_calendar_generation(hierarchy, generated_levels, generated_dimension_ids)
        await db.flush()
        if history_capture is not None:
            history_capture.setdefault("generated_dimension_ids", []).extend(
                dimension.id
                for dimension in history_capture.pop("generated_dimension_objects", [])
                if dimension.id is not None
            )
        return hierarchy

    # Expression-capable path: create UDA expressions for each level.
    generated_names = [
        _clamp_to_limit(f"{_slugify_name(name)}_{component}") for component, _ in components
    ]
    # F-016-01: fiscal/ISO/Thai level keys use calendar-correct period math,
    # matching the calendar table columns and the time-variant SQL.
    gen_expressions = [
        _calendar_component_expression(
            expr, component, calendar_type, fiscal_year_start_month
        )
        for component, _ in components
    ]
    reusable = await _resolve_generated_uda_names(
        db, model_id=model_id, table_id=table_id,
        name_expr_pairs=list(zip(generated_names, gen_expressions)),
        output_data_type="integer",
    )

    for ordinal, (component, level_name) in enumerate(components):
        gen_name = generated_names[ordinal]
        output_type = "integer"
        uda = await _create_generated_uda(
            db,
            model_id=model_id,
            table_id=table_id,
            name=gen_name,
            expression=gen_expressions[ordinal],
            output_data_type=output_type,
            referenced_column_ids=date_source.referenced_column_ids if date_source else [date_key_col_id],
            description=f"Auto-generated for hierarchy '{name}' ({component})",
            reusable=reusable.get(gen_name.lower()),
            history_capture=history_capture,
        )
        key_attribute_id = uda.id
        key_attribute_source = "user_defined_attribute"
        # A generated Gregorian year or month is the calendar part itself.
        # A later edit that replaces the key clears this declaration.
        generated_encoding = _generated_period_key_encoding(component, calendar_type)

        generated_level = HierarchyLevel(
            id=uuid4(),
            hierarchy_id=hierarchy.id,
            name=level_name,
            ordinal=ordinal,
            key_attribute_id=key_attribute_id,
            key_attribute_source=key_attribute_source,
            description=None,
            time_unit=_DATE_COMPONENT_TO_TIME_UNIT.get(component),
            allowed_time_calcs=list(_DEFAULT_TIME_CALCS),
            key_encoding=generated_encoding,
        )
        db.add(generated_level)
        generated_levels.append(generated_level)

        await publish_dimension(
            gen_name, level_name, component, _DATE_COMPONENT_TO_TIME_UNIT.get(component),
            uda.id, "user_defined_attribute",
        )

    _record_calendar_generation(hierarchy, generated_levels, generated_dimension_ids)
    await db.flush()
    if history_capture is not None:
        history_capture.setdefault("generated_dimension_ids", []).extend(
            dimension.id
            for dimension in history_capture.pop("generated_dimension_objects", [])
            if dimension.id is not None
        )
    return hierarchy


def _fiscal_day_key_operand(column: ModelColumn, *, from_date: bool) -> str:
    source = quote_identifier("postgresql", column.column_name)
    if from_date:
        return _calendar_component_expression(source, "day", "fiscal")
    return source


async def _create_fiscal_day_key(
    db, *, model_id: UUID, column: ModelColumn, name: str, history_capture: dict | None,
) -> UserDefinedAttribute:
    expression = _fiscal_day_key_operand(column, from_date=True)
    reusable = await _resolve_generated_uda_names(
        db, model_id=model_id, table_id=column.model_table_id,
        name_expr_pairs=[(name, expression)], output_data_type="integer",
    )
    return await _create_generated_uda(
        db, model_id=model_id, table_id=column.model_table_id, name=name,
        expression=expression, reusable=reusable.get(name.lower()),
        output_data_type="integer", referenced_column_ids=[column.id],
        history_capture=history_capture,
    )


async def _calendar_day_key_inputs(
    db, levels: list[HierarchyLevel], columns: dict[UUID, ModelColumn],
) -> dict[UUID, tuple[UserDefinedAttribute, UserDefinedAttributeColumnRef]]:
    """Resolve generated Day calculations over columns of this calendar."""
    key_ids = {
        level.key_attribute_id for level in levels
        if level.time_unit == "day" and level.key_attribute_source == "user_defined_attribute"
    }
    if not key_ids or not columns:
        return {}
    refs = (await db.execute(
        select(UserDefinedAttribute, UserDefinedAttributeColumnRef)
        .join(UserDefinedAttributeColumnRef)
        .where(UserDefinedAttribute.id.in_(key_ids), UserDefinedAttribute.is_generated.is_(True))
    )).all()
    by_attribute: dict[UUID, list[tuple[UserDefinedAttribute, UserDefinedAttributeColumnRef]]] = defaultdict(list)
    for uda, ref in refs:
        by_attribute[uda.id].append((uda, ref))
    inputs = {}
    for uda_id, pairs in by_attribute.items():
        if len(pairs) != 1:
            continue
        uda, ref = pairs[0]
        column = columns.get(ref.column_id)
        if (
            column is not None
            and uda.table_id == column.model_table_id
            and uda.output_data_type == "integer"
            and (
                matches_calendar_key(uda.expression, _fiscal_day_key_operand(column, from_date=True))
                or uda.expression == cast_calendar_key(_fiscal_day_key_operand(column, from_date=False))
            )
        ):
            inputs[uda_id] = (uda, ref)
    return inputs


def _forget_generated_ownership(hierarchy, *, level_ids=(), attribute_row_ids=()) -> None:
    """Drop deleted levels and level attributes from what the hierarchy records
    as generated, so no later reconciliation acts on a row that is gone."""
    config = hierarchy.date_config
    if not isinstance(config, dict):
        return
    levels = {str(item) for item in level_ids}
    attributes = {str(item) for item in attribute_row_ids}
    updated = dict(config)
    keys = config.get("generated_level_keys")
    if levels and isinstance(keys, list):
        updated["generated_level_keys"] = [
            key for key in keys if not (isinstance(key, dict) and key.get("id") in levels)
        ]
    captions = config.get("generated_year_caption_attribute_ids")
    if attributes and isinstance(captions, list):
        updated["generated_year_caption_attribute_ids"] = [
            item for item in captions if str(item) not in attributes
        ]
    if updated != config:
        hierarchy.date_config = updated


def _record_calendar_generation(hierarchy, levels, dimension_ids) -> None:
    hierarchy.date_config = {
        **hierarchy.date_config, "generated_dimension_ids": dimension_ids,
        "generated_level_keys": [_calendar_level_key(level) for level in levels],
    }


async def _declare_year_level_caption(
    db, *, level: HierarchyLevel, label_column_id: UUID, history_capture: dict | None,
) -> bool:
    """Declare ``year_label`` as the year LEVEL's display attribute (Bug-10627).

    Owner decision 2026-10-01: member captions belong only to hierarchy levels
    that declare a display attribute; a flat dimension has no display column
    (Bug-10630). The generated fiscal/retail year caption is
    therefore declared on the level itself. A level that already carries this
    column (any role) or another display attribute (modeller-chosen) is left
    unchanged. Returns True when a row was added.
    """
    existing = (
        await db.execute(
            select(HierarchyLevelAttribute).where(HierarchyLevelAttribute.level_id == level.id)
        )
    ).scalars().all()
    if any(row.attribute_id == label_column_id or row.role == "display" for row in existing):
        return False
    row = HierarchyLevelAttribute(
        level_id=level.id,
        attribute_id=label_column_id,
        attribute_source="physical_column",
        role="display",
    )
    db.add(row)
    await db.flush()
    # Generate histories already persist these IDs in their reversible token.
    # The hierarchy-local owner marker is for independent producers (notably
    # batch date hierarchy creation) that have no Generate capture.
    if history_capture is None:
        hierarchy = await db.get(HierarchyDefinition, level.hierarchy_id)
        if hierarchy is not None and isinstance(hierarchy.date_config, dict):
            hierarchy.date_config = {
                **hierarchy.date_config,
                "generated_year_caption_attribute_ids": [
                    *hierarchy.date_config.get("generated_year_caption_attribute_ids", []),
                    str(row.id),
                ],
            }
    if history_capture is not None:
        history_capture.setdefault("generated_level_attribute_ids", []).append(row.id)
    return True


async def retarget_calendar_year_captions(
    db,
    *,
    model_id: UUID,
    calendar_table_id: UUID,
    old_caption_column: str | None,
    new_caption_column: str | None,
    history_capture: dict | None = None,
) -> int:
    """Move generated year-level captions when a calendar's caption changes.

    Bug-11594: a year level of a hierarchy generated over this calendar
    (``date_config.calendar_table_id`` marker) whose display attribute is the
    calendar's previously declared caption column is pointed at the newly
    declared column on the same calendar alias, or removed when the caption is
    cleared. Display attributes on any other column are modeller-owned and
    left unchanged. Returns the number of level attributes changed.
    """
    if not old_caption_column or old_caption_column == new_caption_column:
        return 0
    hierarchies = await _generated_calendar_hierarchies(
        db, model_id=model_id, calendar_table_id=calendar_table_id,
    )
    hierarchy_ids = [hierarchy.id for hierarchy in hierarchies]
    if not hierarchy_ids:
        return 0
    generated_level_ids = set()
    # Attribute ownership is only valid while its parent level still matches
    # the exact generated key identity. An edited/replaced Year level turns
    # its former caption into modeller-owned metadata even if the attribute
    # row itself was originally emitted by Generate.
    for hierarchy in hierarchies:
        recorded_keys = hierarchy.date_config.get("generated_level_keys", [])
        if not recorded_keys:
            continue
        for level in await _levels_for_hierarchy(db, hierarchy.id):
            if any(key == _calendar_level_key(level) for key in recorded_keys):
                generated_level_ids.add(level.id)
    history_ids = await calendar_history_caption_ids(db, model_id, calendar_id=calendar_table_id)
    generated_attribute_ids = {UUID(value) for value in history_ids.get(str(calendar_table_id), ())}
    if history_capture is not None:
        generated_attribute_ids.update(
            UUID(str(value)) for value in history_capture.get("generated_level_attribute_ids", [])
        )
    generated_attribute_ids.update(
        UUID(str(value))
        for hierarchy in hierarchies
        for value in hierarchy.date_config.get("generated_year_caption_attribute_ids", [])
    )
    if not generated_attribute_ids:
        return 0
    rows = (
        await db.execute(
            select(HierarchyLevelAttribute, ModelColumn)
            .join(HierarchyLevel, HierarchyLevel.id == HierarchyLevelAttribute.level_id)
            .join(ModelColumn, ModelColumn.id == HierarchyLevelAttribute.attribute_id)
            .join(ModelTable, ModelTable.id == ModelColumn.model_table_id)
            .where(
                HierarchyLevel.hierarchy_id.in_(hierarchy_ids),
                HierarchyLevelAttribute.id.in_(generated_attribute_ids),
                HierarchyLevel.id.in_(generated_level_ids),
                HierarchyLevel.time_unit == "year",
                HierarchyLevelAttribute.role == "display",
                HierarchyLevelAttribute.attribute_source == "physical_column",
                ModelColumn.column_name == old_caption_column,
                ModelTable.calendar_table_id == calendar_table_id,
            )
        )
    ).all()
    # Bug-11694: resolve every target and refuse a role conflict before any
    # caption is changed, so the edit never silently drops a caption.
    planned: list[tuple[HierarchyLevelAttribute, ModelColumn | None]] = []
    for attribute, old_column in rows:
        new_column = None
        if new_caption_column:
            new_column = (
                await db.execute(
                    select(ModelColumn).where(
                        ModelColumn.model_table_id == old_column.model_table_id,
                        ModelColumn.column_name == new_caption_column,
                    ).limit(1)
                )
            ).scalar_one_or_none()
        if new_column is not None:
            conflict = (
                await db.execute(
                    select(HierarchyLevelAttribute.role, HierarchyLevel.name, HierarchyDefinition.name)
                    .join(HierarchyLevel, HierarchyLevel.id == HierarchyLevelAttribute.level_id)
                    .join(HierarchyDefinition, HierarchyDefinition.id == HierarchyLevel.hierarchy_id)
                    .where(
                        HierarchyLevelAttribute.level_id == attribute.level_id,
                        HierarchyLevelAttribute.attribute_id == new_column.id,
                    ).limit(1)
                )
            ).first()
            if conflict is not None:
                role, level_name, hierarchy_name = conflict
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Level '{level_name}' of hierarchy '{hierarchy_name}' already "
                        f"uses column '{new_caption_column}' as its '{role}' attribute, "
                        "so it cannot also become the year caption. Remove that "
                        "attribute from the level, or choose another caption column."
                    ),
                )
        planned.append((attribute, new_column))
    for attribute, new_column in planned:
        if (
            history_capture is not None
            and attribute.id not in history_capture.get("generated_level_attribute_ids", [])
        ):
            history_capture.setdefault("hierarchy_level_attributes", []).append({
                "id": str(attribute.id), "level_id": str(attribute.level_id),
                "attribute_id": str(attribute.attribute_id),
                "attribute_source": attribute.attribute_source, "role": attribute.role,
            })
        if new_column is None:
            await db.delete(attribute)
        else:
            attribute.attribute_id = new_column.id
    if planned:
        await db.flush()
    return len(planned)


async def _generated_calendar_hierarchies(
    db, *, model_id: UUID, calendar_table_id: UUID,
) -> list[HierarchyDefinition]:
    """Hierarchies generated over a calendar (``date_config`` marker)."""
    marker = str(calendar_table_id)
    return [
        hierarchy
        for hierarchy in (
            await db.execute(
                select(HierarchyDefinition).where(HierarchyDefinition.model_id == model_id)
            )
        ).scalars().all()
        if isinstance(hierarchy.date_config, dict)
        and hierarchy.date_config.get("calendar_table_id") == marker
    ]


async def calendar_dependent_hierarchy_names(
    db, *, model_id: UUID, calendar_table_id: UUID, other_than_type: str | None = None,
) -> list[str]:
    """Names of hierarchies built over a calendar (Bug-11689).

    A hierarchy depends on the calendar when it was generated over it or when
    any of its levels is keyed on a column of one of the calendar's model tables.
    ``other_than_type`` keeps only hierarchies declared for another calendar
    type, the ones Hierarchy Health reports as a calendar type mismatch.
    """
    hierarchies = {
        hierarchy.id: hierarchy
        for hierarchy in await _generated_calendar_hierarchies(
            db, model_id=model_id, calendar_table_id=calendar_table_id,
        )
    }
    hierarchies.update(
        (hierarchy.id, hierarchy)
        for hierarchy in (
            await db.execute(
                select(HierarchyDefinition)
                .join(HierarchyLevel, HierarchyLevel.hierarchy_id == HierarchyDefinition.id)
                .join(ModelColumn, ModelColumn.id == HierarchyLevel.key_attribute_id)
                .join(ModelTable, ModelTable.id == ModelColumn.model_table_id)
                .where(
                    HierarchyDefinition.model_id == model_id,
                    HierarchyLevel.key_attribute_source == "physical_column",
                    ModelTable.calendar_table_id == calendar_table_id,
                )
            )
        ).scalars().unique().all()
    )
    return sorted({
        hierarchy.name
        for hierarchy in hierarchies.values()
        if other_than_type is None or (
            hierarchy.calendar_type is not None
            and normalize_calendar_type(hierarchy.calendar_type)
            != normalize_calendar_type(other_than_type)
        )
    })


async def _generated_calendar_dimension_ids(
    db, *, model_id: UUID, calendar_table_id: UUID,
    hierarchies: list[HierarchyDefinition],
) -> set[UUID]:
    """Companion ownership from existing hierarchy and calendar history provenance."""
    metadata_records = [hierarchy.date_config for hierarchy in hierarchies]
    metadata_records.extend((await db.execute(
        select(CalendarHistoryProvenance.generated_metadata).where(
            CalendarHistoryProvenance.model_id == model_id,
            CalendarHistoryProvenance.calendar_id == calendar_table_id,
        )
    )).scalars().all())
    return {
        UUID(value) for metadata in metadata_records
        for value in (metadata or {}).get("generated_dimension_ids", [])
    }


async def prune_generated_calendar_levels(
    db, *, model_id: UUID, calendar_table_id: UUID, retained_column_names: set[str],
) -> list[str]:
    """Prune only proven generated keys on calendar columns actually removed.

    A hierarchy's marker does not authorize deletion of its authored levels.
    Missing or changed per-level provenance leaves the existing dependency
    guard to refuse a destructive rebuild. Surviving keys are never pruned.
    """
    removed: list[str] = []
    hierarchies = await _generated_calendar_hierarchies(
        db, model_id=model_id, calendar_table_id=calendar_table_id,
    )
    companion_ids = await _generated_calendar_dimension_ids(
        db, model_id=model_id, calendar_table_id=calendar_table_id, hierarchies=hierarchies,
    )
    removed_columns = {column.id: column for column in (await db.execute(
        select(ModelColumn).join(ModelTable).where(
            ModelTable.model_id == model_id,
            ModelTable.calendar_table_id == calendar_table_id,
            ModelColumn.column_name.not_in(retained_column_names),
        )
    )).scalars().all()}
    for hierarchy in hierarchies:
        if hierarchy.type != "date_embedded":
            continue
        owned_keys = hierarchy.date_config.get("generated_level_keys") or []
        owned_levels = [
            level for level in await _levels_for_hierarchy(db, hierarchy.id)
            if _calendar_level_key(level) in owned_keys
        ]
        removed_day_keys = (
            await _calendar_day_key_inputs(db, owned_levels, removed_columns)
            if hierarchy.calendar_type == "fiscal" else {}
        )
        levels = [
            level for level in owned_levels
            if (level.key_attribute_source == "physical_column" and level.key_attribute_id in removed_columns)
            or level.key_attribute_id in removed_day_keys
        ]
        if not levels:
            continue
        # Key ownership does not own later attributes on the level. Refuse
        # before deleting companions or invoking the level's cascading delete.
        # Generated captions are reconciled by their own owner before pruning;
        # any attribute still attached here requires the modeller's decision.
        attributes = (await db.execute(
            select(HierarchyLevelAttribute)
            .where(HierarchyLevelAttribute.level_id.in_([level.id for level in levels]))
        )).scalars().all()
        if attributes:
            affected = {attribute.level_id for attribute in attributes}
            names = ", ".join(
                f"{hierarchy.name}.{level.name}" for level in levels if level.id in affected
            )
            raise HTTPException(status_code=409, detail=(
                f"Calendar rebuild would remove level attributes on {names}. "
                "Move or explicitly remove those attributes before changing the calendar type."
            ))
        candidate_udas = await _collect_level_uda_ids(db, levels, model_id=model_id)
        physical_keys = {
            level.key_attribute_id for level in levels
            if level.key_attribute_source == "physical_column"
        }
        if physical_keys or removed_day_keys:
            candidates = select(Dimension.id).where(
                Dimension.model_id == model_id,
                Dimension.id.in_(companion_ids),
                Dimension.is_time_dim.is_(True),
                or_(Dimension.source_column_id.in_(physical_keys),
                    Dimension.user_defined_attribute_id.in_(removed_day_keys)),
            )
            bound_names = (await db.execute(
                select(Dimension.name).join(
                    FactGroupDimensionBinding,
                    FactGroupDimensionBinding.dimension_id == Dimension.id,
                ).where(Dimension.id.in_(candidates))
            )).scalars().all()
            if bound_names:
                raise HTTPException(status_code=409, detail=(
                    "Calendar rebuild would remove dimensions with fact group bindings: "
                    f"{', '.join(sorted(set(bound_names)))}. "
                    "Move or explicitly remove those bindings before changing the calendar type."
                ))
            from src.api.dimensions import assert_dimensions_deletable

            names = (await db.execute(
                select(Dimension.name).where(Dimension.id.in_(candidates))
            )).scalars().all()
            await assert_dimensions_deletable(db, model_id, set(names))
            await db.execute(delete(Dimension).where(Dimension.id.in_(candidates)))
        for level in levels:
            removed.append(f"{hierarchy.name}.{level.name}")
            await db.delete(level)
        await db.flush()
        await _delete_unreferenced_generated_udas(
            db, model_id=model_id, candidate_uda_ids=candidate_udas,
        )
        await _reindex_levels(db, hierarchy.id)
    return sorted(removed)


def _clear_changed_key_encoding(level, previous_basis: tuple) -> None:
    """An encoding is a declaration about one key, source and time unit."""
    if previous_basis != (level.key_attribute_id, level.key_attribute_source, level.time_unit):
        level.key_encoding = None


async def retarget_calendar_period_columns(
    db,
    *,
    project_id: UUID,
    model_id: UUID,
    calendar_table_id: UUID,
    old_mappings: dict[str, str | None],
    new_mappings: dict[str, str | None],
    fiscal_year_start_month: int | None,
    history_capture: dict | None = None,
    rebuilding: bool = False,
) -> int:
    """Keep hierarchies generated over a calendar on its declared columns.

    Bug-11688 / Bug-11690: when a mapped period column (``year_column``,
    ``month_column``, ... or ``date_column``) is renamed, every reference a
    generated hierarchy holds to the previously mapped column on one of the
    calendar's model tables moves to the newly mapped column on the same table:
    the level key, the time dimension serving that level, and the generated
    fact-to-calendar join on the date column. IDs are preserved. The new column
    must already be advertised on the table. Generated hierarchies also take the
    calendar's fiscal start month for their calendar declaration. Hierarchies a
    modeller built by hand are left unchanged.
    Removing a slot still used by a level is refused, including on older
    generated hierarchies with incomplete ownership images. Only a rebuild
    can leave unavailable levels for the existing pruning/dependency checks.
    Returns the number of references changed.
    """
    from src.api.dimensions import set_dimension_backing

    renamed = {
        field: (old_mappings[field], new_mappings[field])
        for field in old_mappings
        if old_mappings.get(field) and new_mappings.get(field)
        and old_mappings[field] != new_mappings[field]
    }
    removed = {
        field: name for field, name in old_mappings.items()
        if name and not new_mappings.get(field)
    } if not rebuilding else {}
    hierarchies = await _generated_calendar_hierarchies(
        db, model_id=model_id, calendar_table_id=calendar_table_id,
    )
    original_configs = {hierarchy.id: hierarchy.date_config for hierarchy in hierarchies}
    owned_keys = {
        hierarchy.id: [dict(key) for key in hierarchy.date_config.get("generated_level_keys", [])]
        for hierarchy in hierarchies
    }
    fiscal_hierarchy_ids = {hierarchy.id for hierarchy in hierarchies if hierarchy.calendar_type == "fiscal"}
    changed = 0
    for hierarchy in hierarchies:
        if (
            fiscal_year_start_month is not None
            and hierarchy.fiscal_year_start_month is not None
            and hierarchy.fiscal_year_start_month != fiscal_year_start_month
        ):
            if history_capture is not None:
                history_capture.setdefault("hierarchy_fiscal_starts", []).append({
                    "id": str(hierarchy.id),
                    "fiscal_year_start_month": hierarchy.fiscal_year_start_month,
                })
            hierarchy.fiscal_year_start_month = fiscal_year_start_month
            changed += 1
    if (not renamed and not removed and not (rebuilding and fiscal_hierarchy_ids)) or not hierarchies:
        if changed:
            await db.flush()
        return changed
    columns = (
        await db.execute(
            select(ModelColumn)
            .join(ModelTable, ModelTable.id == ModelColumn.model_table_id)
            .where(
                ModelTable.model_id == model_id,
                ModelTable.calendar_table_id == calendar_table_id,
            )
        )
    ).scalars().all()
    by_id = {column.id: column for column in columns}
    by_name = {(column.model_table_id, column.column_name): column for column in columns}
    def replacements_for_role(field: str) -> dict[UUID, UUID]:
        names = renamed.get(field)
        if names is None:
            return {}
        old_name, new_name = names
        return {
            column.id: target.id
            for column in columns
            if column.column_name == old_name
            and (target := by_name.get((column.model_table_id, new_name))) is not None
        }

    levels = (
        await db.execute(
            select(HierarchyLevel).where(
                HierarchyLevel.hierarchy_id.in_([hierarchy.id for hierarchy in hierarchies]),
                or_(
                    HierarchyLevel.key_attribute_source == "physical_column",
                    (HierarchyLevel.hierarchy_id.in_(fiscal_hierarchy_ids))
                    & (HierarchyLevel.time_unit == "day"),
                ),
            )
        )
    ).scalars().all()
    fiscal_day_inputs = await _calendar_day_key_inputs(db, levels, by_id)
    level_tables_by_hierarchy: dict[UUID, set[UUID]] = {}
    rekeyed: dict[tuple[UUID, str], tuple[UUID, str]] = {}
    for level in levels:
        existing_day_key = fiscal_day_inputs.get(level.key_attribute_id)
        column_id = existing_day_key[1].column_id if existing_day_key else level.key_attribute_id
        column = by_id.get(column_id)
        if column is not None:
            level_tables_by_hierarchy.setdefault(level.hierarchy_id, set()).add(column.model_table_id)
        # Date and Day may share a physical column, while retaining distinct
        # declared roles. A level follows its time unit, never another slot's
        # replacement merely because the old column name happens to match.
        generated_key = next((
            key for key in owned_keys[level.hierarchy_id] if key == _calendar_level_key(level)
        ), None)
        field = f"{level.time_unit}_column"
        if column is not None and removed.get(field) == column.column_name:
            raise HTTPException(status_code=409, detail=(
                f"Cannot clear {field} while generated hierarchy level '{level.name}' "
                "still uses it. Remap or remove that level before clearing the mapping."
            ))
        # Refusing removal needs no mutation authority. Retargeting does:
        # only an exact current generated key may follow a calendar remap.
        if generated_key is None or column is None:
            continue
        new_id = replacements_for_role(field).get(column_id)
        is_fiscal_day = level.hierarchy_id in fiscal_hierarchy_ids and field == "day_column"
        if new_id is None and is_fiscal_day and new_mappings.get(field) == column.column_name:
            # Rebuilding can replace a date-typed Day with an integer in place.
            new_id = column_id
        if new_id is None:
            continue
        new_column = by_id[new_id]
        key_id, key_source = new_id, "physical_column"
        previous_calculation = None
        if is_fiscal_day and existing_day_key:
            uda, ref = existing_day_key
            from_date = is_date_anchor_type(await column_type(db, new_column))
            operand = _fiscal_day_key_operand(new_column, from_date=from_date)
            expression = cast_calendar_key(operand)
            if ref.column_id == new_id and (uda.expression == expression or (from_date and uda.expression == operand)):
                continue
            previous_calculation = {
                "expression": uda.expression, "column_ref_id": str(ref.id), "column_id": str(ref.column_id),
                "expression_after": expression, "column_id_after": str(new_id),
            }
            uda.expression, ref.column_id = expression, new_id
            key_id, key_source = uda.id, "user_defined_attribute"
        elif is_fiscal_day and is_date_anchor_type(await column_type(db, new_column)):
            # Use the level ID to keep this key distinct from any authored
            # calculation or a former generated key on the same table.
            uda = await _create_fiscal_day_key(
                db, model_id=model_id, column=new_column, name=f"fiscal_day_{level.id.hex}",
                history_capture=history_capture,
            )
            key_id, key_source = uda.id, "user_defined_attribute"
        elif new_id == column_id:
            continue
        if history_capture is not None:
            history_capture.setdefault("hierarchy_level_keys", []).append({
                "id": str(level.id), "key_attribute_id": str(level.key_attribute_id),
                "key_attribute_source": level.key_attribute_source,
                "key_encoding": level.key_encoding,
                **({"day_calculation": previous_calculation} if previous_calculation else {}),
            })
        if level.key_attribute_source == "physical_column":
            rekeyed[(level.key_attribute_id, level.time_unit)] = (key_id, key_source)
        encoding_basis = (level.key_attribute_id, level.key_attribute_source, level.time_unit)
        level.key_attribute_id, level.key_attribute_source = key_id, key_source
        _clear_changed_key_encoding(level, encoding_basis)
        generated_key.update(_calendar_level_key(level))
        changed += 1
    if rekeyed:
        companion_ids = await _generated_calendar_dimension_ids(
            db, model_id=model_id, calendar_table_id=calendar_table_id, hierarchies=hierarchies,
        )
        for dimension in (
            await db.execute(
                select(Dimension).where(
                    Dimension.model_id == model_id,
                    Dimension.is_time_dim.is_(True),
                    Dimension.source_column_id.in_({old_id for old_id, _unit in rekeyed}),
                    Dimension.id.in_(companion_ids),
                )
            )
        ).scalars().all():
            target = rekeyed.get((dimension.source_column_id, dimension.time_grain))
            if target is None:
                continue
            if history_capture is not None:
                history_capture.setdefault("dimension_source_columns", []).append({
                    "id": str(dimension.id),
                    "source_column_id": str(dimension.source_column_id),
                    "user_defined_attribute_id": None,
                })
            key_id, key_source = target
            changed += await set_dimension_backing(
                db, dimension, source_column_id=key_id if key_source == "physical_column" else None,
                uda_id=key_id if key_source == "user_defined_attribute" else None,
            )
    # A generated hierarchy can declare either endpoint as its period date.
    # For a fact-side date, the physical level table identifies its calendar
    # occurrence. Authored period-column joins stay for the dependency guard.
    declared_date_by_hierarchy = {
        hierarchy.id: str(hierarchy.date_config.get("source_attribute_id"))
        for hierarchy in hierarchies
        if hierarchy.date_config.get("source_attribute_source", "physical_column") == "physical_column"
    }
    declared_dates = set(declared_date_by_hierarchy.values())
    association_date_by_hierarchy = dict(declared_date_by_hierarchy)
    for hierarchy in hierarchies:
        config = hierarchy.date_config
        if (
            config.get("source_attribute_source") != "user_defined_attribute"
            or not config.get("source_attribute_id")
            or not level_tables_by_hierarchy.get(hierarchy.id)
        ):
            continue
        source = await _resolve_sql_attribute(
            db, project_id=project_id, model_id=model_id, attribute_id=UUID(str(config["source_attribute_id"])),
            source="user_defined_attribute", require_dimension_table=False,
        )
        # The existing calendar generator associates a single-column date UDA
        # through that physical column. Keep its declared UDA date unchanged.
        if len(source.referenced_column_ids) == 1:
            association_date_by_hierarchy[hierarchy.id] = str(source.referenced_column_ids[0])
    fact_date_associations = {
        (date_id, table_id)
        for hierarchy_id, date_id in association_date_by_hierarchy.items()
        for table_id in level_tables_by_hierarchy.get(hierarchy_id, ())
    }
    date_replacement = replacements_for_role("date_column")
    if date_replacement:
        new_date_ids = {str(old_id): str(new_id) for old_id, new_id in date_replacement.items()}
        for hierarchy in hierarchies:
            config = hierarchy.date_config
            new_date_id = new_date_ids.get(str(config.get("source_attribute_id")))
            if (
                new_date_id is None
                or config.get("source_attribute_source", "physical_column") != "physical_column"
            ):
                continue
            hierarchy.date_config = {**config, "source_attribute_id": new_date_id}
            changed += 1
        for join in (
            await db.execute(
                select(Join).where(
                    Join.model_id == model_id,
                    Join.right_column_id.in_(tuple(date_replacement)),
                )
            )
        ).scalars().all():
            if (
                str(join.right_column_id) not in declared_dates
                and (str(join.left_column_id), join.right_table_id) not in fact_date_associations
            ):
                continue
            if history_capture is not None:
                history_capture.setdefault("join_right_columns", []).append({
                    "id": str(join.id), "right_column_id": str(join.right_column_id),
                })
            join.right_column_id = date_replacement[join.right_column_id]
            changed += 1
    for hierarchy in hierarchies:
        config = hierarchy.date_config
        if owned_keys[hierarchy.id] != config.get("generated_level_keys", []):
            hierarchy.date_config = {**config, "generated_level_keys": owned_keys[hierarchy.id]}
        if history_capture is not None and hierarchy.date_config != original_configs[hierarchy.id]:
            history_capture.setdefault("hierarchy_date_configs", []).append({
                "id": str(hierarchy.id), "date_config": original_configs[hierarchy.id],
            })
    if changed:
        await db.flush()
    return changed


async def _calendar_year_caption_column_name(
    db, *, model_id: UUID, calendar_table_id: UUID | None,
) -> str | None:
    """The physical name of a calendar's year caption column, or None.

    Bug-10629 (owner, 2026-10-02, "7.a"): never decided from a column's name.
    The registration's declared caption is authoritative for new associations.
    Older registrations can reuse a hierarchy's explicit display attribute or
    the generated calendar's declared ``year_label`` metadata. A bound calendar
    with no declared caption has none.
    """
    if calendar_table_id is None:
        return None
    calendar = await db.get(CalendarTable, calendar_table_id)
    if calendar is None:
        return None
    declared_caption = getattr(calendar, "year_caption_column", None)
    if declared_caption:
        return declared_caption
    marker = str(calendar_table_id)
    hierarchies = (
        await db.execute(
            select(HierarchyDefinition).where(HierarchyDefinition.model_id == model_id)
        )
    ).scalars().all()
    for hierarchy in hierarchies:
        config = hierarchy.date_config
        if not isinstance(config, dict) or config.get("calendar_table_id") != marker:
            continue
        caption_id = (
            await db.execute(
                select(HierarchyLevelAttribute.attribute_id)
                .join(HierarchyLevel, HierarchyLevel.id == HierarchyLevelAttribute.level_id)
                .where(
                    HierarchyLevel.hierarchy_id == hierarchy.id,
                    HierarchyLevel.time_unit == "year",
                    HierarchyLevelAttribute.role == "display",
                    HierarchyLevelAttribute.attribute_source == "physical_column",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if caption_id is not None:
            column = await db.get(ModelColumn, caption_id)
            if column is not None:
                return column.column_name
    if calendar.autocreated:
        return _GENERATED_YEAR_LABEL_COLUMN
    return None


def _owns_generated_key(owned_keys: dict, level) -> bool:
    """A level's current key is still the one generation recorded for it."""
    return owned_keys.get(str(level.id)) == _calendar_level_key(level)


async def _key_table_id(db, key_id, key_source: str) -> UUID | None:
    """The model table holding a key column or calculation."""
    if key_source == "physical_column":
        key = await db.get(ModelColumn, key_id)
        return key.model_table_id if key is not None else None
    key = await db.get(UserDefinedAttribute, key_id)
    return key.table_id if key is not None else None


async def _level_key_table_id(db, level) -> UUID | None:
    """The model table holding a level's key column or calculation."""
    return await _key_table_id(db, level.key_attribute_id, level.key_attribute_source)


def _dimension_key(dimension) -> tuple[UUID, str]:
    if dimension.source_column_id is not None:
        return dimension.source_column_id, "physical_column"
    return dimension.user_defined_attribute_id, "user_defined_attribute"


def _calendar_move_refusal(hierarchy_name: str, *, fact_side: list, weeks: list) -> str:
    def names(levels) -> str:
        return ", ".join(f"'{level.name}'" for level in levels)

    parts = [f"Calendar reconciliation cannot move hierarchy '{hierarchy_name}' to its calendar."]
    if fact_side:
        parts.append(
            f"These levels cannot be keyed on the calendar table: {names(fact_side)}. "
            "They would keep reading the fact table's date beneath calendar levels. "
            "Map a calendar column for each of these levels in Calendar tables, or "
            "remove them from the hierarchy, then retry."
        )
    if weeks:
        parts.append(
            f"A fiscal hierarchy has no week level, so these levels cannot stay in it: {names(weeks)}. "
            "The calendar's week column numbers ISO weeks, not fiscal weeks. Remove them from "
            "the hierarchy, or recreate the hierarchy on a calendar type with weeks, such as "
            "retail or ISO week, then retry."
        )
    return " ".join(parts)


async def reconcile_generated_calendar_captions(
    db,
    *,
    model_id: UUID,
    calendar_table_id: UUID,
    calendar_type: str,
    caption_column_name: str | None = None,
    history_capture: dict | None = None,
    companion_aliases: dict | None = None,
) -> int:
    """Reconcile generated fiscal/retail hierarchies with their calendar.

    Auto-generation is intentionally idempotent and therefore skips a hierarchy
    whose name already exists.  A calendar rebuild must still revisit the
    generated year dimension after the physical ``year_label`` column appears.
    This narrow pass follows the persisted ``date_config.calendar_table_id``
    marker and only changes server-generated time dimensions whose key column
    and caption column belong to the same generated calendar alias. Legacy
    expression-backed levels move to the same alias, including fiscal Day.
    """
    from src.api.dimensions import set_dimension_backing

    if calendar_type not in {"fiscal", "retail_445"}:
        return 0
    rows = (
        await db.execute(select(HierarchyDefinition).where(HierarchyDefinition.model_id == model_id))
    ).scalars().all()
    reconciled = 0
    calendar_marker = str(calendar_table_id)
    calendar = await db.get(CalendarTable, calendar_table_id)
    if calendar is None:
        return 0
    spine = (
        await db.execute(
            select(ModelTable).where(
                ModelTable.model_id == model_id,
                ModelTable.calendar_table_id == calendar_table_id,
                ModelTable.alias_of_table_id.is_(None),
                ModelTable.table_type == "calendar",
            ).order_by(ModelTable.id).limit(1)
        )
    ).scalar_one_or_none()
    if spine is None:
        return 0
    for hierarchy in rows:
        config = hierarchy.date_config
        if not isinstance(config, dict) or config.get("calendar_table_id") != calendar_marker:
            continue
        if hierarchy.calendar_type != calendar_type or hierarchy.type != "date_embedded":
            continue
        levels = (
            await db.execute(
                select(HierarchyLevel).where(HierarchyLevel.hierarchy_id == hierarchy.id)
            )
        ).scalars().all()
        # A modeller may remove the Year level; the remaining levels are
        # still reconciled, and only the Year caption step is skipped.
        year_level = next((level for level in levels if level.time_unit == "year"), None)
        if "generated_level_keys" not in config:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Calendar hierarchy '{hierarchy.name}' predates per-level generation "
                    "provenance. Its captions cannot be safely reconciled. Review its "
                    "authored levels and dependencies, then remove this hierarchy and "
                    "any retained calendar-association join for its source date. Recreate "
                    "it using Hierarchies > New > Date intelligence with the same "
                    "source date and calendar. Retry Generate afterwards."
                ),
            )
        # A calendar marker cannot establish ownership after a modeller
        # replaces a key: only a recorded generated key moves.
        owned_keys = {key["id"]: key for key in (config.get("generated_level_keys") or [])}
        year_owned = year_level is not None and _owns_generated_key(owned_keys, year_level)
        # Bug-10629: the generated year dimension is identified by the
        # attribute id it shares with the year level, captured BEFORE a legacy
        # level is re-keyed below; never by a generated name.
        original_year_key_id = year_level.key_attribute_id if year_level is not None else None
        key_column = await db.get(ModelColumn, year_level.key_attribute_id) if year_owned else None
        alias = None
        if year_owned and key_column is None and year_level.key_attribute_source == "user_defined_attribute":
            # Legacy fiscal hierarchies were expression-backed.  They are
            # server-generated (date_config marker + time hierarchy), so
            # upgrade their levels to the existing physical calendar alias
            # rather than leaving a caption pointer to a non-existent source.
            source_id = config.get("source_attribute_id")
            try:
                source_attribute_id = UUID(str(source_id))
            except (TypeError, ValueError):
                source_attribute_id = None
            source_kind = config.get("source_attribute_source")
            source_column = (
                await db.get(ModelColumn, source_attribute_id)
                if source_attribute_id is not None and source_kind in (None, "physical_column")
                else None
            )
            if source_column is None:
                if source_kind == "user_defined_attribute" or (
                    source_kind is None and source_attribute_id is not None
                    and await db.get(UserDefinedAttribute, source_attribute_id) is not None
                ):
                    raise HTTPException(status_code=409, detail=(
                        f"Calendar reconciliation cannot join hierarchy '{hierarchy.name}' "
                        "using its calculated date. Use a physical date column for the "
                        "calendar-table hierarchy, or keep the calculation in a separate hierarchy."
                    ))
                continue
            joined_key = await find_joined_calendar_columns(
                db, model_id, source_column.id,
                ModelTable.calendar_table_id == calendar_table_id,
                ModelTable.id != spine.id,
                ModelColumn.column_name == calendar.date_column,
            )
            alias, date_alias_column = joined_key or (None, None)

            if alias is not None and history_capture is not None:
                recorded_ids = {
                    str(item.get("id"))
                    for item in history_capture.setdefault("reused_model_tables", [])
                    if isinstance(item, dict) and item.get("id")
                }
                if str(alias.id) not in recorded_ids:
                    history_capture["reused_model_tables"].append({
                        "id": str(alias.id),
                        "calendar_table_id": str(alias.calendar_table_id)
                        if alias.calendar_table_id is not None else None,
                        "table_type": alias.table_type,
                    })
            if alias is not None:
                await _adopt_calendar_occurrence(
                    db, spine=spine, alias=alias, history_capture=history_capture,
                )
            else:
                recorded = (companion_aliases or {}).get(str(source_column.id))
                if recorded:
                    alias_name = recorded["alias"]
                    occupied = (await db.execute(select(ModelTable.id).where(
                        ModelTable.model_id == model_id, ModelTable.alias == alias_name,
                    ))).scalar_one_or_none()
                    if occupied is not None:
                        raise HTTPException(status_code=409, detail="A recorded calendar companion alias is now in use.")
                else:
                    alias_name = await _next_calendar_alias(
                        db, model_id, source_column.column_name, set()
                    )
                alias = ModelTable(
                    model_id=model_id,
                    source_id=spine.source_id,
                    table_type="dim_detail",
                    physical_name=spine.physical_name,
                    alias=alias_name,
                    display_name=f"{hierarchy.name} Calendar",
                    calendar_table_id=calendar_table_id,
                )
                db.add(alias)
                await db.flush()
                if history_capture is not None:
                    history_capture.setdefault("generated_model_table_ids", []).append(alias.id)
                spine_columns = (
                    await db.execute(
                        select(ModelColumn).where(ModelColumn.model_table_id == spine.id)
                    )
                ).scalars().all()
                for source in spine_columns:
                    db.add(_copy_calendar_column(source, alias.id))
                await db.flush()
                date_alias_column = next(
                    (item for item in (await db.execute(
                        select(ModelColumn).where(ModelColumn.model_table_id == alias.id)
                    )).scalars().all() if item.column_name == calendar.date_column),
                    None,
                )
                if date_alias_column is not None:
                    join = Join(
                        model_id=model_id,
                        left_table_id=source_column.model_table_id,
                        right_table_id=alias.id,
                        join_type=_CALENDAR_ALIAS_JOIN_TYPE,
                        cardinality=_CALENDAR_ALIAS_CARDINALITY,
                        left_column_id=source_column.id,
                        right_column_id=date_alias_column.id,
                    )
                    db.add(join)
                    await db.flush()
                    if history_capture is not None:
                        history_capture.setdefault("generated_join_ids", []).append(join.id)
            if history_capture is not None:
                history_capture.setdefault("companion_aliases", {})[str(source_column.id)] = {
                    "alias": alias.alias,
                }
        else:
            # An earlier reconciliation may have moved some generated levels
            # and left others on the fact date. The calendar alias a generated
            # key already uses (the Year's while the modeller has not replaced
            # it) is the one every remaining level must join.
            owned_levels = [item for item in levels if _owns_generated_key(owned_keys, item)]
            for level in [year_level] if year_owned else owned_levels:
                table_id = await _level_key_table_id(db, level)
                anchor = await load_scoped_record(db, ModelTable, table_id, model_id=model_id) if table_id is not None else None
                if (
                    anchor is not None
                    and anchor.calendar_table_id == calendar_table_id
                ):
                    alias = anchor
                    break
        if alias is not None:
            alias_columns = (
                await db.execute(
                    select(ModelColumn).where(ModelColumn.model_table_id == alias.id)
                )
            ).scalars().all()
            by_name = {item.column_name: item for item in alias_columns}
            component_columns = {
                "year": getattr(calendar, "year_column", None),
                "half": getattr(calendar, "half_column", None),
                "quarter": getattr(calendar, "quarter_column", None),
                "month": getattr(calendar, "month_column", None),
                "week": getattr(calendar, "week_column", None),
                "day": getattr(calendar, "day_column", None),
            }
            # Every level of a fiscal hierarchy moves to the calendar or none
            # does: a level left on the fact date would show members under
            # empty calendar parents for facts the calendar does not cover.
            # Ownership decides only whether a level may move; an authored
            # fiscal level that stays off the calendar is refused like a
            # generated one, also after an earlier partial move. A fiscal
            # hierarchy has no week level: the calendar's week column numbers
            # ISO weeks, wherever the key sits and whoever keyed it. A retail
            # hierarchy keeps a level authored beside its calendar levels (such
            # as a trading day) and refuses it only when levels would move.
            movable, fact_side, weeks, on_calendar, authored_retail = [], [], [], [], []
            for level in levels:
                generated = _owns_generated_key(owned_keys, level)
                if calendar_type == "fiscal" and level.time_unit == "week":
                    weeks.append(level)
                elif await _level_key_table_id(db, level) == alias.id:
                    on_calendar.append(level)
                elif generated and by_name.get(component_columns.get(level.time_unit)) is not None:
                    movable.append(level)
                elif not generated and calendar_type != "fiscal":
                    authored_retail.append(level)
                else:
                    fact_side.append(level)
            if ((fact_side or weeks) and (movable or on_calendar)) or (authored_retail and movable):
                raise HTTPException(status_code=409, detail=_calendar_move_refusal(
                    hierarchy.name, fact_side=[*fact_side, *authored_retail], weeks=weeks,
                ))
            # A level an earlier reconciliation moved keeps its previous key
            # in the calendar history, so a recorded companion dimension that
            # move left on that key follows the level below. Without that
            # proof a companion off the calendar may be the modeller's edit:
            # it is named rather than guessed.
            moved: dict[tuple[UUID, str, str], tuple[UUID, str]] = {}
            dimension_ids = config.get("generated_dimension_ids")
            moved_before = {
                str(level.id): level for level in on_calendar
                if _owns_generated_key(owned_keys, level)
            }
            if dimension_ids and moved_before:
                for metadata in (await db.execute(
                    select(CalendarHistoryProvenance.generated_metadata).where(
                        CalendarHistoryProvenance.model_id == model_id,
                        CalendarHistoryProvenance.calendar_id == calendar_table_id,
                    )
                )).scalars().all():
                    for record in (metadata or {}).get("hierarchy_level_keys") or []:
                        level = moved_before.get(str(record.get("id")))
                        try:
                            previous_id = UUID(str(record.get("key_attribute_id")))
                        except (TypeError, ValueError):
                            continue
                        if level is None or previous_id == level.key_attribute_id:
                            continue
                        moved.setdefault(
                            (previous_id, record.get("key_attribute_source"), level.time_unit),
                            (level.key_attribute_id, level.key_attribute_source),
                        )
                by_grain = {level.time_unit: level for level in moved_before.values()}
                left_behind = []
                for dimension in (await db.execute(select(Dimension).where(
                    Dimension.model_id == model_id,
                    Dimension.id.in_([UUID(value) for value in dimension_ids]),
                    Dimension.is_time_dim.is_(True),
                    Dimension.time_grain.in_(list(by_grain)),
                ).order_by(Dimension.name))).scalars().all():
                    level = by_grain[dimension.time_grain]
                    key = _dimension_key(dimension)
                    if key == (level.key_attribute_id, level.key_attribute_source) or (
                        *key, level.time_unit,
                    ) in moved:
                        continue
                    table_id = await _key_table_id(db, *key)
                    table = await load_scoped_record(db, ModelTable, table_id, model_id=model_id) if table_id is not None else None
                    if table is not None and table.calendar_table_id == calendar_table_id:
                        continue
                    left_behind.append(dimension)
                if left_behind:
                    raise HTTPException(status_code=409, detail=(
                        f"Calendar reconciliation cannot move hierarchy '{hierarchy.name}' to its "
                        "calendar. These time dimensions created with it still read the fact "
                        "table's date while their hierarchy levels read the calendar: "
                        + ", ".join(f"'{dimension.name}'" for dimension in left_behind)
                        + ". Key each of them on its level's calendar column in Dimensions, "
                        "or delete it, then retry."
                    ))
            for level in movable:
                level_id = str(level.id)
                component = level.time_unit
                physical = by_name.get(component_columns.get(component))
                key_id, key_source = physical.id, "physical_column"
                fiscal_day = calendar_type == "fiscal" and component == "day"
                if fiscal_day and is_date_anchor_type(await column_type(db, physical)):
                    day = await _create_fiscal_day_key(
                        db, model_id=model_id, column=physical, name=f"fiscal_day_{level.id.hex}",
                        history_capture=history_capture,
                    )
                    key_id, key_source = day.id, "user_defined_attribute"
                old_key_id = level.key_attribute_id
                encoding_basis = (old_key_id, level.key_attribute_source, level.time_unit)
                if history_capture is not None:
                    history_capture.setdefault("hierarchy_level_keys", []).append({
                        "id": str(level.id), "key_attribute_id": str(level.key_attribute_id),
                        "key_attribute_source": level.key_attribute_source,
                        "key_encoding": level.key_encoding,
                    })
                level.key_attribute_id, level.key_attribute_source = key_id, key_source
                _clear_changed_key_encoding(level, encoding_basis)
                owned_keys[level_id] = _calendar_level_key(level)
                moved[(old_key_id, encoding_basis[1], component)] = (key_id, key_source)
            # Each recorded companion dimension follows its level's key, by
            # time grain and previous key; an authored or since-edited
            # dimension no longer shares that key and stays as it is.
            if moved and dimension_ids:
                previous_ids = {old_id for old_id, _source, _unit in moved}
                for dimension in (await db.execute(select(Dimension).where(
                    Dimension.model_id == model_id,
                    Dimension.id.in_([UUID(value) for value in dimension_ids]),
                    Dimension.is_time_dim.is_(True),
                    or_(
                        Dimension.source_column_id.in_(previous_ids),
                        Dimension.user_defined_attribute_id.in_(previous_ids),
                    ),
                ))).scalars().all():
                    target = moved.get((*_dimension_key(dimension), dimension.time_grain))
                    if target is None:
                        continue
                    if history_capture is not None:
                        history_capture.setdefault("dimension_source_columns", []).append({
                            "id": str(dimension.id),
                            "source_column_id": str(dimension.source_column_id)
                            if dimension.source_column_id is not None else None,
                            "user_defined_attribute_id": str(dimension.user_defined_attribute_id)
                            if dimension.user_defined_attribute_id is not None else None,
                        })
                    key_id, key_source = target
                    await set_dimension_backing(
                        db, dimension, source_column_id=key_id if key_source == "physical_column" else None,
                        uda_id=key_id if key_source == "user_defined_attribute" else None,
                    )
            if list(owned_keys.values()) != config["generated_level_keys"]:
                if history_capture is not None:
                    originals = history_capture.setdefault("hierarchy_date_configs", [])
                    if not any(record["id"] == str(hierarchy.id) for record in originals):
                        originals.append({"id": str(hierarchy.id), "date_config": config})
                hierarchy.date_config = {**config, "generated_level_keys": list(owned_keys.values())}
            if not year_owned:
                continue
            key_column = by_name.get(component_columns.get("year")) if key_column is None else key_column
            if key_column is None:
                continue
        if key_column is None or year_level.key_attribute_source != "physical_column":
            continue
        if caption_column_name is None:
            caption_column_name = await _calendar_year_caption_column_name(
                db, model_id=model_id, calendar_table_id=calendar_table_id,
            )
        if not caption_column_name:
            continue
        label_result = await db.execute(
            select(ModelColumn).where(
                ModelColumn.model_table_id == key_column.model_table_id,
                ModelColumn.column_name == caption_column_name,
            ).limit(1)
        )
        label_column = label_result.scalar_one_or_none()
        if label_column is None:
            continue
        level_changed = await _declare_year_level_caption(
            db, level=year_level, label_column_id=label_column.id,
            history_capture=history_capture,
        )
        if level_changed:
            reconciled += 1
        if "generated_dimension_ids" in config:
            # Recorded companions moved with their levels above, and an empty
            # record means generation created none; any other dimension on
            # the old Year key is the modeller's.
            continue
        # Only a hierarchy generated before companion ids were recorded
        # reaches this point: its Year dimension shares the Year key and grain.
        dimension = (
            await db.execute(
                select(Dimension).where(
                    Dimension.model_id == model_id,
                    Dimension.is_time_dim.is_(True),
                    Dimension.time_grain == "year",
                    or_(
                        Dimension.source_column_id == original_year_key_id,
                        Dimension.user_defined_attribute_id == original_year_key_id,
                    ),
                ).order_by(Dimension.id).limit(1)
            )
        ).scalar_one_or_none()
        if dimension is None:
            continue
        if dimension.source_column_id != key_column.id:
            if history_capture is not None:
                history_capture.setdefault("dimension_source_columns", []).append({
                    "id": str(dimension.id),
                    "source_column_id": str(dimension.source_column_id)
                    if dimension.source_column_id is not None else None,
                    "user_defined_attribute_id": str(dimension.user_defined_attribute_id)
                    if dimension.user_defined_attribute_id is not None else None,
                })
            await set_dimension_backing(db, dimension, source_column_id=key_column.id, uda_id=None)
            if not level_changed:
                reconciled += 1
    await db.flush()
    return reconciled


# ---------------------------------------------------------------------------
# Batch date hierarchy endpoints
# ---------------------------------------------------------------------------

@router.get(
    "/columns/unassigned-dates",
    response_model=list[UnassignedDateColumn],
    dependencies=[require_role("modeler")],
)
async def list_unassigned_date_columns(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
) -> list[UnassignedDateColumn]:
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        rows = await _get_unassigned_date_cols(db, model_id)
        return [
            UnassignedDateColumn(
                column_id=r.id,
                column_name=r.column_name,
                display_name=r.display_name,
                data_type=r.data_type,
                table_id=r.table_id,
                table_alias=r.table_alias,
                is_uda=r.is_uda,
            )
            for r in rows
        ]


async def verify_fiscal_calendar_mappings(
    *, table_name: str, connection_type: str,
    date_column: str | None, mappings: dict[str, str | None], day_column_type: str | None,
    fiscal_start: int, bearer: str, model_id: UUID, source_id: UUID,
) -> None:
    """Check mapped keys against the calendar table builder in one source scan."""
    if not date_column:
        raise _validation_error(
            "Declare a date column before mapping levels of a generated fiscal hierarchy.",
            field="calendar_table_id", code="C1",
        )
    probe = {
        "table_name": table_name, "date_column": date_column, "mappings": mappings,
        "day_column_type": day_column_type, "fiscal_start": fiscal_start,
    }
    try:
        sql = build_fiscal_calendar_mapping_probe(connection_type=connection_type, **probe)
        if sql is None:
            return
        result = await _introspect_batch_via_router(
            str(model_id), [("fiscal_keys", sql)], bearer, source_id=str(source_id),
        )
        matches, columns, error = result["fiscal_keys"]
        if error is not None:
            raise ValueError(
                "Could not verify fiscal calendar keys. Check the source and the calendar's date and level mappings."
            )
        slot = matches[0][columns[0]] if matches else None
        if slot is not None and (
            not isinstance(slot, str) or (slot != "date_column" and not mappings.get(slot))
        ):
            raise ValueError("Could not verify fiscal calendar keys. The source probe returned an invalid result.")
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=503, detail="Could not verify fiscal calendar keys. Retry when the source is available.",
        ) from exc
    except ValueError as exc:
        raise _validation_error(str(exc), field="calendar_table_id", code="C1") from exc
    except (KeyError, IndexError, TypeError) as exc:
        raise _validation_error(
            "Could not verify fiscal calendar keys. Check the source and the calendar's date and level mappings.",
            field="calendar_table_id", code="C1",
        ) from exc

    if slot is None:
        return
    if slot == "date_column":
        message = f"The fiscal calendar date column '{date_column}' contains a missing date."
    else:
        message = (
            f"The mapped fiscal level column '{mappings[slot]}' ({slot}) does not match "
            f"the calendar dates for fiscal start month {fiscal_start}. "
            "Regenerate the calendar or map a column with the correct fiscal keys."
        )
    raise _validation_error(message, field="calendar_table_id", code="C1")


@router.post(
    "/hierarchies/batch-date",
    response_model=HierarchyBatchDateResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def batch_create_date_hierarchies(
    project_id: UUID,
    model_id: UUID,
    body: HierarchyBatchDateRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> HierarchyBatchDateResponse:
    async with (
        asynccontextmanager(get_tenant_db)(current_user.tenant_id) as db,
        _date_generation_name_conflicts(db),
    ):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock

        grain = (body.grain or "").strip().lower() or None
        if grain is not None and grain not in DATE_HIERARCHY_TEMPLATES:
            raise _validation_error(
                "Unsupported grain template. Expected: " + ", ".join(sorted(DATE_HIERARCHY_TEMPLATES)),
                field="grain",
                code="D2",
            )

        cal_mt = await load_scoped_record(db, ModelTable, body.calendar_table_id, model_id=model_id)
        if cal_mt is None:
            raise _not_found("Calendar model table not found")

        # A selected occurrence can supply the preferred join, but must
        # never become the parent of a second generation of column copies.
        try:
            if cal_mt.alias_of_table_id is not None:
                parent = await db.get(ModelTable, cal_mt.alias_of_table_id)
                validate_alias_identity(cal_mt, parent)
                cal_mt = parent
            elif cal_mt.table_type == "dim_detail":
                cal_mt = await calendar_companion_spine(db, cal_mt) or cal_mt
        except ModelTableAliasError as exc:
            raise _validation_error(str(exc), field="calendar_table_id", code="D2") from exc

        # Bug-6722: determine expression-capable vs table-bound.
        batch_expr_capable = False
        batch_cal_type = "standard"
        cal_info_batch: CalendarTable | None = None
        if cal_mt.calendar_table_id is not None:
            cal_info_batch = await db.scalar(
                scoped_select(CalendarTable, model_id=model_id, project_id=project_id)
                .where(
                    CalendarTable.id == cal_mt.calendar_table_id,
                    CalendarTable.data_source_id == cal_mt.source_id,
                )
            )
            if cal_info_batch is not None:
                batch_cal_type = normalize_calendar_type(
                    getattr(cal_info_batch, "calendar_type", None)
                ) or "standard"
                batch_expr_capable = (
                    batch_cal_type in EXPRESSION_CAPABLE_CALENDAR_TYPES
                    and batch_cal_type != "fiscal"
                )
        registration_id = cal_info_batch.id if cal_info_batch is not None else None
        # A registered calendar generates its own levels, narrowed to the
        # grain when one is requested; an unregistered spine needs a grain.
        if cal_info_batch is not None and batch_cal_type in CALENDAR_HIERARCHY_TEMPLATES:
            _calendar_levels(batch_cal_type, grain, field="grain")
        elif grain is None:
            raise _validation_error(
                "Choose a grain: this calendar table has no registered calendar to take the levels from.",
                field="grain", code="D2",
            )
        else:
            _date_hierarchy_components(grain, batch_cal_type if cal_info_batch else None, field="grain")

        cal_date_key_col: ModelColumn | None = None

        # Table-bound types still need the calendar date-key column for the
        # alias join.
        if not batch_expr_capable:
            if cal_mt.table_type != "calendar":
                raise _validation_error(
                    "Choose the original calendar table for Date intelligence.",
                    field="calendar_table_id", code="D2",
                )
            connector = await table_connector(db, cal_mt.id)
            if cal_info_batch is not None and cal_info_batch.date_column:
                date_key_result = await db.execute(
                    select(ModelColumn)
                    .where(
                        ModelColumn.model_table_id == cal_mt.id,
                        ModelColumn.column_name == cal_info_batch.date_column,
                    )
                    .limit(1)
                )
                cal_date_key_col = date_key_result.scalar_one_or_none()

            # Bug-10644: never pick the date key by its column name. Without a
            # declared calendar date column, the only safe inference is a
            # calendar table with exactly one date/timestamp-typed column.
            if cal_date_key_col is None:
                cal_cols = (await db.execute(
                    select(ModelColumn).where(ModelColumn.model_table_id == cal_mt.id)
                )).scalars().all()
                date_typed = [
                    c for c in cal_cols
                    if is_date_anchor_type(resolve_source_scalar_type(c.data_type, connector))
                ]
                if len(date_typed) == 1:
                    cal_date_key_col = date_typed[0]

            if (
                cal_date_key_col is None or cal_date_key_col.drift_removed
                or not is_date_anchor_type(resolve_source_scalar_type(cal_date_key_col.data_type, connector))
            ):
                raise _validation_error(
                    "Could not determine the calendar's date column. "
                    "Declare it with Calendar tables > Bind existing (choose the "
                    "date column and the period columns); it is only inferred when "
                    "the calendar table has exactly one date-typed column.",
                    field="calendar_table_id",
                    code="D3",
                )

        # When the caller specifies column_ids, process only those columns.
        col_id_filter = set(body.column_ids) if body.column_ids else None
        unassigned = await _get_unassigned_date_cols(
            db, model_id, selected_ids=col_id_filter,
            calendar_registration_id=registration_id,
        )
        if not batch_expr_capable and col_id_filter:
            calculated = [
                attr.column_name for attr in unassigned
                if attr.is_uda and attr.id in col_id_filter
            ]
            if calculated:
                raise _validation_error(
                    "Joining to this calendar requires a physical date column. "
                    f"Remove the calculated dates from the selection: {', '.join(calculated)}.",
                    field="column_ids", code="D1",
                )

        created_hierarchies = 0
        created_aliases = 0
        skipped: list[HierarchyBatchDateSkipped] = []
        used_aliases: set[str] = set()
        verified_join_types: set[tuple[str, str]] = set()
        verified_fiscal_mappings: set[tuple[tuple[tuple[str, str], ...], str | None]] = set()
        spine_columns: dict[str, ModelColumn] | None = None

        for attr in unassigned:
            if col_id_filter is not None and attr.id not in col_id_filter:
                continue
            if attr.table_id == cal_mt.id:
                skipped.append(HierarchyBatchDateSkipped(
                    column_name=attr.column_name,
                    reason="column belongs to calendar table",
                ))
                continue

            if attr.is_uda and not batch_expr_capable:
                skipped.append(HierarchyBatchDateSkipped(
                    column_name=attr.column_name,
                    reason="joining to this calendar requires a physical date column",
                ))
                continue

            # An unassigned date has no hierarchy yet, so a hierarchy that
            # already holds its name belongs to another date: a clash (H1).
            hier_name = _calendar_hier_label(attr.display_name, attr.column_name)
            existing = await db.execute(
                select(HierarchyDefinition.id)
                .where(
                    HierarchyDefinition.model_id == model_id,
                    HierarchyDefinition.name == hier_name,
                )
                .limit(1)
            )
            if existing.scalar_one_or_none() is not None:
                raise _validation_error(
                    f"A hierarchy named '{hier_name}' already exists for another date. Rename that "
                    f"hierarchy, or give the date '{attr.column_name}' of table '{attr.table_alias}' "
                    "a different display name.",
                    field="column_ids", code="H1", status_code=status.HTTP_409_CONFLICT,
                )

            if batch_expr_capable:
                date_source = None
                if attr.is_uda:
                    date_source = await _resolve_sql_attribute(
                        db, project_id=project_id, model_id=model_id, attribute_id=attr.id,
                        source="user_defined_attribute",
                    )
                await _create_date_hierarchy_for_alias(
                    db,
                    model_id=model_id,
                    table_id=attr.table_id,
                    date_key_col_id=attr.id,
                    date_key_col_name=attr.column_name,
                    date_source=date_source,
                    grain=grain,
                    name=hier_name,
                    calendar_type=batch_cal_type,
                    calendar_table_id=registration_id,
                    fiscal_year_start_month=(
                        cal_info_batch.fiscal_year_start_month
                        if cal_info_batch else None
                    ),
                )
                created_hierarchies += 1
            else:
                from src.api.calendar import _load_source_with_connection, verify_calendar_join_key

                joined_key = await find_joined_calendar_columns(
                    db, model_id, attr.id,
                    ModelTable.source_id == cal_mt.source_id,
                    ModelTable.physical_name == cal_mt.physical_name,
                    ModelTable.calendar_table_id == cal_mt.calendar_table_id,
                    or_(
                        ModelTable.id == cal_mt.id,
                        ModelTable.alias_of_table_id == cal_mt.id,
                        ModelTable.table_type == "dim_detail",
                    ),
                    ModelColumn.column_name == cal_date_key_col.column_name,
                    preferred_table_id=body.calendar_table_id,
                )
                join_table, join_key = joined_key or (cal_mt, cal_date_key_col)
                left_type = attr.data_type
                join_types = left_type, join_key.data_type
                if join_types not in verified_join_types:
                    source, connection = await _load_source_with_connection(
                        db, cal_mt.source_id, model_id, project_id=project_id,
                    )
                    await verify_calendar_join_key(
                        model_id=model_id, source=source, connection=connection, table=join_table,
                        key=join_key, left_type=left_type,
                        bearer=forward_user_token(current_user),
                    )
                    verified_join_types.add(join_types)

                if joined_key is None:
                    alias_alias = await _next_calendar_alias(db, model_id, attr.column_name, used_aliases)
                    used_aliases.add(alias_alias)
                    alias = ModelTable(
                        model_id=model_id,
                        source_id=cal_mt.source_id,
                        table_type="dim_detail",
                        physical_name=cal_mt.physical_name,
                        alias=alias_alias,
                        display_name=hier_name,
                        calendar_table_id=cal_mt.calendar_table_id,
                    )
                    db.add(alias)
                    await db.flush()
                    alias_date_key = _copy_calendar_column(cal_date_key_col, alias.id)
                    db.add(alias_date_key)
                    await db.flush()
                    db.add(Join(
                        model_id=model_id,
                        left_table_id=attr.table_id,
                        right_table_id=alias.id,
                        join_type=_CALENDAR_ALIAS_JOIN_TYPE,
                        cardinality=_CALENDAR_ALIAS_CARDINALITY,
                        left_column_id=attr.id,
                        right_column_id=alias_date_key.id,
                    ))
                    created_aliases += 1
                else:
                    alias, alias_date_key = joined_key
                    await _adopt_calendar_occurrence(db, spine=cal_mt, alias=alias)

                # A new or reused occurrence exposes only the registered roles.
                # Keep column identity when multiple roles share one source column.
                copied_columns = {alias_date_key.column_name: alias_date_key}
                if joined_key is not None:
                    copied_columns.update({
                        col.column_name: col for col in (await db.scalars(
                            select(ModelColumn).where(ModelColumn.model_table_id == alias.id),
                        )).all()
                    })
                if alias.id != cal_mt.id and spine_columns is None:
                    spine_columns = {col.column_name: col for col in (await db.scalars(
                        select(ModelColumn).where(
                            ModelColumn.model_table_id == cal_mt.id,
                            ModelColumn.drift_removed.is_(False),
                        ),
                    )).all()}
                if alias.id != cal_mt.id and joined_key is not None:
                    # Reuse existing ids, including columns from an older
                    # companion created before column links were recorded.
                    for column in copied_columns.values():
                        original = spine_columns.get(column.column_name)
                        if original is None or column.alias_of_column_id not in (None, original.id):
                            raise HTTPException(status_code=409, detail="Calendar column lineage has changed.")
                        column.alias_of_column_id = original.id
                        if original.is_hidden and not column.is_hidden:
                            column.is_hidden = True
                            column.hidden_reason = original.hidden_reason
                batch_column_id_map: dict[str, UUID] = {}
                batch_cal_columns = CALENDAR_COLUMN_SETS.get(batch_cal_type, {})
                for slot, component_key in batch_cal_columns.items():
                    if slot == "date_column" or (batch_cal_type == "fiscal" and slot == "week_column"):
                        continue
                    phys_col_name = getattr(cal_info_batch, slot, None)
                    if not phys_col_name:
                        continue
                    column = copied_columns.get(phys_col_name)
                    if column is None and alias.id != cal_mt.id:
                        source_column = spine_columns.get(phys_col_name)
                        if source_column is not None:
                            column = _copy_calendar_column(source_column, alias.id)
                            db.add(column)
                            await db.flush()
                            copied_columns[phys_col_name] = column
                    if column is not None and not column.drift_removed:
                        batch_column_id_map[component_key] = column.id

                if batch_cal_type == "fiscal":
                    from src.api._table_qualify import qualify_physical_name

                    mappings = {
                        slot: getattr(cal_info_batch, slot)
                        for slot, component in batch_cal_columns.items()
                        if component in batch_column_id_map
                    }
                    day_column = copied_columns.get(mappings.get("day_column"))
                    day_column_type = day_column.data_type if day_column is not None else None
                    mapping_key = (tuple(mappings.items()), day_column_type)
                    if mapping_key not in verified_fiscal_mappings:
                        source, connection = await _load_source_with_connection(
                            db, cal_mt.source_id, model_id, project_id=project_id,
                        )
                        await verify_fiscal_calendar_mappings(
                            model_id=model_id, source_id=source.id,
                            table_name=qualify_physical_name(cal_mt.physical_name, connection, source),
                            connection_type=connection.connection_type,
                            date_column=cal_date_key_col.column_name,
                            mappings=mappings,
                            day_column_type=day_column_type,
                            fiscal_start=cal_info_batch.fiscal_year_start_month,
                            bearer=forward_user_token(current_user),
                        )
                        verified_fiscal_mappings.add(mapping_key)

                # Bug-7203/7204: pass calendar metadata and column map
                await _create_date_hierarchy_for_alias(
                    db,
                    model_id=model_id,
                    table_id=alias.id,
                    date_key_col_id=alias_date_key.id,
                    date_key_col_name=alias_date_key.column_name,
                    grain=grain,
                    name=hier_name,
                    calendar_type=batch_cal_type if cal_info_batch else None,
                    fiscal_year_start_month=(
                        cal_info_batch.fiscal_year_start_month
                        if cal_info_batch else None
                    ),
                    column_id_map=batch_column_id_map if cal_info_batch else None,
                    caption_source_table_id=cal_mt.id,
                    calendar_table_id=registration_id,
                )
                created_hierarchies += 1

        await db.commit()

        return HierarchyBatchDateResponse(
            created_hierarchies=created_hierarchies,
            created_aliases=created_aliases,
            skipped=skipped,
        )
