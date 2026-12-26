"""The field surface a persona can query: proved fields, hierarchies and composites, with its process-local cache (Bug-10470: split out of ``routes``)."""
from __future__ import annotations

import asyncio
import time
import uuid
from collections import OrderedDict
from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlglot import exp

from shared.auth.project_access import load_authorized_model
from shared.config import settings as config_settings
from shared.recipes.schema import (
    SemanticProgramReferenceError, program_operand_model_ids, published_composite_program,
)
from shared.schemas.measure_kinds import default_aggregation, is_calculated, is_composite
from shared.type_family import resolve_source_scalar_type
from src.api.field_surface_groups import probe_sql
from src.api.field_surface_key import field_surface_key as _field_surface_key
from src.api.field_surface_build import FieldSurfaceBuild
from src.api.field_surface_build import count_check as _count_field_surface_check
from src.api.field_surface_build import current_build as _field_surface_build
from src.api.error_detail import client_bind_error_detail
from src.api.query_contracts import DeployedSnapshotConflict, FieldSurface
from src.api.query_contracts import FieldTargetAvailability
from src.api.query_contracts import JdbcCatalogueField, JdbcCatalogueFields
from src.ir.logical_query import BoundQuery
from src.ir.logical_query import SemanticBindingError
from src.ir.logical_query import UnsupportedComposedQueryError
from src.security import Principal
from src.semantic.fact_group_selection import is_virtual_row_count
from src.semantic.snapshot_resolver import DeployedShape, deployed_table_connectors


# Process-local catalogue acceleration (Bug-13188). The key carries every input
# of the governed build, read live before each lookup (``field_surface_key``),
# so a deployment, persona or policy edit is a new key on every replica without
# an invalidation message, and an entry is never served after its inputs
# change. Entries therefore have no lifetime; the least recently used one is
# dropped only to bound memory (``FIELD_SURFACE_CACHE_MAX_ENTRIES``). The
# deployed snapshot and policy tables remain durable authority, never this cache.
_field_surface_cache: OrderedDict[tuple[str, ...], FieldSurface] = OrderedDict()


# Bug-10098: one in-flight computation per field-surface key.
_field_surface_locks: dict[tuple[str, ...], asyncio.Lock] = {}


# Requests currently holding or waiting on each key's lock. The lock is
# dropped only when none is left, so a waiter never builds beside a newcomer.
_field_surface_lock_users: dict[tuple[str, ...], int] = {}


async def _field_surface_explain(*args, **kwargs):
    import src.api.query_explain as query_explain

    _count_field_surface_check()
    return await query_explain._handle_explain(*args, **kwargs)


def _field_surface_from_bound(bound: BoundQuery) -> FieldSurface:
    measures = [str(item.id) for item in bound.resolved_measures if getattr(item, "id", None)]
    dimensions = [str(item.id) for item in bound.resolved_dimensions if getattr(item, "id", None)]
    filter_rows = getattr(bound, "resolved_filter_dimensions_by_name", {}) or {}
    filter_names = {item.dimension_name for item in getattr(bound, "resolved_filters", []) or []}
    filter_names.update(getattr(bound, "where_referenced_dimensions", ()) or ())
    # A logical hierarchy level binds its key for execution. Only an
    # independently bound field can publish the key's physical or UDA identity.
    metadata_fields = [item for item in [*bound.resolved_measures, *bound.resolved_dimensions]
                       if not getattr(item, "is_hierarchy_level", False)]
    surface = FieldSurface(
        measures=measures, dimensions=dimensions, hierarchies=[],
        filter_dimensions=sorted({str(filter_rows[name].id) for name in filter_names
                                  if name in filter_rows and getattr(filter_rows[name], "id", None)}),
        measure_names=[str(item.name) for item in bound.resolved_measures],
        dimension_names=[str(item.name) for item in bound.resolved_dimensions],
        columns=sorted({str(item.source_column_id)
                        for item in metadata_fields if getattr(item, "source_column_id", None)}),
        user_defined_attributes=sorted({str(item.user_defined_attribute_id)
                        for item in metadata_fields if getattr(item, "user_defined_attribute_id", None)}),
    )
    evidence = getattr(bound, "source_evidence", None)
    surface._join_ids.update(getattr(evidence, "join_ids", None) or ())
    return surface


