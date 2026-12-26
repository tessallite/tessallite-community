"""
Measure CRUD routes.

Role requirements:
  GET (list / get) → viewer+
  POST / PATCH     → modeler+
  DELETE           → modeler+
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.routing import APIRoute
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from shared.auth.project_access import load_scoped_record
from shared.config.resolver import get_setting
from shared.db.models import (
    Dimension,
    DrillThroughSet,
    HierarchyDefinition,
    HierarchyLevel,
    Join,
    Measure,
    Model,
    ModelColumn,
    ModelTable,
    ProjectCrossModelRecipe,
    UserDefinedAttribute,
)
from shared.db.session import get_tenant_db
from shared.deploy_resolver_core import index_snapshot_rows
from shared.recipes.schema import program_operand_model_ids
from shared.schemas.measure_formats import (
    CANONICAL_TIME_VARIANT_ORDER,
    MEASURE_FORMAT_ERROR,
    TIME_VARIANTS_ACCEPTING_N,
    TIME_VARIANTS_REQUIRING_N,
    admissible_variant_kinds,
    is_valid_format,
    variant_display_label,
)
from shared.schemas.domains.dimensions_measures import (
    calc_agg_mode_error,
    derive_is_additive,
    derived_semi_additive_error,
    measure_backing_required_error,
    measure_source_conflict,
    normalize_measure_name,
)
from shared.schemas.measure_kinds import (
    declares_non_additive,
    is_calculated,
    is_composite,
    is_derived,
    is_time_variant,
)
from shared.schemas.pydantic_models import (
    CalculatedExpressionValidateRequest,
    CalculatedExpressionValidateResponse,
    CompositeMeasureValidateRequest,
    CompositeMeasureValidateResponse,
    DrillJoinPath,
    DrillJoinPathHop,
    DrillJoinPathsResponse,
    DrillThroughSetColumnInfo,
    DrillThroughSetEnrichedResponse,
    DrillThroughSetResponse,
    DrillThroughSetUpdate,
    MeasureCreate,
    MeasureRenameImpactItem,
    MeasureRenameImpactResponse,
    MeasureResponse,
    MeasureUpdate,
    RedundantPartnerInfo,
)
from shared.semantic.calculated_expression import (
    ExpressionValidationError,
    ParsedExpression,
    parse_expression,
)
from shared.semantic.drill_curation import (
    drill_dimension_keeps_rows,
    drill_dimensions_by_column,
    drill_override_cardinality,
)
from shared.semantic.model_validator import (
    _load_model_structure,
    attribute_validation_reason,
    calculated_measure_operand_error,
    calculated_measure_table_error,
    calculated_variant_error,
    calculated_variant_statistics,
    calculated_statistic_error,
    snapshot_measure_structure,
    calculated_measure_reference_error,
    composite_measure_reason,
    cross_model_source_reason,
    measure_attribute_type_error,
    measure_source_table_error,
    revalidate_model,
    validate_measure,
)
from src.api._attribute_names import assert_attribute_names_available
from src.api._model_lock import acquire_model_definition_lock
from src.auth.middleware import CurrentUser, enforce_model_scope, get_current_user
from src.auth.rbac import require_role, role_can_author
from src.api._column_helpers import resolve_registered_column
from shared.semantic.variant_date import (
    VARIANT_INHERITED_VALUES,
    default_date_reference,
    variant_base_error,
)
from shared.semantic.variant_eligibility import (
    period_units_on_date,
    variant_date_reason,
    variant_eligibility_reason,
    variant_kind_reason,
)
from src.api._default_date_dimension import (
    SETTING_LABEL as DEFAULT_DATE_LABEL,
    date_change_warning,
    classify_candidates,
    measure_table_id as default_date_measure_table_id,
    validate_default_date,
)
from src.api._field_surface import catalogue_snapshot, catalogue_surface, requested_query_scope
from src.api._scope import (
    scoped_select,
    ensure_model_in_project,
    ensure_ref_in_model,
    glossary_text_for_target as _glossary_text_for_target,
    glossary_texts_for_targets as _glossary_texts_for_targets,
    purge_entity_soft_references,
)
from src.deployed_metadata import DeployedFamily, snapshot_orm_rows
from src.dependencies.guard import typed_program_uses
from src.dependencies.loader import ModelDependencyLoader
from src.measure_rename import (
    UnsafeMeasureRename,
    plan_measure_renames,
    propagate_measure_renames,
    saved_query_visibility_candidates,
)
from src.api.saved_queries import visible_saved_query_ids
from src.redundant_partners import load_redundant_partners as _load_redundant_partners


class _JsonFraction(str):
    """A JSON number token containing a decimal point or exponent."""


def _decode_json_fractions(value: Any, *, exact_constants: bool = False) -> Any:
    if isinstance(value, _JsonFraction):
        return float(value)
    if isinstance(value, dict):
        for key, item in value.items():
            if exact_constants and key == "const" and isinstance(item, _JsonFraction):
                value[key] = str(item)
            else:
                value[key] = _decode_json_fractions(item, exact_constants=exact_constants)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            value[index] = _decode_json_fractions(item, exact_constants=exact_constants)
    return value


class _MeasureWriteRequest(Request):
    async def json(self) -> Any:
        if not hasattr(self, "_json"):
            body = json.loads(await self.body(), parse_float=_JsonFraction)
            if isinstance(body, dict):
                program = body.get("composite_program")
                if isinstance(program, dict) and "combine" in program:
                    # Use the same exact decimal representation as the editor and JSONB.
                    program["combine"] = _decode_json_fractions(program["combine"], exact_constants=True)
            self._json = _decode_json_fractions(body)
        return self._json


class _MeasureRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        if self.body_field is None or self.body_field.field_info.annotation not in (MeasureCreate, MeasureUpdate):
            return handler

        async def handle(request: Request):
            return await handler(_MeasureWriteRequest(request.scope, request.receive))

        return handle


if TYPE_CHECKING:
    from src.dependencies.guard import DeleteImpactApproval

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/measures", tags=["measures"],
    route_class=_MeasureRoute,
)

_SOURCE_FIELDS = {"source_table_id", "source_column_name", "user_defined_attribute_id"}
_DEFAULT_DATE_FIELDS = {"date_dimension_column_id", "date_dimension_uda_id"}
_VARIANT_SNAPSHOT_FIELDS = {*VARIANT_INHERITED_VALUES, "is_additive"}
_VARIANT_CASCADE_FIELDS = _SOURCE_FIELDS | _DEFAULT_DATE_FIELDS | _VARIANT_SNAPSHOT_FIELDS
_CALENDAR_FIELDS = {"hierarchy_id", "calendar_model_table_id"}
_REVALIDATION_FIELDS = _VARIANT_CASCADE_FIELDS | _CALENDAR_FIELDS | {
    "name", "expression", "calc_agg_mode", "composite_program", "variant_n",
    "cross_model_source_model_id", "cross_model_source_measure_id",
}


async def _dependent_measure_models(
    db, project_id: UUID, model_id: UUID, measure_id: UUID | None = None,
    *, proposed_name: str | None = None,
) -> set[UUID]:
    """Other models whose measures use this measure, or any measure of the model."""
    roots = scoped_select(Measure, model_id=model_id, project_id=project_id).with_only_columns(Measure.id)
    if measure_id is not None:
        roots = roots.where(Measure.id == measure_id)
    seen: set[UUID] = set((await db.execute(roots)).scalars().all())
    if not seen:
        return set()
    homes: set[UUID] = set()
    loader = ModelDependencyLoader(db)
    pending = [(model_id, root) for root in seen]
    indexes: dict[UUID, dict[UUID, list[tuple[UUID, UUID]]]] = {}

    def add_dependent(home: UUID, dependent: UUID) -> None:
        if dependent not in seen:
            homes.add(home)
            seen.add(dependent)
            pending.append((home, dependent))

    while pending:
        operands: set[UUID] = set()
        while pending:
            source_model_id, source_measure_id = pending.pop()
            operands.add(source_measure_id)
            if source_model_id not in indexes:
                local = await loader.load_local_measure_dependents(
                    project_id, source_model_id,
                    proposed_name=(measure_id, proposed_name)
                    if proposed_name and source_model_id == model_id else None,
                )
                index = {
                    source: [(source_model_id, dependent) for dependent in children]
                    for source, children in local.items()
                }
                for home, reference, _, source in await loader.load_cross_model_index(
                    project_id, source_model_id, include_local=True,
                ):
                    index.setdefault(UUID(source), []).append((UUID(home), UUID(reference)))
                indexes[source_model_id] = index
            for home_id, dependent_id in indexes[source_model_id].get(source_measure_id, ()):
                add_dependent(home_id, dependent_id)

        composites, calculations = await typed_program_uses(
            db, project_id=project_id, measure_ids=operands,
        )
        for use in composites:
            add_dependent(use.model_id, use.measure_id)
        calculation_homes = {home for use in calculations for home in use.model_ids} - homes - {model_id}
        if calculation_homes:
            homes.update((await db.execute(
                select(Model.id).where(
                    Model.project_id == project_id, Model.id.in_(calculation_homes),
                )
            )).scalars().all())
    return homes - {model_id}


async def _composite_operand_lock_ids(db, project_id: UUID, program: dict | None) -> set[UUID]:
    if program is None or not isinstance(program.get("operands"), list):
        return set()
    try:
        model_ids = {UUID(value) for value in program_operand_model_ids(program)}
    except ValueError:
        return set()  # Program validation will refuse the malformed ID.
    if not model_ids:
        return set()
    return set((await db.execute(
        select(Model.id).where(Model.project_id == project_id, Model.id.in_(model_ids))
    )).scalars().all())


async def _cross_model_source_lock_ids(
    db, project_id: UUID, source_model_id: UUID | None,
) -> set[UUID]:
    if source_model_id is None:
        return set()
    try:
        await ensure_model_in_project(db, project_id=project_id, model_id=source_model_id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        raise HTTPException(
            status_code=400,
            detail=(
                "cross_model_source_model_id must reference a model in the same project. "
                "Cross-project references are not supported."
            ),
        ) from exc
    return {source_model_id}


async def _measure_catalogue(
    db, current_user: CurrentUser, project_id: UUID, model_id: UUID, measure_id: UUID,
    *, persona_id: UUID | None, query_scope: dict | None, deployed_only: bool = False,
) -> tuple[DeployedFamily, dict] | None:
    surface = await catalogue_surface(
        db, current_user, project_id, model_id, persona_id=persona_id, query_scope=query_scope,
        deployed_only=deployed_only,
    )
    if surface is None:
        return None
    catalogue = await catalogue_snapshot(db, model_id, "measures", surface)
    key = str(measure_id)
    if key not in surface["measures"] or key not in catalogue.rows:
        raise HTTPException(status_code=404, detail="Measure not found")
    return catalogue, surface


async def _composite_view(
    db, measure: Measure, project_id: UUID | None, programs_by_id: dict | None = None,
) -> dict | None:
    """Lane 4: the short form of a composite measure's program."""
    program_id = getattr(measure, "semantic_program_id", None)
    if program_id is None:
        return None
    from src.api._composite_measures import composite_program_view

    row = (
        programs_by_id.get(program_id) if programs_by_id is not None
        else await load_scoped_record(db, ProjectCrossModelRecipe, program_id, project_id=project_id)
    )
    return composite_program_view(getattr(row, "semantic_program", None))


