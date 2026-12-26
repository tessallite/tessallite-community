"""Deployed-snapshot adapter for consumption metadata catalogues.

Editor routes continue to read live ORM rows. Consumption callers opt in with
``deployed_only=true``; those responses keep live governance/security filtering
but take entity membership and definition fields from the deployed snapshot.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, TypeVar
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel

from shared.auth.middleware import CurrentUser
from shared.db.models import Model
from shared.deploy_resolver_core import (
    coerce_snapshot_column,
    index_snapshot_rows,
    load_deployed_snapshot,
    snapshot_connection_types,
)
from shared.recipes.schema import SemanticProgramReferenceError, published_composite_program
from shared.schemas.measure_kinds import is_time_variant
from shared.semantic.variant_date import (
    date_joins,
    dimension_date_reference,
    hierarchy_date_source,
    same_date,
    variant_date_reference,
)
from shared.type_family import is_money_type, resolve_source_scalar_type, source_table_connectors


class DeployedMetadataInvalidError(Exception):
    error_code = "DEPLOYED_SNAPSHOT_INVALID"


def deployed_metadata_conflict(message: str = "The deployed model version could not be read.") -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"code": DeployedMetadataInvalidError.error_code, "message": message},
    )


@dataclass(frozen=True)
class DeployedFamily:
    rows: dict[str, dict[str, Any]]
    snapshot: dict[str, Any]
    published_at: datetime
    deployed_version_id: str | None = None
    deploy_epoch: int | None = None
    table_connectors: dict[str, str | None] = field(default_factory=dict)

    def measure_source_type(self, column: dict[str, Any] | None) -> str | None:
        if column is None:
            return None
        native = column.get("data_type")
        return native if is_money_type(native) else self.physical_type(column)

    def physical_type(self, column: dict[str, Any]) -> str | None:
        data_type = column.get("data_type")
        connector = self.table_connectors.get(str(column.get("model_table_id")))
        return resolve_source_scalar_type(data_type, connector) if data_type and connector else data_type


def _published_at(snapshot: dict[str, Any], model: Model) -> datetime:
    raw = snapshot.get("exported_at")
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            pass
    deployed_at = getattr(model, "last_deployed_at", None)
    if isinstance(deployed_at, datetime):
        return deployed_at
    return datetime.fromtimestamp(0, tz=UTC)


async def deployed_family(
    db: Any,
    *,
    model_id: UUID,
    family: str,
    expected_version_id: str | None = None,
) -> DeployedFamily:
    """Load one complete deployed family, including snapshot lookup context."""
    model = await db.get(Model, model_id)
    if model is None:
        raise HTTPException(status_code=404, detail="Model not found")
    if expected_version_id is not None and str(model.deployed_version_id) != expected_version_id:
        raise HTTPException(status_code=409, detail="Deployed model changed; reload its field surface")
    try:
        snapshot = await load_deployed_snapshot(
            db,
            model,
            family=family,
            error_cls=DeployedMetadataInvalidError,
        )
    except DeployedMetadataInvalidError as exc:
        raise deployed_metadata_conflict(str(exc)) from exc
    if snapshot is None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "MODEL_NOT_DEPLOYED",
                "message": "The model has no deployed metadata catalogue.",
            },
        )
    table_connectors = {}
    if family in {"dimensions", "measures", "hierarchies", "kpis"} and snapshot.get("data_sources"):
        connection_types = await snapshot_connection_types(db, model.project_id, snapshot)
        table_connectors = source_table_connectors(snapshot, connection_types)
    return DeployedFamily(
        rows=index_snapshot_rows(snapshot, family),
        snapshot=snapshot,
        published_at=_published_at(snapshot, model),
        deployed_version_id=(
            str(model.deployed_version_id)
            if getattr(model, "deployed_version_id", None) is not None else None
        ),
        deploy_epoch=getattr(model, "deploy_epoch", None),
        table_connectors=table_connectors,
    )


ResponseT = TypeVar("ResponseT", bound=BaseModel)


def authoring_response(
    response: ResponseT, *, can_author: bool, consumer_fields: frozenset[str],
) -> ResponseT:
    """Return the definition to authors and only approved field values to consumers."""
    if can_author:
        return response
    return type(response).model_validate(response.model_dump(include=set(consumer_fields)))


def published_period_dates(
    family: DeployedFamily, surface: dict[str, Any],
) -> dict[str, tuple[bool, list[str]]]:
    """Resolve each published variant's date against the admitted flat dimensions."""
    dimensions = index_snapshot_rows(family.snapshot, "dimensions")
    by_backing: dict[tuple[str, str], list[str]] = {}
    for dimension_id in surface["dimensions"]:
        if backing := dimension_date_reference(dimensions.get(dimension_id)):
            by_backing.setdefault((backing[0], str(backing[1])), []).append(dimension_id)
    result = {}
    for measure_id in surface["measures"]:
        measure = family.rows.get(measure_id)
        if measure and is_time_variant(measure):
            base = family.rows.get(str(measure.get("variant_of_measure_id")))
            backing = variant_date_reference(measure, base)
            result[measure_id] = (
                backing is not None,
                by_backing.get((backing[0], str(backing[1])), []) if backing else [],
            )
    return result


