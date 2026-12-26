"""Read-only preparation for the existing snapshot installation pipeline."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Iterator
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select

from shared.connector_qualify import is_date_anchor_type
from shared.db import models
from shared.deploy_resolver_core import SnapshotValueError, coerce_snapshot_column, snapshot_definition_value
from shared.schemas.domains.governance_advanced import validate_kpi_reduction_agg
from shared.schemas.domains.hierarchies import (
    HIERARCHY_NAME_ADAPTER, SegmentConfigError, declared_period_date, validate_segment_config,
    week_level_detail,
)
from shared.semantic.kpi_bands import validate_bands


ROW_FAMILIES = (
    ("data_sources", models.DataSource), ("data_targets", models.DataTarget),
    ("tables", models.ModelTable), ("columns", models.ModelColumn),
    ("calendar_tables", models.CalendarTable), ("joins", models.Join),
    ("dimensions", models.Dimension), ("measures", models.Measure),
    ("user_defined_attributes", models.UserDefinedAttribute),
    ("uda_column_refs", models.UserDefinedAttributeColumnRef),
    ("hierarchies", models.HierarchyDefinition), ("fact_groups", models.FactGroup),
    ("conformed_dimensions", models.ConformedDimension),
    ("named_sets", models.NamedSet), ("kpis", models.KPI),
    ("named_queries", models.NamedQuery), ("drill_through_sets", models.DrillThroughSet),
    ("aggregates", models.AggregateDefinition), ("pockets", models.PocketDefinition),
    ("personas", models.Persona), ("data_tags", models.DataTag),
    ("persona_tag_restrictions", models.PersonaTagRestriction),
    ("row_security_rules", models.RowSecurityRule), ("glossary_entries", models.GlossaryEntry),
    ("source_statistics", models.SourceStatistics), ("source_join_statistics", models.SourceJoinStatistics),
    ("lineage_mappings", models.LineageMapping), ("model_parameters", models.ModelParameter),
    ("data_quality_rules", models.DataQualityRule), ("entity_translations", models.EntityTranslation),
    ("aggregate_lifecycle_events", models.AggregateLifecycleEvent),
)


# References that point outside the model by design. A shared dimension is
# project-scoped: a linked one is owned by another model of the project, and
# restore keeps that owner only when it exists in the destination project
# (Bug-13238), so the snapshot-local check does not apply.
_PROJECT_SCOPED_REFERENCES = frozenset({(models.ConformedDimension, "owner_model_id")})


_NESTED_LIST_FAMILIES = {
    "hierarchies": (("levels", models.HierarchyLevel),),
    "fact_groups": (("table_bindings", models.FactGroupTableBinding),),
    "conformed_dimensions": (("bindings", models.FactGroupDimensionBinding),),
    "glossary_entries": (("synonyms", models.GlossarySynonym), ("attachments", models.GlossaryAttachment)),
    "source_statistics": (("columns", models.SourceColumnStatistics),),
    "aggregates": (("columns", models.AggregateColumn),),
    "pockets": (("predicates", models.PocketPredicate),),
}


_NESTED_OBJECT_FAMILIES = {
    "aggregates": (("refresh_policy", models.AggregateRefreshPolicy),),
    "pockets": (("refresh_policy", models.PocketRefreshPolicy),),
    "named_queries": (("refresh_policy", models.NamedQueryRefreshPolicy),
                      ("artifact", models.NamedQueryArtifact)),
}


_SINGLE_ROW_FAMILIES = (
    ("model_alias_map", models.ModelAliasMap),
    ("refresh_sla_config", models.RefreshSLAConfig),
    ("ai_scheduler_config", models.ModelAISchedulerConfig),
)


def _snapshot_rows(snapshot: dict[str, Any]) -> Iterator[tuple[str, type, dict]]:
    """Follow the serializer's row families, including its nested row shapes."""
    model_row = snapshot.get("model", {})
    if not isinstance(model_row, dict):
        raise ValueError("model: expected an object")
    yield "model", models.Model, model_row
    for family, model in ROW_FAMILIES:
        rows = snapshot.get(family, [])
        if rows is None and family != "joins":
            continue
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError(f"{family}: expected a list of objects")
        for index, row in enumerate(rows):
            path = f"{family}[{index}]"
            yield path, model, row
            nested = _NESTED_LIST_FAMILIES.get(family, ())
            for key, child_model in nested:
                children = row.get(key, [])
                if not isinstance(children, list) or any(not isinstance(child, dict) for child in children):
                    raise ValueError(f"{path}.{key}: expected a list of objects")
                for child_index, child in enumerate(children):
                    yield f"{path}.{key}[{child_index}]", child_model, child
                    if child_model is models.HierarchyLevel:
                        attributes = child.get("attributes", [])
                        if not isinstance(attributes, list) or any(not isinstance(attr, dict) for attr in attributes):
                            raise ValueError(f"{path}.{key}[{child_index}].attributes: expected a list of objects")
                        for attr_index, attr in enumerate(attributes):
                            yield f"{path}.{key}[{child_index}].attributes[{attr_index}]", models.HierarchyLevelAttribute, attr
            for key, child_model in _NESTED_OBJECT_FAMILIES.get(family, ()):
                if row.get(key) is not None:
                    if not isinstance(row[key], dict):
                        raise ValueError(f"{path}.{key}: expected an object")
                    yield f"{path}.{key}", child_model, row[key]
            if family == "aggregates":
                coverages = row.get("quantile_coverage", [])
                if not isinstance(coverages, list) or any(not isinstance(coverage, dict) for coverage in coverages):
                    raise ValueError(f"{path}.quantile_coverage: expected a list of objects")
                for coverage_index, coverage in enumerate(coverages):
                    yield f"{path}.quantile_coverage[{coverage_index}]", models.QuantileCoverage, coverage
    for family, model in _SINGLE_ROW_FAMILIES:
        if snapshot.get(family) is not None:
            if not isinstance(snapshot[family], dict):
                raise ValueError(f"{family}: expected an object")
            yield family, model, snapshot[family]


