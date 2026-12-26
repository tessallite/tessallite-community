"""Programs built for ordinary queries: separate fact groups and composite measures (Bug-10470: split out of ``snapshot_resolver``)."""
from __future__ import annotations

from shared.schemas.measure_kinds import default_aggregation, is_composite
from src.semantic import fact_group_membership as _fact_group_membership
from src.semantic import fact_group_selection as _fact_group_selection

import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import Model
from shared.recipes.schema import SemanticProgramReferenceError, published_composite_program
from src.ir.logical_query import DeployedSnapshotUnavailableError
from src.ir.logical_query import LogicalQuery
from src.ir.logical_query import UnsupportedComposedQueryError


_MeasureBinder = Callable[[Any, list[str]], Awaitable[None]]
_CompositionBinder = Callable[[Any, list[str], list[str]], Awaitable[None]]


def _ordinary_name_list(values: Any) -> tuple[str, ...] | None:
    """Return unique, non-empty case-insensitive names from a query list."""
    if not isinstance(values, list) or not values:
        return None
    names = tuple(str(value).strip() for value in values)
    if any(not name for name in names):
        return None
    folded = tuple(name.casefold() for name in names)
    if len(folded) != len(set(folded)):
        return None
    return folded


def _ordinary_program_matches(
    *,
    declaration: Any,
    logical_query: LogicalQuery,
    model: Any,
    shape: snapshot_resolver.DeployedShape,
) -> bool:
    """Check only the ordinary request fields needed to identify a program.

    This is deliberately a narrow preselection check.  The selected declaration
    still goes through ``resolve_selected_semantic_program`` and the existing
    composition preparation path, which perform the complete validation and
    authorization checks.
    """
    if not isinstance(declaration, dict):
        return False
    program = declaration.get("semantic_program")
    if not isinstance(program, dict):
        return False
    output = program.get("output")
    if not isinstance(output, dict) or output.get("shape") != "row_aligned":
        return False
    columns = output.get("columns")
    if not isinstance(columns, list) or not columns:
        return False
    output_names = [
        column["name"].strip().casefold()
        for column in columns
        if isinstance(column, dict) and isinstance(column.get("name"), str)
    ]
    if len(output_names) != len(columns) or any(not name for name in output_names):
        return False
    if len(output_names) != len(set(output_names)):
        return False

    requested_measures = _ordinary_name_list(
        getattr(logical_query, "requested_measures", None)
    )
    requested_dimensions = _ordinary_name_list(
        getattr(logical_query, "requested_dimensions", None)
    )
    grain = _ordinary_name_list(getattr(logical_query, "grain", None))
    if (
        requested_measures is None
        or requested_dimensions is None
        or grain is None
        or requested_measures != tuple(output_names)
        or set(requested_dimensions) != set(grain)
    ):
        return False

    from_tables = getattr(logical_query, "from_tables", None)
    model_slug = getattr(model, "slug", None)
    if (
        not isinstance(from_tables, list)
        or len(from_tables) != 1
        or not isinstance(model_slug, str)
        or not model_slug.strip()
        or not isinstance(from_tables[0], str)
        or from_tables[0].strip().strip('"`').casefold() != model_slug.strip().casefold()
    ):
        return False

    alignment = output.get("alignment")
    if not isinstance(alignment, list) or not alignment:
        return False
    # C3: project identity ``name`` is the shared output identity. Callers
    # request that name (or an alias of it); duplicate semantic_key metadata
    # is not part of the published schema.
    identity_names_by_id: dict[str, str] = {}
    for identity in shape.conformed_dimensions:
        if not isinstance(identity, dict) or not isinstance(identity.get("name"), str):
            continue
        try:
            identity_id = str(uuid.UUID(str(identity.get("id"))))
        except (ValueError, TypeError, AttributeError):
            continue
        identity_name = identity["name"].strip().casefold()
        if not identity_name or identity_id in identity_names_by_id:
            return False
        identity_names_by_id[identity_id] = identity_name

    alignment_names: list[str] = []
    seen_alignment: set[tuple[str, int]] = set()
    for item in alignment:
        if not isinstance(item, dict):
            return False
        try:
            conformed_id = str(uuid.UUID(str(item.get("conformed_dimension_id"))))
        except (ValueError, TypeError, AttributeError):
            return False
        grain_rank = item.get("grain_rank")
        if isinstance(grain_rank, bool) or not isinstance(grain_rank, int) or grain_rank < 0:
            return False
        spec = (conformed_id, grain_rank)
        if spec in seen_alignment or conformed_id not in identity_names_by_id:
            return False
        seen_alignment.add(spec)
        alignment_names.append(identity_names_by_id[conformed_id])
    return (
        len(alignment_names) == len(set(alignment_names))
        and set(requested_dimensions).issubset(alignment_names)
    )


def _measure_row_by_name(shape: snapshot_resolver.DeployedShape, name: str, *, model_label: Any) -> Any:
    """Resolve one deployed measure by exact/casefold name."""
    needle = name.strip().casefold()
    matches = [
        measure
        for measure in shape.measures
        if isinstance(getattr(measure, "name", None), str)
        and str(measure.name).strip().casefold() == needle
    ]
    if len(matches) != 1:
        detail = "unknown" if not matches else "ambiguous"
        raise _fact_group_membership._composed_refusal(
            model_label,
            f"ordinary separate-group measure {name!r} is {detail}",
        )
    return matches[0]