async def jdbc_catalogue_fields(
    db: AsyncSession, project_id: uuid.UUID, shape: DeployedShape, surface: FieldSurface,
) -> JdbcCatalogueFields:
    """Project JDBC column metadata for fields proved by the caller's bind."""
    udas = {str(row.get("id")): row for row in shape.user_defined_attribute_rows}
    table_connectors = await deployed_table_connectors(db, project_id, shape)

    def field_metadata(field: Any, *, measure: bool) -> JdbcCatalogueField:
        column = shape.columns_by_id.get(str(field.source_column_id), {})
        uda = udas.get(str(field.user_defined_attribute_id), {})
        data_type = getattr(field, "data_type", None) if measure else None
        if not measure:
            native_type = column.get("data_type") or uda.get("output_data_type")
            if native_type:
                connector = table_connectors.get(str(column.get("model_table_id")))
                data_type = resolve_source_scalar_type(native_type, connector)
        return JdbcCatalogueField(
            id=str(field.id),
            name=field.name,
            display_name=field.display_name,
            description=field.description,
            display_folder=field.display_folder,
            data_type=data_type,
            default_agg=default_aggregation(field) if measure else None,
            # The binder leaves measures of other models out of a row listing.
            is_star_column=not (measure and (
                is_composite(field) or getattr(field, "cross_model_source_measure_id", None)
            )),
            is_nullable=bool(column.get("is_nullable", True)),
            is_primary_key=not measure and bool(column.get("is_primary_key")),
        )

    dimensions, measures = set(surface.dimensions), set(surface.measures)
    return JdbcCatalogueFields(
        dimensions=[field_metadata(field, measure=False) for field in shape.dimensions
                    if str(field.id) in dimensions],
        measures=[field_metadata(field, measure=True) for field in shape.measures
                  if str(field.id) in measures],
    )


def pocket_output_source_columns(bound: BoundQuery) -> list[dict[str, str]]:
    """Physical output identities from the same governed star bind as pocket SQL."""
    from shared.schemas.measure_kinds import is_plain_physical_standard

    shape = getattr(bound, "deployed_shape", None)
    declared = getattr(shape, "columns_by_id", {}) or {}
    fields = [
        *((field, False) for field in bound.resolved_dimensions),
        *((field, True) for field in bound.resolved_measures),
    ]
    output_counts: dict[str, int] = {}
    for field, _ in fields:
        name = str(getattr(field, "name", "")).casefold()
        output_counts[name] = output_counts.get(name, 0) + 1
    result = []
    for field, is_measure in fields:
        source_id = getattr(field, "source_column_id", None)
        if (
            output_counts[str(getattr(field, "name", "")).casefold()] != 1
            or not getattr(field, "name", None)
            or source_id is None or str(source_id) not in declared
            or getattr(field, "expression", None)
            or getattr(field, "calc_expression", None)
            or getattr(field, "user_defined_attribute_id", None)
            or (is_measure and not is_plain_physical_standard(field))
        ):
            continue
        result.append({"output_name": str(field.name), "source_column_id": str(source_id)})
    return result


def _declared_target_surface(surface: FieldSurface, shape: Any) -> list[FieldTargetAvailability]:
    """Describe the declared targets for an authorized model editor.

    A raw attribute has a verdict only through a directly bound semantic field.
    No model field represents a draft-only/raw-only target: that is unknown,
    not permission to substitute an equally named field or walk an expression.
    """
    def value(row: Any, key: str) -> Any:
        return row.get(key) if isinstance(row, dict) else getattr(row, key, None)

    targets: list[FieldTargetAvailability] = []
    fields = [*(getattr(shape, "measures", []) or []), *(getattr(shape, "dimensions", []) or [])]
    for kind, rows, allowed in (
        ("measure", getattr(shape, "measures", []) or [], surface.measures),
        ("dimension", getattr(shape, "dimensions", []) or [], surface.dimensions),
        ("hierarchy", getattr(shape, "hierarchy_rows", []) or [], surface.hierarchies),
    ):
        for row in rows:
            target_id = str(value(row, "id") or "")
            if target_id:
                targets.append(FieldTargetAvailability(
                    kind=kind, id=target_id,
                    status="available" if target_id in allowed else "unavailable",
                    reason=None if target_id in allowed else "not_bindable_in_scope",
                ))
            if kind == "hierarchy":
                for level in value(row, "levels") or []:
                    level_id = str(value(level, "id") or "")
                    if level_id:
                        targets.append(FieldTargetAvailability(
                            kind="hierarchy_level", id=level_id,
                            status="available" if target_id in allowed else "unavailable",
                            reason=None if target_id in allowed else "hierarchy_not_bindable_in_scope",
                        ))
    for kind, rows, reference_key, table_key, allowed in (
        ("column", list((getattr(shape, "columns_by_id", {}) or {}).values()),
         "source_column_id", "model_table_id", surface.columns),
        ("user_defined_attribute", getattr(shape, "user_defined_attribute_rows", []) or [],
         "user_defined_attribute_id", "table_id", surface.user_defined_attributes),
    ):
        represented = {str(value(row, reference_key)) for row in fields if value(row, reference_key)}
        for row in rows:
            target_id = str(value(row, "id") or "")
            if not target_id:
                continue
            status = "available" if target_id in allowed else "unavailable" if target_id in represented else "unknown"
            targets.append(FieldTargetAvailability(
                kind=kind, id=target_id, table_id=str(value(row, table_key)) if value(row, table_key) else None,
                status=status, reason=None if status == "available" else
                "not_bindable_in_scope" if status == "unavailable" else "not_represented_by_served_semantic_field",
            ))
    for row in (getattr(shape, "tables_by_id", {}) or {}).values():
        target_id = str(value(row, "id") or "")
        statuses = [t.status for t in targets if t.table_id == target_id]
        status = ("available" if statuses and all(s == "available" for s in statuses) else
                  "partial" if "available" in statuses else
                  "unavailable" if statuses and all(s == "unavailable" for s in statuses) else "unknown")
        if target_id:
            targets.append(FieldTargetAvailability(
                kind="table", id=target_id, status=status,
                reason=None if status == "available" else "partial_served_surface" if status == "partial" else
                "not_bindable_in_scope" if status == "unavailable" else "not_represented_by_served_semantic_field",
            ))
    return targets


