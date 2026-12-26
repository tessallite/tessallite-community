"""A time variant's date and period levels in the source rewrite.

The rule is owned by ``shared.semantic.variant_date``: a variant's date is its
base measure's default date dimension, and a calendar hierarchy supplies period
levels only when it is built on that date. This module applies the rule to one
bound query:

* the date binds over the caller's persona-scoped model
  (``BoundQuery.persona_date_surface``; SQL generation rule 4). There is no
  access check after binding and no comparison of names;
* the periods of a variant on a report are the time fields built on its date.
  A time field of another date is a grouping only;
* a variant with no usable date is refused with a message that names the
  measure and the setting, never a hidden field, and returns no number.

Nothing here picks a "first" or "finest" date, and nothing reads the aggregate
or pocket inventory.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Iterable, Sequence

from sqlglot import exp

from shared.schemas.measure_kinds import is_time_variant
from shared.semantic.variant_date import (
    SETTING_LABEL,
    DateReference,
    date_joins,
    hierarchy_built_on,
    missing_base_date_message,
    variant_date_reference,
)
from src.ir.logical_query import (
    DeployedSnapshotUnavailableError,
    ModelNotDeployedError,
    SemanticBindingError,
)
from src.rewrite.calendar_support import (
    _is_time_dimension,
    default_date_on_persona_surface,
)


def unshown_time_comparisons(bound_query: Any) -> list[Any]:
    """Time comparisons a statement uses and does not show.

    A statement can test or sort by a measure it does not return: a
    grouped-value condition (``HAVING``, a measure filter) or a sort key. Such
    a time comparison has no stored column to read; like a shown one it is an
    operation on hierarchy members over the persona model query. The measures
    a statement returns are resolved by the binder; these are found here, from
    the same deployed model, so that every route treats them alike: the source
    route calculates them, the aggregate and pocket routes decline.

    The binder has already refused a name outside the caller's persona
    surface, and the date of each one binds over that surface where it is
    resolved; nothing here decides visibility.
    """
    logical = getattr(bound_query, "logical_query", None)
    shown = {
        str(getattr(measure, "name", "")).casefold()
        for measure in getattr(bound_query, "resolved_measures", None) or []
    }
    found: dict[str, Any] = {}

    def _keep(measure: Any) -> None:
        name = getattr(measure, "name", None)
        if (
            name
            and is_time_variant(measure)
            and name.casefold() not in shown
        ):
            found.setdefault(name.casefold(), measure)

    for predicate in getattr(bound_query, "resolved_measure_filters", None) or []:
        _keep(getattr(predicate, "measure", None))

    resolved_having = getattr(bound_query, "resolved_having", None)
    if resolved_having is not None and getattr(logical, "having_raw", None):
        for measure in resolved_having.measures.values():
            _keep(measure)
        names: set[str] = set()
    else:
        names = {str(name) for name in getattr(logical, "having_columns", None) or []}
    has_order = bool(
        getattr(logical, "order_by", None)
        or getattr(logical, "has_unresolvable_order", False)
    )
    resolved_order = getattr(bound_query, "resolved_order", None) if has_order else None
    if resolved_order is not None:
        for measure in resolved_order.measures.values():
            _keep(measure)
    else:
        names |= {str(name) for name, _direction in getattr(logical, "order_by", None) or []}
        if getattr(logical, "has_unresolvable_order", False):
            # A sort by an expression (ORDER BY SUM(m)) is kept as written; its
            # column names are read from the same parse the rewrite sorts by.
            from src.rewrite.source_sql import _extract_raw_order_node

            order = _extract_raw_order_node(logical)
            if order is not None:
                names |= {column.name for column in order.find_all(exp.Column)}
    # A SELECT alias or a dimension of that name is what the statement means.
    taken = {
        str(alias).casefold()
        for alias in getattr(logical, "order_by_alias_names", None) or ()
    }
    taken |= {
        str(item.alias).casefold()
        for item in getattr(logical, "select_expressions", None) or []
        if getattr(item, "alias", None)
    }
    taken |= {
        str(name).casefold()
        for name in getattr(bound_query, "resolved_dimensions_by_name", None) or {}
    }
    wanted = {name.casefold() for name in names} - taken
    if wanted:
        shape = getattr(bound_query, "deployed_shape", None)
        for measure in getattr(shape, "measures", None) or []:
            if str(getattr(measure, "name", "")).casefold() in wanted:
                _keep(measure)
    return list(found.values())


def with_unshown_time_comparisons(bound_query: Any) -> Any:
    """The bound query with its unshown time comparisons among its measures.

    ``unshown_measure_names`` records which ones the answer does not return.
    """
    if getattr(bound_query, "unshown_measure_names", None):
        return bound_query
    unshown = unshown_time_comparisons(bound_query)
    if not unshown:
        return bound_query
    return replace(
        bound_query,
        resolved_measures=[*bound_query.resolved_measures, *unshown],
        unshown_measure_names=frozenset(measure.name for measure in unshown),
    )


def statement_time_comparisons(bound_query: Any) -> list[str]:
    """Names of every time comparison a statement uses, shown or not."""
    return [
        measure.name for measure in bound_query.resolved_measures
        if is_time_variant(measure)
    ] + [
        measure.name for measure in (
            [] if getattr(bound_query, "unshown_measure_names", None)
            else unshown_time_comparisons(bound_query)
        )
    ]


def variant_base(measure: Any, base_map: dict) -> Any | None:
    """The measure whose default date a variant works from.

    A stored variant uses the base named by ``variant_of_measure_id``, read
    from the same deployed model; when that base cannot be resolved the
    variant has no date. A measure used as a time comparison through a client
    hint is its own base.
    """
    if getattr(measure, "variant_of_measure_id", None) is None:
        return measure
    return base_map.get(getattr(measure, "name", None))


def _level_keys(row: dict) -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    for level in row.get("levels", None) or []:
        key_id = level.get("key_attribute_id")
        if key_id is None:
            continue
        kind = (
            "uda" if level.get("key_attribute_source") == "user_defined_attribute"
            else "column"
        )
        keys.add((kind, str(key_id)))
    return keys


def dimension_hierarchy_ids(
    dimension: Any, hierarchy_rows: Sequence[dict], *, time_only: bool = False,
) -> set[str]:
    """The hierarchies that declare a dimension's attribute as a level key.

    Identity is by id (the dimension's own ``hierarchy_id``, or its column or
    user-defined attribute named as a level key). Names, types and formulas
    are not read. ``time_only`` keeps hierarchies declared as time.
    """
    rows = [
        row for row in hierarchy_rows
        if not time_only or row.get("dimension_kind") == "time"
    ]
    own = getattr(dimension, "hierarchy_id", None)
    if own is not None:
        return {str(row.get("id")) for row in rows if str(row.get("id")) == str(own)}
    uda_id = getattr(dimension, "user_defined_attribute_id", None)
    column_id = getattr(dimension, "source_column_id", None)
    if uda_id is not None:
        key = ("uda", str(uda_id))
    elif column_id is not None:
        key = ("column", str(column_id))
    else:
        return set()
    return {str(row.get("id")) for row in rows if key in _level_keys(row)}


@dataclass(frozen=True)
class VariantAxis:
    """One variant's date and the hierarchies that supply its periods."""

    measure_name: str
    base: Any
    reference: DateReference | None
    declared_hierarchy_id: Any
    hierarchy_ids: frozenset[str]
    hierarchy_rows: tuple
    refusal: SemanticBindingError | None = None

    def require(self) -> None:
        if self.refusal is not None:
            raise self.refusal

    def backs(self, dimension: Any) -> bool:
        """The dimension is the date itself (same column or attribute)."""
        if self.reference is None:
            return False
        kind, ref_id = self.reference
        attribute = (
            "source_column_id" if kind == "column" else "user_defined_attribute_id"
        )
        if kind == "column" and getattr(
            dimension, "user_defined_attribute_id", None,
        ) is not None:
            return False
        value = getattr(dimension, attribute, None)
        return value is not None and str(value) == str(ref_id)

    def holds(self, dimension: Any) -> bool:
        """The dimension is the date or a period level built on it."""
        return self.backs(dimension) or bool(
            self.hierarchy_ids
            & dimension_hierarchy_ids(dimension, self.hierarchy_rows)
        )

    def dimensions(self, dimensions: Iterable[Any]) -> list:
        """The time dimensions among ``dimensions`` that are this axis."""
        return [
            dimension for dimension in dimensions
            if _is_time_dimension(dimension) and self.holds(dimension)
        ]