def validate_snapshot_structure(snapshot: dict[str, Any]) -> list[tuple[str, type, dict]]:
    """Refuse malformed row and calendar level shapes before using the snapshot."""
    from shared.model_snapshot.import_contracts import SnapshotSchemaError, named_set_revert_certification

    try:
        if "model_settings" in snapshot and not isinstance(snapshot["model_settings"], dict):
            raise ValueError("model_settings: expected an object")
        named_set_revert_certification(snapshot)
        rows = list(_snapshot_rows(snapshot))
        for path, model, hierarchy in rows:
            if model is not models.HierarchyDefinition or hierarchy.get("dimension_kind") != "time":
                continue
            levels = hierarchy.get("levels", [])
            if not any(level.get("time_unit") == "week" for level in levels):
                continue
            level_fields = models.HierarchyLevel.__table__.c
            ordered = sorted(levels, key=lambda level: snapshot_definition_value(level, level_fields.ordinal))
            calendar_type = snapshot_definition_value(hierarchy, model.__table__.c.calendar_type)
            if detail := week_level_detail(calendar_type, [
                (level.get("time_unit"), snapshot_definition_value(level, level_fields.name))
                for level in ordered
            ]):
                raise ValueError(f"{path}.levels: {detail['reason']}")
        from shared.semantic.join_predicate import JoinPredicateGraph

        joins = [row for _path, owner, row in rows if owner is models.Join and row.get("key_pairs") is not None]
        if joins:
            graph = JoinPredicateGraph(
                snapshot.get("tables") or (), snapshot.get("columns") or (),
                snapshot.get("user_defined_attributes") or (),
            )
            for join in joins:
                try:
                    if any(str(join.get(f"{side}_table_id")) not in graph.tables for side in ("left", "right")):
                        raise ValueError("A join references a missing table.")
                    graph.resolve(join)
                except ValueError as exc:
                    raise ValueError(f"Join {join.get('id')} has an invalid key predicate: {exc}") from exc
        return rows
    except ValueError as exc:
        raise SnapshotSchemaError(str(exc)) from exc


def snapshot_period_date_references(
    rows: list[tuple[str, type, dict]], problems: list[str],
) -> dict[str, tuple[UUID, str]]:
    references = {}
    for path, model, row in rows:
        if model is models.HierarchyDefinition:
            try:
                reference = declared_period_date(row.get("date_config"))
            except ValueError as exc:
                problems.append(f"{path}.date_config: {exc}")
            else:
                if reference is not None:
                    references[path] = reference
    return references


