"""Resolve ordinary alignment names from the deployed model's dimensions.

Neutral keys use the dimension's existing identity. They create no stored
conformed declaration; every child still binds and proves its own join path.
"""
from __future__ import annotations

from collections.abc import Mapping

from shared.db.runtime_workarea_contracts import type_kind
from shared.semantic.model_table_alias import (
    columns_on_selected_occurrences, resolve_selected_table_occurrences,
)
from src.ir.logical_query import SemanticBindingError, UnsupportedComposedQueryError


def ordinary_identity(shape, name, *, model_label):
    from src.semantic.snapshot_resolver import _composed_refusal, _dimension_families
    from shared.semantic.graph_order import is_fact_table

    key = name.strip().casefold()
    identities = [d for d in shape.conformed_dimensions
                  if str(d.get("name", "")).strip().casefold() == key]
    dimensions = [d for d in shape.dimensions
                  if str(d.name).strip().casefold() == key]
    if len(identities) == 1:
        identity = identities[0]
        backing = {str(b.get("dimension_id")) for b in shape.conformed_bindings_by_id.values()
                   if str(b.get("conformed_dimension_id")) == str(identity["id"])}
        if any(str(d.id) not in backing for d in dimensions):
            raise _composed_refusal(model_label, f'The name "{name}" identifies different fields. Use an unambiguous field name.')
        return identity
    # Fact groups are lined up by a physical key column. A calculated or
    # user-defined field has none, so it is refused in words, not attempted.
    if not identities and len(dimensions) == 1 and getattr(dimensions[0], "source_column_id", None):
        families = _dimension_families(shape, dimensions[0], model_label=model_label)
        if not any(is_fact_table(shape.tables_by_id[table]) for table in families):
            return {"id": str(dimensions[0].id), "name": dimensions[0].name}
    raise UnsupportedComposedQueryError(
        f'The field "{name}" cannot be used across the asked fact groups in model "{model_label}". '
        "Use a field that every asked fact group holds.")


def neutral_binding(shape, *, fact_group_id, dimension_id, model_label):
    from src.semantic.snapshot_resolver import _dimension_families, _fact_group_families

    dimension = shape.dimensions_by_id.get(str(dimension_id))
    if dimension is None:
        return None
    families = _fact_group_families(shape, model_label=model_label).get(str(fact_group_id), set())
    if not _dimension_families(shape, dimension, model_label=model_label).issubset(families):
        return None
    return {"id": str(dimension.id), "dimension_id": str(dimension.id)}


def resolve_neutral_binding(shape, *, model_id, fact_group_id, dimension_id):
    from src.semantic.snapshot_resolver import ResolvedConformedBinding

    dimension = shape.dimensions_by_id[str(dimension_id)]
    group = next(g for g in shape.fact_groups if str(g["id"]) == str(fact_group_id))
    columns, _tables = resolve_selected_table_occurrences(
        shape.tables_by_id, shape.columns_by_id,
        [b["model_table_id"] for b in group["table_bindings"]],
    )
    column = columns.get(str(dimension.source_column_id))
    if not isinstance(column, Mapping):
        raise UnsupportedComposedQueryError(f'The dimension "{dimension.name}" has no usable key in this query.')
    _kind, sql_type = type_kind(column["data_type"])
    return ResolvedConformedBinding(
        conformed_dimension_id=str(dimension.id), binding_id=str(dimension.id),
        dimension_id=str(dimension.id), grain_rank=0,
        key_column_id=str(column["id"]), key_column_name=column["column_name"],
        key_data_type=sql_type, key_table_id=str(column["model_table_id"]),
        semantic_key=dimension.name, dimension_name=dimension.name,
        model_id=str(model_id), fact_group_id=str(fact_group_id), compatibility="exact",
    )