def missing_variant_date_error(measure: Any, base: Any) -> SemanticBindingError:
    name = getattr(measure, "name", "")
    base_name = getattr(base, "name", None)
    if base_name is None or base_name == name:
        return SemanticBindingError(
            f"Measure {name!r} is calculated as a time comparison, which works "
            f"from the measure's {SETTING_LABEL}, and that is not set. Set the "
            f"{SETTING_LABEL} on the measure and deploy the model."
        )
    return SemanticBindingError(
        missing_base_date_message(name, base_name).replace(
            f"on '{base_name}'.", f"on '{base_name}' and deploy the model.",
        )
    )


def unavailable_variant_date_error(measure: Any) -> SemanticBindingError:
    """Refusal for a caller whose model does not hold the variant's date.

    Names the measure and the setting, never the date field itself.
    """
    return SemanticBindingError(
        f"Measure {getattr(measure, 'name', '')!r} is a time comparison and "
        f"works from the {SETTING_LABEL} of its base measure. That date is not "
        f"available with your current access, so the measure cannot be "
        f"calculated for you. Ask the model owner for access to it."
    )


def unjoinable_variant_date_error(measure: Any) -> SemanticBindingError:
    return SemanticBindingError(
        f"Measure {getattr(measure, 'name', '')!r}: the {SETTING_LABEL} of its "
        f"base measure cannot be joined to the measure's table in this query. "
        f"Join the two tables in the model, or choose a {SETTING_LABEL} on the "
        f"measure's own table, and deploy the model."
    )