def snapshot_conformed_dimension_problems(snapshot: dict[str, Any]) -> list[str]:
    """Check persisted declarations with the same resolver that serves their keys."""
    from shared.semantic.conformed_binding import (
        ConformedBindingError, conformed_key_kind, resolve_conformed_binding, snapshot_binding_shape,
    )

    identities = snapshot.get("conformed_dimensions") or []
    if not identities:
        return []
    shape = snapshot_binding_shape(snapshot)
    model_id = (snapshot.get("model") or {}).get("id")
    group_names = {
        str(group.get("id")): group.get("name") or group.get("id")
        for group in snapshot.get("fact_groups") or []
    }
    problems = []
    for identity in identities:
        kinds = set()
        for binding in identity.get("bindings") or []:
            try:
                resolved = resolve_conformed_binding(
                    shape=shape, model_id=model_id, fact_group_id=binding.get("fact_group_id"),
                    conformed_dimension_id=identity.get("id"), binding_id=binding.get("id"), grain_rank=0,
                )
            except ConformedBindingError as exc:
                name = identity.get("display_name") or identity.get("name") or identity.get("id")
                group_id = binding.get("fact_group_id")
                group = group_names.get(str(group_id), group_id)
                problems.append(f"shared dimension '{name}' in fact group '{group}' cannot be resolved ({exc.detail})")
            else:
                kinds.add(conformed_key_kind(resolved.key_data_type))
        if len(kinds) > 1:
            problems.append(f"Shared dimension {identity.get('name')!r} has incompatible key types.")
    return problems