def _sole_fact_group_for_measure(
    shape: snapshot_resolver.DeployedShape,
    measure: Any,
    *,
    model_label: Any,
    required_conformed_ids: tuple[str, ...] = (),
) -> str:
    """Return the FactGroup that covers a measure for this separate-group child.

    Measure membership discovers candidates. Required shared-dimension bindings
    then apply complete-request disambiguation: a group that owns the measure
    but cannot bind the requested identities is not eligible for this child.
    Only when multiple groups remain after that filter do we refuse as
    unproven-equivalent ambiguity (Phase 3 review M4 / F1).
    """
    matches: list[str] = []
    for group in shape.fact_groups:
        if not isinstance(group, Mapping):
            continue
        group_id = group.get("id")
        if group_id is None or not str(group_id).strip():
            continue
        group_key = str(group_id).strip()
        if _fact_group_membership.measure_belongs_to_fact_group(
            shape, measure, group_key, model_label=model_label,
        ):
            matches.append(group_key)
    if len(matches) == 0:
        raise _fact_group_membership._composed_refusal(
            model_label,
            "no deployed FactGroup covers one ordinary measure in the bound query",
        )
    # Binding filter disambiguates multi-candidate ownership only. A sole owner
    # that lacks a requested binding still proceeds (non-conformed NULL later).
    if required_conformed_ids and len(matches) > 1:
        eligible = [
            group_key
            for group_key in matches
            if all(
                _binding_for_group_identity(
                    shape,
                    fact_group_id=group_key,
                    conformed_id=conformed_id,
                    model_label=model_label,
                )
                is not None
                for conformed_id in required_conformed_ids
            )
        ]
        if len(eligible) == 1:
            return eligible[0]
        if len(eligible) > 1:
            matches = eligible
    if len(matches) > 1:
        raise _fact_group_membership._composed_refusal(
            model_label,
            "several deployed FactGroups cover one ordinary measure; "
            "their governed populations are not proven equivalent",
        )
    return matches[0]


def _conformed_identity_by_name(
    shape: snapshot_resolver.DeployedShape,
    name: str,
    *,
    model_label: Any,
) -> dict[str, Any]:
    """Map a caller dimension/grain name to one project identity."""
    from src.semantic.group_dimensions import ordinary_identity

    return ordinary_identity(shape, name, model_label=model_label)


def _binding_for_group_identity(
    shape: snapshot_resolver.DeployedShape,
    *,
    fact_group_id: str,
    conformed_id: str,
    model_label: Any,
) -> dict[str, Any] | None:
    """Find the explicit FactGroupDimensionBinding for one group and identity."""
    matches: list[dict[str, Any]] = []
    for binding_id, binding in (shape.conformed_bindings_by_id or {}).items():
        if not isinstance(binding, Mapping) or not binding:
            continue
        if (
            str(binding.get("fact_group_id") or "").strip() == fact_group_id
            and str(binding.get("conformed_dimension_id") or "").strip() == conformed_id
        ):
            matches.append(dict(binding))
    if len(matches) > 1:
        raise _fact_group_membership._composed_refusal(
            model_label,
            "shared-dimension binding is duplicated for a FactGroup",
        )
    if matches:
        return matches[0]
    from src.semantic.group_dimensions import neutral_binding

    return neutral_binding(shape, fact_group_id=fact_group_id,
                           dimension_id=conformed_id, model_label=model_label)


# Bug-10445: a counted output is an integer. Declaring it NUMERIC made the
# combine CAST every count to NUMERIC, so a drill-across COUNT came back as
# text ('2') while the same count on one fact group is an integer.
_INTEGER_AGGREGATIONS = frozenset({"count", "count_distinct"})


def _ordinary_measure_operand_id(model_id: str, fact_group_id: str, measure_id: str) -> str:
    # Reconstructing the same ordinary calculation must preserve its input
    # identities, including when a receipt is rebound for exact-result reuse.
    return str(uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"tessallite:ordinary-measure:{model_id}:{fact_group_id}:{measure_id}",
    ))


def _ordinary_output_data_type(logical_query: LogicalQuery, name: str, measure: Any) -> str:
    """Declared type of an ordinary sourced output column.

    The operand runs the caller's own aggregation for this output when the
    request names one, else the measure's default aggregation (the same
    choice composition preparation makes); a count is ``bigint``, every other
    aggregation ``numeric``.
    """
    requested = {
        column.casefold(): str(expression.agg_function).casefold()
        for expression in (getattr(logical_query, "select_expressions", None) or [])
        if getattr(expression, "classification", None) == "analytical"
        and getattr(expression, "agg_function", None)
        for column in (getattr(expression, "inner_column", None), getattr(expression, "alias", None))
        if isinstance(column, str) and column.strip()
    }
    aggregation = requested.get(
        name.strip().casefold(), default_aggregation(measure),
    )
    return output_type_of_aggregation(aggregation)


def output_type_of_aggregation(aggregation: str) -> str:
    """A count is ``bigint``; every other aggregation is ``numeric``."""
    return "bigint" if str(aggregation).casefold() in _INTEGER_AGGREGATIONS else "numeric"