async def _build_response(
    db,
    measure: Measure,
    redundant_partners: dict | None = None,
    *,
    project_id: UUID | None = None,
    include_eligible: bool = False,
    glossary_texts: dict[UUID, str] | None = None,
    restricted_cols: set[UUID] | None = None,
    columns_by_id: dict[UUID, ModelColumn] | None = None,
    attributes_by_id: dict[UUID, UserDefinedAttribute] | None = None,
    programs_by_id: dict[UUID, ProjectCrossModelRecipe] | None = None,
) -> MeasureResponse:
    """Build a MeasureResponse enriched with column name and table id.

    Cascades the source column's `is_hidden` flag onto the measure itself
    so the gateway can filter the catalog without a second round trip
    (Phase 1 of the semantic-layer plan).

    Resolves `effective_description` from the glossary precedence chain
    `approved glossary entry > measure.description > none` so the gateway
    can surface curated glossary text in Excel tooltips automatically
    (Phase 4 of the semantic-layer plan).
    """
    col_name = None
    col_data_type = None
    table_id = None
    uda_name = None
    declared_hidden = bool(getattr(measure, "is_hidden", False))
    source_hidden = False
    if measure.source_column_id:
        col = (
            columns_by_id.get(measure.source_column_id) if columns_by_id is not None
            else await db.scalar(
                scoped_select(ModelColumn, model_id=measure.model_id, project_id=project_id)
                .where(ModelColumn.id == measure.source_column_id)
            )
        )
        if col:
            col_name = col.column_name
            col_data_type = getattr(col, "data_type", None)
            table_id = col.model_table_id
            source_hidden = bool(col.is_hidden)
    if measure.user_defined_attribute_id:
        uda = (
            attributes_by_id.get(measure.user_defined_attribute_id) if attributes_by_id is not None
            else await load_scoped_record(db, UserDefinedAttribute, measure.user_defined_attribute_id, model_id=measure.model_id)
        )
        if uda:
            uda_name = uda.name
            table_id = uda.table_id

    if glossary_texts is not None:
        glossary_text = glossary_texts.get(measure.id)
    else:
        # Bug-9392: no direct attachment falls back to the physical column's
        # term, matching the deployed snapshot (serialiser) exactly.
        glossary_text = await _glossary_text_for_target(
            db, measure.model_id, "measure", measure.id,
            fallback_column_id=measure.source_column_id,
        )
    effective_description = glossary_text or measure.description

    # F-015-12: eligibility is an N+1 cost (2 extra queries per measure) and
    # is consumed by nothing on the list path. Compute it only when explicitly
    # requested (single-measure GET); the catalog list path skips it entirely.
    # The canonical eligibility source for pickers is /available-variants.
    eligible_kinds = await _eligible_variant_kinds(db, measure) if include_eligible else None

    resp_hierarchy_id = getattr(measure, "hierarchy_id", None)
    resp_date_dim_col_id = getattr(measure, "date_dimension_column_id", None)

    partner_info = None
    if (
        redundant_partners is not None
        and measure.source_column_id is not None
        and measure.source_column_id in redundant_partners
    ):
        hint = redundant_partners[measure.source_column_id]
        # Bug-6141 (fail-closed): the redundant-partner hint echoes the partner
        # column's NAME (and a reason string built from it). If that partner
        # column is CLS-restricted for the effective persona, suppress the hint
        # entirely so a restricted column name does not leak on an otherwise
        # visible measure (mirrors the dimensions surface).
        partner_restricted = (
            restricted_cols is not None
            and getattr(hint, "partner_column_id", None) in restricted_cols
        )
        if not partner_restricted:
            partner_info = RedundantPartnerInfo(
                partner_column_name=hint.partner_column_name,
                partner_table_name=hint.partner_table_name,
                partner_physical_table=hint.partner_physical_table,
                join_type=hint.join_type,
                reason=hint.reason,
            )

    return MeasureResponse(
        id=measure.id,
        model_id=measure.model_id,
        name=measure.name,
        display_name=measure.display_name,
        description=measure.description,
        effective_description=effective_description,
        display_folder=measure.display_folder,
        is_hidden=declared_hidden or source_hidden,
        declared_is_hidden=declared_hidden,
        source_is_hidden=source_hidden,
        source_column_id=measure.source_column_id,
        source_column_name=col_name,
        source_column_data_type=col_data_type,
        source_table_id=table_id,
        user_defined_attribute_id=measure.user_defined_attribute_id,
        user_defined_attribute_name=uda_name,
        measure_type=measure.measure_type,
        expression=measure.expression,
        referenced_measure_names=_drill_references(measure.measure_type, measure.expression),
        calc_agg_mode=getattr(measure, "calc_agg_mode", None),
        data_type=measure.data_type,
        default_agg=measure.default_agg,
        format=measure.format,
        variant_kind=measure.variant_kind,
        variant_of_measure_id=measure.variant_of_measure_id,
        variant_n=measure.variant_n,
        eligible_variant_kinds=eligible_kinds,
        is_additive=measure.is_additive,
        non_additive_declared=declares_non_additive(measure),
        semi_additive_behavior=getattr(measure, "semi_additive_behavior", None),
        semi_additive_account_column_id=getattr(measure, "semi_additive_account_column_id", None),
        calendar_model_table_id=getattr(measure, "calendar_model_table_id", None),
        hierarchy_id=resp_hierarchy_id,
        date_dimension_column_id=resp_date_dim_col_id,
        date_dimension_uda_id=getattr(measure, "date_dimension_uda_id", None),
        resolved_calendar_id=getattr(measure, "resolved_calendar_id", None),
        resolved_date_col_id=getattr(measure, "resolved_date_col_id", None),
        is_invalid=bool(getattr(measure, "is_invalid", False)),
        invalid_reason=getattr(measure, "invalid_reason", None),
        cross_model_source_model_id=getattr(measure, "cross_model_source_model_id", None),
        cross_model_source_measure_id=getattr(measure, "cross_model_source_measure_id", None),
        composite_program=await _composite_view(db, measure, project_id, programs_by_id),
        redundant_partner=partner_info,
        created_at=measure.created_at,
        updated_at=measure.updated_at,
    )


async def _resolve_variant_calendar_snapshot(
    db, model_id: UUID, hierarchy_id: UUID | None,
    *, project_id: UUID,
) -> tuple[UUID | None, UUID | None]:
    """Resolve the denormalised calendar snapshot for a period-aware variant.

    The multi-calendar design (architecture_multi-calendar.md) stores the
    resolved CalendarTable and date column directly on the variant measure so
    query-time resolution is a single FK hop. This is the producer step that
    was never built (F-016-02): walk the variant's ``hierarchy_id`` to the
    calendar alias ModelTable and read its ``calendar_table_id``.

    Chain: HierarchyDefinition → HierarchyLevel.key_attribute_id → owning
    ModelTable (via ModelColumn for physical levels, via
    UserDefinedAttribute.table_id for UDA-keyed generated hierarchies) →
    ModelTable.calendar_table_id → CalendarTable.

    Returns ``(resolved_calendar_id, resolved_date_col_id)``. Either may be
    None: an expression-only calendar (standard / fiscal / iso_week /
    thai_buddhist hierarchy built directly on a fact column, with no calendar
    alias) has no calendar table — the snapshot stays NULL and the query path
    computes period boundaries by expression.
    """
    from shared.db.models import CalendarTable

    if hierarchy_id is None:
        return (None, None)

    level_rows = await db.execute(
        scoped_select(HierarchyLevel, model_id=model_id, project_id=project_id)
        .with_only_columns(HierarchyLevel.key_attribute_id, HierarchyLevel.key_attribute_source)
        .where(HierarchyLevel.hierarchy_id == hierarchy_id)
    )
    # Collect the distinct owning ModelTable for every level key.
    table_ids: list[UUID] = []
    for attr_id, source in level_rows.all():
        owning_table_id: UUID | None = None
        if source == "physical_column":
            col = await db.scalar(
                scoped_select(ModelColumn, model_id=model_id, project_id=project_id)
                .where(ModelColumn.id == attr_id)
            )
            owning_table_id = col.model_table_id if col is not None else None
        elif source == "user_defined_attribute":
            uda = await load_scoped_record(db, UserDefinedAttribute, attr_id, model_id=model_id)
            owning_table_id = uda.table_id if uda is not None else None
        if owning_table_id is not None and owning_table_id not in table_ids:
            table_ids.append(owning_table_id)

    for table_id in table_ids:
        mt = await load_scoped_record(db, ModelTable, table_id, model_id=model_id)
        if mt is None or mt.calendar_table_id is None:
            continue
        cal = await db.scalar(
            scoped_select(CalendarTable, model_id=model_id, project_id=project_id)
            .where(CalendarTable.id == mt.calendar_table_id, CalendarTable.data_source_id == mt.source_id)
        )
        if cal is None:
            continue
        # The date column is the alias-table ModelColumn matching the
        # calendar's date_column (mirrors migration 0079's backfill).
        date_col_id: UUID | None = None
        if cal.date_column:
            col_row = await db.execute(
                select(ModelColumn.id).where(
                    ModelColumn.model_table_id == table_id,
                    ModelColumn.column_name == cal.date_column,
                ).limit(1)
            )
            date_col_id = col_row.scalar_one_or_none()
        return (mt.calendar_table_id, date_col_id)

    return (None, None)


async def _ensure_calendar_alias_table(
    db,
    *,
    calendar_model_table_id: UUID | None,
    model_id: UUID,
    project_id: UUID,
) -> ModelTable | None:
    """Prove a body-supplied ``calendar_model_table_id`` names a calendar alias
    ModelTable owned by the path project+model.

    Single home for a check that used to be written out twice — once inside
    ``_resolve_calendar_alias_for_measure`` (create) and once inline in
    ``update_measure`` — each with its own ``db.get`` + ``!= model_id``
    comparison. That shape is the "unscoped body foreign key" defect class's
    hand-rolled cousin, so the ownership half now delegates to the canonical
    primitive in ``_scope`` and only the calendar-alias STATE check (a
    statement about the row, not about who owns it) stays here.

    Returns ``None`` when no id was supplied; otherwise the resolved row.
    """
    if calendar_model_table_id is None:
        return None
    alias_table = await ensure_ref_in_model(
        db,
        ModelTable,
        ref_id=calendar_model_table_id,
        model_id=model_id,
        project_id=project_id,
        field_name="calendar_model_table_id",
        noun="a table in this model",
        error_code="CALENDAR_ALIAS_TABLE_NOT_IN_MODEL",
    )
    if alias_table.calendar_table_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "error_code": "NOT_A_CALENDAR_ALIAS",
                "field": "calendar_model_table_id",
                "ids": [str(calendar_model_table_id)],
                "message": (
                    "ModelTable referenced by calendar_model_table_id is not a "
                    "calendar alias (its calendar_table_id is NULL)."
                ),
            },
        )
    return alias_table


async def _resolve_calendar_alias_for_measure(
    db,
    *,
    model_id: UUID,
    project_id: UUID,
    variant_kind: str | None,
    variant_of_measure_id: UUID | None,
    calendar_model_table_id: UUID | None,
) -> UUID | None:
    """Validate and resolve the ModelTable alias acting as the measure's
    calendar.

    For variant rows (``variant_kind`` set): the variant inherits its
    calendar from the base measure. Any value supplied on the variant is
    ignored. Period-aware variants require the base to have a calendar.

    For base measures (``variant_kind`` is None): the supplied
    ``calendar_model_table_id`` is validated to point at a ModelTable in
    this model whose ``calendar_table_id`` is set.

    Both body references (``variant_of_measure_id`` and
    ``calendar_model_table_id``) are proven through ``_scope``'s canonical
    body-FK primitive. This function previously carried its own
    ``db.get(...) ... != model_id`` pair — one of the four hand-rolled
    re-inventions the primitive family was built to retire. ``project_id``
    must come from the URL path, never the body.
    """
    if is_time_variant({"variant_kind": variant_kind, "variant_of_measure_id": variant_of_measure_id}):
        if variant_of_measure_id is None:
            return None
        base = await ensure_ref_in_model(
            db,
            Measure,
            ref_id=variant_of_measure_id,
            model_id=model_id,
            project_id=project_id,
            field_name="variant_of_measure_id",
            noun="a base measure in this model",
            error_code="VARIANT_BASE_NOT_IN_MODEL",
        )
        return base.calendar_model_table_id

    alias_table = await _ensure_calendar_alias_table(
        db,
        calendar_model_table_id=calendar_model_table_id,
        model_id=model_id,
        project_id=project_id,
    )
    return alias_table.id if alias_table is not None else None


async def _eligible_variant_kinds(db, measure: Measure) -> list[str] | None:
    """Variant kinds the frontend may offer as ticks on this base measure.

    One rule (``admissible_variant_kinds``): the measure has a Default date
    dimension, its aggregation allows the kind, and a kind that refers to a
    unit has a level of that unit in a time hierarchy built on that date.
    Returns ``None`` for variant rows and for a measure without the date,
    and an empty list when the base definition is invalid.
    """
    if is_time_variant(measure) or default_date_reference(measure) is None:
        return None
    reason, statistics = await _variant_base_checks(db, measure)
    if reason:
        return []
    kinds = admissible_variant_kinds(
        level_units=await period_units_on_date(db, measure.model_id, measure),
        semi_additive_behavior=getattr(measure, "semi_additive_behavior", None),
        base_aggregation=getattr(measure, "default_agg", None),
    )
    return [kind for kind in kinds if not calculated_statistic_error(kind, statistics)]




async def _resolve_calculated_expression(
    db,
    project_id: UUID,
    model_id: UUID,
    expression: str,
    *,
    self_measure_id: UUID | None,
    calc_agg_mode: str | None = None,
) -> tuple[ParsedExpression, list[UUID]]:
    """Parse a calculated-measure expression and resolve its references.

    Returns ``(parsed, referenced_ids)``. Raises 400 if the expression is
    malformed, references a measure that is missing, invalid or disallowed,
    or would introduce a cyclic dependency in the same model.
    """
    try:
        parsed = parse_expression(expression)
    except ExpressionValidationError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid expression: {exc}") from exc

    referenced_names = list(parsed.referenced_names)
    if not referenced_names:
        raise HTTPException(
            status_code=400,
            detail="Calculated measure expression must reference at least one measure via measure(\"name\")",
        )

    result = await db.execute(
        select(Measure).where(
            Measure.model_id == model_id,
            Measure.name.in_(referenced_names),
        )
    )
    name_to_measure = {m.name: m for m in result.scalars().all()}

    missing = sorted(set(referenced_names) - name_to_measure.keys())
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown measure references: {', '.join(missing)}",
        )

    candidate = Measure(calc_agg_mode=calc_agg_mode, name="draft")
    if reason := calculated_measure_reference_error(name_to_measure.values()):
        raise HTTPException(status_code=400, detail=reason)
    structure = await _load_model_structure(model_id, db)
    if reason := calculated_measure_table_error(candidate, name_to_measure.values(), structure):
        raise HTTPException(status_code=400, detail=reason)
    if reason := await calculated_measure_operand_error(
        db, project_id, model_id, name_to_measure.values(), structure,
        self_measure_id=self_measure_id,
    ):
        raise HTTPException(status_code=400, detail=reason)

    referenced_ids = [name_to_measure[n].id for n in referenced_names]

    return parsed, referenced_ids