def snapshot_orm_rows(orm_cls: type, rows: dict[str, dict[str, Any]]) -> list[Any]:
    """Build detached definition rows for security checks over deployed state."""
    result: list[Any] = []
    for snapshot_row in rows.values():
        item = orm_cls()
        for column in orm_cls.__table__.columns:
            if column.name in snapshot_row:
                setattr(
                    item,
                    column.name,
                    coerce_snapshot_column(snapshot_row[column.name], column),
                )
        result.append(item)
    return result


def snapshot_uda_column_map(snapshot: dict[str, Any]) -> dict[UUID, set[UUID]]:
    mapping: dict[UUID, set[UUID]] = {}
    for row in snapshot.get("uda_column_refs") or []:
        try:
            attribute_id = UUID(str(row["attribute_id"]))
            column_id = UUID(str(row["column_id"]))
        except (KeyError, TypeError, ValueError):
            continue
        mapping.setdefault(attribute_id, set()).add(column_id)
    return mapping


def snapshot_dimension_name(
    snapshot: dict[str, Any], *, attribute_id: UUID | str, source: str,
    allowed_dimension_ids: set[str] | None = None,
) -> str | None:
    """Resolve a hierarchy attribute against the published dimension definition."""
    reference = (
        "source_column_id" if source == "physical_column"
        else "user_defined_attribute_id"
    )
    names = sorted(
        row["name"] for row in snapshot.get("dimensions", [])
        if str(row.get(reference)) == str(attribute_id)
        and (allowed_dimension_ids is None or str(row.get("id")) in allowed_dimension_ids)
        and row.get("is_invalid") is not True
        and isinstance(row.get("name"), str) and row["name"]
    )
    return names[0] if names else None


async def deployed_glossary_descriptions(
    family: DeployedFamily, *, model_id: UUID, family_name: str,
    current_user: CurrentUser, persona_id: UUID | None, query_scope: dict | None,
) -> dict[str, str]:
    """Read a description overlay for the same deployed version and caller scope."""
    if not family.snapshot.get("glossary_entries"):
        return {}
    from src.api._field_surface import bound_field_surface

    scope = query_scope or {}
    snapshot_pin = family.deployed_version_id
    surface = await bound_field_surface(
        str(model_id), current_user,
        persona_id=str(persona_id) if persona_id else None,
        fact_group_id=scope.get("fact_group_id"),
        model_personas=[f"{key}:{value}" for key, value in scope.get("model_personas", {}).items()],
        model_fact_groups=[f"{key}:{value}" for key, value in scope.get("model_fact_groups", {}).items()],
        expected_deployed_version_id=snapshot_pin,
        include_glossary_descriptions=True,
    )
    if surface.get("deployed_version_id") != snapshot_pin:
        raise HTTPException(status_code=409, detail="Deployed model changed; reload its field surface")
    return surface.get("glossary_descriptions", {}).get(family_name, {})