def _separate_group_inputs(
    model: Any, shape: snapshot_resolver.DeployedShape, logical_query: LogicalQuery,
) -> tuple[list[str], list[Any], list[str], bool] | None:
    """Identify the named measures and the grouping of a possible composition."""
    model_label = str(getattr(model, "display_name", None) or getattr(model, "id", "model"))
    if not isinstance(shape.fact_groups, list) or len(shape.fact_groups) < 2:
        return None
    from src.composition.result_stage import result_measure_names

    measure_names = [
        str(name).strip()
        for name in result_measure_names(logical_query, shape)
        if isinstance(name, str) and name.strip()
    ]
    # COUNT(*) is a virtual row count of the selected population.  It has no
    # measure row or fact-group lineage of its own; the ordinary bound-query
    # selector assigns it to the group selected by the other measures.
    has_row_count = any(name.casefold() == "__row_count" for name in measure_names)
    measure_names = [name for name in measure_names if name.casefold() != "__row_count"]
    dimension_names = _fact_group_selection._requested_fields(logical_query, measure_names, shape)
    grain_names = [
        str(name).strip()
        for name in (getattr(logical_query, "grain", None) or [])
        if isinstance(name, str) and name.strip()
    ]
    # Bug-10335: no dimensions is a grand total across the groups.
    if not measure_names:
        return None
    if {n.casefold() for n in dimension_names} != {n.casefold() for n in grain_names}:
        return None

    # Complete-request authority first: if any FactGroup covers every
    # requested measure, the ordinary selector owns 0/1/many (including
    # alias-backed overlap). Separate-group composition is only a fallback
    # when no single group can answer the full measure set.
    try:
        resolved_measures = [
            _measure_row_by_name(shape, name, model_label=model_label)
            for name in measure_names
        ]
    except UnsupportedComposedQueryError:
        # Bug-10947: requested_measures also inventories aggregate input reads
        # (e.g. CASE condition dimensions). They are not composition operands.
        # Leave the inventory intact and let the ordinary persona-owned binder
        # resolve it, including refusals for unknown or unavailable fields.
        return None
    return measure_names, resolved_measures, dimension_names, has_row_count


def _one_group_covers_measures(shape, measures, *, model_label):
    return any(
        all(
            _fact_group_membership.measure_belongs_to_fact_group(
                shape, measure, str(group["id"]).strip(), model_label=model_label,
            )
            for measure in measures
        )
        for group in shape.fact_groups
        if isinstance(group, Mapping) and str(group.get("id") or "").strip()
    )