async def validate_calculated_measure_definition(
    db,
    project_id: UUID,
    model_id: UUID,
    measure: Measure,
    *,
    expression: str | None,
    calc_agg_mode: Any,
    check_source_conflict: bool = False,
) -> tuple[ParsedExpression, list[UUID]]:
    """Validate a calculated measure's proposed definition without mutating it."""
    if mode_error := calc_agg_mode_error(measure.measure_type, calc_agg_mode):
        raise HTTPException(status_code=400, detail=mode_error)
    if not is_calculated(measure):
        raise HTTPException(
            status_code=400,
            detail="expression only applies to calculated measures",
        )
    if check_source_conflict:
        proposed = {
            field: getattr(measure, field, None)
            for field in (
                "measure_type", "source_column_id", "user_defined_attribute_id",
                "expression", "calc_agg_mode", "variant_kind", "variant_of_measure_id",
                "semantic_program_id", "cross_model_source_model_id", "cross_model_source_measure_id",
            )
        }
        proposed["expression"] = expression
        proposed["calc_agg_mode"] = calc_agg_mode
        if reason := measure_source_conflict(proposed):
            raise HTTPException(status_code=422, detail=reason)
    return await _resolve_calculated_expression(
        db, project_id, model_id, expression or "", self_measure_id=measure.id, calc_agg_mode=calc_agg_mode,
    )


# F-018-20: `_glossary_text_for_target` was copy-pasted here and in
# dimensions.py. It now lives in `_scope.py` and is imported (aliased) at the
# top of this module.


@router.post(
    "/validate-expression",
    response_model=CalculatedExpressionValidateResponse,
    dependencies=[require_role("modeler")],
)
async def validate_calculated_expression(
    project_id: UUID,
    model_id: UUID,
    body: CalculatedExpressionValidateRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> CalculatedExpressionValidateResponse:
    """Validate a calculated-measure expression without saving it.

    Used by the Measures panel to give modellers live feedback while they
    author a calculated measure. Reuses the same resolver the create /
    update endpoints use, so the rules (single-pass, allow-listed
    functions, cycle detection) stay in one place.
    """
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-8956: ``self_measure_id`` is a body-supplied foreign key that
        # identifies the proposed definition. Resolve it in the home model
        # before using it as the cycle check's starting point.
        await ensure_ref_in_model(
            db,
            Measure,
            ref_id=body.self_measure_id,
            model_id=model_id,
            project_id=project_id,
            field_name="self_measure_id",
            noun="a measure in this model",
        )
        try:
            parsed, referenced_ids = await _resolve_calculated_expression(
                db, project_id, model_id, body.expression, self_measure_id=body.self_measure_id,
                calc_agg_mode=body.calc_agg_mode,
            )
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
            return CalculatedExpressionValidateResponse(valid=False, error=detail)
        sample_value = None
        sample_error = None
        if body.sample:
            from src.api._measure_sample import sample_calculated_measure
            sample_value, sample_error = await sample_calculated_measure(
                db, project_id=project_id, model_id=model_id, current_user=current_user,
                expression=body.expression, calc_agg_mode=body.calc_agg_mode,
                default_agg=body.default_agg,
                measure_name=body.measure_name,
            )
        return CalculatedExpressionValidateResponse(
            valid=True,
            referenced_measure_ids=list(referenced_ids),
            referenced_measure_names=list(parsed.referenced_names),
            sample_value=sample_value,
            sample_error=sample_error,
        )


@router.post(
    "/validate-composite",
    response_model=CompositeMeasureValidateResponse,
    dependencies=[require_role("modeler")],
)
async def validate_composite_measure(
    project_id: UUID,
    model_id: UUID,
    body: CompositeMeasureValidateRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> CompositeMeasureValidateResponse:
    """Validate and optionally sample a proposed composite measure before saving."""
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        from src.api._measure_sample import sample_composite_measure
        try:
            if not body.sample:
                from src.api._composite_measures import build_composite_program
                await build_composite_program(
                    db, project_id=project_id, measure_name=body.measure_name or "sample_measure",
                    composite_program=body.composite_program,
                )
                return CompositeMeasureValidateResponse(valid=True)
            sample_value, sample_error = await sample_composite_measure(
                db, project_id=project_id, model_id=model_id, current_user=current_user,
                composite_program=body.composite_program, measure_name=body.measure_name,
            )
            return CompositeMeasureValidateResponse(
                valid=True, sample_value=sample_value, sample_error=sample_error,
            )
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
            return CompositeMeasureValidateResponse(valid=False, error=detail)


@router.post(
    "",
    response_model=MeasureResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_measure(
    project_id: UUID,
    model_id: UUID,
    body: MeasureCreate,
    current_user: CurrentUser = Depends(get_current_user),
) -> MeasureResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        source_locks = await _cross_model_source_lock_ids(
            db, project_id, body.cross_model_source_model_id,
        )
        source_locks.update(await _composite_operand_lock_ids(db, project_id, body.composite_program))
        await acquire_model_definition_lock(db, model_id, model_ids=source_locks or None)
        measure = await create_measure_in_session(db, project_id, model_id, body, current_user)
        await db.commit()
        await db.refresh(measure)
        return await _build_response(db, measure, project_id=project_id)


async def create_measure_in_session(db, project_id: UUID, model_id: UUID, body: MeasureCreate, current_user: CurrentUser) -> Measure:
    """Apply with definition locks held for the home and the direct source models."""
    await assert_attribute_names_available(db, model_id, [body.name])
    if body.user_defined_attribute_id and (body.source_table_id or body.source_column_name):
        raise HTTPException(
            status_code=400,
            detail="Provide either source column fields or user_defined_attribute_id, not both",
        )
    if not is_valid_format(body.format):
        raise HTTPException(status_code=400, detail=MEASURE_FORMAT_ERROR)

    # Body-supplied foreign keys that land on the persisted row without any
    # other owner check. ``require_role`` proved the caller owns the PATH
    # project; it never inspects the body, so without these a modeller in
    # project A could point a measure's semi-additive account column or
    # window ordering column at project B's column id. Guarded here, BEFORE
    # any branch, because a guard placed on one branch is exactly how the
    # gap reappears when a new branch is added.
    await ensure_ref_in_model(
        db,
        ModelColumn,
        ref_id=body.semi_additive_account_column_id,
        model_id=model_id,
        project_id=project_id,
        field_name="semi_additive_account_column_id",
        noun="a column in this model",
    )
    await ensure_ref_in_model(
        db,
        ModelColumn,
        ref_id=body.date_dimension_column_id,
        model_id=model_id,
        project_id=project_id,
        field_name="date_dimension_column_id",
        noun="a column in this model",
    )
    await ensure_ref_in_model(
        db,
        UserDefinedAttribute,
        ref_id=body.date_dimension_uda_id,
        model_id=model_id,
        project_id=project_id,
        field_name="date_dimension_uda_id",
        noun="a user-defined attribute in this model",
    )

    source_column_id = None
    source_attribute = None
    user_defined_attribute_id = body.user_defined_attribute_id
    date_dimension_column_id = body.date_dimension_column_id
    date_dimension_uda_id = body.date_dimension_uda_id
    # Mutable working copies of the snapshot fields. For variants these
    # are overwritten server-side from the base measure (F-015-11) so the
    # API never trusts client-supplied source/agg/type values.
    variant_default_agg = body.default_agg
    variant_data_type = body.data_type
    variant_semi_additive_behavior = body.semi_additive_behavior
    variant_semi_additive_account_column_id = body.semi_additive_account_column_id

    if is_calculated(body):
        await _resolve_calculated_expression(
            db, project_id, model_id, body.expression or "", self_measure_id=None, calc_agg_mode=body.calc_agg_mode,
        )
    elif is_time_variant(body):
        # F-015-11: the variant's source/agg/type snapshot is resolved
        # server-side from the base measure AFTER the eligibility gate
        # below (so an ineligible variant still returns 422 first). Client-
        # supplied source fields are ignored — the API is the authority for
        # the snapshot, not the caller.
        pass
    else:
        if bool(body.source_table_id) != bool(body.source_column_name):
            raise HTTPException(
                status_code=400,
                detail="source_table_id and source_column_name must be supplied together.",
            )
        if body.source_table_id and body.source_column_name:
            table, col = await resolve_registered_column(
                db, body.source_table_id, body.source_column_name,
                model_id=model_id, project_id=project_id,
            )
            source_column_id = col.id
            if reason := measure_source_table_error(table):
                raise HTTPException(status_code=422, detail=reason)
        elif user_defined_attribute_id:
            source_attribute = await _check_measure_source_attribute(
                db, project_id, model_id, user_defined_attribute_id,
            )
            if reason := measure_attribute_type_error(
                body.default_agg, source_attribute.name, source_attribute.output_data_type,
            ):
                raise HTTPException(status_code=422, detail=reason)

    calendar_model_table_id = await _resolve_calendar_alias_for_measure(
        db,
        model_id=model_id,
        project_id=project_id,
        variant_kind=body.variant_kind,
        variant_of_measure_id=body.variant_of_measure_id,
        calendar_model_table_id=body.calendar_model_table_id,
    )

    # Prove that the referenced measure belongs to the named model and project.
    await ensure_ref_in_model(
        db,
        Measure,
        ref_id=body.cross_model_source_measure_id,
        model_id=body.cross_model_source_model_id,
        project_id=project_id,
        field_name="cross_model_source_measure_id",
        noun="a measure in the referenced source model",
    )
    if body.cross_model_source_measure_id is not None:
        reason = await cross_model_source_reason(
            db, project_id, body.cross_model_source_model_id, body.cross_model_source_measure_id,
            authoring=True,
        )
        if reason:
            raise HTTPException(status_code=422, detail=reason)

    # Bug-6224: a supplied hierarchy_id must reference a hierarchy owned by
    # THIS model. Without the check a measure can pin to a foreign or
    # non-existent hierarchy id, which later resolves calendar/variant
    # context against a hierarchy the model does not own (or silently against
    # nothing).
    await _validate_hierarchy_in_model(db, model_id, body.hierarchy_id, project_id=project_id)

    resolved_calendar_id: UUID | None = None
    resolved_date_col_id: UUID | None = None
    if is_time_variant(body):
        reason = await _check_variant_eligibility(
            db, model_id, body.variant_kind, body.variant_of_measure_id,
            override_hierarchy_id=body.hierarchy_id,
            variant_name=body.name,
        )
        if reason:
            raise HTTPException(status_code=422, detail=reason)
        # F-015-11: snapshot source/agg/type from the base now that the
        # variant is eligible. _check_variant_eligibility already verified
        # the base exists in this model, so the fetch is safe.
        base = await load_scoped_record(db, Measure, body.variant_of_measure_id, model_id=model_id)
        if base is not None:
            source_column_id = base.source_column_id
            user_defined_attribute_id = base.user_defined_attribute_id
            source_attribute = await ensure_ref_in_model(
                db, UserDefinedAttribute, ref_id=user_defined_attribute_id,
                model_id=model_id, project_id=project_id,
                field_name="user_defined_attribute_id",
                noun="a user-defined attribute in this model",
            )
            variant_default_agg = base.default_agg
            variant_data_type = base.data_type
            variant_semi_additive_behavior = getattr(base, "semi_additive_behavior", None)
            variant_semi_additive_account_column_id = getattr(
                base, "semi_additive_account_column_id", None
            )
            # Bug-10950 / Bug-10951: a variant has no date setting of its
            # own. It works from its base measure's default date
            # dimension, and the row carries the base's reference. A
            # request that names another date for the variant is refused.
            if (
                date_dimension_column_id is not None
                or date_dimension_uda_id is not None
            ) and (
                date_dimension_column_id != base.date_dimension_column_id
                or date_dimension_uda_id != base.date_dimension_uda_id
            ):
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"Measure '{body.name}' is a time variant of "
                        f"'{base.name}' and works from the "
                        f"{DEFAULT_DATE_LABEL} of '{base.name}'. A variant "
                        f"has no {DEFAULT_DATE_LABEL} of its own; change "
                        f"it on '{base.name}'."
                    ),
                )
            date_dimension_column_id = base.date_dimension_column_id
            date_dimension_uda_id = base.date_dimension_uda_id
        # F-016-02: resolve and store the denormalised calendar snapshot so
        # query-time calendar binding is a single FK hop. The variant's
        # hierarchy (explicit body.hierarchy_id, else inherited from the
        # base) is walked to its calendar alias table.
        _snapshot_hierarchy_id = body.hierarchy_id
        if _snapshot_hierarchy_id is None and body.variant_of_measure_id is not None:
            _base = await load_scoped_record(db, Measure, body.variant_of_measure_id, model_id=model_id)
            _snapshot_hierarchy_id = getattr(_base, "hierarchy_id", None) if _base else None
        resolved_calendar_id, resolved_date_col_id = (
            await _resolve_variant_calendar_snapshot(
                db, model_id, _snapshot_hierarchy_id, project_id=project_id,
            )
        )

    if not is_time_variant(body):
        await _check_default_date(
            db, model_id,
            measure_name=body.name,
            source_column_id=source_column_id,
            user_defined_attribute_id=user_defined_attribute_id,
            semi_additive_behavior=body.semi_additive_behavior,
            column_id=date_dimension_column_id,
            uda_id=date_dimension_uda_id,
        )

    composite_row = None
    if is_composite(body):
        from src.api._composite_measures import build_composite_program, save_program

        composite_row = await save_program(
            db, project_id=project_id, model=await db.get(Model, model_id),
            measure_name=body.name, description=body.description,
            program=await build_composite_program(
                db, project_id=project_id, measure_name=body.name,
                composite_program=body.composite_program,
            ),
        )
        variant_data_type = "numeric"

    # Bug-10640: a measure made directly from a calculated field carries
    # the field's description unless the request gives its own.
    measure_description = body.description
    if measure_description is None and source_attribute is not None:
        measure_description = source_attribute.description

    measure = Measure(
        model_id=model_id,
        name=body.name,
        display_name=body.display_name or body.name,
        description=measure_description,
        display_folder=body.display_folder,
        is_hidden=body.is_hidden,
        source_column_id=source_column_id,
        user_defined_attribute_id=user_defined_attribute_id,
        measure_type=body.measure_type,
        expression=body.expression,
        calc_agg_mode=body.calc_agg_mode,
        data_type=variant_data_type,
        default_agg=variant_default_agg,
        format=body.format,
        variant_kind=body.variant_kind,
        variant_of_measure_id=body.variant_of_measure_id,
        variant_n=body.variant_n,
        is_additive=body.is_additive,
        non_additive_declared=True if body.non_additive_declared else None,
        semi_additive_behavior=variant_semi_additive_behavior,
        semi_additive_account_column_id=variant_semi_additive_account_column_id,
        calendar_model_table_id=calendar_model_table_id,
        hierarchy_id=body.hierarchy_id,
        resolved_calendar_id=resolved_calendar_id,
        resolved_date_col_id=resolved_date_col_id,
        date_dimension_column_id=date_dimension_column_id,
        date_dimension_uda_id=date_dimension_uda_id,
        cross_model_source_model_id=body.cross_model_source_model_id,
        cross_model_source_measure_id=body.cross_model_source_measure_id,
        semantic_program_id=composite_row.id if composite_row is not None else None,
    )
    if reason := measure_backing_required_error(measure):
        raise HTTPException(status_code=422, detail=reason)
    db.add(measure)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        if any(name in str(exc) for name in ("measures_model_id_name_key", "uq_measures_model_name_folded")):
            raise HTTPException(
                status_code=409,
                detail=f"A measure named '{body.name}' already exists in this model (ignoring letter case).",
            )
        raise
    if composite_row is not None:
        if reason := await composite_measure_reason(db, measure, authoring=True):
            raise HTTPException(status_code=422, detail=reason)
    _ensure_drill_through_set(db, measure)
    await db.flush()
    return measure


async def _check_measure_source_attribute(
    db, project_id: UUID, model_id: UUID, attribute_id: UUID,
) -> UserDefinedAttribute:
    attribute = await ensure_ref_in_model(
        db, UserDefinedAttribute, ref_id=attribute_id, model_id=model_id,
        project_id=project_id, field_name="user_defined_attribute_id",
        noun="a user-defined attribute in this model", required=True,
    )
    if reason := attribute_validation_reason(attribute):
        raise HTTPException(status_code=422, detail=reason)
    if attribute.table_id is not None:
        table = await ensure_ref_in_model(
            db, ModelTable, ref_id=attribute.table_id, model_id=model_id, project_id=project_id,
            field_name="source_table_id", noun="a table in this model",
            error_code="TABLE_NOT_IN_MODEL", required=True,
        )
        if reason := measure_source_table_error(table):
            raise HTTPException(status_code=422, detail=reason)
    return attribute


async def _check_default_date(
    db,
    model_id: UUID,
    *,
    measure_name: str,
    source_column_id: UUID | None,
    user_defined_attribute_id: UUID | None,
    semi_additive_behavior: str | None,
    column_id: UUID | None,
    uda_id: UUID | None,
    validate_choice: bool = True,
) -> None:
    """Save rules of a base measure's default date dimension.

    A semi-additive behaviour needs one, and a chosen one must pass the
    eligibility rule the pick list uses.
    """
    if semi_additive_behavior and column_id is None and uda_id is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Measure '{measure_name}' uses the semi-additive behaviour "
                f"'{semi_additive_behavior}', which needs a date to work from. "
                f"Choose a {DEFAULT_DATE_LABEL} for the measure."
            ),
        )
    if not validate_choice or (column_id is None and uda_id is None):
        return
    reason = await validate_default_date(
        db, model_id,
        measure_name=measure_name,
        measure_table=await default_date_measure_table_id(
            db, source_column_id=source_column_id,
            user_defined_attribute_id=user_defined_attribute_id,
        ),
        column_id=column_id,
        uda_id=uda_id,
    )
    if reason:
        raise HTTPException(status_code=422, detail=reason)