def _bound_target_surface(surface: FieldSurface, shape: DeployedShape) -> list[FieldTargetAvailability]:
    """Describe only targets admitted by the bind, with their deployed metadata."""
    targets = [
        FieldTargetAvailability(kind=kind, id=identity, status="available")
        for kind, identities in (
            ("measure", surface.measures),
            ("dimension", surface.dimensions),
            ("hierarchy", surface.hierarchies),
        )
        for identity in identities
    ]
    hierarchy_ids = set(surface.hierarchies)
    targets.extend(
        FieldTargetAvailability(kind="hierarchy_level", id=str(level["id"]), status="available")
        for row in (getattr(shape, "hierarchy_rows", None) or ())
        if str(row["id"]) in hierarchy_ids
        for level in row.get("levels") or ()
        if level.get("id")
    )
    attributes = {
        str(row["id"]): row for row in (getattr(shape, "user_defined_attribute_rows", None) or ())
    }
    table_ids: set[str] = set()
    for kind, identities, rows, table_key in (
        ("column", surface.columns, getattr(shape, "columns_by_id", None) or {}, "model_table_id"),
        ("user_defined_attribute", surface.user_defined_attributes, attributes, "table_id"),
    ):
        for identity in identities:
            table = rows.get(identity, {}).get(table_key)
            table_id = str(table) if table else None
            targets.append(FieldTargetAvailability(
                kind=kind, id=identity, table_id=table_id, status="available",
            ))
            if table_id:
                table_ids.add(table_id)
    targets.extend(
        FieldTargetAvailability(kind="table", id=identity, status="available")
        for identity in sorted(table_ids)
    )
    return targets


def _ai_bound_field_ids(bound: BoundQuery) -> list[str] | None:
    """IDs from this governed bind when every value-bearing field has tag lineage."""
    fields = list(bound.resolved_measures) + list(bound.resolved_dimensions)
    if not fields or any(
        getattr(field, "id", None) is None
        or getattr(field, "source_column_id", None) is None
        or getattr(field, "user_defined_attribute_id", None) is not None
        or is_calculated(field)
        for field in fields
    ):
        return None
    return [str(field.id) for field in fields]


def _field_source_column_ids(field: Any, shape: Any) -> set[str] | None:
    """Physical columns behind one bound model field, or None when unprovable."""
    if (is_calculated(field)
            or getattr(field, "calc_expression", None) is not None):
        return None
    columns: set[str] = set()
    uda_id = getattr(field, "user_defined_attribute_id", None)
    source_id = getattr(field, "source_column_id", None)
    if uda_id is not None:
        # UDA column refs are serialized with the deployed expression and
        # already own its physical dependency list for the CLS closure.
        if (source_id is not None or shape is None
                or not isinstance(getattr(shape, "user_defined_attribute_rows", None), list)
                or not isinstance(getattr(shape, "uda_column_ref_rows", None), list)
                or not isinstance(getattr(shape, "columns_by_id", None), dict)
                or any(not isinstance(row, dict) for row in shape.user_defined_attribute_rows)
                or any(not isinstance(row, dict) for row in shape.uda_column_ref_rows)):
            return None
        udas = [row for row in shape.user_defined_attribute_rows
                if str(row.get("id")) == str(uda_id)]
        if len(udas) != 1 or udas[0].get("table_id") is None:
            return None
        table_id = str(udas[0].get("table_id"))
        refs = [row for row in shape.uda_column_ref_rows
                if str(row.get("attribute_id")) == str(uda_id)]
        if not refs or any(
            ref.get("column_id") is None
            or not isinstance(shape.columns_by_id.get(str(ref.get("column_id"))), dict)
            or str(shape.columns_by_id[str(ref.get("column_id"))].get("id")) != str(ref.get("column_id"))
            or str(shape.columns_by_id[str(ref.get("column_id"))].get("model_table_id")) != table_id
            for ref in refs
        ):
            return None
        columns.update(str(ref["column_id"]) for ref in refs)
    elif source_id is not None:
        columns.add(str(source_id))
    else:
        return None
    return columns