def snapshot_measure_problems(snapshot: dict[str, Any]) -> list[str]:
    """Definition checks shared by snapshot installation and publication."""
    from shared.recipes.schema import SemanticProgramSchemaError, validate_semantic_program
    from shared.schemas.domains.dimensions_measures import (
        _validate_variant_fields, measure_backing_required_error, measure_source_conflict,
        normalize_measure_name, required_measure_definition_error,
    )
    from shared.schemas.measure_kinds import is_calculated
    from shared.semantic.model_validator import (
        calculated_measure_mode_error, calculated_measure_references,
        measure_attribute_type_error, measure_source_table_error, snapshot_measure_structure,
        snapshot_operand_problem,
    )
    from shared.semantic.variant_date import cross_fact_default_date_reason, variant_inherited_source_error

    tables = {str(row.get("id")): row for row in snapshot.get("tables") or []}
    columns = {str(row.get("id")): row for row in snapshot.get("columns") or []}
    attributes = {str(row.get("id")): row for row in snapshot.get("user_defined_attributes") or []}
    measures = {str(row["id"]): row for row in snapshot.get("measures") or [] if row.get("id") is not None}
    problems = []
    structure = None
    for index, measure in enumerate(snapshot.get("measures") or []):
        path = f"measures[{index}] ({measure.get('name') or measure.get('id')})"
        name = measure.get("name")
        try:
            if normalize_measure_name(name if isinstance(name, str) else None) != name:
                problems.append(f"{path}.name: remove leading or trailing whitespace")
        except ValueError as exc:
            problems.append(f"{path}.name: {exc}")
        if reason := (
            measure_source_conflict(measure)
            or required_measure_definition_error(measure, stored=True)
            or measure_backing_required_error(measure)
        ):
            problems.append(f"{path}: {reason}")
        elif is_calculated(measure):
            if structure is None:
                structure = snapshot_measure_structure(snapshot)
            references, reason = calculated_measure_references(
                SimpleNamespace(**measure), structure,
            )
            if reason is None:
                reason = calculated_measure_mode_error(SimpleNamespace(**measure), references)
            if reason:
                problems.append(f"{path}.expression: {reason}")
        column = columns.get(str(measure.get("source_column_id")))
        attribute = attributes.get(str(measure.get("user_defined_attribute_id")))
        table_id = column.get("model_table_id") if column else attribute.get("table_id") if attribute else None
        table = tables.get(str(table_id))
        if table is not None and (reason := measure_source_table_error(table)):
            problems.append(f"{path}: {reason}")
        if attribute is not None and (reason := measure_attribute_type_error(
            measure.get("default_agg"), attribute.get("name"), attribute.get("output_data_type") or "",
        )):
            problems.append(f"{path}: {reason}")
        if reason := cross_fact_default_date_reason(
            measure, tables=tables, columns=columns, attributes=attributes,
        ):
            problems.append(f"{path}: {reason}")
        try:
            kind = _validate_variant_fields(
                measure.get("variant_kind"), measure.get("variant_of_measure_id"),
                measure.get("variant_n"),
            )
        except (ValueError, TypeError) as exc:
            problems.append(f"{path}: {exc}")
        else:
            if kind != measure.get("variant_kind"):
                problems.append(f"{path}.variant_kind: use the canonical value '{kind}'")
            base = measures.get(str(measure.get("variant_of_measure_id")))
            if kind is not None and base is not None:
                reason = (
                    variant_inherited_source_error(measure, base)
                    or _snapshot_variant_value_error(measure, base)
                )
                if reason:
                    problems.append(f"{path}: {reason}")
    calculated_rows = [m for m in snapshot.get("measures") or [] if is_calculated(m)]
    if calculated_rows:
        if structure is None:
            structure = snapshot_measure_structure(snapshot)
        rows_by_name = {
            str(row.get("name")): row for row in calculated_rows if row.get("name")
        }
        reported_cycles: set[frozenset[str]] = set()

        def _cycle_path(name: str, active: list[str]) -> list[str] | None:
            if name in active:
                return active[active.index(name):] + [name]
            row = rows_by_name.get(name)
            if row is None:
                return None
            refs, _ = calculated_measure_references(SimpleNamespace(**row), structure)
            for ref in refs:
                found = _cycle_path(ref.name, [*active, name])
                if found is not None:
                    return found
            return None

        for row in calculated_rows:
            name = str(row.get("name") or "")
            cycle = _cycle_path(name, [])
            if cycle is None:
                continue
            key = frozenset(cycle)
            if key in reported_cycles:
                continue
            reported_cycles.add(key)
            path = f"measures[{snapshot.get('measures', []).index(row)}] ({name})"
            problems.append(
                f"{path}.expression: Calculated measures cannot reference each other in a cycle: "
                + " -> ".join(cycle)
            )
    model_id = str((snapshot.get("model") or {}).get("id"))
    declarations = snapshot.get("semantic_programs")
    if declarations is not None and not isinstance(declarations, list):
        return [*problems, "semantic_programs: expected a list of objects"]
    for index, declaration in enumerate(declarations or []):
        if not isinstance(declaration, dict):
            problems.append(f"semantic_programs[{index}]: expected an object")
            continue
        program = declaration.get("semantic_program")
        if program is None:
            continue
        path = f"semantic_programs[{index}].semantic_program"
        try:
            validate_semantic_program(program, path=path)
        except SemanticProgramSchemaError as exc:
            problems.append(str(exc))
            continue
        for operand in program["operands"]:
            if str(operand["model_id"]) != model_id:
                continue
            if structure is None:
                structure = snapshot_measure_structure(snapshot)
            if reason := snapshot_operand_problem(structure, operand):
                problems.append(f"{path}: operand '{operand['name']}': {reason}")
    return problems


def _snapshot_variant_value_error(variant: dict, base: dict) -> str | None:
    from shared.semantic.variant_date import variant_inherited_value_error

    def read(row: dict, field: str) -> Any:
        return snapshot_definition_value(row, models.Measure.__table__.columns[field])

    try:
        return variant_inherited_value_error(variant, base, value_of=read)
    except SnapshotValueError as exc:
        return str(exc)