def conformed_name_dimensions(shape, query, measures, dimensions):
    """Bind a conformed name through the caller's admitted backing dimensions.

    ``measures`` and ``dimensions`` are the fields this bind has already
    admitted for the caller. An ordinary bind needs exactly one backing in
    the selected FactGroup. A composition probe just needs a backing in the
    home model, since each operand will bind its local dimension separately.
    """
    import copy

    from src.semantic.snapshot_resolver import measure_belongs_to_fact_group

    composition_probe = getattr(query, "bind_composed_dimensions", False)
    group = getattr(query, "composed_fact_group_id", None)
    if group is None:
        # The caller's own choice settles the group for naming. Whether that
        # group can answer the question is decided after binding, as always.
        chosen = getattr(query, "requested_fact_group_hint", None)
        if chosen is not None and any(str(g["id"]) == str(chosen) for g in shape.fact_groups):
            group = str(chosen)
    if group is None and not composition_probe:
        asked = {str(name).casefold() for name in (getattr(query, "requested_measures", None) or [])}
        requested = [m for m in measures if str(m.name).casefold() in asked]
        if not requested:
            return []
        groups = []
        for candidate in shape.fact_groups:
            try:
                if all(measure_belongs_to_fact_group(shape, m, str(candidate["id"]),
                                                     model_label=query.model_id) for m in requested):
                    groups.append(str(candidate["id"]))
            except SemanticBindingError:
                return []
        if len(groups) != 1:
            return []
        group = groups[0]
    admitted = {str(d.id): d for d in dimensions}
    taken = {str(f.name).casefold() for f in [*measures, *dimensions]}
    own = {str(d.name).casefold(): d for d in dimensions}
    # Every place the statement names a field: shown, filtered, or the input
    # of an aggregate (COUNT(DISTINCT region) is read as a requested measure).
    asked_names = {str(n).casefold() for n in [
        *(getattr(query, "requested_dimensions", None) or []),
        *(getattr(query, "requested_measures", None) or []),
        *(getattr(f, "dimension_name", None) for f in (getattr(query, "filters", None) or [])),
    ] if n}
    names = []
    for identity in shape.conformed_dimensions:
        name = str(identity.get("name") or "").strip()
        if not name:
            continue
        backing = [admitted[str(b.get("dimension_id"))] for b in shape.conformed_bindings_by_id.values()
                   if str(b.get("conformed_dimension_id")) == str(identity["id"])
                   and (composition_probe or str(b.get("fact_group_id")) == str(group))
                   and str(b.get("dimension_id")) in admitted]
        if name.casefold() in taken:
            # An ordinary field of that name keeps its meaning when it is the
            # same field. When the caller's model holds two different fields
            # under one name, a question that uses the name is refused, as it
            # is across fact groups; neither meaning is chosen.
            native = own.get(name.casefold())
            if (len(backing) == 1 and native is not None and str(native.id) != str(backing[0].id)
                    and name.casefold() in asked_names):
                raise SemanticBindingError(
                    f'The name "{name}" identifies different fields. Use an unambiguous field name.')
            continue
        if not backing or (not composition_probe and len(backing) != 1):
            continue
        named = copy.copy(backing[0])
        named.name = name
        names.append(named)
    return names


def selected_group_columns(bound, columns):
    """Give compatibility the same canonical-to-occurrence map as source SQL."""
    shape = bound.deployed_shape
    group_id = bound.logical_query.composed_fact_group_id
    if not group_id or shape is None:
        return columns
    group = next(g for g in shape.fact_groups if str(g["id"]) == str(group_id))
    return columns_on_selected_occurrences(
        shape.tables_by_id, shape.columns_by_id,
        [b["model_table_id"] for b in group["table_bindings"]], columns,
    )


def time_rank(dimension):
    """Position of a field's time level, finest first; None when it has none."""
    from shared.semantic.time_variants_sql import _TIME_GRAIN_RANK

    read = dimension.get if isinstance(dimension, Mapping) else (lambda key: getattr(dimension, key, None))
    # A plain field declares its level as time_grain, a hierarchy level as time_unit.
    return _TIME_GRAIN_RANK.get(str(read("time_grain") or read("time_unit") or "").strip().lower())


def group_time_level(shape, group, *, model_label):
    """The time level a fact group is held at: the finest date field of its own fact tables.

    None when its fact tables carry no date field with a level. The level
    depends only on the deployed shape, so it is kept on the shape per group
    (Bug-11288); the group object itself is held so a different group object
    with the same id never reads another's level.
    """
    from src.semantic.fact_group_selection import deployed_shape_memo

    memo = deployed_shape_memo(shape)
    levels = memo.setdefault("group_time_levels", {}) if memo is not None else None
    key = str(group.get("id"))
    if levels is not None and key in levels and levels[key][0] is group:
        return levels[key][1]
    level = _resolve_group_time_level(shape, group, model_label=model_label)
    if levels is not None:
        levels[key] = (group, level)
    return level


def _resolve_group_time_level(shape, group, *, model_label):
    from shared.semantic.graph_order import is_fact_table
    from src.semantic.snapshot_resolver import _canonical_table_family, _dimension_families

    own = {
        _canonical_table_family(shape, binding["model_table_id"], model_label=model_label)
        for binding in group["table_bindings"]
        if is_fact_table(shape.tables_by_id[str(binding["model_table_id"])])
    }
    ranks = []
    for dimension in shape.dimensions:
        rank = time_rank(dimension)
        if rank is None:
            continue
        try:
            families = _dimension_families(shape, dimension, model_label=model_label)
        except SemanticBindingError:
            continue
        if families and families <= own:
            ranks.append(rank)
    return min(ranks, default=None)