def _complex_sql_source_column_ids(bound: BoundQuery) -> set[str] | None:
    """Bug-10457: lineage of a complex-SQL passthrough (window expressions,
    CTEs) from the names the binder's containment walk proved it reads.

    A name may be a model field (its own lineage) and/or a modelled physical
    column (every column with that name — a superset only makes disclosure
    stricter). Any name that maps to neither, or a star read, is unprovable.
    """
    reads = getattr(bound, "complex_sql_reads", None)
    shape = getattr(bound, "deployed_shape", None)
    if not reads or shape is None or not isinstance(getattr(shape, "columns_by_id", None), dict):
        return None
    fields_by_name: dict[str, list[Any]] = {}
    for field in list(getattr(shape, "measures", None) or []) + list(getattr(shape, "dimensions", None) or []):
        if getattr(field, "name", None):
            fields_by_name.setdefault(str(field.name).lower(), []).append(field)
    column_ids_by_name: dict[str, set[str]] = {}
    for column_id, row in shape.columns_by_id.items():
        if isinstance(row, dict) and row.get("column_name"):
            column_ids_by_name.setdefault(str(row["column_name"]).lower(), set()).add(str(column_id))
    columns: set[str] = set()
    for name in reads:
        fields = fields_by_name.get(name, [])
        physical = column_ids_by_name.get(name, set())
        if not fields and not physical:
            return None
        for field in fields:
            field_columns = _field_source_column_ids(field, shape)
            if field_columns is None:
                return None
            columns |= field_columns
        columns |= physical
    return columns


def _ai_bound_source_columns(bound: BoundQuery) -> list[dict[str, str]] | None:
    """Pin physical value lineage from the executed governed bind and snapshot."""
    # COUNT(*) reads no column value, so it neither proves nor refuses the
    # disclosure of the fields beside it. Alone it stays unproven.
    fields = [
        field for field in [*bound.resolved_measures, *bound.resolved_dimensions]
        if not is_virtual_row_count(field)
    ]
    shape = getattr(bound, "deployed_shape", None)
    if not fields:
        if not getattr(bound.logical_query, "has_complex_sql", False):
            return None
        complex_columns = _complex_sql_source_column_ids(bound)
        if not complex_columns:
            return None
        columns = complex_columns
    else:
        columns = set()
        for field in fields:
            field_columns = _field_source_column_ids(field, shape)
            if field_columns is None:
                return None
            columns |= field_columns
    model_id = str(bound.model.id)
    return [
        {"model_id": model_id, "column_id": column_id}
        for column_id in sorted(columns)
    ]


async def _composites_visible_on_field_surface(
    surface: FieldSurface,
    *,
    model: Any,
    shape: Any,
    db: AsyncSession,
    principal: Principal,
    current_user: Any,
    persona: Any,
    tenant_id: str,
    model_personas: dict[str, str] | None = None,
    fact_group_id: str | None = None,
    model_fact_groups: dict[str, str] | None = None,
    composite_operand_models: dict[str, list[str]] | None = None,
) -> FieldSurface:
    """Dry-run each home composite through its ordinary governed child bind."""
    composites = {
        str(measure.id): measure for measure in shape.measures
        if is_composite(measure)
    }
    if not composites:
        return surface
    from src.api.governed_query import bind_composition_fields
    from src.composition.semantic_program import (
        _canonical_operand_sql, prepare_selected_semantic_program,
    )

    kept_ids: list[str] = []
    kept_names: list[str] = []
    authorized_models = {str(model.id)}
    for measure_id, measure_name in zip(surface.measures, surface.measure_names, strict=True):
        measure = composites.get(measure_id)
        if measure is None:
            kept_ids.append(measure_id)
            kept_names.append(measure_name)
            continue
        try:
            body = _owner_api_query_contracts.ExecuteRequest(
                model_id=str(model.id),
                raw_query=_canonical_operand_sql(
                    model_slug=model.slug,
                    measure_name=measure.name,
                    aggregation=default_aggregation(measure),
                ),
                protocol="jdbc",
                persona_id=str(persona.id) if persona is not None else None,
                model_personas=model_personas or None,
                fact_group_id=fact_group_id, model_fact_groups=model_fact_groups,
                force_route="source",
            )
            logical = _owner_api_query_parameters._parse(body)
            await bind_composition_fields(model, [measure_name], db, persona=persona)
            selected = await _owner_semantic_ordinary_programs.resolve_ordinary_composite_measure_program(
                model.id, db, logical,
            )
            if selected is None:
                continue
            if composite_operand_models is not None:
                foreign_ids = program_operand_model_ids(selected.semantic_program) - {str(model.id)}
                # Expose only the selector identities, after the home bind and
                # each operand model's metadata entitlement. A child persona
                # or fact-group choice may still be needed to bind the measure.
                for operand_id in sorted(foreign_ids - authorized_models):
                    await load_authorized_model(
                        db, current_user, model_id=operand_id, project_id=model.project_id,
                    )
                    authorized_models.add(operand_id)
                if foreign_ids:
                    composite_operand_models[measure_id] = sorted(foreign_ids)
            await prepare_selected_semantic_program(
                selected, body, logical, db,
                principal=principal, current_user=current_user,
                service_scope_verified=True,
                user_identity=principal.user_identity,
                tenant_id=tenant_id,
            )
        except (HTTPException, SemanticBindingError) as exc:
            # Only a definite governed refusal withholds this composite. A
            # missing snapshot, policy failure or unavailable dependency is
            # not evidence for a smaller successful catalogue.
            if isinstance(exc, _owner_ir_logical_query.DeployedSnapshotUnavailableError):
                raise
            if isinstance(exc, HTTPException) and not (
                exc.status_code in {403, 404} or _is_plain_bind_refusal(exc)
            ):
                raise
            _owner_api_query_failure_log.logger.debug("Composite bind probe refused for model %s measure %s", model.id, measure_id, exc_info=True)
            continue
        kept_ids.append(measure_id)
        kept_names.append(measure_name)
    return surface.model_copy(update={"measures": kept_ids, "measure_names": kept_names})