async def validate_snapshot_variant_eligibility(
    snapshot: dict[str, Any], *, action: str, measure_ids: set[str] | None = None,
) -> None:
    """Check a pinned variant with only its own snapshot's model metadata."""
    from shared.model_snapshot.import_contracts import SnapshotSchemaError
    from shared.schemas.measure_kinds import is_calculated, is_time_variant
    from shared.semantic.model_validator import calculated_variant_error
    from shared.semantic.variant_date import VariantRowError, align_variant_rows, date_joins
    from shared.semantic.variant_eligibility import variant_eligibility_reason

    rows = snapshot.get("measures") or []
    variants = [
        row for row in rows if is_time_variant(row)
        and (measure_ids is None or str(row.get("id")) in measure_ids)
    ]
    measures = {str(row["id"]): row for row in rows if row.get("id") is not None}
    if not variants:
        return
    # Import can fill inherited legacy fields during installation. Publication
    # serves the selected snapshot as stored, so its inherited fields must
    # already agree. Check a copy and keep the historical restore exception
    # at the caller.
    try:
        variant_ids = {str(row.get("id")) for row in variants}
        selected_rows = variants + [
            measures[base_id] for base_id in {str(row.get("variant_of_measure_id")) for row in variants}
            if base_id in measures and base_id not in variant_ids
        ]
        changed, _ = align_variant_rows(
            [dict(row) for row in selected_rows], refuse_date_conflict=True, refuse_disallowed_kind=False,
        )
    except VariantRowError as exc:
        raise SnapshotSchemaError(str(exc)) from exc
    if changed and action == "published":
        raise SnapshotSchemaError(
            "Time variants must carry their base measure's source and Default date dimension. "
            "Save the corrected model definition before publishing."
        )
    hierarchies = {
        str(row["id"]): row for row in snapshot.get("hierarchies") or []
        if row.get("id") is not None
    }
    joins = date_joins(snapshot.get("joins"), snapshot.get("tables"), snapshot.get("columns"))
    problems = []
    snapshot_structure = None
    for variant in variants:
        name = variant.get("name") or str(variant.get("id"))
        base = measures[str(variant["variant_of_measure_id"])]
        base_object = SimpleNamespace(**{**base, "name": base.get("name") or str(base.get("id"))})
        if measure_ids is not None and (reason := _snapshot_variant_value_error(variant, base)):
            problems.append(reason)
            continue
        reason = await variant_eligibility_reason(
            None, (snapshot.get("model") or {}).get("id"),
            base=base_object,
            kind=variant["variant_kind"],
            hierarchy_id=variant.get("hierarchy_id"), variant_name=name,
            hierarchies=hierarchies, joins=joins,
        )
        if reason is None and is_calculated(base_object):
            if snapshot_structure is None:
                from shared.semantic.model_validator import snapshot_measure_structure

                snapshot_structure = snapshot_measure_structure(snapshot)
            reason = calculated_variant_error(base_object, snapshot_structure, variant["variant_kind"])
        if reason:
            problems.append(f"Time variant '{name}' cannot be {action}. {reason}")
    if problems:
        raise SnapshotSchemaError("; ".join(problems))


def _named_set_reference_problems(snapshot: dict[str, Any]) -> list[str]:
    """Name what the lists of a snapshot use that its own model does not have."""
    from shared.semantic.named_set_binding import NamedSetSurface
    from shared.semantic.named_set_references import named_set_reference_error

    named_sets = [row for row in snapshot.get("named_sets") or [] if row.get("expression")
                  and row.get("list_type") != "sql_fixed"]
    if not named_sets:
        return []
    surface = NamedSetSurface.from_objects(
        snapshot.get("dimensions"), snapshot.get("measures"), snapshot.get("hierarchies"),
    )
    names = {str(row.get("name") or "").lower() for row in snapshot["named_sets"]}
    problems = []
    for row in named_sets:
        if not isinstance(row["expression"], str):
            continue  # The column type check reports it.
        error = named_set_reference_error(
            row["expression"], surface, names - {str(row.get("name") or "").lower()},
        )
        if error:
            problems.append(f"Named set {row.get('name')!r}: {error}")
    return problems