async def _validate_hierarchy_in_model(
    db, model_id: UUID, hierarchy_id: UUID | None, *, project_id: UUID,
) -> None:
    """Bug-6224: ensure a supplied hierarchy_id belongs to this model.

    No-op when ``hierarchy_id`` is None (the field is optional). Raises 422 when
    the hierarchy does not exist or is owned by a different model.

    Bug-8951: migrated from hand-rolled ``db.get`` + ``!= model_id`` to the
    canonical ``_scope.ensure_ref_in_model`` primitive.
    """
    await ensure_ref_in_model(
        db,
        HierarchyDefinition,
        ref_id=hierarchy_id,
        model_id=model_id,
        project_id=project_id,
        field_name="hierarchy_id",
        noun="a hierarchy in this model",
    )


def _ensure_drill_through_set(db, measure: Measure) -> None:
    """Create an empty set; the measure owns the implicit source table."""
    if not is_derived(measure):
        db.add(DrillThroughSet(measure_id=measure.id))


_CONSUMER_MEASURE_FIELDS = frozenset({
    "id", "model_id", "name", "display_name", "description", "effective_description",
    "display_folder", "is_hidden", "measure_type", "data_type", "source_column_data_type",
    "default_agg", "format", "display_currency", "variant_kind", "variant_of_measure_id",
    "period_date_dimension_ids", "period_date_known", "is_additive",
    "semi_additive_behavior", "created_at", "updated_at",
})


async def _published_display_currency(db, catalogue: DeployedFamily, project_id: UUID) -> str:
    key = "locale.currency"
    currency = (catalogue.snapshot.get("model_settings") or {}).get(key)
    if currency is not None:
        return str(currency)
    return await get_setting(key, tenant_session=db, project_id=project_id)


def _drill_references(kind: str, expression: str | None) -> list[str]:
    if kind != "calculated" or not expression:
        return []
    try:
        return list(dict.fromkeys(parse_expression(expression).referenced_names))
    except ExpressionValidationError:
        # A legacy expression the parser rejects cannot be decomposed.
        return []


def _published_measure_response(
    row: dict, catalogue: DeployedFamily, *, glossary_description: str | None,
    can_author: bool, visible_measures: set[str], period_dates: dict[str, tuple[bool, list[str]]],
    display_currency: str,
) -> MeasureResponse:
    from src.deployed_metadata import authoring_response, snapshot_response

    response = snapshot_response(
        MeasureResponse, row, catalogue, glossary_description=glossary_description,
        include_composite_program=can_author,
    )
    if can_author:
        response.referenced_measure_names = _drill_references(response.measure_type, response.expression)
    response.display_currency = display_currency
    if can_author:
        response.non_additive_declared = declares_non_additive(row)
    if dates := period_dates.get(str(response.id)):
        response.period_date_known, ids = dates
        response.period_date_dimension_ids = [UUID(value) for value in ids]
    if not can_author and str(response.variant_of_measure_id) not in visible_measures:
        response.variant_of_measure_id = None
    return authoring_response(
        response, can_author=can_author, consumer_fields=_CONSUMER_MEASURE_FIELDS,
    )