async def _multi_fact_field_surface(
    *, model: Any, shape: Any, db: AsyncSession, principal: Principal,
    current_user: Any, persona: Any, include_hidden: bool,
    unbindable_field_ids: frozenset[str] = frozenset(),
    fact_group_id: str | None = None,
    model_fact_groups: dict[str, str] | None = None,
) -> FieldSurface:
    """Discover fields through persona-bound, non-executing projections.

    A whole-model star is not an executable query when fields belong to
    separate fact groups, when a composite has no physical source column, or
    when a table is joined to nothing. The deployed shape supplies candidates
    only; each returned identity comes from a governed bind. A model without
    fact groups is handled as one group that holds the whole model.

    ``unbindable_field_ids`` names fields the router refuses for every caller
    (an invalid user-defined attribute). They are never advertised.
    """
    from src.api.field_surface_groups import batched_field_surface

    return await batched_field_surface(
        model=model, shape=shape, db=db, principal=principal,
        current_user=current_user, persona=persona, include_hidden=include_hidden,
        unbindable_field_ids=unbindable_field_ids, fact_group_id=fact_group_id,
        model_fact_groups=model_fact_groups,
    )


async def _bound_hierarchy_ids(
    bound: BoundQuery,
    body: _owner_api_query_contracts.ExecuteRequest,
    db: AsyncSession,
    principal: Principal,
    persona_id: str | None,
    persona: Any | None,
) -> list[str]:
    """Bind each complete hierarchy projection over this caller's model.

    A star projection contains flat dimensions but does not expand hierarchy
    level aliases. Complete hierarchies are therefore proved through the same
    explain path as a client query; a partial or refused one is not advertised.
    """
    if getattr(bound, "deployed_shape", None) is None:
        return []
    from src.api.field_surface_hierarchies import bound_hierarchy_ids
    return await bound_hierarchy_ids(bound, body, db, principal, persona_id, persona)


def _parse_model_personas(values: list[str], *, label: str = "model_persona") -> dict[str, str]:
    """``["<model_id>:<persona_id>", ...]`` -> ``{model_id: persona_id}``."""
    parsed: dict[str, str] = {}
    for value in values:
        model_key, sep, persona_key = str(value).partition(":")
        if not sep or not model_key.strip() or not persona_key.strip():
            raise HTTPException(
                status_code=422,
                detail=f"{label} must be '<model_id>:<choice_id>'",
            )
        if label == "model_fact_group" and parsed.get(model_key.strip().casefold(), persona_key.strip()) != persona_key.strip():
            raise HTTPException(status_code=422, detail="Conflicting model fact-group choices")
        parsed[model_key.strip().casefold()] = persona_key.strip()
    return parsed


async def persona_field_surface(
    db: AsyncSession,
    *,
    current_user: Any,
    model: Any,
    persona: Any | None,
    model_persona: list[str] | None = None,
    fact_group_id: str | None = None,
    model_fact_groups: dict[str, str] | None = None,
    composite_operand_models: dict[str, list[str]] | None = None,
    include_declared_targets: bool = False,
) -> tuple[FieldSurface, bool]:
    """Count the governed checks of one build and log them once."""
    state = FieldSurfaceBuild()
    token = _field_surface_build.set(state)
    try:
        return await _persona_field_surface(
            db, current_user=current_user, model=model, persona=persona,
            model_persona=model_persona,
            fact_group_id=fact_group_id, model_fact_groups=model_fact_groups,
            composite_operand_models=composite_operand_models,
            include_declared_targets=include_declared_targets,
        )
    finally:
        _field_surface_build.reset(token)
        if state.built:
            _owner_api_query_failure_log.logger.info("Field surface build model=%s checks=%d elapsed_ms=%.1f",
                        model.id, state.checks, (time.monotonic() - state.started) * 1000)