def resolve_variant_axis(
    measure: Any,
    base: Any | None,
    *,
    bound_query: Any,
    hierarchy_rows: Sequence[dict],
    joins: Iterable[Any],
) -> VariantAxis:
    """Resolve one variant's date and period hierarchies for this caller."""
    name = getattr(measure, "name", "")
    declared = getattr(measure, "hierarchy_id", None)
    rows = tuple(hierarchy_rows or ())

    def _axis(reference, hierarchy_ids=frozenset(), refusal=None) -> VariantAxis:
        return VariantAxis(
            measure_name=name, base=base, reference=reference,
            declared_hierarchy_id=declared, hierarchy_ids=frozenset(hierarchy_ids),
            hierarchy_rows=rows, refusal=refusal,
        )

    reference = variant_date_reference(measure, base) if base is not None else None
    if reference is None:
        return _axis(None, refusal=missing_variant_date_error(measure, base))
    if not default_date_on_persona_surface(bound_query, base):
        return _axis(reference, refusal=unavailable_variant_date_error(measure))

    # Bug-11016: every hierarchy built on the date supplies period levels.
    # The comparison follows the hierarchy whose fields the report uses; the
    # hierarchy's calendar type and the variant's own declared hierarchy do
    # not restrict it.
    joins = list(joins or ())
    return _axis(reference, {
        str(row.get("id")) for row in rows
        if hierarchy_built_on(row, reference, joins)
    })


def resolve_variant_axes(
    bound_query: Any,
    base_map: dict,
    *,
    hierarchy_rows: Sequence[dict],
    joins: Iterable[Any],
    measures: Iterable[Any] | None = None,
) -> dict[str, VariantAxis]:
    """The axis of every time variant in the query, keyed by measure name."""
    # A calendar reached through a dimension alias is built on the date that
    # alias is joined to; the alias rows come from the version the query runs
    # against.
    shape = getattr(bound_query, "deployed_shape", None)
    joins = date_joins(
        joins,
        (getattr(shape, "tables_by_id", None) or {}).values(),
        (getattr(shape, "columns_by_id", None) or {}).values(),
    )
    axes: dict[str, VariantAxis] = {}
    for measure in (
        bound_query.resolved_measures if measures is None else measures
    ):
        if not is_time_variant(measure):
            continue
        axes[measure.name] = resolve_variant_axis(
            measure, variant_base(measure, base_map),
            bound_query=bound_query, hierarchy_rows=hierarchy_rows, joins=joins,
        )
    return axes


def query_variant_axes(bound_query: Any) -> dict[str, VariantAxis]:
    """The variant axes of a bound query, for callers without a database.

    The source rewrite resolves them once (``BoundQuery.variant_axes``). A
    caller that runs before or beside it (the aggregate rewrite) resolves them
    from the deployed version pinned on the query: bases, hierarchies and
    joins all come from that one version.
    """
    axes = getattr(bound_query, "variant_axes", None)
    if axes is not None:
        return axes
    shape = getattr(bound_query, "deployed_shape", None)
    by_id = {
        str(getattr(measure, "id", None)): measure
        for measure in getattr(shape, "measures", None) or []
        if getattr(measure, "id", None) is not None
    }
    base_map = {
        measure.name: by_id[base_id]
        for measure in bound_query.resolved_measures
        if (base_id := str(getattr(measure, "variant_of_measure_id", None))) in by_id
    }
    return resolve_variant_axes(
        bound_query, base_map,
        hierarchy_rows=getattr(shape, "hierarchy_rows", None) or [],
        joins=getattr(shape, "join_rows", None) or [],
    )


def variant_hierarchy_rows(bound_query: Any) -> list[dict]:
    """Take period hierarchies from the same snapshot used by the binder."""
    shape = getattr(bound_query, "deployed_shape", None)
    if shape is not None:
        return list(getattr(shape, "hierarchy_rows", None) or [])
    if getattr(bound_query.model, "deployed_version_id", None) is None:
        raise ModelNotDeployedError("Deploy the model before querying its calendar periods.")
    raise DeployedSnapshotUnavailableError(
        "The deployed model snapshot is unavailable; redeploy the model "
        "before querying its calendar periods."
    )