@router.get("", response_model=list[MeasureResponse])
async def list_measures(
    project_id: UUID,
    model_id: UUID,
    persona_id: UUID | None = Query(default=None),
    deployed_only: bool = Query(default=False),
    include_hidden: bool = Query(default=False, deprecated=True),
    current_user: CurrentUser = Depends(get_current_user),
    reader_role: str | None = require_role("viewer"),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> list[MeasureResponse]:
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        surface = await catalogue_surface(
            db, current_user, project_id, model_id, persona_id=persona_id,
            deployed_only=deployed_only, query_scope=query_scope,
        )
        if surface is not None:
            from src.deployed_metadata import deployed_glossary_descriptions, published_period_dates

            catalogue = await catalogue_snapshot(db, model_id, "measures", surface)
            rows = [
                catalogue.rows[field_id] for field_id in surface["measures"]
                if field_id in catalogue.rows
            ]
            descriptions = await deployed_glossary_descriptions(
                catalogue, model_id=model_id, family_name="measures",
                current_user=current_user, persona_id=persona_id, query_scope=query_scope,
            )
            can_author = role_can_author(reader_role)
            visible_measures = set(surface["measures"])
            period_dates = published_period_dates(catalogue, surface)
            display_currency = await _published_display_currency(db, catalogue, project_id)
            return [
                _published_measure_response(
                    row, catalogue, glossary_description=descriptions.get(str(row["id"])),
                    can_author=can_author, visible_measures=visible_measures, period_dates=period_dates,
                    display_currency=display_currency,
                )
                for row in sorted(rows, key=lambda row: row["name"])
            ]
        stmt = select(Measure).where(Measure.model_id == model_id).order_by(Measure.name)
        partners = await _load_redundant_partners(db, model_id)
        result = await db.execute(stmt)
        measures = result.scalars().all()
        glossary_texts = await _glossary_texts_for_targets(
            db, model_id, "measure", [m.id for m in measures],
            fallback_column_ids={m.id: m.source_column_id for m in measures},
        )
        # Hydrate only the fields already selected by the governed surface.
        # Keep the owning predicates in each read, including persisted FKs.
        column_ids = {m.source_column_id for m in measures if m.source_column_id}
        attribute_ids = {m.user_defined_attribute_id for m in measures if m.user_defined_attribute_id}
        program_ids = {getattr(m, "semantic_program_id", None) for m in measures} - {None}
        columns_by_id = {
            row.id: row for row in (await db.execute(
                scoped_select(ModelColumn, model_id=model_id, project_id=project_id)
                .where(ModelColumn.id.in_(column_ids))
            )).scalars()
        } if column_ids else {}
        attributes_by_id = {
            row.id: row for row in (await db.execute(
                scoped_select(UserDefinedAttribute, model_id=model_id, project_id=project_id)
                .where(UserDefinedAttribute.id.in_(attribute_ids))
            )).scalars()
        } if attribute_ids else {}
        programs_by_id = {
            row.id: row for row in (await db.execute(
                select(ProjectCrossModelRecipe).where(
                    ProjectCrossModelRecipe.project_id == project_id,
                    ProjectCrossModelRecipe.id.in_(program_ids),
                )
            )).scalars()
        } if program_ids else {}
        out: list[MeasureResponse] = []
        for m in measures:
            response = await _build_response(
                db, m, partners, project_id=project_id, glossary_texts=glossary_texts,
                columns_by_id=columns_by_id, attributes_by_id=attributes_by_id,
                programs_by_id=programs_by_id,
            )
            out.append(response)
        return out


class DefaultDateDimensionOption(BaseModel):
    """One model dimension judged as a measure's default date dimension."""

    dimension_id: UUID
    dimension_name: str
    display_name: str
    kind: str | None = None
    column_id: UUID | None = None
    uda_id: UUID | None = None
    table_id: UUID | None = None
    table_name: str | None = None
    data_type: str | None = None
    reason: str | None = None


class DefaultDateDimensionOptions(BaseModel):
    eligible: list[DefaultDateDimensionOption]
    ineligible: list[DefaultDateDimensionOption]


@router.get(
    "/default-date-dimensions", response_model=DefaultDateDimensionOptions,
)
async def list_default_date_dimensions(
    project_id: UUID,
    model_id: UUID,
    measure_id: UUID | None = Query(default=None),
    source_table_id: UUID | None = Query(default=None),
    user_defined_attribute_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    _: None = require_role("modeler"),
) -> DefaultDateDimensionOptions:
    """The pick list for a measure's default date dimension.

    The measure's table comes from the saved measure (``measure_id``) or, for a
    measure still being drafted, from ``source_table_id`` or the table of
    ``user_defined_attribute_id``. A measure with no table of its own is
    offered every date dimension of the model.
    """
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        measure_table: UUID | None = None
        if source_table_id is not None:
            await ensure_ref_in_model(
                db, ModelTable, ref_id=source_table_id, model_id=model_id,
                project_id=project_id, field_name="source_table_id",
                noun="a table in this model",
            )
            measure_table = source_table_id
        elif user_defined_attribute_id is not None:
            await ensure_ref_in_model(
                db, UserDefinedAttribute, ref_id=user_defined_attribute_id,
                model_id=model_id, project_id=project_id,
                field_name="user_defined_attribute_id",
                noun="a user-defined attribute in this model",
            )
            measure_table = await default_date_measure_table_id(
                db, source_column_id=None,
                user_defined_attribute_id=user_defined_attribute_id,
            )
        elif measure_id is not None:
            measure = await _draft_measure_or_404(db, project_id, model_id, measure_id)
            measure_table = await default_date_measure_table_id(
                db, source_column_id=measure.source_column_id,
                user_defined_attribute_id=measure.user_defined_attribute_id,
            )
        candidates = await classify_candidates(
            db, model_id, measure_table=measure_table,
        )
        rows = [DefaultDateDimensionOption(**vars(c)) for c in candidates]
        return DefaultDateDimensionOptions(
            eligible=[r for r in rows if r.reason is None],
            ineligible=[r for r in rows if r.reason is not None],
        )


@router.get("/{measure_id}", response_model=MeasureResponse)
async def get_measure(
    project_id: UUID,
    model_id: UUID,
    measure_id: UUID,
    persona_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    reader_role: str | None = require_role("viewer"),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> MeasureResponse:
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        governed = await _measure_catalogue(
            db, current_user, project_id, model_id, measure_id,
            persona_id=persona_id, query_scope=query_scope,
        )
        if governed is not None:
            from src.deployed_metadata import deployed_glossary_descriptions, published_period_dates

            catalogue, surface = governed
            row = catalogue.rows[str(measure_id)]
            descriptions = await deployed_glossary_descriptions(
                catalogue, model_id=model_id, family_name="measures",
                current_user=current_user, persona_id=persona_id, query_scope=query_scope,
            )
            return _published_measure_response(
                row, catalogue, glossary_description=descriptions.get(str(measure_id)),
                can_author=role_can_author(reader_role), visible_measures=set(surface["measures"]),
                period_dates=published_period_dates(catalogue, surface),
                display_currency=await _published_display_currency(db, catalogue, project_id),
            )
        row = (await db.execute(
            scoped_select(Measure, model_id=model_id, project_id=project_id)
            .where(Measure.id == measure_id)
        )).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Measure not found")
        partners = await _load_redundant_partners(db, model_id)
        return await _build_response(db, row, partners, project_id=project_id, include_eligible=True)


@router.patch(
    "/{measure_id}",
    response_model=MeasureResponse,
    dependencies=[require_role("modeler")],
)
async def update_measure(
    project_id: UUID,
    model_id: UUID,
    measure_id: UUID,
    body: MeasureUpdate,
    current_user: CurrentUser = Depends(get_current_user),
    request: Request = None,
) -> MeasureResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        raw = body.model_dump(exclude_unset=True)
        # Only an explicit boolean changes the modeller's preference.
        for preference in ("is_additive", "is_hidden"):
            if raw.get(preference) is None:
                raw.pop(preference, None)
        source_touched = bool(_SOURCE_FIELDS & raw.keys())
        revalidate = bool(_REVALIDATION_FIELDS & raw.keys())
        homes = (
            await _dependent_measure_models(
                db, project_id, model_id, measure_id, proposed_name=raw.get("name"),
            )
            if revalidate else set()
        )
        source_locks = await _cross_model_source_lock_ids(
            db, project_id, body.cross_model_source_model_id,
        )
        source_locks.update(await _composite_operand_lock_ids(db, project_id, body.composite_program))
        await acquire_model_definition_lock(db, model_id, model_ids=(homes | source_locks) or None)
        m = await load_scoped_record(db, Measure, measure_id, model_id=model_id)
        if m is None:
            raise HTTPException(status_code=404, detail="Measure not found")
        if revalidate:
            # Recheck discovery under the definition locks before changing any rows.
            current_homes = await _dependent_measure_models(
                db, project_id, model_id, measure_id, proposed_name=raw.get("name"),
            )
            if current_homes - (homes | source_locks):
                raise HTTPException(
                    status_code=409,
                    detail="The dependencies of this measure changed. Retry the edit.",
                )
            homes = current_homes
        updates = raw.copy()
        if "name" in updates and updates["name"] != m.name:
            await assert_attribute_names_available(
                db, model_id, [updates["name"]], measure_ids={m.id},
            )
        # measure_type is immutable on PATCH. Converting a standard measure
        # into a calculated one (or vice versa) changes too many invariants
        # to do safely in-place; delete + recreate is the supported path.
        if "measure_type" in updates and updates["measure_type"] != m.measure_type:
            raise HTTPException(
                status_code=400,
                detail="measure_type cannot be changed; delete and recreate the measure",
            )
        if reason := derived_semi_additive_error(m, updates.get("semi_additive_behavior")):
            raise HTTPException(status_code=422, detail=reason)
        # Lane 4: a composite measure's definition is its program row.
        composite_update = updates.pop("composite_program", None)
        if is_composite(m):
            allowed = {"name", "display_name", "description", "display_folder", "format", "measure_type", "is_hidden"}
            forbidden = sorted(set(updates) - allowed)
            if forbidden:
                raise HTTPException(
                    status_code=400,
                    detail=f"composite measures cannot change {', '.join(forbidden)}",
                )
            if composite_update is not None or "name" in updates or "description" in updates:
                from shared.db.models import ProjectCrossModelRecipe
                from src.api._composite_measures import (
                    build_composite_program, composite_program_view, save_program,
                )

                name = updates.get("name", m.name)
                current = await load_scoped_record(db, ProjectCrossModelRecipe, m.semantic_program_id, project_id=project_id)
                short_form = composite_update if composite_update is not None else composite_program_view(
                    getattr(current, "semantic_program", None)
                )
                program_row = await save_program(
                    db, project_id=project_id, model=await db.get(Model, model_id),
                    measure_name=name, description=updates.get("description", m.description),
                    program=await build_composite_program(
                        db, project_id=project_id, measure_name=name,
                        composite_program=short_form or {},
                    ),
                    existing_id=m.semantic_program_id,
                )
                m.semantic_program_id = program_row.id
                if reason := await composite_measure_reason(db, m, authoring=True):
                    raise HTTPException(status_code=422, detail=reason)
        elif composite_update is not None:
            raise HTTPException(
                status_code=400,
                detail="composite_program is only valid on a composite measure",
            )
        # Variant rows are immutable except for label/format/variant_n. The
        # snapshot fields (source, agg, data_type, ...) inherit from the base
        # at creation and must not drift away from it.
        if is_time_variant(m):
            _VARIANT_MUTABLE_FIELDS = {
                "name",
                "display_name",
                "description",
                "display_folder",
                "format",
                "variant_n",
                "is_hidden",
            }
            forbidden = sorted(set(updates.keys()) - _VARIANT_MUTABLE_FIELDS)
            if forbidden:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Variant measures inherit "
                        + ", ".join(forbidden)
                        + " from the base measure and cannot be modified directly."
                    ),
                )
        if "variant_n" in updates:
            if updates["variant_n"] is None and m.variant_kind in TIME_VARIANTS_REQUIRING_N:
                raise HTTPException(
                    status_code=422,
                    detail=f"variant_n is required for {m.variant_kind} variants. Specify the number of periods.",
                )
            if updates["variant_n"] is not None and m.variant_kind not in TIME_VARIANTS_ACCEPTING_N:
                raise HTTPException(
                    status_code=400,
                    detail="variant_n is only valid for trailing_n / moving_avg_n / cagr variants",
                )
        if "format" in updates and not is_valid_format(updates["format"]):
            raise HTTPException(status_code=400, detail=MEASURE_FORMAT_ERROR)

        if mode_error := calc_agg_mode_error(
            m.measure_type, updates.get("calc_agg_mode", getattr(m, "calc_agg_mode", None)),
        ):
            raise HTTPException(status_code=400, detail=mode_error)
        # Calculated-measure-specific updates.
        if is_calculated(m):
            forbidden_calc = {
                "source_table_id", "source_column_name", "user_defined_attribute_id",
                "variant_kind", "variant_of_measure_id", "variant_n",
            }
            conflict = sorted(set(updates.keys()) & forbidden_calc)
            if conflict:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Calculated measures cannot carry " + ", ".join(conflict)
                    ),
                )
            if "expression" in updates or "calc_agg_mode" in updates:
                await validate_calculated_measure_definition(
                    db, project_id, model_id, m,
                    expression=updates.get("expression", m.expression),
                    calc_agg_mode=updates.get("calc_agg_mode", m.calc_agg_mode),
                )
            # Clear any stale soft-invalid state when the modeller edits the
            # expression; if it's still broken, downstream revalidate will
            # re-flag it.
            if "expression" in updates:
                m.is_invalid = False
                m.invalid_reason = None
        else:
            # Standard / variant measures cannot carry an expression.
            if updates.get("expression") is not None:
                raise HTTPException(
                    status_code=400,
                    detail="expression only applies to calculated measures",
                )
        if updates.get("user_defined_attribute_id") is not None and (
            updates.get("source_table_id") is not None or updates.get("source_column_name") is not None
        ):
            raise HTTPException(
                status_code=400,
                detail="Provide either source column fields or user_defined_attribute_id, not both",
            )
        if "calendar_model_table_id" in updates:
            if is_time_variant(m):
                raise HTTPException(
                    status_code=400,
                    detail="calendar_model_table_id is inherited from the base measure and cannot be set on a variant.",
                )
            new_cal = updates["calendar_model_table_id"]
            # Same guard as create, from the same helper — this block used to
            # carry its own copy of the db.get + model_id comparison.
            await _ensure_calendar_alias_table(
                db,
                calendar_model_table_id=new_cal,
                model_id=model_id,
                project_id=project_id,
            )
            await db.execute(
                Measure.__table__.update()
                .where(Measure.variant_of_measure_id == m.id)
                .values(calendar_model_table_id=new_cal)
            )
        # Resolve column name if provided. F-015-21: a half-supplied source
        # pair (only one of source_table_id / source_column_name) must fail
        # loud rather than being silently discarded — create requires the
        # pair, so update must too.
        has_table = "source_table_id" in updates
        has_col = "source_column_name" in updates
        if has_table != has_col:
            raise HTTPException(
                status_code=400,
                detail="source_table_id and source_column_name must be supplied together.",
            )
        previous_drill_table = (
            await _intrinsic_drill_table_id(db, m) if source_touched and not is_derived(m) else None
        )
        if has_table and has_col:
            table_id = updates.pop("source_table_id")
            col_name = updates.pop("source_column_name")
            if table_id and col_name:
                table, col = await resolve_registered_column(
                    db, table_id, col_name,
                    model_id=model_id, project_id=project_id,
                )
                if reason := measure_source_table_error(table):
                    raise HTTPException(status_code=422, detail=reason)
                m.source_column_id = col.id
                m.user_defined_attribute_id = None
            elif table_id or col_name:
                # One half set, the other explicitly null — also incoherent.
                raise HTTPException(
                    status_code=400,
                    detail="source_table_id and source_column_name must be supplied together.",
                )
            else:
                m.source_column_id = None
        if "user_defined_attribute_id" in updates:
            uda_id = updates["user_defined_attribute_id"]
            if uda_id:
                await _check_measure_source_attribute(db, project_id, model_id, uda_id)
                m.source_column_id = None
        merged_definition = {
            field: updates.get(field, getattr(m, field, None))
            for field in (
                "measure_type", "source_column_id", "user_defined_attribute_id",
                "expression", "calc_agg_mode", "variant_kind", "variant_of_measure_id",
                "semantic_program_id", "cross_model_source_model_id", "cross_model_source_measure_id",
            )
        }
        if reason := measure_source_conflict(merged_definition):
            raise HTTPException(status_code=422, detail=reason)
        if source_touched or "cross_model_source_model_id" in updates:
            if reason := measure_backing_required_error(merged_definition):
                raise HTTPException(status_code=422, detail=reason)
        if {"default_agg", "user_defined_attribute_id"} & updates.keys():
            attribute_id = updates.get("user_defined_attribute_id", m.user_defined_attribute_id)
            if attribute_id is not None:
                attribute = await load_scoped_record(db, UserDefinedAttribute, attribute_id, model_id=model_id)
                if attribute is not None and (reason := measure_attribute_type_error(
                    updates.get("default_agg", m.default_agg), attribute.name, attribute.output_data_type,
                )):
                    raise HTTPException(status_code=422, detail=reason)
        old_name = m.name
        new_name = updates.get("name")
        if new_name and "display_name" not in updates and (not m.display_name or m.display_name == m.name):
            updates["display_name"] = new_name
        if "display_name" in updates and (updates["display_name"] is None or not str(updates["display_name"]).strip()):
            updates["display_name"] = new_name or m.name
        # The same body foreign keys create guards, guarded again on the PATCH
        # path. ``setattr(m, k, v)`` below writes every remaining key of
        # ``updates`` straight onto the row, so a field that is only checked in
        # create_measure is fully re-openable through PATCH.
        if "semi_additive_account_column_id" in updates:
            await ensure_ref_in_model(
                db,
                ModelColumn,
                ref_id=updates["semi_additive_account_column_id"],
                model_id=model_id,
                project_id=project_id,
                field_name="semi_additive_account_column_id",
                noun="a column in this model",
            )
        if "date_dimension_column_id" in updates:
            await ensure_ref_in_model(
                db,
                ModelColumn,
                ref_id=updates["date_dimension_column_id"],
                model_id=model_id,
                project_id=project_id,
                field_name="date_dimension_column_id",
                noun="a column in this model",
            )
        if "date_dimension_uda_id" in updates:
            await ensure_ref_in_model(
                db,
                UserDefinedAttribute,
                ref_id=updates["date_dimension_uda_id"],
                model_id=model_id,
                project_id=project_id,
                field_name="date_dimension_uda_id",
                noun="a user-defined attribute in this model",
            )
        # The default date dimension has one backing. Choosing a column
        # replaces a stored attribute and the reverse.
        if updates.get("date_dimension_column_id") is not None:
            updates.setdefault("date_dimension_uda_id", None)
        elif updates.get("date_dimension_uda_id") is not None:
            updates.setdefault("date_dimension_column_id", None)
        _default_date_touched = bool(
            (_DEFAULT_DATE_FIELDS | {"semi_additive_behavior"}) & updates.keys()
        )
        if not is_time_variant(m) and (_default_date_touched or source_touched):
            _new_date_col = updates.get(
                "date_dimension_column_id", m.date_dimension_column_id
            )
            _new_date_uda = updates.get(
                "date_dimension_uda_id", m.date_dimension_uda_id
            )
            _date_changed = (
                _new_date_col != m.date_dimension_column_id
                or _new_date_uda != m.date_dimension_uda_id
            )
            await _check_default_date(
                db, model_id,
                measure_name=updates.get("name") or m.name,
                source_column_id=m.source_column_id,
                user_defined_attribute_id=updates.get(
                    "user_defined_attribute_id", m.user_defined_attribute_id
                ),
                semi_additive_behavior=(
                    updates.get("semi_additive_behavior", m.semi_additive_behavior)
                    if _default_date_touched else None
                ),
                column_id=_new_date_col,
                uda_id=_new_date_uda,
                # A stored choice is re-judged only when it or the measure's
                # source changes; an unrelated edit does not reopen it.
                validate_choice=_date_changed or source_touched,
            )
            if _date_changed:
                # Clearing or changing the date is accepted. When time
                # variants work from it, the modeller confirms what happens to
                # them first (the same confirm step as a guarded delete).
                from src.dependencies.guard import confirm_impact_change
                _date_warning = await date_change_warning(
                    db, model_id, base=m,
                    new_column_id=_new_date_col, new_uda_id=_new_date_uda, base_updates=updates,
                )
                if _date_warning:
                    confirm_impact_change(
                        request,
                        (current_user.tenant_id, str(project_id), str(model_id), "measures", str(measure_id),
                         str(_new_date_col), str(_new_date_uda)),
                        _date_warning["message"],
                        affected_variants=_date_warning["variants"],
                    )
        if "cross_model_source_measure_id" in updates:
            # Scope is the MERGED source model — a PATCH may re-point the
            # measure without re-sending the model (or vice versa), so reading
            # only ``updates`` would validate against the wrong model. The
            # merged model id is either the value proven in-project before locking,
            # or a value already proven when it was persisted.
            # ``MeasureUpdate._check_cross_model_ref_update`` pairs the two
            # fields inside one payload, so when the measure id is present and
            # non-null the model id is too; the persisted fallback is what keeps
            # this correct if that pairing is ever relaxed. A null measure id
            # short-circuits in the helper before the model id is read.
            effective_source_model_id = updates.get(
                "cross_model_source_model_id", m.cross_model_source_model_id
            )
            await ensure_ref_in_model(
                db,
                Measure,
                ref_id=updates["cross_model_source_measure_id"],
                model_id=effective_source_model_id,
                project_id=project_id,
                field_name="cross_model_source_measure_id",
                noun="a measure in the referenced source model",
            )
        # Bug-6224: a re-pointed hierarchy_id must also belong to this model.
        if "hierarchy_id" in updates:
            await _validate_hierarchy_in_model(db, model_id, updates["hierarchy_id"], project_id=project_id)
        if "name" in updates and new_name != old_name:
            try:
                await propagate_measure_renames(
                    db, model_id, {m.id: (old_name, new_name)}
                )
            except UnsafeMeasureRename as exc:
                await db.rollback()
                identity = current_user.email or current_user.user_id
                visible = await visible_saved_query_ids(
                    db, model_id, current_user, saved_query_visibility_candidates(exc.references, identity),
                )
                raise HTTPException(
                    status_code=409,
                    detail=exc.detail_for(identity, visible_saved_queries=visible),
                ) from exc
        non_additive_declared = (
            raw["is_additive"] is False if "is_additive" in raw else declares_non_additive(m)
        )
        for k, v in updates.items():
            setattr(m, k, v)
        # Keep the declaration even while the current shape independently
        # prevents addition. A later eligible aggregation still has to honor it.
        m.non_additive_declared = True if non_additive_declared else None
        m.is_additive = derive_is_additive(
            default_agg=m.default_agg,
            measure_type=m.measure_type,
            variant_kind=m.variant_kind,
            semi_additive_behavior=getattr(
                m, "semi_additive_behavior", None
            ),
            cross_model_source_model_id=getattr(m, "cross_model_source_model_id", None),
            cross_model_source_measure_id=getattr(m, "cross_model_source_measure_id", None),
            declared=not non_additive_declared,
        )
        if source_touched and not is_derived(m):
            if previous_drill_table != await _intrinsic_drill_table_id(db, m):
                # The old projection and join path describe a different grain.
                # Keep the modeller's independent page-size setting.
                affected_measures = select(Measure.id).where(
                    Measure.model_id == model_id, Measure.variant_of_measure_id == m.id,
                )
                await db.execute(
                    update(DrillThroughSet)
                    .where(
                        (DrillThroughSet.measure_id == m.id)
                        | DrillThroughSet.measure_id.in_(affected_measures)
                    )
                    .values(source_table_id=None, detail_columns=None,
                            joined_dimension_ids=None, source_join_path=None)
                )
        if not is_time_variant(m) and _VARIANT_CASCADE_FIELDS & raw.keys():
            cascade_vals: dict = {}
            if source_touched:
                cascade_vals["source_column_id"] = m.source_column_id
                cascade_vals["user_defined_attribute_id"] = m.user_defined_attribute_id
            for field in _VARIANT_SNAPSHOT_FIELDS & raw.keys():
                cascade_vals[field] = getattr(m, field)
            if _DEFAULT_DATE_FIELDS & raw.keys():
                cascade_vals["date_dimension_column_id"] = m.date_dimension_column_id
                cascade_vals["date_dimension_uda_id"] = m.date_dimension_uda_id
            # Bug-8257: the cascade targets are VARIANT rows, and a variant is
            # non-additive across periods by construction (rule 2 of
            # ``derive_is_additive``) — stacking PY/YTD/trailing values across
            # periods double-counts even when the base aggregation is a plain
            # sum. Copying the base's flag verbatim would write a True onto
            # every variant of an additive base. Derive with the variant's own
            # nature instead. Also fires when only ``default_agg`` cascaded, so
            # the variant's flag cannot be left describing the old aggregation.
            if "is_additive" in cascade_vals or "default_agg" in cascade_vals:
                cascade_vals["is_additive"] = derive_is_additive(
                    default_agg=m.default_agg,
                    measure_type=m.measure_type,
                    variant_kind="__variant__",
                    # Deep-review R6 finding 6: passed deliberately, not
                    # because it can change the answer -- ``variant_kind``
                    # already forces False on its own, so this argument is
                    # inert TODAY. It is here so that every call site of
                    # ``derive_is_additive`` supplies the full shape: a
                    # future rule ordered BEFORE the variant rule would
                    # otherwise silently read None here and this cascade
                    # would drift from the other three producers.
                    semi_additive_behavior=getattr(
                        m, "semi_additive_behavior", None
                    ),
                    cross_model_source_model_id=getattr(m, "cross_model_source_model_id", None),
                    cross_model_source_measure_id=getattr(m, "cross_model_source_measure_id", None),
                    declared=m.is_additive,
                )
            if cascade_vals:
                # Revalidation must see the new source even if the date check
                # already loaded these variant rows into the session.
                await db.execute(
                    update(Measure)
                    .where(Measure.variant_of_measure_id == m.id)
                    .values(**cascade_vals)
                )
        # F-016-02: re-resolve the calendar snapshot when the calendar binding
        # of a base measure changes (hierarchy re-pointed or calendar alias
        # changed). The architecture mandates the snapshot is re-resolved on
        # edit; cascade the fresh snapshot to every variant of this base.
        if not is_time_variant(m) and _CALENDAR_FIELDS & raw.keys():
            new_cal_id, new_date_col_id = await _resolve_variant_calendar_snapshot(
                db, model_id, getattr(m, "hierarchy_id", None), project_id=project_id,
            )
            await db.execute(
                Measure.__table__.update()
                .where(Measure.variant_of_measure_id == m.id)
                .values(
                    resolved_calendar_id=new_cal_id,
                    resolved_date_col_id=new_date_col_id,
                )
            )
        try:
            if revalidate:
                await db.flush()
                if updates.get("cross_model_source_measure_id") is not None:
                    reason = await cross_model_source_reason(
                        db, project_id, m.cross_model_source_model_id, m.cross_model_source_measure_id,
                        authoring=True,
                    )
                    if reason:
                        raise HTTPException(status_code=422, detail=reason)
                # Draft verdicts propagate to dependents. Aggregates still serve the deployed version.
                for affected_id in (model_id, *sorted(homes, key=str)):
                    await revalidate_model(affected_id, db, aggregates=False)
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            if any(name in str(exc) for name in ("measures_model_id_name_key", "uq_measures_model_name_folded")):
                raise HTTPException(
                    status_code=409,
                    detail=f"A measure named '{updates.get('name', m.name)}' already exists in this model.",
                )
            raise
        await db.refresh(m)
        return await _build_response(db, m, project_id=project_id)