async def _persona_field_surface(
    db: AsyncSession,
    *,
    current_user: Any,
    model: Any,
    persona: Any | None,
    model_persona: list[str] | None = None,
    fact_group_id: str | None = None,
    model_fact_groups: dict[str, str] | None = None,
    composite_operand_models: dict[str, list[str]] | None = None,
    include_declared_targets: bool = False,
) -> tuple[FieldSurface, bool]:
    """The fields the caller's persona can bind, from one governed star explain.

    The single owner of the per-persona field surface: the Excel/agent
    catalogue (``GET .../field-surface``) and the headless metadata listings
    (Bug-10288) both read it, so no listing decides visibility with a second
    hidden-column, allow-list or CLS check (pinned rules 1 and 3). The caller
    has already authorized ``model`` and resolved ``persona``. Returns the
    surface (a private copy) and whether it needs no live composite recheck.
    Proofs are cached only after current persona/CLS/RLS reads. Composite
    visibility is re-probed every time while a composite reads another model,
    under that model's own policy.
    """
    principal = Principal.from_current_user(current_user)
    # A caller cannot turn a business persona into a technical catalogue
    # with a request flag. Only the resolved persona owns that choice; a
    # caller without one is the model's default persona and sees visible
    # fields only, like the model service lists (Bug-11667).
    effective_include_hidden = persona_gate.persona_includes_hidden(persona)
    key_inputs = dict(
        current_user=current_user, model=model, persona=persona, principal=principal,
        include_hidden=effective_include_hidden,
        fact_group_id=fact_group_id, model_fact_groups=model_fact_groups,
    )
    key, shape = await _field_surface_key(db, **key_inputs)
    if shape is None and model.deployed_version_id is not None:
        raise DeployedSnapshotConflict()
    from src.semantic.snapshot_resolver import validate_requested_fact_group
    request_scope = _owner_api_query_contracts.ExecuteRequest(model_id=str(model.id), raw_query="", fact_group_id=fact_group_id,
                                   model_fact_groups=model_fact_groups)
    fact_group_id = request_scope.requested_group_for(str(model.id))
    try:
        validate_requested_fact_group(shape, fact_group_id, model_label=model.id)
    except SemanticBindingError as exc:
        raise HTTPException(status_code=422, detail=client_bind_error_detail(exc)) from exc
    has_composites = _has_composites(shape)

    async def with_composites(native: FieldSurface) -> FieldSurface:
        if has_composites:
            for measure in shape.measures:
                if is_composite(measure):
                    native.measures.append(str(measure.id))
                    native.measure_names.append(str(measure.name))
            native = await _composites_visible_on_field_surface(
                native, model=model, shape=shape, db=db,
                principal=principal, current_user=current_user,
                persona=persona, tenant_id=current_user.tenant_id,
                model_personas=_parse_model_personas(model_persona or []),
                fact_group_id=fact_group_id, model_fact_groups=model_fact_groups,
                composite_operand_models=composite_operand_models,
            )
        _describe_field_surface(native, shape, model, persona, fact_group_id)
        return native

    # The key covers the home model's deployed version, persona, policy and
    # principal. Composites that read only this model are covered too; the
    # request's persona choices per model are not in the key.
    covered = not has_composites or (not model_persona and _composites_read_only(shape, model.id))
    # A stored list says whether its composites are in it.
    entry = (*key, str(covered))
    # Bug-10098: the non-composite part is cached for every model. Concurrent
    # misses on one key wait for a single computation instead of each
    # re-probing every field.
    surface = _cached_field_surface(entry)
    if surface is None:
        lock = _field_surface_locks.setdefault(entry, asyncio.Lock())
        _field_surface_lock_users[entry] = _field_surface_lock_users.get(entry, 0) + 1
        try:
            async with lock:
                surface = _cached_field_surface(entry)
                if surface is None:
                    if (state := _field_surface_build.get()) is not None:
                        state.built = True
                    # Bug-10548: one build runs up to hundreds of governed
                    # probes over the same deployed version; each re-read that
                    # version's field-compatibility metadata (the deployed
                    # snapshot; aggregates are not read, Bug-10957), about half
                    # of a 12 s build. Share it for this build only, through the
                    # existing request-scoped memo (persona and security state
                    # are still read by every probe).
                    memo_token = _owner_api_field_compatibility.request_preparation_memo.set(
                        _owner_api_field_compatibility.request_preparation_memo.get() or {}
                    )
                    try:
                        surface = await _native_field_surface(
                            db, model=model, shape=shape, principal=principal,
                            current_user=current_user, persona=persona,
                            include_hidden=effective_include_hidden,
                            has_composites=has_composites,
                            fact_group_id=fact_group_id, model_fact_groups=model_fact_groups,
                        )
                        if covered:
                            surface = await with_composites(surface)
                    finally:
                        field_compat.request_preparation_memo.reset(memo_token)
                    # An input edited while the build ran may have reached
                    # some probes: such a result answers this request only.
                    if (await _field_surface_key(db, **key_inputs))[0] == key:
                        _store_field_surface(entry, surface)
        finally:
            users = _field_surface_lock_users.get(entry, 1) - 1
            if users > 0:
                _field_surface_lock_users[entry] = users
            else:
                _field_surface_lock_users.pop(entry, None)
                if _field_surface_locks.get(entry) is lock:
                    _field_surface_locks.pop(entry, None)
    if not covered:
        if (state := _field_surface_build.get()) is not None:
            state.built = True
        # Composite visibility also depends on the operand models' own
        # deployments and personas, which this key does not cover: re-probe.
        surface = await with_composites(surface)
    if include_declared_targets:
        # Editor-only declarations must never become part of a cache entry
        # that a later catalogue request can read.
        surface.targets = _declared_target_surface(surface, shape)
    return surface, covered