def validate_snapshot_values(snapshot: dict[str, Any]) -> None:
    """Reject forbidden definitions before any installation or cleanup write.

    Types and rules remain with their respective definition owners.
    This preparation pass collects field paths; it never repairs a payload.
    """
    from shared.model_snapshot.import_contracts import ProjectImportError, sanitise_imported_config
    from shared.model_snapshot.import_contracts import (
        SnapshotSchemaError, _clamp_certification_status,
        _coerce_measure_additivity, _validate_measure_enums,
        _DQ_TARGET_SNAP_TYPE_KEYS,
        _hierarchy_has_dangling_attribute,
        _validate_row_security_rule_on_import,
    )

    from shared.semantic.join_predicate import refuse_duplicate_relationships
    from shared.schemas.domains.aggregates_security import (
        POPULATION_PARTICIPATION_SOURCE_VALUES,
        POPULATION_PARTICIPATION_VALUES,
    )

    rows = validate_snapshot_structure(snapshot)
    problems: list[str] = []
    period_dates = snapshot_period_date_references(rows, problems)
    # The relationship identity rule the model editor applies (self and repeated joins).
    try:
        refuse_duplicate_relationships(snapshot.get("joins") or [])
    except ValueError as exc:
        problems.append(f"joins: {exc}")
    measure_names: dict[str, str] = {}
    for measure in snapshot.get("measures") or []:
        name = measure.get("name")
        if isinstance(name, str):
            previous = measure_names.get(name.lower())
            if previous is not None:
                problems.append(f"measures: names {previous!r} and {name!r} collide ignoring letter case")
            measure_names[name.lower()] = name
    owned_ids: dict[str, set[str]] = {}
    for _path, model, row in rows:
        owned_ids.setdefault(model.__tablename__, set())
        if row.get("id") is not None:
            owned_ids[model.__tablename__].add(str(row["id"]))
    period_date_types = {
        (source, str(row["id"])): row.get(type_field)
        for source, family, type_field in (
            ("physical_column", "columns", "data_type"),
            ("user_defined_attribute", "user_defined_attributes", "output_data_type"),
        )
        for row in snapshot.get(family) or [] if row.get("id") is not None
    }
    # Bug-12980: indirect owners (columns, calendars, nested rows) also need
    # empty inventories when absent. Reuse the same shapes as row enumeration.
    snapshot_models = {models.Model, models.HierarchyLevelAttribute, models.QuantileCoverage}
    snapshot_models.update(model for _family, model in (*ROW_FAMILIES, *_SINGLE_ROW_FAMILIES))
    for nested_shapes in (_NESTED_LIST_FAMILIES, _NESTED_OBJECT_FAMILIES):
        snapshot_models.update(model for children in nested_shapes.values() for _key, model in children)
    for model in snapshot_models:
        owned_ids.setdefault(model.__tablename__, set())
    # Absent model-owned families cannot make a foreign reference valid.
    for mapper in models.Model.registry.mappers:
        table = mapper.local_table
        if "model_id" in table.c:
            owned_ids.setdefault(table.name, set())
    for path, model, row in rows:
        for key, value in row.items():
            if key in {
                models.PocketDefinition: {"predicates", "refresh_policy"},
                models.AggregateDefinition: {"columns", "refresh_policy", "quantile_coverage"},
                models.NamedQuery: {"artifact", "refresh_policy"},
            }.get(model, set()):
                continue
            column = model.__table__.columns.get(key)
            if column is None:
                continue  # Nested and transport fields are handled by their owners.
            if value is None and not column.nullable:
                problems.append(f"{path}.{key}: NULL is not allowed")
                continue
            try:
                coerce_snapshot_column(value, column)
            except SnapshotValueError as exc:
                problems.append(f"{path}.{key}: {exc}")
            if value is not None and (model, key) not in _PROJECT_SCOPED_REFERENCES:
                # Stored statistics outlive draft rows, but imported definitions
                # may still reference only measures in their own bundle.
                targets = [fk.column.table.name for fk in column.foreign_keys]
                if model is models.AggregateColumn and key == "measure_id":
                    targets.append(models.Measure.__tablename__)
                for target in targets:
                    if key != "active_refresh_run_id" and target in owned_ids and str(value) not in owned_ids[target]:
                        problems.append(f"{path}.{key}: referenced id {value} is absent from this snapshot")
        if model in (models.DataSource, models.DataTarget) and "config" in row:
            try:
                sanitise_imported_config(row["config"], label=path)
            except ProjectImportError as exc:
                problems.append(str(exc))
        if model is models.Join:
            for field, allowed in (
                ("population_participation", POPULATION_PARTICIPATION_VALUES),
                ("population_participation_source", POPULATION_PARTICIPATION_SOURCE_VALUES),
            ):
                value = row.get(field)
                if value is not None and (not isinstance(value, str) or value not in allowed):
                    problems.append(f"{path} (join {row.get('id')}).{field}: invalid value {value!r}")
        if model is models.Dimension and (tables := row.get("calc_expression_tables")) is not None:
            if not isinstance(tables, list):
                problems.append(f"{path}.calc_expression_tables: expected a list of table IDs")
            else:
                for index, table_id in enumerate(tables):
                    if not isinstance(table_id, str) or table_id not in owned_ids["model_tables"]:
                        problems.append(
                            f"{path}.calc_expression_tables[{index}]: table {table_id!r} "
                            "is absent from this snapshot"
                        )
        if model in (models.KPI, models.NamedSet):
            try:
                _clamp_certification_status(row, object_kind=path, object_id=row.get("id"))
            except SnapshotSchemaError as exc:
                problems.append(str(exc))
        if model is models.KPI:
            for field in ("inner_agg", "outer_agg"):
                try:
                    validate_kpi_reduction_agg(row.get(field))
                except ValueError as exc:
                    problems.append(f"{path}.{field}: {exc}")
            if isinstance(meta := row.get("presentation_meta"), dict) and "bands" in meta:
                problems.extend(f"{path}.presentation_meta.bands: {error}" for error in validate_bands(meta["bands"]))
        if model is models.Measure:
            for validate in (_validate_measure_enums, _coerce_measure_additivity):
                try:
                    validate(dict(row))
                except SnapshotSchemaError as exc:
                    problems.append(f"{path}: {exc}")
        if model is models.DataQualityRule:
            from shared.data_quality.validator import validate_rule_config
            from shared.data_quality.model_query import snapshot_target_data_type

            target_type = row.get("target_type")
            family = _DQ_TARGET_SNAP_TYPE_KEYS.get(target_type, "") if isinstance(target_type, str) else ""
            targets = {
                str(target["id"]): target for target in snapshot.get(family) or []
                if target.get("id") is not None
            }
            target = targets.get(str(row.get("target_id")))
            if target is None:
                problems.append(f"{path}.target_id: target is absent from this model snapshot")
            try:
                data_type = snapshot_target_data_type(target_type, target, snapshot) if target else None
                validate_rule_config(row.get("rule_type"), row.get("rule_config"),
                                     data_type=data_type)
            except ValueError as exc:
                problems.append(f"{path}.rule_config: {exc}")
        if model is models.DataTag:
            for index, reference in enumerate(row.get("column_ids") or []):
                if str(reference) not in owned_ids.get("model_columns", set()):
                    problems.append(f"{path}.column_ids[{index}]: target is absent from this snapshot")
        if model in (models.HierarchyDefinition, models.HierarchyLevel):
            if "name" not in row:
                problems.append(f"{path}.name: field is required")
            elif isinstance(row["name"], str):
                try:
                    HIERARCHY_NAME_ADAPTER.validate_python(row["name"])
                except ValidationError as exc:
                    message = exc.errors(include_url=False, include_input=False)[0]["msg"]
                    problems.append(f"{path}.name: {message}")
        if model is models.HierarchyDefinition:
            if row.get("segment_config") is not None:
                try:
                    # Snapshot installation preserves values as supplied.
                    validate_segment_config(row["segment_config"])
                except SegmentConfigError as exc:
                    field = f"segment_config.{exc.field}" if exc.field else "segment_config"
                    problems.append(f"{path}.{field}: {exc}")
            reason = _hierarchy_has_dangling_attribute(
                row, owned_ids[models.ModelColumn.__tablename__],
                owned_ids[models.UserDefinedAttribute.__tablename__],
            )
            if reason:
                problems.append(f"{path}: {reason}")
            if path in period_dates:
                attribute_id, source = period_dates[path]
                data_type = period_date_types.get((source, str(attribute_id)))
                if not isinstance(data_type, str) or not is_date_anchor_type(data_type):
                    problems.append(
                        f"{path}.date_config: period date must reference a date or timestamp in this model"
                    )
        if model is models.RowSecurityRule:
            try:
                _validate_row_security_rule_on_import(row, rule_label=str(row.get("id", path)))
            except SnapshotSchemaError as exc:
                problems.append(str(exc))
    settings = snapshot.get("model_settings") or {}
    target = settings.get("pocket.target_id")
    if target not in (None, "") and str(target) not in owned_ids.get("data_targets", set()):
        problems.append("model_settings.pocket.target_id: referenced target is absent from this snapshot")
    problems.extend(snapshot_conformed_dimension_problems(snapshot))
    problems.extend(snapshot_measure_problems(snapshot))
    problems.extend(_named_set_reference_problems(snapshot))
    if problems:
        raise SnapshotSchemaError("Import/restore refused: " + "; ".join(problems))