@router.delete(
    "/{measure_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_measure(
    project_id: UUID,
    model_id: UUID,
    measure_id: UUID,
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        await delete_measure_in_session(db, project_id, model_id, measure_id, request, current_user)
        await db.commit()


async def delete_measure_in_session(
    db, project_id: UUID, model_id: UUID, measure_id: UUID, request: Request, current_user: CurrentUser,
    *, impact_approval: DeleteImpactApproval | None = None,
) -> None:
    """Apply in the caller's model-scoped transaction, with its definition lock held."""
    from src.api.personas import strip_id_from_personas

    m = (await db.execute(scoped_select(Measure, model_id=model_id, project_id=project_id).where(Measure.id == measure_id))).scalar_one_or_none()
    if m is None:
        raise HTTPException(status_code=404, detail="Measure not found")

    from src.dependencies.guard import assert_no_typed_program_references

    await assert_no_typed_program_references(
        db,
        project_id=project_id,
        model_id=model_id,
        measure_ids=[measure_id],
        operation="delete a measure",
    )

    # Bug-7787 Phase 3: impact guard — block or require acknowledgement
    # before proceeding with the delete.
    from src.dependencies.guard import evaluate_delete_impact

    await evaluate_delete_impact(
        db, current_user.tenant_id, project_id, model_id,
        "measure", measure_id, request=request, approval=impact_approval,
    )
    # F-015-17: variant rows are removed by the variant_of_measure_id
    # CASCADE FK when the base is deleted, but the DB cascade does not
    # touch persona allow-lists. Enumerate the cascade-deleted variant ids
    # and strip each from personas first, so deleting a base never leaves
    # dangling variant UUIDs inside included_measure_ids (which would then
    # silently shrink filtered allow-lists and travel in export/import).
    variant_id_rows = await db.execute(
        select(Measure.id).where(Measure.variant_of_measure_id == measure_id)
    )
    cascade_ids = [measure_id, *variant_id_rows.scalars().all()]
    for obj_id in cascade_ids:
        await strip_id_from_personas(
            db, actor_email=current_user.email, model_id=model_id, object_id=obj_id, object_class="measure"
        )
        # Soft-referencing translation/preference rows have no FK back to
        # the measure and would otherwise linger forever (F-029-15).
        await purge_entity_soft_references(db, model_id=model_id, entity_id=obj_id)
    program_id = getattr(m, "semantic_program_id", None)
    await db.delete(m)
    await db.flush()
    if program_id is not None:
        # Lane 4: the program row belongs to this composite measure alone.
        from shared.db.models import ProjectCrossModelRecipe

        program = await load_scoped_record(db, ProjectCrossModelRecipe, program_id, project_id=project_id)
        if program is not None:
            await db.delete(program)
            await db.flush()
    await revalidate_model(model_id, db, aggregates=False)


# ---------------------------------------------------------------------------
# Available variants — drives the pivot's "fx+" popover (Phase 6.B / B8).
# ---------------------------------------------------------------------------

async def _variant_base_checks(
    db, base: Measure, *, variant_name: str | None = None,
) -> tuple[str | None, tuple[str, ...]]:
    if reason := variant_base_error(variant_name, base):
        return reason, ()
    structure = await _load_model_structure(base.model_id, db)
    if reason := validate_measure(base, structure):
        return f"Base measure '{base.name}' is invalid: {reason}", ()
    return calculated_variant_error(base, structure), calculated_variant_statistics(base, structure)


async def _check_variant_eligibility(
    db, model_id: UUID, variant_kind: str, variant_of_measure_id: UUID | None,
    *, override_hierarchy_id: UUID | None = None,
    variant_name: str | None = None,
) -> str | None:
    """Return an error string if the variant is ineligible, or None if OK.

    Every variant works from its base measure's default date dimension, so the
    base must have one. An explicitly named hierarchy must be built on that
    date. A kind that refers to a unit needs that unit on a time hierarchy
    built on the date.
    """
    if variant_of_measure_id is None:
        return "variant_of_measure_id is required for variant measures."
    base = await load_scoped_record(db, Measure, variant_of_measure_id, model_id=model_id)
    if base is None:
        return "Base measure not found in this model."
    if is_time_variant(base):
        return "Cannot create a variant of a variant measure."
    reason, statistics = await _variant_base_checks(db, base, variant_name=variant_name)
    if reason or (reason := calculated_statistic_error(variant_kind, statistics)):
        return reason
    return await variant_eligibility_reason(
        db, model_id, base=base, kind=variant_kind,
        hierarchy_id=override_hierarchy_id, variant_name=variant_name,
    )


@router.get(
    "/{measure_id}/rename-impact",
    response_model=MeasureRenameImpactResponse,
    dependencies=[require_role("modeler")],
)
async def measure_rename_impact(
    project_id: UUID,
    model_id: UUID,
    measure_id: UUID,
    new_name: str = Query(
        min_length=1,
        description="The candidate new measure name.",
    ),
    current_user: CurrentUser = Depends(get_current_user),
) -> MeasureRenameImpactResponse:
    """Preview what renaming this measure would change.

    The KPI DSL binds measures by NAME, so a rename silently orphans every KPI
    expression that referenced the old one unless the cascade rewrites it. The
    cascade exists (``propagate_measure_renames``); what was missing is the
    modeller's ability to SEE the affected KPIs before committing. This endpoint
    answers exactly that, from the SAME enumeration the rename itself runs, so
    the preview can never disagree with what the PATCH does.

    Read-only: nothing is written and no row lock is taken.
    """
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        measure = await _draft_measure_or_404(db, project_id, model_id, measure_id)

        try:
            candidate = normalize_measure_name(new_name)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        _updates, _coverage, _unsafe, plan = await plan_measure_renames(
            db, model_id, {measure.id: (measure.name, candidate)},
            for_update=False,
        )
        identity = current_user.email or current_user.user_id
        visible_saved_queries = await visible_saved_query_ids(
            db, model_id, current_user,
            saved_query_visibility_candidates([*plan.rewrites, *plan.blockers], identity),
        )
        plan = plan.for_viewer(identity, visible_saved_queries=visible_saved_queries)
        return MeasureRenameImpactResponse(
            measure_id=measure.id,
            current_name=measure.name,
            new_name=candidate,
            safe=plan.safe,
            rewrites=[
                MeasureRenameImpactItem(
                    consumer_type=item.consumer_type,
                    consumer_id=item.consumer_id,
                    consumer_name=item.consumer_name,
                    field=item.field,
                )
                for item in plan.rewrites
            ],
            blockers=[
                MeasureRenameImpactItem(
                    consumer_type=item.consumer_type,
                    consumer_id=item.consumer_id,
                    consumer_name=item.consumer_name,
                    field=item.field,
                )
                for item in plan.blockers
            ],
        )

    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.get("/{measure_id}/available-variants", dependencies=[require_role("modeler")])
async def list_available_variants(
    project_id: UUID,
    model_id: UUID,
    measure_id: UUID,
    persona_id: UUID | None = Query(default=None),
    hierarchy_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> dict:
    """Per-variant eligibility table for a base measure.

    Returns the 14 canonical kinds in catalog order, each annotated with
    ``eligible``, a human-readable ``reason`` when ineligible, and
    ``existing_measure_id`` when a variant row already exists for this
    base (so the client can disable the entry and link to it).

    Variant rows themselves (``variant_kind is not None``) return an empty
    list — a variant of a variant is not permitted.
    """
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        governed = await _measure_catalogue(
            db, current_user, project_id, model_id, measure_id,
            persona_id=persona_id, query_scope=query_scope,
        )
        if governed is None:
            measure = await _draft_measure_or_404(db, project_id, model_id, measure_id)
        else:
            catalogue, surface = governed
            key = str(measure_id)
            measure = snapshot_orm_rows(Measure, {key: catalogue.rows[key]})[0]

        if is_time_variant(measure):
            return {"variants": []}

        if governed is None:
            await _validate_hierarchy_in_model(db, model_id, hierarchy_id, project_id=project_id)
            existing_rows = await db.execute(
                select(Measure.id, Measure.variant_kind).where(Measure.variant_of_measure_id == measure_id)
            )
            existing_by_kind = {kind: str(mid) for mid, kind in existing_rows.all() if kind}
            date_reason, statistics = await _variant_base_checks(db, measure)
            units = set()
            if date_reason is None:
                date_reason = await variant_date_reason(db, model_id, base=measure, hierarchy_id=hierarchy_id)
                if date_reason is None:
                    units = await period_units_on_date(db, model_id, measure)
        else:
            statistics = ()
            visible_measures = set(surface["measures"])
            existing_by_kind = {
                row["variant_kind"]: mid for mid, row in catalogue.rows.items()
                if mid in visible_measures and row.get("variant_kind")
                and str(row.get("variant_of_measure_id")) == key
            }
            visible_hierarchies = set(surface["hierarchies"])
            hierarchies = {
                hid: row for hid, row in index_snapshot_rows(catalogue.snapshot, "hierarchies").items()
                if hid in visible_hierarchies
            }
            if hierarchy_id is not None and str(hierarchy_id) not in hierarchies:
                raise HTTPException(status_code=404, detail="Hierarchy not found")
            units = await period_units_on_date(
                db, model_id, measure, snapshot=catalogue.snapshot, hierarchies=hierarchies,
            )
            date_reason = await variant_date_reason(
                db, model_id, base=measure, hierarchy_id=hierarchy_id,
                snapshot=catalogue.snapshot, hierarchies=hierarchies,
            )

            if not date_reason and is_calculated(measure):
                # Resolve dependencies only inside the pinned snapshot. Never
                # disclose restricted helper names in the eligibility response.
                structure = snapshot_measure_structure(catalogue.snapshot)
                date_reason = calculated_variant_error(measure, structure)
                statistics = calculated_variant_statistics(measure, structure)

        base_name = measure.name
        base_display = measure.display_name or measure.name

        variants = []
        for kind in CANONICAL_TIME_VARIANT_ORDER:
            reason = date_reason or calculated_statistic_error(kind, statistics) or variant_kind_reason(
                kind,
                measure_name=measure.name,
                units=units,
                semi_additive_behavior=getattr(measure, "semi_additive_behavior", None),
                base_aggregation=getattr(measure, "default_agg", None),
            )
            existing_id = existing_by_kind.get(kind)
            variants.append({
                "kind": kind,
                "eligible": reason is None,
                "reason": reason,
                "suggested_name": f"{base_name}_{kind}",
                # F-015-22: human-readable label, not the raw kind token, so
                # the BI catalog shows "Revenue (YTD Prior Year)" rather than
                # "Revenue (ytd_prior_year)".
                "suggested_display_name": f"{base_display} ({variant_display_label(kind)})",
                "existing_measure_id": existing_id,
            })
        return {"variants": variants}


# ---------------------------------------------------------------------------
# Drill-through set curation (Phase 8.A)
# ---------------------------------------------------------------------------


async def _draft_measure_or_404(db, project_id: UUID, model_id: UUID, measure_id: UUID) -> Measure:
    measure = (await db.execute(
        scoped_select(Measure, model_id=model_id, project_id=project_id).where(Measure.id == measure_id)
    )).scalar_one_or_none()
    if measure is None:
        raise HTTPException(status_code=404, detail="Measure not found")
    return measure


def _require_drill_curation_measure(measure) -> None:
    if is_calculated(measure):
        raise HTTPException(status_code=404, detail="Measure not found")
    if is_derived(measure):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "DRILL_COMPOSITE_HAS_NO_ROWS",
                "message": "A composite measure has no detail rows of its own to curate.",
            },
        )