def _describe_field_surface(
    surface: FieldSurface, shape: DeployedShape, model: Any, persona: Any, fact_group_id: str | None,
) -> None:
    """Attach deployment metadata to fields already admitted by the bind."""
    surface.model_id = str(model.id)
    surface.deployed_version_id = str(model.deployed_version_id)
    surface.persona_id = str(persona.id) if persona else None
    surface.fact_group_id = fact_group_id
    surface.targets = _bound_target_surface(surface, shape)
    # Labels describe the identities already admitted by the governed bind.
    hierarchy_labels = {
        str(row["id"]): str(row["name"])
        for row in (getattr(shape, "hierarchy_rows", None) or [])
    }
    surface.hierarchy_names = [hierarchy_labels[identity] for identity in surface.hierarchies]

    # Describe only admitted identities; binding remains the visibility owner.
    from src.semantic.binder import _is_semantic_object_hidden

    for family in ("measures", "dimensions"):
        admitted = set(getattr(surface, family))
        setattr(surface, f"hidden_{family}", [
            str(field.id) for field in (getattr(shape, family, []) or [])
            if str(field.id) in admitted and (
                bool(getattr(field, "is_hidden", False))
                or _is_semantic_object_hidden(field, getattr(shape, "hidden_column_ids", set()))
            )
        ])
    # Structurally invalid measures can still bind through the fallback for
    # saved reports. The catalogue marks them hidden for new reports.
    admitted_measures = set(surface.measures)
    surface._catalogue_hidden_measures = [
        str(measure.id) for measure in (getattr(shape, "measures", None) or ())
        if str(measure.id) in admitted_measures and getattr(measure, "is_invalid", False)
    ]



def _cached_field_surface(key: tuple[str, ...]) -> FieldSurface | None:
    cached = _field_surface_cache.get(key)
    if cached is None:
        return None
    _field_surface_cache.move_to_end(key)
    return cached.model_copy(deep=True)


def _store_field_surface(key: tuple[str, ...], surface: FieldSurface) -> None:
    _field_surface_cache[key] = surface.model_copy(deep=True)
    _field_surface_cache.move_to_end(key)
    limit = config_settings.get_settings().FIELD_SURFACE_CACHE_MAX_ENTRIES
    while len(_field_surface_cache) > limit:
        _field_surface_cache.popitem(last=False)


def _has_composites(shape: Any) -> bool:
    return bool(shape and any(
        is_composite(measure)
        for measure in shape.measures
    ))


def _composites_read_only(shape: Any, model_id: Any) -> bool:
    """Whether every composite of this deployment computes from *model_id* alone.

    A definition that cannot be read answers no.
    """
    try:
        return all(
            program_operand_model_ids(published_composite_program(
                getattr(shape, "semantic_programs", None) or [],
                program_id=getattr(measure, "semantic_program_id", None), measure_id=measure.id,
            )) == {str(model_id)}
            for measure in shape.measures if is_composite(measure)
        )
    except SemanticProgramReferenceError:
        return False


async def _native_field_surface(
    db: AsyncSession, *, model: Any, shape: Any, principal: Principal,
    current_user: Any, persona: Any | None, include_hidden: bool,
    has_composites: bool,
    fact_group_id: str | None = None,
    model_fact_groups: dict[str, str] | None = None,
) -> FieldSurface:
    """The persona's non-composite fields: one star explain, else per-field probes."""
    star, unbindable = await star_or_fields(
        db, model=model, shape=shape, principal=principal, persona=persona,
        include_hidden=include_hidden, has_composites=has_composites,
        fact_group_id=fact_group_id, model_fact_groups=model_fact_groups,
    )
    if star is None:
        return await _multi_fact_field_surface(
            model=model, shape=shape, db=db, principal=principal,
            current_user=current_user, persona=persona,
            include_hidden=include_hidden, unbindable_field_ids=unbindable,
            fact_group_id=fact_group_id, model_fact_groups=model_fact_groups,
        )
    # A curated star contains no hidden fields. Its bound projected dimensions
    # retain ordinary filter usability; hidden shapes use explicit probes above.
    star.filter_dimensions = list(star.dimensions)
    if shape and len(getattr(shape, "fact_groups", [])) == 1:
        from src.api.field_surface_groups import grouping_from_bound_groups
        star.grouping = grouping_from_bound_groups(
            shape, {str(shape.fact_groups[0]["id"]): star},
            model_id=str(model.id), chosen=False,
        )
    return star