def build_ordinary_separate_group_program(
    *,
    model: Any,
    shape: snapshot_resolver.DeployedShape,
    logical_query: LogicalQuery,
    inputs: tuple[list[str], list[Any], list[str], bool] | None = None,
) -> snapshot_resolver.SelectedSemanticProgram | None:
    """Build a transient row-aligned program for separate FactGroups.

    Returns ``None`` when the ordinary complete-request selector should continue
    — including when any FactGroup covers every requested measure (alias overlap
    included). Raises when the separate-group route is required but compatibility
    cannot be proved. Never requires a published SemanticProgram id from the
    client.
    """
    if inputs is None:
        inputs = _separate_group_inputs(model, shape, logical_query)
        if inputs is None or _one_group_covers_measures(
            shape, inputs[1], model_label=getattr(model, "display_name", None) or model.id,
        ):
            return None
    model_label = str(getattr(model, "display_name", None) or getattr(model, "id", "model"))
    measure_names, resolved_measures, dimension_names, has_row_count = inputs

    if has_row_count:
        raise _fact_group_membership._composed_refusal(
            model_label,
            "COUNT(*) with measures from separate FactGroups has no single "
            "row population; request each group's row count separately",
        )

    model_id = str(getattr(model, "id"))
    identities: list[tuple[str, dict[str, Any]]] = []
    # Filters need the same explicit correspondence as grouping, but the
    # composition owner will keep only requested dimensions as output keys.
    for name in _fact_group_selection._alignment_names(dimension_names, logical_query):
        identity = _conformed_identity_by_name(shape, name, model_label=model_label)
        conformed_id = str(uuid.UUID(str(identity.get("id"))))
        identities.append((name, {**identity, "id": conformed_id}))
    required_conformed_ids = tuple(str(identity["id"]) for _name, identity in identities)

    # No single group covers the complete measure set. Partition each measure
    # to the FactGroup that covers it under the complete requested identities.
    # Overlapping membership alone is not a final ambiguity verdict.
    group_to_measures: dict[str, list[Any]] = {}
    for measure in resolved_measures:
        group_id = _sole_fact_group_for_measure(
            shape,
            measure,
            model_label=model_label,
            required_conformed_ids=required_conformed_ids,
        )
        group_to_measures.setdefault(group_id, []).append(measure)
    if len(group_to_measures) < 2:
        return None
    if not identities:
        # Grand total: declare the shared dimensions every involved group binds;
        # the request rolls them all up, so each group answers one total row.
        # Groups that share none were never declared combinable.
        identities = [
            (str(identity.get("name")), {**identity, "id": str(uuid.UUID(str(identity.get("id"))))})
            for identity in shape.conformed_dimensions
            if isinstance(identity, Mapping) and identity.get("id") is not None
            and all(
                _binding_for_group_identity(
                    shape, fact_group_id=group_id,
                    conformed_id=str(uuid.UUID(str(identity.get("id")))),
                    model_label=model_label,
                ) is not None
                for group_id in group_to_measures
            )
        ]

    # One operand per measure: preparation requires a single measure_id, and
    # ordinary side-by-side alignment publishes each requested measure as its
    # own sourced output column.
    measure_group: dict[str, str] = {}
    for group_id, measures in group_to_measures.items():
        for measure in measures:
            measure_group[str(getattr(measure, "id"))] = group_id

    operands: list[dict[str, Any]] = []
    for index, name in enumerate(measure_names):
        measure = resolved_measures[index]
        group_id = measure_group[str(getattr(measure, "id"))]
        dimension_bindings: list[dict[str, Any]] = []
        for _name, identity in identities:
            binding = _binding_for_group_identity(
                shape,
                fact_group_id=group_id,
                conformed_id=str(identity["id"]),
                model_label=model_label,
            )
            if binding is None:
                # Missing explicit compatibility: leave unbound so preparation
                # can mark this operand non_conformed (NULL contribution) for
                # that alignment key — matching published SemanticPrograms.
                continue
            binding_id = binding.get("id")
            if binding_id is None:
                raise _fact_group_membership._composed_refusal(
                    model_label,
                    "shared-dimension binding is missing a stable id",
                )
            dimension_bindings.append({
                "conformed_dimension_id": str(identity["id"]),
                "binding_id": str(uuid.UUID(str(binding_id))),
                "grain_rank": 0,
            })
        # Fully unbound operands are allowed when siblings still bind the
        # requested identities (checked below). Empty bindings → non_conformed.
        operand_id = _ordinary_measure_operand_id(model_id, group_id, str(measure.id))
        operands.append({
            "id": operand_id,
            "name": f"measure_{index + 1}",
            "model_id": model_id,
            "fact_group_id": group_id,
            "measure_ids": [str(getattr(measure, "id"))],
            "dimension_bindings": dimension_bindings,
        })

    # Every requested alignment identity must be bound by at least one operand;
    # otherwise there is no common grouping to align on.
    bound_identities = {
        str(item["conformed_dimension_id"])
        for operand in operands
        for item in operand["dimension_bindings"]
    }
    if any(str(identity["id"]) not in bound_identities for _name, identity in identities):
        raise _fact_group_membership._composed_refusal(
            model_label,
            "no exact common grouping can be proven across separate FactGroups",
        )

    measure_sources: dict[str, dict[str, str]] = {}
    for operand in operands:
        for measure_id in operand["measure_ids"]:
            measure = next(
                m for m in shape.measures if str(getattr(m, "id")) == str(measure_id)
            )
            measure_sources[str(measure.name).strip().casefold()] = {
                "operand_id": operand["id"],
                "measure_id": str(measure_id),
            }

    first_operand = operands[0]
    first_measure_id = first_operand["measure_ids"][0]
    columns = []
    for index, name in enumerate(measure_names):
        source = measure_sources[name.casefold()]
        columns.append({
            "name": name,
            "data_type": _ordinary_output_data_type(
                logical_query, name, resolved_measures[index],
            ),
            "source": {
                "operand_id": source["operand_id"],
                "measure_id": source["measure_id"],
            },
        })
    program = {
        "kind": "table_program",
        "operands": operands,
        "combine": {
            "ref": {
                "operand_id": first_operand["id"],
                "measure_id": first_measure_id,
            }
        },
        "output": {
            "shape": "row_aligned",
            "columns": columns,
            "alignment": [
                {
                    "conformed_dimension_id": str(identity["id"]),
                    "grain_rank": 0,
                }
                for _name, identity in identities
            ],
        },
    }
    from shared.recipes.schema import SemanticProgramSchemaError, validate_semantic_program
    try:
        validate_semantic_program(program, allow_empty_alignment=not identities)
    except SemanticProgramSchemaError as exc:
        raise _fact_group_membership._composed_refusal(
            model_label,
            f"ordinary separate-group plan is malformed: {exc}",
        ) from exc

    declaration_id = str(uuid.uuid4())
    declaration = {
        "id": declaration_id,
        "name": "ordinary-separate-fact-groups",
        "semantic_program": program,
        "ordinary_derived": True,
    }
    return snapshot_resolver.SelectedSemanticProgram(
        model=model,
        shape=shape,
        declaration=declaration,
        semantic_program=program,
    )


async def resolve_ordinary_separate_group_composition(
    model_id: Any,
    db: AsyncSession,
    logical_query: LogicalQuery,
    expected_deployments: Any = None,
    *,
    bind_fields: _CompositionBinder | None = None,
) -> snapshot_resolver.SelectedSemanticProgram | None:
    """Derive a separate-FactGroup composition from an ordinary request.

    When the caller supplies ``expected_deployments``, apply the same preflight
    identity checks used by published-program selection before any child work.
    Ordinary clients still need no internal IDs; this only honors an assertion
    already present on the request.
    """
    try:
        model_lookup_id = uuid.UUID(str(model_id))
    except (ValueError, TypeError, AttributeError):
        model_lookup_id = model_id
    model = await db.get(Model, model_lookup_id)
    if model is None or getattr(model, "deployed_version_id", None) is None:
        return None
    model_label = str(getattr(model, "display_name", None) or model_lookup_id)
    expected = _fact_group_membership._expected_deployment_map(
        expected_deployments,
        model_label=model_label,
    )
    _fact_group_membership._assert_expected_deployment(
        model,
        expected,
        model_label=model_label,
    )
    shape = await snapshot_resolver.resolve_deployed_shape(model, db)
    if shape is None:
        raise DeployedSnapshotUnavailableError(
            f'Model "{model_label}" is deployed but its deployed snapshot is '
            "unavailable or corrupt."
        )
    inputs = _separate_group_inputs(model, shape, logical_query)
    if inputs is None:
        return None
    names, measures, dimensions, _has_row_count = inputs
    alignment_names = _fact_group_selection._alignment_names(dimensions, logical_query)
    try:
        if _one_group_covers_measures(shape, measures, model_label=model_label):
            return None
    except UnsupportedComposedQueryError:
        if bind_fields is not None:
            await bind_fields(model, names, alignment_names)
        raise
    if bind_fields is not None:
        await bind_fields(model, names, alignment_names)
    selected = build_ordinary_separate_group_program(
        model=model, shape=shape, logical_query=logical_query, inputs=inputs,
    )
    if selected is None or expected is None:
        return selected
    # Same contract as published selection: asserted models must match the
    # program operands exactly (ordinary same-model plans have one model).
    actual_model_ids = {
        _fact_group_membership._binding_model_key(operand.get("model_id"))
        for operand in (selected.semantic_program.get("operands") or [])
        if isinstance(operand, dict)
    }
    expected_model_ids = set(expected)
    if expected_model_ids != actual_model_ids:
        missing = sorted(actual_model_ids - expected_model_ids)
        extra = sorted(expected_model_ids - actual_model_ids)
        detail = "expected deployment bindings do not match program operands"
        if missing:
            detail += f"; missing={missing}"
        if extra:
            detail += f"; extra={extra}"
        raise _fact_group_membership._composed_refusal(model_label, detail)
    return selected