async def _load_drill_through_set_or_404(
    db, project_id: UUID, model_id: UUID, measure_id: UUID,
    *,
    create_if_missing: bool = True,
) -> tuple[Measure, DrillThroughSet]:
    measure = await _draft_measure_or_404(db, project_id, model_id, measure_id)
    _require_drill_curation_measure(measure)
    drill = (await db.execute(
        select(DrillThroughSet).where(DrillThroughSet.measure_id == measure_id)
    )).scalar_one_or_none()
    if drill is None:
        if create_if_missing:
            drill = DrillThroughSet(measure_id=measure.id)
            db.add(drill)
        else:
            # Reading an implicit set must not create a draft row.
            now = datetime.now(timezone.utc)
            drill = DrillThroughSet(id=uuid4(), measure_id=measure.id, created_at=now, updated_at=now)
    return measure, drill


async def _intrinsic_drill_table_id(db, measure: Measure) -> UUID | None:
    return await default_date_measure_table_id(
        db, source_column_id=measure.source_column_id,
        user_defined_attribute_id=measure.user_defined_attribute_id,
    )


async def _drill_model_table(db, project_id: UUID, model_id: UUID, table_id: UUID) -> ModelTable | None:
    return (await db.execute(
        scoped_select(ModelTable, model_id=model_id, project_id=project_id).where(ModelTable.id == table_id)
    )).scalar_one_or_none()


async def _validate_detail_columns(
    db, detail_columns: list[UUID], effective_table_id: UUID | None, project_id: UUID, model_id: UUID,
) -> None:
    if not detail_columns:
        return
    if effective_table_id is None:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "DRILL_NO_SOURCE_TABLE",
                "message": "Cannot validate detail_columns — measure has no resolvable source table.",
            },
        )
    result = await db.execute(
        scoped_select(ModelColumn, model_id=model_id, project_id=project_id)
        .where(ModelColumn.id.in_(detail_columns), ModelColumn.model_table_id == effective_table_id)
        .with_only_columns(ModelColumn.id)
    )
    found = {row for row in result.scalars().all()}
    missing = [cid for cid in detail_columns if cid not in found]
    if missing:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "DRILL_DETAIL_COLUMN_OFF_TABLE",
                "message": (
                    "detail_columns must all reference columns on the effective source table."
                ),
                "invalid_ids": [str(cid) for cid in missing],
            },
        )

    # Bug-5933 (F-019-02): belonging to the effective table is necessary but
    # not sufficient — query-router's drill builder can only project model
    # DIMENSION names in its semantic SQL (`FROM "<model slug>"`); a physical
    # column with no Dimension defined over it raises
    # DRILL_DETAIL_COLUMN_NOT_PROJECTABLE at drill time. Reject the same
    # columns here, at save time, so the curation contract matches the
    # runtime contract instead of failing later for the analyst.
    dim_result = await db.execute(
        select(Dimension.source_column_id).where(
            Dimension.model_id == model_id,
            Dimension.source_column_id.in_(detail_columns),
        )
    )
    projectable = {row for row in dim_result.scalars().all()}
    not_projectable = [cid for cid in detail_columns if cid not in projectable]
    if not_projectable:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "DRILL_DETAIL_COLUMN_NOT_PROJECTABLE",
                "message": (
                    "detail_columns must each have a dimension defined over "
                    "them so query-router can project them through the "
                    "semantic layer. Create a dimension for each column, or "
                    "remove it from the selection."
                ),
                "invalid_ids": [str(cid) for cid in not_projectable],
            },
        )


async def _validate_joined_dimensions(
    db, dimension_ids: list[UUID], project_id: UUID, model_id: UUID, value_table_id: UUID | None,
) -> None:
    if not dimension_ids:
        return
    dims = (await db.execute(
        scoped_select(Dimension, model_id=model_id, project_id=project_id)
        .where(Dimension.id.in_(dimension_ids))
    )).scalars().all()
    missing = set(dimension_ids) - {d.id for d in dims}
    if missing:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "DRILL_DIMENSION_NOT_IN_MODEL",
                "message": "joined_dimension_ids must all belong to this model.",
                "invalid_ids": sorted(map(str, missing)),
            },
        )
    if value_table_id is None:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "DRILL_NO_SOURCE_TABLE",
                "message": "The measure needs a source table before joined dimensions can be configured.",
            },
        )
    columns = {}
    column_ids = {d.source_column_id for d in dims if d.source_column_id is not None}
    if column_ids:
        columns = {column.id: column for column in (await db.execute(
            scoped_select(ModelColumn, model_id=model_id, project_id=project_id)
            .where(ModelColumn.id.in_(column_ids))
        )).scalars().all()}
    attributes = {}
    attribute_ids = {d.user_defined_attribute_id for d in dims if d.user_defined_attribute_id is not None}
    if attribute_ids:
        attributes = {attribute.id: attribute for attribute in (await db.execute(
            scoped_select(UserDefinedAttribute, model_id=model_id, project_id=project_id)
            .where(UserDefinedAttribute.id.in_(attribute_ids))
        )).scalars().all()}
    joins = (await db.execute(
        scoped_select(Join, model_id=model_id, project_id=project_id)
    )).scalars().all()
    unsafe = [
        str(d.id) for d in dims
        if not drill_dimension_keeps_rows(d, value_table_id, columns, attributes, joins)
    ]
    if unsafe:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "DRILL_DIMENSION_MULTIPLIES_MEASURE",
                "message": (
                    "Each joined dimension needs a unique path that keeps one row per measure value. "
                    "Use joins declared many-to-one from the measure's table, or one-to-one."
                ),
                "invalid_ids": unsafe,
            },
        )


def _published_drill_through_set(
    catalogue: DeployedFamily, surface: dict, measure_id: UUID,
) -> tuple[DrillThroughSetResponse, dict[UUID, list[Dimension]]]:
    measure = catalogue.rows[str(measure_id)]
    _require_drill_curation_measure(measure)
    drill = next(
        (row for row in catalogue.snapshot.get("drill_through_sets") or []
         if str(row["measure_id"]) == str(measure_id)),
        None,
    )
    if drill is None:
        drill = {"id": uuid4(), "measure_id": measure_id}
    payload = dict(drill)
    by_column = {}
    admitted = set(surface["dimensions"])
    if payload.get("detail_columns") is not None:
        dimensions = snapshot_orm_rows(Dimension, {
            key: row for key, row in index_snapshot_rows(catalogue.snapshot, "dimensions").items()
            if key in admitted
        })
        by_column = drill_dimensions_by_column(dimensions)
        admitted_columns = {str(column_id) for column_id in by_column}
        payload["detail_columns"] = [
            value for value in payload["detail_columns"] if str(value) in admitted_columns
        ]
    if payload.get("joined_dimension_ids") is not None:
        payload["joined_dimension_ids"] = [
            value for value in payload["joined_dimension_ids"] if str(value) in admitted
        ]
    return DrillThroughSetResponse.model_validate({
        **payload, "created_at": catalogue.published_at, "updated_at": catalogue.published_at,
    }), by_column


def _published_measure_table(catalogue: DeployedFamily, measure: dict) -> str | None:
    if measure.get("source_column_id"):
        columns = index_snapshot_rows(catalogue.snapshot, "columns")
        return columns.get(str(measure["source_column_id"]), {}).get("model_table_id")
    if measure.get("user_defined_attribute_id"):
        attributes = index_snapshot_rows(catalogue.snapshot, "user_defined_attributes")
        return attributes.get(str(measure["user_defined_attribute_id"]), {}).get("table_id")
    return None