async def star_or_fields(
    db: AsyncSession, *, model: Any, shape: Any, principal: Principal,
    persona: Any | None, include_hidden: bool, has_composites: bool,
    fact_group_id: str | None = None,
    model_fact_groups: dict[str, str] | None = None,
    include_hierarchy_surface: bool = True,
) -> tuple[FieldSurface | None, frozenset[str]]:
    """The bound star of the persona's model, or None when each field is proved on its own.

    With None comes the ids of the fields left out of those proofs. The
    field list and the fact-group answer (``fact_group_answer``) both decide
    here, so they take the same path for every model.
    """
    if shape and (fact_group_id is not None or len(getattr(shape, "fact_groups", []) or []) > 1 or has_composites or getattr(shape, "hidden_column_ids", set())):
        return None, frozenset()
    body = ExecuteRequest(
        model_id=str(model.id),
        raw_query=probe_sql(model.slug, [exp.Star()]),
        protocol="jdbc", persona_id=str(persona.id) if persona else None,
        include_hidden=include_hidden,
        fact_group_id=fact_group_id, model_fact_groups=model_fact_groups,
        force_route="source",
    )
    try:
        explained = await _field_surface_explain(
            body, db, principal=principal,
            persona_id=str(persona.id) if persona else None,
            persona=persona,
            include_hierarchy_surface=include_hierarchy_surface,
            include_trace=False,
        )
    except HTTPException as exc:
        # Bug-10098: the only fact group does not cover every model field (for
        # example an unbound calendar table), so the whole-model star has no
        # fact group. Each field is then kept only if its own governed
        # projection binds, exactly as for a multi-fact model.
        if shape is None:
            raise
        if isinstance(exc.__cause__, UnsupportedComposedQueryError):
            return None, frozenset()
        # A table joined to nothing holds a field of this persona's narrowed
        # model, so the narrowed star cannot be written. The persona is still
        # entitled to its other fields: keep each one its own governed
        # projection binds.
        if _is_unjoined_star_refusal(exc):
            return None, frozenset()
        # Bug-10609: one user-defined attribute marked invalid (for example
        # its source column was dropped) makes the router refuse the star, and
        # so the whole model. Leave the fields over invalid attributes out and
        # keep every other field that its own governed projection binds. A
        # query naming an omitted field is still refused by the router.
        unbindable = (
            await _fields_over_invalid_attributes(db, shape)
            if _is_plain_bind_refusal(exc) else {}
        )
        if not unbindable:
            raise
        _owner_api_query_failure_log.logger.warning(
            "Field surface for model %s omits %d field(s) over invalid "
            "user-defined attributes: %s (star refusal: %s)",
            model.id, len(unbindable), ", ".join(sorted(unbindable.values())),
            exc.detail,
        )
        return None, frozenset(unbindable)
    if explained.field_surface is None:
        raise HTTPException(status_code=500, detail="Star bind produced no field surface")
    return explained.field_surface, frozenset()


def _is_unjoined_star_refusal(exc: HTTPException) -> bool:
    from src.rewrite.source_sql import STAR_SPANS_UNJOINED_TABLES

    return (
        exc.status_code == 422
        and isinstance(exc.__cause__, SemanticBindingError)
        and exc.__cause__.reason == STAR_SPANS_UNJOINED_TABLES
    )


def _is_plain_bind_refusal(exc: HTTPException) -> bool:
    """A 422 field/query binding refusal, excluding RLS/policy/config failures."""
    if exc.status_code != 422:
        return False
    if isinstance(exc.detail, str):
        return True
    if not isinstance(exc.detail, dict):
        return False
    error_type = exc.detail.get("error_type")
    if error_type is None:
        return bool(exc.detail.get("sqlstate") or exc.detail.get("message"))
    return error_type in _PLAIN_BIND_REFUSAL_ERROR_TYPES



async def _fields_over_invalid_attributes(db: AsyncSession, shape: Any) -> dict[str, str]:
    """Deployed fields (id -> name) whose user-defined attribute is invalid.

    Uses the same rule on which the router refuses a query
    (``invalid_user_defined_attributes``), so the field surface leaves out
    exactly the fields every query would be refused for.
    """
    from src.semantic.snapshot_resolver import invalid_user_defined_attributes

    fields = [
        field for field in list(shape.measures) + list(shape.dimensions)
        if getattr(field, "user_defined_attribute_id", None) is not None
    ]
    if not fields:
        return {}
    invalid = await invalid_user_defined_attributes(
        db, {uuid.UUID(str(field.user_defined_attribute_id)) for field in fields}, shape,
    )
    return {
        str(field.id): str(field.name) for field in fields
        if str(field.user_defined_attribute_id) in invalid
    }


_PLAIN_BIND_REFUSAL_ERROR_TYPES = frozenset({
    "binding_error",
    "composed_query_unsupported",
    "cross_model_not_resolved",
    "feature_not_supported",
    "field_compatibility",
    "measure_undefined_at_grain",
    "measures_not_available_by_dimensions",
    "no_aggregate_match",
})

import src.api.field_compatibility as _owner_api_field_compatibility
import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_failure_log as _owner_api_query_failure_log
import src.api.query_parameters as _owner_api_query_parameters
import src.ir.logical_query as _owner_ir_logical_query
import src.semantic.ordinary_programs as _owner_semantic_ordinary_programs

# Canonical execution/observation stays with the route orchestrator.
# Imported last: routes imports this module at its top, and moved code
# reaches routes helpers (and names tests patch there) at call time.
from src.api import field_compatibility as field_compat
from src.api.query_contracts import ExecuteRequest
from src.security import persona_gate