def _is_composite_measure(measure: Any) -> bool:
    """Lane 4: a composite measure, or main's single cross-model reference."""
    return (
        is_composite(measure)
        or getattr(measure, "cross_model_source_measure_id", None) is not None
    )


async def _operand_shape(
    db: AsyncSession, model_id: Any, *, model_label: Any, project_id: Any,
) -> tuple[Any, snapshot_resolver.DeployedShape]:
    from src.semantic.semantic_program_snapshot import project_operand_model

    # The home project is part of the lookup: another project's model and an
    # unknown id get the same refusal (Bug-14129).
    model = await project_operand_model(db, model_id, project_id)
    if model is None or getattr(model, "deployed_version_id", None) is None:
        raise _fact_group_membership._composed_refusal(
            model_label, "a model this composite measure reads is not a deployed model of this project",
        )
    shape = await snapshot_resolver.resolve_deployed_shape(model, db)
    if shape is None:
        # Bug-10469: name the home model, like every other composite refusal;
        # the operand's model may be one the caller cannot see.
        raise DeployedSnapshotUnavailableError(
            f'Model "{model_label}": a composite measure operand\'s '
            "deployed snapshot is unavailable or corrupt."
        )
    return model, shape


async def _composite_definition(
    db: AsyncSession, shape: snapshot_resolver.DeployedShape, measure: Any, *, model_label: Any,
    project_id: Any,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Read a pinned home definition, including an old deployed snapshot.

    The measure's own FK must identify exactly one declaration in its home
    snapshot. This is the read-only old-snapshot adapter: operand copies and
    mutable live recipe rows cannot supply a missing home definition.
    """
    program_id = getattr(measure, "semantic_program_id", None)
    if program_id is not None:
        try:
            program = published_composite_program(
                shape.semantic_programs, program_id=program_id, measure_id=measure.id,
            )
        except SemanticProgramReferenceError as exc:
            raise _fact_group_membership._composed_refusal(model_label, str(exc)) from exc
        return [dict(o) for o in program.get("operands") or []], program.get("combine") or {}
    source_model_id = getattr(measure, "cross_model_source_model_id", None)
    source_measure_id = getattr(measure, "cross_model_source_measure_id", None)
    _source_model, source_shape = await _operand_shape(
        db, source_model_id, model_label=model_label, project_id=project_id,
    )
    source_measure = next(
        (m for m in source_shape.measures if str(getattr(m, "id", "")) == str(source_measure_id)),
        None,
    )
    if source_measure is None:
        raise _fact_group_membership._composed_refusal(model_label, f"measure {measure.name!r} references a missing measure")
    operand_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"tessallite:cross-model:{measure.id}"))
    operand = {
        "id": operand_id,
        "name": "reference",
        "model_id": str(source_model_id),
        "fact_group_id": _sole_fact_group_for_measure(
            source_shape, source_measure, model_label=model_label,
        ),
        "measure_ids": [str(source_measure_id)],
        "dimension_bindings": [],
    }
    return [operand], {"ref": {"operand_id": operand_id, "measure_id": str(source_measure_id)}}


async def resolve_ordinary_composite_measure_program(
    model_id: Any,
    db: AsyncSession,
    logical_query: LogicalQuery,
    expected_deployments: Any = None,
    *,
    bind_fields: _CompositionBinder | None = None,
) -> snapshot_resolver.SelectedSemanticProgram | None:
    """The ordinary home measure plan, with home and operand deployments pinned."""
    selected = await _ordinary_composite_measure_program(
        model_id, db, logical_query, bind_fields=bind_fields,
    )
    if selected is None or expected_deployments is None:
        return selected
    await partition_total_deployments(db, [selected], expected_deployments)
    return selected


async def partition_total_deployments(
    db: AsyncSession,
    programs: list[snapshot_resolver.SelectedSemanticProgram | None],
    expected_deployments: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Validate the entire report before giving each total its exact pins.

    A native total uses only the home model. Independent totals always
    include at least one composite, which supplies the governed home.
    """
    home = next((program.model for program in programs if program is not None), None)
    if home is None:
        raise UnsupportedComposedQueryError("The composite measure is no longer available.")
    home_id = _fact_group_membership._binding_model_key(home.id)
    model_label = str(getattr(home, "display_name", None) or home_id)
    expected = _fact_group_membership._expected_deployment_map(expected_deployments, model_label=model_label)
    dependencies = []
    for program in programs:
        model_ids = {home_id}
        if program is not None:
            model_ids.update(
                _fact_group_membership._binding_model_key(operand.get("model_id"))
                for operand in (program.semantic_program.get("operands") or [])
                if isinstance(operand, dict)
            )
        dependencies.append(model_ids)
    actual_model_ids = set().union(*dependencies)
    if set(expected) != actual_model_ids:
        raise _fact_group_membership._composed_refusal(
            model_label, "expected deployment bindings do not match home and operand models",
        )
    from src.semantic.semantic_program_snapshot import project_operand_model

    for operand_model_id in sorted(actual_model_ids):
        operand_model = (
            home if operand_model_id == home_id
            else await project_operand_model(db, operand_model_id, home.project_id)
        )
        if operand_model is None:
            raise _fact_group_membership._composed_refusal(
                model_label, "a model this composite measure reads is not a deployed model of this project",
            )
        try:
            _fact_group_membership._assert_expected_deployment(operand_model, expected, model_label=model_label)
        except UnsupportedComposedQueryError as exc:
            if operand_model_id == home_id:
                raise
            raise _fact_group_membership._composed_refusal(
                model_label, "an operand deployment changed between preflight and execution",
            ) from exc
    bindings = {
        _fact_group_membership._binding_model_key(key): value
        for key, value in expected_deployments.items()
    }
    return [{key: bindings[key] for key in ids} for ids in dependencies]


def _available_operand_id(operand_id: str, *, owner_id: str, reserved: set[str]) -> str:
    if operand_id not in reserved:
        return operand_id
    seed = f"tessallite:composite-operand:{owner_id}:{operand_id}"
    replacement = str(uuid.uuid5(uuid.NAMESPACE_URL, seed))
    while replacement in reserved:
        replacement = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{seed}:{replacement}"))
    return replacement


def _distinct_operand_ids(
    operands: list[dict[str, Any]], combine: dict[str, Any], *, composite_id: str, used: set[str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Claim operand IDs for the report and update this composite's formula."""
    from src.composition.semantic_program import _canonical_id_or_text

    operand_ids = {
        str(operand["id"]): _canonical_id_or_text(operand["id"])
        for operand in operands
    }
    canonical_ids = dict.fromkeys(operand_ids.values())
    reserved = used | set(canonical_ids)
    replacements: dict[str, str] = {}
    for canonical_id in canonical_ids:
        if canonical_id in used:
            replacement = _available_operand_id(
                canonical_id, owner_id=composite_id, reserved=reserved,
            )
            replacements[canonical_id] = replacement
            reserved.add(replacement)
    used.update(replacements.get(canonical_id, canonical_id) for canonical_id in canonical_ids)
    if not replacements:
        return operands, combine
    renamed = {
        operand_id: replacements[canonical_id]
        for operand_id, canonical_id in operand_ids.items() if canonical_id in replacements
    }

    def rewrite(node: Any) -> Any:
        if isinstance(node, dict):
            if set(node) == {"operand_id", "measure_id"}:
                return {**node, "operand_id": renamed.get(str(node["operand_id"]), node["operand_id"])}
            return {key: rewrite(value) for key, value in node.items()}
        if isinstance(node, list):
            return [rewrite(item) for item in node]
        return node

    return (
        [{**operand, "id": renamed.get(str(operand["id"]), operand["id"])} for operand in operands],
        rewrite(combine),
    )


async def _ordinary_composite_measure_program(
    model_id: Any,
    db: AsyncSession,
    logical_query: LogicalQuery,
    *,
    bind_fields: _CompositionBinder | None = None,
) -> snapshot_resolver.SelectedSemanticProgram | None:
    """Lane 4: an ordinary request that names a composite measure.

    Grouped: one row-aligned program — the composite's operands plus one operand
    per other requested measure, aligned on the requested shared dimensions, the
    composite's combine giving its column. Grand total without filters: the
    composite's own program. Each operand is a governed child query (rule 4).
    ``None`` when the request names no composite measure.
    """
    try:
        model_lookup_id = uuid.UUID(str(model_id))
    except (ValueError, TypeError, AttributeError):
        model_lookup_id = model_id
    model = await db.get(Model, model_lookup_id)
    if model is None or getattr(model, "deployed_version_id", None) is None:
        return None
    shape = await snapshot_resolver.resolve_deployed_shape(model, db)
    if shape is None:
        return None
    model_label = str(getattr(model, "display_name", None) or model_lookup_id)
    from src.composition.result_stage import result_measure_names

    measure_names = [
        str(name).strip()
        for name in result_measure_names(logical_query, shape)
        if isinstance(name, str) and name.strip()
    ]
    by_name = {
        str(m.name).strip().casefold(): m
        for m in shape.measures
        if isinstance(getattr(m, "name", None), str)
    }
    # A composite measure named bare in a grouped statement
    # (``SELECT region, gap FROM m GROUP BY region``) is parsed as a field
    # name, not as an aggregate; it is the composite measure all the same.
    bare_composites = [
        str(name).strip()
        for name in (getattr(logical_query, "requested_dimensions", None) or [])
        if isinstance(name, str)
        and by_name.get(str(name).strip().casefold()) is not None
        and _is_composite_measure(by_name[str(name).strip().casefold()])
        and str(name).strip().casefold() not in {n.casefold() for n in measure_names}
    ]
    measure_names = [*measure_names, *bare_composites]
    requested = [by_name.get(name.casefold()) for name in measure_names]
    composites = [m for m in requested if m is not None and _is_composite_measure(m)]
    if not composites:
        return None
    dimension_names = _fact_group_selection._requested_fields(logical_query, measure_names, shape)
    alignment_names = _fact_group_selection._alignment_names(dimension_names, logical_query)
    if bind_fields is not None:
        await bind_fields(model, measure_names, alignment_names)
    composites = list({str(m.id): m for m in composites}.values())
    # Several composite measures in one report (Bug-14002): the first keeps the
    # program's combine; each further one is its own calculated column over its
    # own operands, aligned on the same keys.
    operands: list[dict[str, Any]] = []
    used_operand_ids: set[str] = set()
    composite_combines: dict[str, dict[str, Any]] = {}
    for composite in composites:
        composite_operands, composite_combine = await _composite_definition(
            db, shape, composite, model_label=model_label, project_id=model.project_id,
        )
        composite_operands, composite_combines[str(composite.id)] = _distinct_operand_ids(
            composite_operands, composite_combine, composite_id=str(composite.id),
            used=used_operand_ids,
        )
        operands.extend(composite_operands)
    composite = composites[0]
    combine = composite_combines[str(composite.id)]
    if not alignment_names:
        # A filter is an alignment field, so a total here is unfiltered; several
        # totals are answered side by side by the main entry.
        if len(measure_names) != 1:
            raise _fact_group_membership._composed_refusal(
                model_label,
                "a total combining a composite measure with another measure is answered "
                "only as plain totals side by side, for example SUM(gap), SUM(amount)",
            )
        program = {
            "kind": "composite_measure",
            "operands": operands,
            "combine": combine,
            "output": {
                "shape": "measure",
                "columns": [{"name": measure_names[0], "data_type": "numeric", "source": None}],
                "alignment": [],
            },
        }
    else:
        identities = []
        for name in alignment_names:
            identity = _conformed_identity_by_name(shape, name, model_label=model_label)
            identities.append((name, str(uuid.UUID(str(identity.get("id"))))))
        required = tuple(conformed_id for _name, conformed_id in identities)
        shapes: dict[str, snapshot_resolver.DeployedShape] = {str(model.id): shape}
        for operand in operands:
            if str(operand["model_id"]) not in shapes:
                _, operand_shape = await _operand_shape(
                    db, operand["model_id"], model_label=model_label, project_id=model.project_id,
                )
                shapes[str(operand["model_id"])] = operand_shape
        for name, conformed_id in identities:
            if any(
                _binding_for_group_identity(
                    shapes[str(operand["model_id"])],
                    fact_group_id=str(operand["fact_group_id"]),
                    conformed_id=conformed_id, model_label=model_label,
                ) is None
                for operand in operands
            ):
                # A composite's formula may turn a missing part into a number,
                # so it is never shown empty: every part must reach the field.
                raise _fact_group_membership._composed_refusal(
                    model_label,
                    f'a part of a composite measure of this question is not held by the field "{name}"',
                )
        columns = []
        for index, name in enumerate(measure_names):
            measure = requested[index]
            if measure is None:
                raise _fact_group_membership._composed_refusal(model_label, f"measure {name!r} is unknown")
            if measure is composite:
                columns.append({"name": name, "data_type": "numeric", "source": None})
                continue
            if _is_composite_measure(measure):
                columns.append({
                    "name": name, "data_type": "numeric", "source": None,
                    "combine": composite_combines[str(measure.id)],
                })
                continue
            group_id = _sole_fact_group_for_measure(
                shape, measure, model_label=model_label, required_conformed_ids=required,
            )
            measure_id = str(measure.id)
            operand_id = _available_operand_id(
                _ordinary_measure_operand_id(str(model.id), group_id, measure_id),
                owner_id=measure_id, reserved=used_operand_ids,
            )
            used_operand_ids.add(operand_id)
            operands.append({
                "id": operand_id,
                "model_id": str(model.id),
                "fact_group_id": group_id,
                "measure_ids": [measure_id],
                "dimension_bindings": [],
            })
            columns.append({
                "name": name,
                "data_type": _ordinary_output_data_type(logical_query, name, measure),
                "source": {"operand_id": operand_id, "measure_id": measure_id},
            })
        for index, operand in enumerate(operands, start=1):
            # Each saved definition has its own names. The generated program
            # needs one set of internal names across composite and native operands.
            operand["name"] = f"operand_{index}"
            bindings = []
            for _name, conformed_id in identities:
                binding = _binding_for_group_identity(
                    shapes[str(operand["model_id"])], fact_group_id=str(operand["fact_group_id"]),
                    conformed_id=conformed_id, model_label=model_label,
                )
                if binding is not None and binding.get("id") is not None:
                    bindings.append({
                        "conformed_dimension_id": conformed_id,
                        "binding_id": str(uuid.UUID(str(binding["id"]))),
                        "grain_rank": 0,
                    })
            operand["dimension_bindings"] = bindings
        program = {
            "kind": "table_program",
            "operands": operands,
            "combine": combine,
            "output": {
                "shape": "row_aligned",
                "columns": columns,
                "alignment": [
                    {"conformed_dimension_id": conformed_id, "grain_rank": 0}
                    for _name, conformed_id in identities
                ],
            },
        }
    from shared.recipes.schema import SemanticProgramSchemaError, validate_semantic_program
    try:
        validate_semantic_program(program, allow_column_combines=True)
    except SemanticProgramSchemaError as exc:
        raise _fact_group_membership._composed_refusal(model_label, f"composite measure plan is malformed: {exc}") from exc
    declaration = {
        "id": str(uuid.uuid4()),
        "name": "composite:" + ",".join(str(item.name) for item in composites),
        "semantic_program": program,
        "ordinary_derived": True,
        # The home model's persona allow-list gates each composite measure
        # itself; each operand is gated in its own model by its child query.
        "composite_measures": [{"id": str(item.id), "name": item.name} for item in composites],
    }
    return snapshot_resolver.SelectedSemanticProgram(
        model=model, shape=shape, declaration=declaration, semantic_program=program,
    )


async def scalar_total_has_composite(
    model_id: Any, db: AsyncSession, logical_query: LogicalQuery,
    *, bind_fields: _CompositionBinder | None = None,
) -> bool:
    """Identify the deployed composite surface for a multi-total request.

    Structured callers use this to select the composition entry. Its
    independent-total shortcut also supplies the persona binder. In that
    case keep a report with an unbound ordinary total in the full composer,
    which prepares that operand but leaves its contribution empty.
    """
    names = logical_query.requested_measures or []
    expressions = logical_query.select_expressions or []
    if (not names or max(len(names), len(expressions)) < 2
            or logical_query.requested_dimensions or logical_query.grain):
        return False
    try:
        model_lookup_id = uuid.UUID(str(model_id))
    except (ValueError, TypeError, AttributeError):
        model_lookup_id = model_id
    model = await db.get(Model, model_lookup_id)
    if model is None or getattr(model, "deployed_version_id", None) is None:
        return False
    shape = await snapshot_resolver.resolve_deployed_shape(model, db)
    if shape is None:
        return False
    by_name = {
        str(measure.name).casefold(): measure for measure in shape.measures
    }
    requested = [by_name.get(str(name).casefold()) for name in names]
    if not any(measure is not None and _is_composite_measure(measure) for measure in requested):
        return False
    if bind_fields is None:
        return True
    alignment_names = _fact_group_selection._alignment_names([], logical_query)
    await bind_fields(model, names, alignment_names)
    if not alignment_names:
        return True

    model_label = str(getattr(model, "display_name", None) or model_lookup_id)
    conformed_ids = tuple(
        str(uuid.UUID(str(_conformed_identity_by_name(shape, name, model_label=model_label)["id"])))
        for name in alignment_names
    )
    for measure in requested:
        if measure is None or _is_composite_measure(measure):
            continue
        group_id = _sole_fact_group_for_measure(
            shape, measure, model_label=model_label, required_conformed_ids=conformed_ids,
        )
        if any(
            _binding_for_group_identity(
                shape, fact_group_id=group_id, conformed_id=identity, model_label=model_label,
            ) is None
            for identity in conformed_ids
        ):
            return False
    return True


async def resolve_ordinary_semantic_program_id(
    model_id: Any,
    db: AsyncSession,
    logical_query: LogicalQuery,
    *, bind_measures: _MeasureBinder | None = None,
) -> str | None:
    """Find one matching program from the requested model's deployed shape.

    ``None`` means no declaration describes this ordinary query, so the caller
    must continue through the existing ordinary query path.  A matching set of
    more than one declaration is refused rather than selected by order.
    """
    try:
        model_lookup_id = uuid.UUID(str(model_id))
    except (ValueError, TypeError, AttributeError):
        model_lookup_id = model_id
    model = await db.get(Model, model_lookup_id)
    if model is None or getattr(model, "deployed_version_id", None) is None:
        return None
    shape = await snapshot_resolver.resolve_deployed_shape(model, db)
    if shape is None:
        model_label = str(getattr(model, "display_name", None) or model_lookup_id)
        raise DeployedSnapshotUnavailableError(
            f'Model "{model_label}" is deployed but its deployed snapshot is '
            "unavailable or corrupt."
        )

    matches: list[str] = []
    for declaration in shape.semantic_programs:
        if not _ordinary_program_matches(
            declaration=declaration,
            logical_query=logical_query,
            model=model,
            shape=shape,
        ):
            continue
        try:
            declaration_id = str(uuid.UUID(str(declaration.get("id"))))
        except (ValueError, TypeError, AttributeError):
            # An invalid declaration cannot be selected; strict resolution
            # remains responsible for reporting malformed selected entries.
            continue
        matches.append(declaration_id)
    if matches and bind_measures is not None:
        # Published outputs can have their own names. When a request names a
        # home measure, that name still has to bind before selection can refuse.
        home_names = {str(measure.name).casefold() for measure in shape.measures}
        requested_home_measures = [
            name for name in logical_query.requested_measures if name.casefold() in home_names
        ]
        if requested_home_measures:
            await bind_measures(model, requested_home_measures)
    if len(matches) > 1:
        model_label = str(getattr(model, "display_name", None) or model_lookup_id)
        raise _fact_group_membership._composed_refusal(
            model_label,
            "the ordinary query matches multiple deployed semantic programs; "
            "the published field set must be made unambiguous",
        )
    return matches[0] if matches else None


# Deployed snapshot acquisition stays at its request-pinning owner.
from src.semantic import snapshot_resolver