@router.get(
    "/{measure_id}/drill-through-set",
    response_model=DrillThroughSetResponse,
    dependencies=[require_role("modeler")],
)
async def get_drill_through_set(
    project_id: UUID,
    model_id: UUID,
    measure_id: UUID,
    persona_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> DrillThroughSetResponse:
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        governed = await _measure_catalogue(
            db, current_user, project_id, model_id, measure_id,
            persona_id=persona_id, query_scope=query_scope,
        )
        if governed is not None:
            drill, _ = _published_drill_through_set(*governed, measure_id)
            return drill
        _, drill = await _load_drill_through_set_or_404(
            db, project_id, model_id, measure_id, create_if_missing=False,
        )
        return DrillThroughSetResponse.model_validate(drill)


@router.get(
    "/{measure_id}/drill-through-set/enriched",
    response_model=DrillThroughSetEnrichedResponse,
    dependencies=[require_role("modeler")],
)
async def get_drill_through_set_enriched(
    project_id: UUID,
    model_id: UUID,
    measure_id: UUID,
    persona_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> DrillThroughSetEnrichedResponse:
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        catalogue, surface = await _measure_catalogue(
            db, current_user, project_id, model_id, measure_id,
            persona_id=persona_id, query_scope=query_scope, deployed_only=True,
        )
        drill, by_column = _published_drill_through_set(catalogue, surface, measure_id)
        resolved_cols = [
            DrillThroughSetColumnInfo(
                id=col_id, name=by_column[col_id][0].name,
                display_name=by_column[col_id][0].display_name,
            )
            for col_id in drill.detail_columns or [] if col_id in by_column
        ]
        return DrillThroughSetEnrichedResponse(
            id=drill.id,
            measure_id=drill.measure_id,
            source_table_id=drill.source_table_id,
            detail_columns=resolved_cols,
            joined_dimension_ids=drill.joined_dimension_ids,
            row_limit_override=drill.row_limit_override,
            source_join_path=drill.source_join_path,
        )


@router.patch(
    "/{measure_id}/drill-through-set",
    response_model=DrillThroughSetResponse,
    dependencies=[require_role("modeler")],
)
async def update_drill_through_set(
    project_id: UUID,
    model_id: UUID,
    measure_id: UUID,
    body: DrillThroughSetUpdate,
    current_user: CurrentUser = Depends(get_current_user),
) -> DrillThroughSetResponse:
    """Update the measure's draft detail projection and any source override."""
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        measure, drill = await _load_drill_through_set_or_404(db, project_id, model_id, measure_id)
        updates = body.model_dump(exclude_unset=True)
        intrinsic_id = await _intrinsic_drill_table_id(db, measure)
        previous_source = drill.source_table_id or intrinsic_id
        source_id = updates.get("source_table_id", drill.source_table_id)
        if source_id is not None:
            await ensure_ref_in_model(
                db, ModelTable, ref_id=source_id, model_id=model_id, project_id=project_id,
                field_name="source_table_id", error_code="DRILL_SOURCE_TABLE_NOT_IN_MODEL",
            )
        drill.source_table_id = source_id if source_id != intrinsic_id else None
        effective_id = drill.source_table_id or intrinsic_id
        source_changed = effective_id != previous_source

        for field in ("detail_columns", "joined_dimension_ids", "source_join_path"):
            if field in updates:
                setattr(drill, field, [str(value) for value in updates[field] or []] or None)
            elif source_changed:
                setattr(drill, field, None)
        if "row_limit_override" in updates:
            drill.row_limit_override = updates["row_limit_override"]

        await _validate_detail_columns(
            db, [UUID(str(value)) for value in drill.detail_columns or []],
            effective_id, project_id, model_id,
        )
        await _validate_joined_dimensions(
            db, [UUID(str(value)) for value in drill.joined_dimension_ids or []],
            project_id, model_id, intrinsic_id,
        )
        if drill.source_join_path:
            await _validate_join_path(
                db, [UUID(str(value)) for value in drill.source_join_path], project_id, model_id,
                drill.source_table_id, intrinsic_id,
            )
        elif drill.source_table_id is not None:
            paths = await _eligible_drill_override_paths(
                db, model_id, drill.source_table_id, intrinsic_id,
            )
            if len(paths) != 1:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "DRILL_OVERRIDE_NO_JOIN_PATH",
                        "message": (
                            "Choose a join path to the measure's table that keeps one row per measure "
                            f"value. Found {len(paths)} eligible paths."
                        ),
                    },
                )
            drill.source_join_path = [str(join.id) for join in paths[0][0]]

        await db.commit()
        await db.refresh(drill)
        return DrillThroughSetResponse.model_validate(drill)


@router.delete(
    "/{measure_id}/drill-through-set",
    response_model=DrillThroughSetResponse,
    dependencies=[require_role("modeler")],
)
async def reset_drill_through_set(
    project_id: UUID,
    model_id: UUID,
    measure_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
) -> DrillThroughSetResponse:
    """Clear curation — the row itself is retained so the measure keeps its
    implicit drill-through. Curated fields reset to null (defaults resume).
    """
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        _, drill = await _load_drill_through_set_or_404(db, project_id, model_id, measure_id)
        drill.source_table_id = None
        drill.detail_columns = None
        drill.joined_dimension_ids = None
        drill.row_limit_override = None
        drill.source_join_path = None
        await db.commit()
        await db.refresh(drill)
        return DrillThroughSetResponse.model_validate(drill)


# ---------------------------------------------------------------------------
# Join-path resolver (Phase 8.A.4)
# ---------------------------------------------------------------------------


async def _enumerate_join_paths(
    db, model_id: UUID, source_table_id: UUID, fact_table_id: UUID, max_hops: int = 4,
    *, joins: list[Join] | None = None,
) -> list[list[Join]]:
    """BFS over the model's Join graph from ``source_table_id`` to
    ``fact_table_id``. Returns every simple path (no repeated tables)
    bounded at ``max_hops`` hops.
    """
    if source_table_id == fact_table_id:
        return [[]]
    if joins is None:
        rows = await db.execute(select(Join).where(Join.model_id == model_id))
        joins = list(rows.scalars().all())
    # Adjacency: table_id -> list[(neighbour_table_id, Join)]
    adj: dict[UUID, list[tuple[UUID, Join]]] = {}
    for j in joins:
        adj.setdefault(j.left_table_id, []).append((j.right_table_id, j))
        adj.setdefault(j.right_table_id, []).append((j.left_table_id, j))

    paths: list[list[Join]] = []

    def _dfs(node: UUID, visited_tables: set[UUID], visited_joins: set[UUID], trail: list[Join]):
        if len(trail) > max_hops:
            return
        if node == fact_table_id and trail:
            paths.append(list(trail))
            return
        for nxt, edge in adj.get(node, []):
            if nxt in visited_tables or edge.id in visited_joins:
                continue
            trail.append(edge)
            visited_tables.add(nxt)
            visited_joins.add(edge.id)
            _dfs(nxt, visited_tables, visited_joins, trail)
            trail.pop()
            visited_tables.discard(nxt)
            visited_joins.discard(edge.id)

    _dfs(source_table_id, {source_table_id}, set(), [])
    return paths


async def _eligible_drill_override_paths(
    db, model_id: UUID, source_table_id: UUID, value_table_id: UUID | None,
    *, joins: list[Join] | None = None,
) -> list[tuple[list[Join], str]]:
    if value_table_id is None:
        return []
    paths = await _enumerate_join_paths(db, model_id, source_table_id, value_table_id, joins=joins)
    eligible = []
    for path in paths:
        # Paths come from the override, so each left end must be its
        # predecessor's right end to follow the stored path contract.
        if path and (
            path[0].left_table_id != source_table_id
            or any(a.right_table_id != b.left_table_id for a, b in zip(path, path[1:]))
        ):
            continue
        cardinality = drill_override_cardinality(value_table_id, path)
        if cardinality in {"none", "many-to-one", "one-to-one"}:
            eligible.append((path, cardinality))
    return eligible


@router.get(
    "/{measure_id}/drill-through-set/join-paths",
    response_model=DrillJoinPathsResponse,
    dependencies=[require_role("modeler")],
)
async def list_drill_join_paths(
    project_id: UUID,
    model_id: UUID,
    measure_id: UUID,
    source_table_id: UUID,
    persona_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> DrillJoinPathsResponse:
    """Enumerate join paths from ``source_table_id`` back to the fact's base table.

    Used by the editor's source-table-override picker (Phase 8.A.4).
    """
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        governed = await _measure_catalogue(
            db, current_user, project_id, model_id, measure_id,
            persona_id=persona_id, query_scope=query_scope,
        )
        # Fact table = the measure's intrinsic source table, ignoring an override.
        if governed is None:
            measure = await _draft_measure_or_404(db, project_id, model_id, measure_id)
            _require_drill_curation_measure(measure)
            fact_table_id = await _intrinsic_drill_table_id(db, measure)
            source_in_model = await _drill_model_table(db, project_id, model_id, source_table_id) is not None
            joins = None
        else:
            catalogue, surface = governed
            measure_row = catalogue.rows[str(measure_id)]
            _require_drill_curation_measure(measure_row)
            published_fact = _published_measure_table(catalogue, measure_row)
            fact_table_id = UUID(str(published_fact)) if published_fact else None
            visible_tables = set()
            for family, table_key in (("columns", "model_table_id"), ("user_defined_attributes", "table_id")):
                allowed = set(surface[family])
                visible_tables.update(
                    str(row[table_key]) for row in catalogue.snapshot.get(family) or []
                    if str(row["id"]) in allowed
                )
            source_in_model = str(source_table_id) in visible_tables
            joins = snapshot_orm_rows(Join, {
                jid: row for jid, row in index_snapshot_rows(catalogue.snapshot, "joins").items()
                if str(row["left_table_id"]) in visible_tables and str(row["right_table_id"]) in visible_tables
            })
        if fact_table_id is None:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "DRILL_NO_SOURCE_TABLE",
                    "message": "Cannot enumerate join paths — the measure has no resolvable fact table.",
                },
            )
        # Verify the override candidate belongs to the model.
        if not source_in_model:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "DRILL_SOURCE_TABLE_NOT_IN_MODEL",
                    "message": "source_table_id must reference a table in this model.",
                },
            )
        paths = await _eligible_drill_override_paths(
            db, model_id, source_table_id, fact_table_id, joins=joins,
        )
        return DrillJoinPathsResponse(paths=[
            DrillJoinPath(
                hops=[
                    DrillJoinPathHop(
                        join_id=join.id, left_table_id=join.left_table_id, right_table_id=join.right_table_id,
                    )
                    for join in path
                ],
                cardinality_hint=cardinality,
            )
            for path, cardinality in paths
        ])


async def _validate_join_path(
    db,
    join_ids: list[UUID],
    project_id: UUID,
    model_id: UUID,
    source_table_id: UUID | None,
    fact_table_id: UUID | None,
) -> None:
    """Each id must be a Join in this model, and the chained edges must
    connect the override source end-to-end **in
    forward direction** (left_table_id -> right_table_id at each hop).

    Bug-6276: a contiguous chain is necessary but not sufficient. When
    ``fact_table_id`` is supplied the walk must also TERMINATE at the fact
    table, otherwise the path forms a valid chain that wanders off to some
    unrelated table and the drill can never join back to the fact.

    Bug-7267: the chain must also be directional. A join is defined as
    ``left_table_id -> right_table_id``; the drill SQL builder emits
    ``FROM left JOIN right ON left.col = right.col`` in that order. A
    reverse traversal (cursor matches ``right_table_id``) would produce
    a semantically incorrect join condition (wrong ON clause direction,
    inverted cardinality). Reject paths that require any reverse hop.
    """
    if source_table_id is None or fact_table_id is None:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "DRILL_NO_SOURCE_TABLE",
                "message": "A source join path requires an override and a measure source table.",
            },
        )
    rows = await db.execute(
        scoped_select(Join, model_id=model_id, project_id=project_id).where(Join.id.in_(join_ids))
    )
    joins = {j.id: j for j in rows.scalars().all()}
    missing = [jid for jid in join_ids if jid not in joins]
    if missing:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "DRILL_OVERRIDE_NO_JOIN_PATH",
                "message": "source_join_path references unknown joins.",
                "invalid_ids": [str(j) for j in missing],
            },
        )
    # Walk the chain starting at the override source table.
    cursor = source_table_id
    reversed_hops: list[str] = []
    for jid in join_ids:
        j = joins[jid]
        if j.left_table_id == cursor:
            cursor = j.right_table_id
        elif j.right_table_id == cursor:
            # Bug-7267: record the reverse traversal.
            reversed_hops.append(str(jid))
            cursor = j.left_table_id
        else:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "DRILL_OVERRIDE_NO_JOIN_PATH",
                    "message": (
                        "source_join_path is not a contiguous chain starting "
                        "at the source table."
                    ),
                },
            )
    # Bug-7267: reject paths with reverse-direction hops. The drill SQL
    # builder emits joins in the defined direction (left -> right); a
    # reversed hop would produce an incorrect ON condition and inverted
    # cardinality, yielding wrong drill results.
    if reversed_hops:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "DRILL_JOIN_PATH_WRONG_DIRECTION",
                "message": (
                    "source_join_path traverses one or more joins in reverse "
                    "direction (right-to-left), which would produce incorrect "
                    "drill SQL. Reverse the join definition or choose a "
                    "forward-only path."
                ),
                "reversed_join_ids": reversed_hops,
            },
        )
    # Bug-6276: the chain must land on the fact table, not merely be contiguous.
    if cursor != fact_table_id:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "DRILL_OVERRIDE_NO_JOIN_PATH",
                "message": (
                    "source_join_path must terminate at the measure's fact "
                    "table so the drill can join back to it."
                ),
            },
        )
    path = [joins[jid] for jid in join_ids]
    if drill_override_cardinality(fact_table_id, path) not in {
        "many-to-one", "one-to-one",
    }:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "DRILL_EXPANDING_OVERRIDE_MULTIPLIES_MEASURE",
                "message": "Choose a source join path that keeps one row per measure value.",
            },
        )