def snapshot_response(
    response_type: type[ResponseT],
    snapshot_row: dict[str, Any],
    family: DeployedFamily,
    *, glossary_description: str | None = None, include_composite_program: bool = False,
) -> ResponseT:
    """Build a response without requiring a mutable live definition row.

    Snapshot membership remains authoritative even when a modeller has deleted
    an object only in the draft. Derived display names are resolved from the
    same snapshot so a draft column rename cannot leak into the catalogue.
    """
    # Composite programs are hydrated only through the explicit authoring gate.
    payload = {
        name: snapshot_row[name]
        for name in response_type.model_fields
        if name in snapshot_row and name != "composite_program"
    }
    payload.setdefault("created_at", family.published_at)
    payload.setdefault("updated_at", family.published_at)
    if "effective_description" in response_type.model_fields:
        payload["effective_description"] = glossary_description or snapshot_row.get("description")

    columns = index_snapshot_rows(family.snapshot, "columns")
    tables = index_snapshot_rows(family.snapshot, "tables")
    udas = index_snapshot_rows(family.snapshot, "user_defined_attributes")

    def _column(column_id: Any) -> dict[str, Any] | None:
        return columns.get(str(column_id)) if column_id else None

    source_column = _column(snapshot_row.get("source_column_id"))
    uda = udas.get(str(snapshot_row.get("user_defined_attribute_id")))
    source_table_id = (
        source_column.get("model_table_id") if source_column
        else uda.get("table_id") if uda
        else None
    )
    source_table = tables.get(str(source_table_id)) if source_table_id else None
    if "high_cardinality" in response_type.model_fields:
        from src.api._column_helpers import dimension_high_cardinality

        payload["high_cardinality"] = dimension_high_cardinality(
            source_column.get("cardinality_estimate") if source_column else None,
            source_table.get("row_count_estimate") if source_table else None,
        )
    if "is_hidden" in response_type.model_fields:
        declared = bool(payload.get("is_hidden"))
        inherited = bool(source_column and source_column.get("is_hidden"))
        payload["is_hidden"] = declared or inherited
        if "declared_is_hidden" in response_type.model_fields:
            payload.update(declared_is_hidden=declared, source_is_hidden=inherited)
    if include_composite_program:
        program_id = snapshot_row.get("semantic_program_id")
        if program_id is not None:
            from src.api._composite_measures import composite_program_view

            try:
                program = published_composite_program(
                    family.snapshot.get("semantic_programs") or [],
                    program_id=program_id, measure_id=snapshot_row["id"],
                )
            except SemanticProgramReferenceError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            payload["composite_program"] = composite_program_view(program)
    physical_type = family.physical_type(source_column) if source_column else None
    payload.update({
        "source_column_name": source_column.get("column_name") if source_column else None,
        "source_column_data_type": family.measure_source_type(source_column),
        "source_table_id": source_table_id,
        "source_table_alias": source_table.get("alias") if source_table else None,
        "source_table_display_name": (
            source_table.get("display_name") if source_table else None
        ),
        "user_defined_attribute_name": uda.get("name") if uda else None,
    })
    if "is_backed_attribute" in response_type.model_fields:
        payload["is_backed_attribute"] = bool(source_column or uda)
        payload["is_calculated_attribute"] = bool(uda)
    if "data_type" in response_type.model_fields and "data_type" not in payload:
        payload["data_type"] = (
            physical_type if source_column
            else uda.get("output_data_type") if uda
            else None
        )
    return response_type.model_validate(payload)