async def missing_destination_audiences(snapshot: dict, db: Any) -> list[tuple[str, str]]:
    """Persona audience roles and row-rule roles or groups the destination does not carry.

    A role is carried when Tessallite issues it or a local user or group mapping
    of the tenant holds it; a directory group is carried when a group mapping
    names it. Claim-based rules name identity-provider claim values, which the
    tenant keeps no record of, so they are not compared.
    """
    from shared.auth.roles import PRODUCT_ROLE_NAMES
    from shared.security.row_security_audit import DEFAULT_ATTRIBUTE_SOURCE, ROW_SECURITY_CLAIM_SOURCES

    wanted: list[tuple[str, str, str]] = []
    for index, persona in enumerate(snapshot.get("personas") or []):
        for position, role in enumerate(persona.get("audience_roles") or []):
            wanted.append(("role", f"personas[{index}].audience_roles[{position}]", role))
    for index, rule in enumerate(snapshot.get("row_security_rules") or []):
        source = rule.get("attribute_source") or DEFAULT_ATTRIBUTE_SOURCE
        if source in ROW_SECURITY_CLAIM_SOURCES:
            continue
        kind = "group" if source == "idp_group" else "role"
        for position, value in enumerate(rule.get("applies_to_roles") or []):
            if value != "*":
                wanted.append((kind, f"row_security_rules[{index}].applies_to_roles[{position}]", value))
    if not wanted:
        return []
    roles = set(PRODUCT_ROLE_NAMES)
    roles.update((await db.execute(select(models.LocalUser.role).distinct())).scalars())
    roles.update((await db.execute(select(models.IdpGroupRoleMapping.role).distinct())).scalars())
    groups = set((await db.execute(select(models.IdpGroupRoleMapping.idp_group_name).distinct())).scalars())
    return [
        (path, str(value)) for kind, path, value in wanted
        if str(value) not in (groups if kind == "group" else roles)
    ]