def snapshot_hierarchy_detail(
    snapshot_row: dict[str, Any],
    family: DeployedFamily,
    *,
    surface: dict[str, Any],
    can_author: bool,
):
    """Build published hierarchy detail with only caller-visible attribute references."""
    from shared.schemas.domains.hierarchies import (
        HierarchyAttributeRef,
        HierarchyDetailResponse,
        HierarchyLevelAttributeResponse,
        HierarchyLevelResponse,
    )

    columns = index_snapshot_rows(family.snapshot, "columns")
    tables = index_snapshot_rows(family.snapshot, "tables")
    udas = index_snapshot_rows(family.snapshot, "user_defined_attributes")
    visible_columns = set(surface["columns"])
    visible_udas = set(surface["user_defined_attributes"])
    dimensions = index_snapshot_rows(family.snapshot, "dimensions")
    dimension_keys: dict[tuple[str, str], list[str]] = {}
    for dimension_id in sorted(surface["dimensions"], key=lambda key: (dimensions.get(key, {}).get("name") or "", key)):
        backing = dimension_date_reference(dimensions.get(dimension_id))
        if backing:
            kind, identifier = backing
            dimension_keys.setdefault((kind, str(identifier)), []).append(dimension_id)
    period_measure_matches = {}
    hierarchy_date = hierarchy_date_source(snapshot_row)
    if hierarchy_date is not None and isinstance(family.snapshot.get("joins"), list):
        joins = date_joins(family.snapshot["joins"], tables.values(), columns.values())
        measures = index_snapshot_rows(family.snapshot, "measures")
        for measure_id in surface.get("measures", ()):
            measure = measures.get(measure_id)
            if not measure or not is_time_variant(measure):
                continue
            base = measures.get(str(measure.get("variant_of_measure_id")))
            date = variant_date_reference(measure, base)
            if date is not None:
                period_measure_matches[measure_id] = same_date(hierarchy_date, date, joins)

    def _visible_attribute(attribute_id: Any, source: str) -> bool:
        visible = visible_udas if source == "user_defined_attribute" else visible_columns
        return str(attribute_id) in visible

    def _attribute_row(attribute_id: Any, source: str) -> dict[str, Any] | None:
        rows = udas if source == "user_defined_attribute" else columns
        return rows.get(str(attribute_id))

    def _attribute_ref(attribute_id: Any, source: Any) -> HierarchyAttributeRef | None:
        source_name = str(source or "physical_column")
        if not _visible_attribute(attribute_id, source_name):
            return None
        row = _attribute_row(attribute_id, source_name)
        if row is None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": DeployedMetadataInvalidError.error_code,
                    "message": "A deployed hierarchy attribute is missing from the snapshot.",
                },
            )
        table_id = row.get("table_id") or row.get("model_table_id")
        table = tables.get(str(table_id))
        if table is None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": DeployedMetadataInvalidError.error_code,
                    "message": "A deployed hierarchy table is missing from the snapshot.",
                },
            )
        return HierarchyAttributeRef(
            id=attribute_id,
            name=row.get("name") or row.get("column_name") or "",
            table_id=table_id,
            table_name=(
                table.get("alias")
                or table.get("display_name")
                or table.get("physical_name")
                or ""
            ),
            data_type=row.get("output_data_type") or family.physical_type(row) or "string",
            source=source_name,
        )

    def _scoped_config(config: dict[str, Any] | None) -> dict[str, Any] | None:
        if config is None:
            return None
        scoped = {key: config[key] for key in ("template", "mode", "delimiter", "levels", "segments")
                  if key in config}
        source_id = config.get("source_attribute_id")
        source = config.get("source_attribute_source") or "physical_column"
        if _visible_attribute(source_id, source):
            scoped.update(source_attribute_id=source_id, source_attribute_source=source)
        return scoped or None

    levels = []
    for level in snapshot_row.get("levels") or []:
        key_id = level.get("key_attribute_id")
        key_source = level.get("key_attribute_source") or "physical_column"
        # BI clients still need the type of the authorised logical level.
        key_row = _attribute_row(key_id, key_source) or {}
        level_attributes = level.get("attributes") or []
        attributes = []
        for attribute in level_attributes if can_author else ():
            ref = _attribute_ref(attribute.get("attribute_id"), attribute.get("attribute_source"))
            if ref is not None:
                attributes.append(HierarchyLevelAttributeResponse(
                    id=attribute.get("id"), attribute=ref, role=attribute.get("role"),
                ))
        key_kind = "uda" if key_source == "user_defined_attribute" else "column"
        key_dimension_ids = dimension_keys.get((key_kind, str(key_id)), [])
        key_dimension_name = dimensions[key_dimension_ids[0]]["name"] if key_dimension_ids else None
        levels.append(HierarchyLevelResponse(
            id=level.get("id"),
            name=level.get("name") or "",
            ordinal=int(level.get("ordinal") or 0),
            key_attribute=_attribute_ref(key_id, key_source) if can_author else None,
            key_dimension_ids=key_dimension_ids,
            key_dimension_name=key_dimension_name,
            has_display_attribute=any(
                attr.get("role") == "display" and _visible_attribute(
                    attr.get("attribute_id"), attr.get("attribute_source") or "physical_column",
                )
                for attr in level_attributes
            ),
            data_type=key_row.get("output_data_type") or family.physical_type(key_row),
            attributes=attributes,
            description=level.get("description"),
            time_unit=level.get("time_unit"),
            allowed_time_calcs=list(level.get("allowed_time_calcs") or []) if can_author else [],
            key_encoding=level.get("key_encoding"),
        ))

    return HierarchyDetailResponse(
        id=snapshot_row.get("id"),
        model_id=snapshot_row.get("model_id"),
        name=snapshot_row.get("name") or "",
        type=snapshot_row.get("type") or "explicit",
        dimension_kind=snapshot_row.get("dimension_kind"),
        description=snapshot_row.get("description"),
        segment_config=_scoped_config(snapshot_row.get("segment_config")) if can_author else None,
        date_config=_scoped_config(snapshot_row.get("date_config")) if can_author else None,
        period_measure_matches=period_measure_matches,
        calendar_type=snapshot_row.get("calendar_type"),
        fiscal_year_start_month=snapshot_row.get("fiscal_year_start_month"),
        is_default_time=bool(snapshot_row.get("is_default_time")),
        levels=levels,
        created_at=family.published_at,
        updated_at=family.published_at,
    )