async def validate_destination_references(
    snapshot: dict,
    db: Any,
    *,
    project_id: UUID | None,
    restoring: bool = False,
    connection_id_remap: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Required FKs must resolve in scope; soft actor identities remain exact."""
    from shared.model_snapshot.import_contracts import SnapshotDestinationReferenceError

    if restoring:
        references = []
        for family in ("data_sources", "data_targets"):
            for index, row in enumerate(snapshot.get(family) or []):
                reference = row.get("project_connection_id")
                if reference is not None:
                    connection_id = UUID((connection_id_remap or {}).get(str(reference), str(reference)))
                    label = row.get("display_name") or row.get("id") or index
                    references.append((family, label, connection_id))
        if references:
            found = set((await db.execute(
                select(models.ProjectConnection.id)
                .where(
                    models.ProjectConnection.project_id == project_id,
                    models.ProjectConnection.id.in_({reference for _, _, reference in references}),
                )
                .order_by(models.ProjectConnection.id)
                .with_for_update(read=True, key_share=True)
            )).scalars())
            missing = [
                f"{family} {label!r}: connection {reference} is unavailable in this project"
                for family, label, reference in references if reference not in found
            ]
            if missing:
                raise SnapshotDestinationReferenceError("; ".join(missing))

    for family in ("model", "ai_scheduler_config"):
        for field in ("llm_config_id", "glossary_llm_config_id"):
            reference = (snapshot.get(family) or {}).get(field)
            if reference is None:
                continue
            query = select(models.LLMProviderConfig.id).where(
                models.LLMProviderConfig.id == UUID(str(reference)),
                models.LLMProviderConfig.project_id == project_id,
            )
            if restoring:
                query = query.with_for_update(read=True, key_share=True)
            found = (await db.execute(query)).scalar_one_or_none()
            if found is None:
                raise SnapshotDestinationReferenceError(
                    f"{family}.{field}: LLM configuration {reference} is unavailable in this project"
                )
    creators = {
        str(row["created_by"]) for row in snapshot.get("glossary_entries") or []
        if row.get("created_by") is not None
    }
    if not creators:
        return []
    present = {str(value) for value in (await db.execute(
        select(models.LocalUser.id).where(models.LocalUser.id.in_([UUID(value) for value in creators]))
    )).scalars()}
    return [
        (f"glossary_entries[{index}].created_by", str(row["created_by"]))
        for index, row in enumerate(snapshot.get("glossary_entries") or [])
        if row.get("created_by") is not None and str(row["created_by"]) not in present
    ]
