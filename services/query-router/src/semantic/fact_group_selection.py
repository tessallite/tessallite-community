"""Fact-group selection for a bound query and the execution-support checks (Bug-10470: split out of ``snapshot_resolver``)."""
from __future__ import annotations

from shared.semantic import graph_order as _graph_order
from src.semantic import fact_group_membership as _fact_group_membership

from collections.abc import Mapping
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from src.semantic import snapshot_resolver

from sqlalchemy.ext.asyncio import AsyncSession

from shared.security.predicate_compiler import SecurityColumnOwner
from src.ir.logical_query import LogicalQuery
from src.ir.logical_query import SemanticBindingError
from src.ir.logical_query import UnsupportedComposedQueryError


def ensure_fact_group_execution_supported(
    shape: snapshot_resolver.DeployedShape,
    *,
    model_label: Any,
    logical_query: LogicalQuery | None = None,
    allow_unselected: bool = False,
    allow_exact_source: bool = False,
) -> None:
    """Guard FactGroup/SemanticProgram serving before one-fact execution.

    FactGroup membership is validated from the deployed table-occurrence IDs.
    A selected or sole group can continue through the old one-fact route only
    when it contains exactly one fact-table occurrence; dimensions and other
    non-fact members remain allowed. Governed selection can admit multiple
    occurrences with ``allow_exact_source``; routing then requires the exact
    source construction after security injection. Other callers retain the
    multi-fact refusal until their execution paths are verified. More than
    one group is deliberately published and pinned, but cannot be routed by
    this path until the complete bound request proves which group covers it.
    During binding, ``allow_unselected`` permits this function to validate the
    deployed declarations before that request is complete; the post-bind
    governed selector may then admit a sole eligible group or choose among
    proven-equivalent candidates. This structural escape never serves an
    unselected query. Keeping this check against the deployed shape (rather
    than mutable model tables) makes the refusal follow the same immutable
    authority as the query that would otherwise be served. Valid
    shared-calculation declarations are not query-router measures: their
    existing agent runner refuses execution until semantic-program execution is
    enabled, while ordinary model queries must remain available.
    """
    malformed_programs = [
        row for row in shape.semantic_programs if not isinstance(row, dict)
    ]
    if malformed_programs:
        raise UnsupportedComposedQueryError(
            f'Model "{model_label}" contains an invalid shared-calculation '
            "declaration. The published definition is intact, but serving is "
            "refused until the declaration is repaired."
        )
    malformed = [row for row in shape.fact_groups if not isinstance(row, dict)]
    if malformed:
        raise UnsupportedComposedQueryError(
            f'Model "{model_label}" contains an invalid fact-group declaration. '
            "The published definition is intact, but serving is refused until "
            "the declaration is repaired."
        )
    memo = deployed_shape_memo(shape)
    validated_groups: list[tuple[dict[str, Any], int]] | None = (
        memo.get("validated_fact_groups") if memo is not None else None
    )
    if validated_groups is None:
        validated_groups = []
        seen_group_ids: set[str] = set()
        for group in shape.fact_groups:
            raw_group_id = group.get("id")
            group_key = str(raw_group_id).strip() if raw_group_id is not None else ""
            if group_key and group_key in seen_group_ids:
                raise UnsupportedComposedQueryError(
                    f'Model "{model_label}" contains duplicate fact-group id '
                    f"{group_key}."
                )
            if group_key:
                seen_group_ids.add(group_key)
            _member_ids, fact_occurrences = _fact_group_membership._validate_fact_group_membership(
                shape,
                group,
                model_label=model_label,
            )
            validated_groups.append((group, fact_occurrences))
        if memo is not None:
            memo["validated_fact_groups"] = validated_groups
    selected_group_id = getattr(logical_query, "composed_fact_group_id", None)
    if selected_group_id is not None:
        selected_group_id = str(selected_group_id)
        if logical_query is None or not selected_group_id:
            raise UnsupportedComposedQueryError(
                f'Model "{model_label}" has an invalid composed fact-group '
                "selection. The child query is refused."
            )
        selected_groups = [
            (group, fact_count)
            for group, fact_count in validated_groups
            if str(group.get("id")) == selected_group_id
        ]
        if len(selected_groups) != 1:
            raise UnsupportedComposedQueryError(
                f'Model "{model_label}" selected fact group '
                f"{selected_group_id} is not in its deployed snapshot."
            )
        fact_occurrences = selected_groups[0][1]
        if fact_occurrences != 1 and not (allow_exact_source and fact_occurrences > 1):
            raise UnsupportedComposedQueryError(
                f'Model "{model_label}" selected fact group '
                f"{selected_group_id} contains {fact_occurrences} fact-table "
                "occurrences; exact multi-fact execution is not enabled."
            )
        # A semantic-program child may use the ordinary binder/router path for
        # this one fact group; every unselected multi-group query remains
        # refused below.
        return
    group_count = len(shape.fact_groups)
    if group_count == 0:
        return
    # The binder invokes this function once before it has finished resolving
    # the query.  That call is a structural snapshot check only: the complete
    # bound request selects the group below.  No caller may use this escape to
    # execute an unselected multi-group query; the final call is made after
    # ``select_fact_group_for_bound_query`` has set the internal marker and
    # therefore still applies the normal execution guard.
    if allow_unselected:
        return
    if group_count == 1:
        _group, fact_occurrences = validated_groups[0]
        if fact_occurrences != 1:
            raise UnsupportedComposedQueryError(
                f'Model "{model_label}" contains a single fact-group '
                f"with {fact_occurrences} fact-table occurrences; exact "
                "multi-fact execution is not enabled."
            )
        return
    raise UnsupportedComposedQueryError(
        f'Model "{model_label}" has {group_count} fact groups and this question was not '
        "matched to one of them. Ask with fields that one fact group holds, or with "
        "fields its fact groups share."
    )


def deployed_shape_memo(shape: Any) -> dict[str, Any] | None:
    """Facts derived only from one deployed shape, kept on that shape.

    A ``DeployedShape`` is built once per deployed version and never changed
    afterwards; a deploy builds a new one. Its group validation, group
    families, group table occurrences and group time levels therefore hold for
    as long as the shape does, and are worked out once instead of once per
    field of every governed check (Bug-13187, Bug-11288). The memo is a plain
    attribute, not a dataclass field, so a copy of the shape starts empty.
    Only successful results are kept: a refusal is raised again on every call.
    Shape doubles that are not a ``DeployedShape`` get no memo. The memo also
    records the shape's input collections and starts again when one of them
    is replaced, so it never answers for inputs it was not built from.
    """
    from src.semantic.snapshot_resolver import DeployedShape

    if not isinstance(shape, DeployedShape):
        return None
    inputs = tuple(getattr(shape, name, None) for name in _MEMO_INPUTS)
    state = vars(shape).get("_derived_memo")
    if state is None or len(state[0]) != len(inputs) or any(
        held is not current for held, current in zip(state[0], inputs)
    ):
        state = (inputs, {})
        vars(shape)["_derived_memo"] = state
    return state[1]


# The deployed collections every memoised fact is derived from.
_MEMO_INPUTS = (
    "measures", "dimensions", "fact_groups", "tables_by_id", "columns_by_id",
    "user_defined_attribute_rows", "semantic_programs",
)


def _shape_row_value(row: Any, name: str, default: Any = None) -> Any:
    """Read one deployed-snapshot value from a mapping or hydrated row."""
    if isinstance(row, Mapping):
        return row.get(name, default)
    return getattr(row, name, default)


def is_virtual_row_count(measure: Any) -> bool:
    """True for COUNT(*): a query-level row count that reads no source column.

    It can be selected by a sole group; with multiple groups the absence of
    physical lineage must remain ambiguous rather than first-match.
    """
    return str(_shape_row_value(measure, "name") or "") == "__row_count"


def _canonical_table_family(
    shape: snapshot_resolver.DeployedShape,
    table_id: Any,
    *,
    model_label: Any,
) -> str:
    """Return a table's canonical family, validating one explicit alias hop."""
    key = str(table_id).strip() if table_id is not None else ""
    tables = getattr(shape, "tables_by_id", None)
    if not key or not isinstance(tables, Mapping):
        raise _fact_group_membership._composed_refusal(model_label, "deployed source tables are malformed")
    table = tables.get(key)
    if not isinstance(table, Mapping):
        raise _fact_group_membership._composed_refusal(
            model_label, "fact-group dependency references an unknown source table"
        )
    row_id = _shape_row_value(table, "id")
    if row_id is None or str(row_id).strip() != key:
        raise _fact_group_membership._composed_refusal(
            model_label, "deployed source table mapping key does not match its id"
        )
    alias_of = _shape_row_value(table, "alias_of_table_id")
    if alias_of is None or not str(alias_of).strip():
        return key
    parent_key = str(alias_of).strip()
    parent = tables.get(parent_key)
    if not isinstance(parent, Mapping):
        raise _fact_group_membership._composed_refusal(
            model_label, "fact-group dependency alias parent is missing"
        )
    parent_id = _shape_row_value(parent, "id")
    if parent_id is None or str(parent_id).strip() != parent_key:
        raise _fact_group_membership._composed_refusal(
            model_label, "deployed source table alias parent is malformed"
        )
    if _shape_row_value(parent, "alias_of_table_id"):
        raise _fact_group_membership._composed_refusal(
            model_label, "fact-group dependency alias parent cannot itself be an alias"
        )
    return parent_key


def _fact_group_families(
    shape: snapshot_resolver.DeployedShape,
    *,
    model_label: Any,
) -> dict[str, set[str]]:
    """Build validated canonical-family membership for each deployed group."""
    memo = deployed_shape_memo(shape)
    cached = memo.get("fact_group_families") if memo is not None else None
    if cached is None:
        cached = {key: frozenset(value) for key, value in _resolve_fact_group_families(
            shape, model_label=model_label,
        ).items()}
        if memo is not None:
            memo["fact_group_families"] = cached
    return {key: set(value) for key, value in cached.items()}


def _group_table_ids(shape: snapshot_resolver.DeployedShape) -> dict[str, frozenset[str]]:
    """Each deployed group's own table occurrences, by group id (read-only)."""
    memo = deployed_shape_memo(shape)
    cached = memo.get("group_table_ids") if memo is not None else None
    if cached is None:
        cached = {
            str(_shape_row_value(group, "id")): frozenset(
                str(_shape_row_value(binding, "model_table_id"))
                for binding in _shape_row_value(group, "table_bindings")
            )
            for group in shape.fact_groups
        }
        if memo is not None:
            memo["group_table_ids"] = cached
    return cached


def _resolve_fact_group_families(
    shape: snapshot_resolver.DeployedShape,
    *,
    model_label: Any,
) -> dict[str, set[str]]:
    groups = getattr(shape, "fact_groups", None)
    if not isinstance(groups, list):
        raise _fact_group_membership._composed_refusal(model_label, "deployed fact-group declarations are malformed")
    result: dict[str, set[str]] = {}
    for group in groups:
        if not isinstance(group, Mapping):
            raise _fact_group_membership._composed_refusal(model_label, "deployed fact-group declarations are malformed")
        group_id = _shape_row_value(group, "id")
        group_key = str(group_id).strip() if group_id is not None else ""
        if not group_key:
            raise _fact_group_membership._composed_refusal(model_label, "fact group has no stable id")
        bindings = _shape_row_value(group, "table_bindings")
        if not isinstance(bindings, list) or not bindings:
            raise _fact_group_membership._composed_refusal(model_label, "fact group table bindings are missing or empty")
        families: set[str] = set()
        for binding in bindings:
            if not isinstance(binding, Mapping):
                raise _fact_group_membership._composed_refusal(model_label, "fact group table bindings are malformed")
            table_id = _shape_row_value(binding, "model_table_id")
            families.add(_canonical_table_family(shape, table_id, model_label=model_label))
        if group_key in result:
            raise _fact_group_membership._composed_refusal(model_label, f"duplicate fact-group id {group_key}")
        result[group_key] = families
    return result


def _column_family(
    shape: snapshot_resolver.DeployedShape,
    column_id: Any,
    *,
    model_label: Any,
    canonical: bool = True,
) -> str:
    """Resolve one stable deployed column to its canonical table family."""
    key = str(column_id).strip() if column_id is not None else ""
    columns = getattr(shape, "columns_by_id", None)
    if not key or not isinstance(columns, Mapping):
        raise _fact_group_membership._composed_refusal(model_label, "bound dependency has no physical column lineage")
    column = columns.get(key)
    if not isinstance(column, Mapping):
        raise _fact_group_membership._composed_refusal(model_label, "bound dependency physical column is missing or malformed")
    row_id = _shape_row_value(column, "id")
    if row_id is None or str(row_id).strip() != key:
        raise _fact_group_membership._composed_refusal(model_label, "bound dependency column mapping key does not match its id")
    table_id = _shape_row_value(column, "model_table_id")
    if table_id is None or not str(table_id).strip():
        raise _fact_group_membership._composed_refusal(model_label, "bound dependency column has no source table")
    family = _canonical_table_family(shape, table_id, model_label=model_label)
    return family if canonical else str(table_id).strip()


def _dimension_families(
    shape: snapshot_resolver.DeployedShape,
    dimension: Any,
    *,
    model_label: Any,
) -> set[str]:
    """Resolve every physical family used by a bound dimension.

    A normal dimension contributes its key column.  Captions come only from a
    hierarchy level's display attribute, projected as its own resolved
    companion column (Bug-10627 / Bug-10630).
    A calculated dimension has no key column, so its pinned
    ``calc_expression_tables`` are the physical lineage; the expression is
    intentionally not parsed again here.  UDA-backed dimensions use the
    already-pinned UDA table identity.

    The result is kept on the shape per lineage (Bug-13187): it depends only on
    the immutable deployed shape and the lineage, so it is computed once per
    deployed version, not once per probe. The cache is a plain attribute, not a
    dataclass field, so a copy of the shape starts without one. A refusal is
    not kept and is raised again on every call.
    """
    calc_tables = _shape_row_value(dimension, "calc_expression_tables")
    lineage = (
        str(_shape_row_value(dimension, "source_column_id")),
        _shape_row_value(dimension, "calc_expression") is not None,
        tuple(str(t) for t in calc_tables) if isinstance(calc_tables, list) else repr(calc_tables),
        str(_shape_row_value(dimension, "user_defined_attribute_id")),
    )
    memo = deployed_shape_memo(shape)
    cache = memo.setdefault("dimension_families", {}) if memo is not None else None
    if cache is not None and lineage in cache:
        return set(cache[lineage])
    families = _resolve_dimension_families(shape, dimension, model_label=model_label)
    if cache is not None:
        cache[lineage] = frozenset(families)
    return families


def _resolve_dimension_families(
    shape: snapshot_resolver.DeployedShape,
    dimension: Any,
    *,
    model_label: Any,
) -> set[str]:
    source_column_id = _shape_row_value(dimension, "source_column_id")
    families: set[str] = set()
    if source_column_id is not None and str(source_column_id).strip():
        families.add(_column_family(shape, source_column_id, model_label=model_label))
    else:
        calc_expression = _shape_row_value(dimension, "calc_expression")
        if calc_expression is not None:
            calc_tables = _shape_row_value(dimension, "calc_expression_tables")
            if not isinstance(calc_tables, list) or not calc_tables:
                raise _fact_group_membership._composed_refusal(
                    model_label,
                    "calculated dimension table lineage is missing or malformed",
                )
            for table_id in calc_tables:
                families.add(_canonical_table_family(
                    shape, table_id, model_label=model_label,
                ))
        else:
            uda_id = _shape_row_value(dimension, "user_defined_attribute_id")
            if uda_id is not None and str(uda_id).strip():
                rows = getattr(shape, "user_defined_attribute_rows", None)
                if not isinstance(rows, list):
                    raise _fact_group_membership._composed_refusal(model_label, "deployed user-defined-attribute rows are malformed")
                matches = [
                    row for row in rows
                    if isinstance(row, Mapping)
                    and str(_shape_row_value(row, "id")).strip() == str(uda_id).strip()
                ]
                if len(matches) != 1:
                    raise _fact_group_membership._composed_refusal(model_label, "bound dimension user-defined attribute is missing or ambiguous")
                families.add(_canonical_table_family(
                    shape,
                    _shape_row_value(matches[0], "table_id"),
                    model_label=model_label,
                ))
            else:
                raise _fact_group_membership._composed_refusal(model_label, "bound dimension has zero physical lineage")

    if not families:
        raise _fact_group_membership._composed_refusal(model_label, "bound dimension has zero physical lineage")
    return families


def _lookup_named_dependency(
    rows: Any,
    name: Any,
    *,
    kind: str,
    model_label: Any,
) -> Any | None:
    """Find one already-deployed semantic dependency by exact/casefold name."""
    if not isinstance(rows, list) or not name:
        return None
    text = str(name)
    exact = [row for row in rows if _shape_row_value(row, "name") == text]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise _fact_group_membership._composed_refusal(model_label, f"{kind} dependency {text!r} is duplicated")
    folded = [row for row in rows if str(_shape_row_value(row, "name") or "").casefold() == text.casefold()]
    if len(folded) == 1:
        return folded[0]
    if len(folded) > 1:
        raise _fact_group_membership._composed_refusal(model_label, f"{kind} dependency {text!r} is ambiguous")
    return None


def validate_requested_fact_group(shape: Any, requested_id: str | None, *, model_label: Any) -> None:
    """A public choice must identify a group in this pinned deployed shape."""
    if requested_id is not None and str(requested_id) not in _fact_group_families(shape, model_label=model_label):
        raise _fact_group_membership._composed_refusal(model_label, "requested fact group is not in this deployed model")


def fact_group_binding_surface(surface: Any, requested_id: str) -> Any:
    """Prepare one group's namespace before binding any user references.

    Bug-13031: the complete-query selector cannot narrow an already-expanded
    star. Reuse its dependency proof on INTERNAL metadata fields instead. This
    is not a visibility decision: persona and CLS owners still narrow this
    surface, and the complete governed request must prove the group afterwards.
    The full pinned shape stays private backing for calculations and policies.
    """
    from dataclasses import replace
    from shared.schemas.measure_kinds import is_composite
    from src.ir.logical_query import BoundQuery

    label = getattr(surface.model, "display_name", None) or surface.logical_query.model_id
    requested_id = str(requested_id)
    validate_requested_fact_group(surface.deployed_shape, requested_id, model_label=label)
    probe = BoundQuery(
        logical_query=LogicalQuery(
            model_id=surface.logical_query.model_id,
            protocol=surface.logical_query.protocol,
            raw_query="", requested_measures=[], requested_dimensions=[],
            filters=[], grain=[], order_by=[], limit=None, offset=None,
            query_fingerprint="",
        ),
        model=surface.model, deployed_shape=surface.deployed_shape,
        resolved_measures=[], resolved_dimensions=[], resolved_filters=[],
    )

    # The probe holds one field and nothing else, so a field's verdict depends
    # only on the deployed shape, the field and the group. Each probe of a
    # catalogue build asks it again for every field of the model (Bug-11288):
    # the verdict of a field that is a row of the shape itself is kept on the
    # shape. Other field objects (hierarchy levels and captions built per
    # bind) are proved on every call.
    memo = deployed_shape_memo(surface.deployed_shape)
    own_rows = verdicts = None
    if memo is not None:
        own_rows = memo.get("own_field_rows")
        if own_rows is None:
            own_rows = memo["own_field_rows"] = {
                id(row): row for row in [*surface.deployed_shape.measures, *surface.deployed_shape.dimensions]
            }
        verdicts = memo.setdefault("group_member_verdicts", {})

    def member(field: Any, *, measures: bool) -> bool:
        probe.resolved_measures = [field] if measures else []
        probe.resolved_dimensions = [] if measures else [field]
        try:
            candidates = _fact_group_candidates_for_bound_query(probe, model_label=label)
        except UnsupportedComposedQueryError:
            # A field whose lineage cannot be proved is not a member; it
            # must not take the group's other fields with it.
            return False
        return candidates is not None and requested_id in candidates

    def members(fields: list[Any], *, measures: bool) -> list[Any]:
        admitted = []
        for field in fields:
            # A cross-group calculation has no column on a group's row surface.
            if measures and (is_composite(field) or getattr(field, "cross_model_source_measure_id", None)):
                continue
            if own_rows is not None and own_rows.get(id(field)) is field:
                key = (requested_id, measures, id(field))
                if key not in verdicts:
                    verdicts[key] = member(field, measures=measures)
                verdict = verdicts[key]
            else:
                verdict = member(field, measures=measures)
            if verdict:
                admitted.append(field)
        return admitted

    measures = members(surface.resolved_measures, measures=True)
    dimensions = members(surface.resolved_dimensions, measures=False)
    return replace(
        surface, resolved_measures=measures, resolved_dimensions=dimensions,
        resolved_measures_by_name={field.name: field for field in measures},
        resolved_dimensions_by_name={field.name: field for field in dimensions},
        resolved_filter_dimensions_by_name={field.name: field for field in dimensions},
        persona_narrowed_star=True,
    )


def _fact_group_candidates_for_bound_query(
    bound_query: Any,
    *,
    model_label: Any,
    security_column_owners: tuple[SecurityColumnOwner, ...] = (),
    requested_fact_group_id: str | None = None,
    security_owners_by_group: Mapping[str, tuple[SecurityColumnOwner, ...]] | None = None,
) -> set[str] | None:
    """Find field-covered FactGroups from the complete bound request.

    Declared table families must cover every bound dependency. The final
    chooser refuses multiple groups until equivalence can be proved and
    retains the multi-fact execution guard until exact source SQL is available.
    A preselected
    composition child is restricted to that exact group while its complete,
    post-persona bound dependencies are checked; it is never switched to a
    different candidate.
    """
    shape = getattr(bound_query, "deployed_shape", None)
    logical_query = getattr(bound_query, "logical_query", None)
    # ``resolve_deployed_shape`` always returns a ``DeployedShape`` in the
    # serving path. Keep lightweight legacy/test BoundQuery doubles without a
    # FactGroup contract on the existing route/rewrite path; they represent no
    # selectable deployed groups and must not be mistaken for snapshot data.
    if shape is None or not hasattr(shape, "fact_groups"):
        if requested_fact_group_id is not None:
            raise _fact_group_membership._composed_refusal(model_label, "requested fact group has no deployed model surface")
        return None

    preselected = getattr(logical_query, "composed_fact_group_id", None)
    if preselected is not None:
        # Lane 3: a drill-across child may target a group of linked facts; the
        # router serves it with the exact linked-fact source SQL.
        ensure_fact_group_execution_supported(
            shape,
            model_label=model_label,
            logical_query=logical_query,
            allow_exact_source=True,
        )
        preselected = str(preselected)

    if preselected is None:
        # This performs the structural validation before candidate derivation.
        # It does not permit execution; the final call below uses the selected
        # marker.
        ensure_fact_group_execution_supported(
            shape,
            model_label=model_label,
            logical_query=logical_query,
            allow_unselected=True,
        )
    groups = _fact_group_families(shape, model_label=model_label)
    group_table_ids = _group_table_ids(shape)

    def _group_has_table_occurrence(
        group_id: str, table_id: Any, column_id: Any = None,
    ) -> bool:
        """Require exact occurrence or its explicit, pinned alias lineage."""
        table_key = str(table_id).strip()
        if table_key in group_table_ids.get(group_id, set()):
            return True
        if column_id is None:
            return False
        base_table = shape.tables_by_id.get(table_key)
        base_column = shape.columns_by_id.get(str(column_id).strip())
        if not isinstance(base_table, Mapping) or not isinstance(base_column, Mapping):
            return False
        group = next(
            (g for g in shape.fact_groups if str(_shape_row_value(g, "id")) == group_id),
            None,
        )
        if group is None:
            return False
        matches = []
        for binding in _shape_row_value(group, "table_bindings") or ():
            alias_id = str(_shape_row_value(binding, "model_table_id") or "").strip()
            alias = shape.tables_by_id.get(alias_id)
            if not isinstance(alias, Mapping):
                continue
            if str(_shape_row_value(alias, "alias_of_table_id") or "").strip() != table_key:
                continue
            if any(
                _shape_row_value(alias, field) != _shape_row_value(base_table, field)
                for field in ("source_id", "physical_name", "table_type")
            ):
                continue
            alias_columns = [
                column for column in shape.columns_by_id.values()
                if isinstance(column, Mapping)
                and str(_shape_row_value(column, "model_table_id") or "").strip() == alias_id
                and str(_shape_row_value(column, "alias_of_column_id") or "").strip()
                    == str(column_id).strip()
                and _shape_row_value(column, "column_name")
                    == _shape_row_value(base_column, "column_name")
                and _shape_row_value(column, "data_type")
                    == _shape_row_value(base_column, "data_type")
            ]
            if len(alias_columns) == 1:
                matches.append(alias_id)
        return len(matches) == 1
    if requested_fact_group_id is not None:
        requested_fact_group_id = str(requested_fact_group_id)
        validate_requested_fact_group(shape, requested_fact_group_id, model_label=model_label)
        if preselected is not None and requested_fact_group_id != preselected:
            raise _fact_group_membership._composed_refusal(model_label, "requested fact group conflicts with the published operand group")
    if not groups:
        return None

    # Bug-10328: a complex statement (CTE, derived table, set operation, window,
    # ROLLUP) is served at the source over the model relation. Its dependencies
    # are the model fields that relation reads; the binder's flattened request
    # also carries names the statement defines itself (``rn``), which are not
    # model fields. Use only the relation's field list for such a statement.
    from src.rewrite.model_relation import complex_statement_fields

    complex_fields = complex_statement_fields(bound_query)

    def _bound_items(attr: str) -> Any:
        if complex_fields is not None:
            return ()
        return getattr(bound_query, attr, ()) or ()

    def _logical_items(attr: str) -> Any:
        if complex_fields is not None:
            return ()
        return getattr(logical_query, attr, ()) or ()

    dimensions_by_name = getattr(bound_query, "resolved_dimensions_by_name", {}) or {}
    filter_dimensions = getattr(bound_query, "resolved_filter_dimensions_by_name", {}) or {}
    measures = list(_bound_items("resolved_measures"))

    def _measure_for_id(measure_id: Any) -> Any:
        """Resolve a predicate's stable id against the pinned measure rows."""
        key = str(measure_id).strip() if measure_id is not None else ""
        rows = getattr(shape, "measures", None)
        if not key or not isinstance(rows, list):
            raise _fact_group_membership._composed_refusal(
                model_label,
                "bound measure predicate has no valid deployed measure id",
            )
        matches = [
            row for row in rows
            if str(_shape_row_value(row, "id") or "").strip() == key
        ]
        if len(matches) != 1:
            detail = "missing" if not matches else "duplicated"
            raise _fact_group_membership._composed_refusal(
                model_label,
                f"bound measure predicate measure id is {detail} or ambiguous",
            )
        return matches[0]

    for predicate in _bound_items("resolved_measure_filters"):
        measure_id = _shape_row_value(predicate, "measure_id")
        measure = _measure_for_id(measure_id)
        if not is_virtual_row_count(measure):
            measures.append(measure)

    # Synthetic row count has no physical source column.  It contributes no
    # family requirement; other dependencies (if present) still determine the
    # group, while a row-count-only query remains ambiguous across groups.
    measures = [measure for measure in measures if not is_virtual_row_count(measure)]

    # The existing measure lineage helper is the one authority for direct,
    # variant, UDA-backed and calculated measure forms.  Candidate filtering is
    # done after collecting every bound dependency below; otherwise an
    # order-only measure or a filter-only dimension could be accidentally left
    # out of the group decision.
    # A prepared composition child is already pinned by its published
    # declaration. It may be rejected when post-persona/default-filter
    # dependencies fall outside that group, but it must never be reallocated
    # to another group that happens to cover them.
    candidate_ids = ({preselected} if preselected is not None else set(groups))

    from src.semantic.group_dimensions import group_time_level, time_rank

    required_dimension_families: list[set[str]] = []
    asked_time_ranks: list[int] = []

    # A date grouped through a recognised date function is asked at that
    # function's level (DATE_TRUNC('month', day) is a month), for this query only.
    from shared.semantic.time_variants_sql import _TIME_GRAIN_RANK

    # A date grouped at several levels is asked at the finest of them, and a
    # date also grouped as it is written is asked at its own level.
    grouped_levels: dict[str, Any] = {}
    for grain, column in _logical_items("time_period_grains"):
        key, level = str(column).casefold(), _TIME_GRAIN_RANK.get(str(grain).strip().lower())
        known = grouped_levels.get(key, level)
        grouped_levels[key] = None if level is None or known is None else min(known, level)
    for name in _logical_items("grain"):
        grouped_levels.pop(str(name).casefold(), None)

    def _families_of(dimension: Any, *, as_written: bool = False) -> set[str]:
        rank = time_rank(dimension)
        if rank is not None:
            # A filter reads the field as it is written; only a grouping is rolled up.
            grouped = None if as_written else grouped_levels.get(str(getattr(dimension, "name", "")).casefold())
            asked_time_ranks.append(max(rank, grouped) if grouped is not None else rank)
        return _dimension_families(shape, dimension, model_label=model_label)

    def _dimension_for_name(name: Any) -> Any | None:
        if not name:
            return None
        text = str(name)
        return (
            dimensions_by_name.get(text)
            or filter_dimensions.get(text)
            # Explicit hierarchy levels may be curation-hidden in the name
            # map, but remain canonical objects on this persona-bound request.
            or _lookup_named_dependency(
                list(_bound_items("resolved_dimensions")), text,
                kind="dimension", model_label=model_label,
            )
            or _lookup_named_dependency(
                getattr(shape, "dimensions", []), text,
                kind="dimension", model_label=model_label,
            )
        )

    def _measure_for_name(name: Any) -> Any | None:
        if not name:
            return None
        return _lookup_named_dependency(
            getattr(shape, "measures", []), name,
            kind="measure", model_label=model_label,
        )

    # Representable WHERE filters are part of the bound request even when the
    # filtered dimension is not projected.  Use the binder's canonical object;
    # never recover a dependency by inspecting raw SQL text.
    for resolved_filter in _bound_items("resolved_filters"):
        name = getattr(resolved_filter, "dimension_name", None)
        dimension = _dimension_for_name(name)
        if dimension is not None:
            required_dimension_families.append(
                _families_of(dimension, as_written=True)
            )
            continue
        measure = _measure_for_name(name)
        if measure is None:
            raise _fact_group_membership._composed_refusal(model_label, f"bound filter dependency {name!r} is missing")
        measures.append(measure)

    for dimension in list(_bound_items("resolved_dimensions")):
        required_dimension_families.append(
            _families_of(dimension)
        )
    for name in _bound_items("where_referenced_dimensions"):
        dimension = _dimension_for_name(name)
        if dimension is None:
            raise _fact_group_membership._composed_refusal(model_label, f"bound dimension {name!r} is missing")
        required_dimension_families.append(
            _families_of(dimension, as_written=True)
        )
    for name in _logical_items("grain"):
        dimension = _dimension_for_name(name)
        if dimension is None:
            raise _fact_group_membership._composed_refusal(model_label, f"bound grain dimension {name!r} is missing")
        required_dimension_families.append(
            _families_of(dimension)
        )

    # Derived leaves and relabel/group-key projections are already bound to
    # stable deployed column identities.  Include their physical families; an
    # unresolved identity cannot safely select a group.
    required_bound_column_ids: list[Any] = []
    resolved_dimensions_by_id = {
        str(_shape_row_value(dimension, "id")): dimension
        for dimension in [*_bound_items("resolved_dimensions"),
                          *dimensions_by_name.values(), *filter_dimensions.values()]
    }
    resolved_measures_by_id = {
        str(_shape_row_value(measure, "id")): measure
        for measure in _bound_items("resolved_measures")
    }
    for expression in _bound_items("bound_derived_expressions"):
        inputs = getattr(expression, "inputs", None)
        if not inputs:
            # An expression that was read and holds no column (CURRENT_DATE,
            # 1 + 1) reads no model field, so it selects no group. One that
            # could not be read at all keeps the refusal: its leaves are unknown.
            if str(getattr(expression, "expression_fingerprint", "") or "").startswith("raw:"):
                raise _fact_group_membership._composed_refusal(model_label, "bound derived expression has zero physical lineage")
            continue
        # Serving lineage does not replace a field's semantic dependency: a
        # bound dimension keeps its families and time level, a bound measure
        # its membership rule. Only a raw leaf depends on its column alone.
        complete_lineage = all(getattr(item, "column_id", None) for item in inputs)
        # Semantic fields already bound over the caller's model retain their
        # ids. Never recover a raw leaf by looking up a name on the full shape.
        for item in inputs:
            dimension_id = getattr(item, "dimension_id", None)
            if dimension_id is not None:
                dimension = resolved_dimensions_by_id.get(str(dimension_id))
                if dimension is None:
                    raise _fact_group_membership._composed_refusal(model_label, "bound derived dimension is missing")
                required_dimension_families.append(_families_of(dimension))
                source_column_id = _shape_row_value(dimension, "source_column_id")
                if source_column_id is not None:
                    required_bound_column_ids.append(source_column_id)
                continue
            measure_id = getattr(item, "measure_id", None)
            if measure_id is not None:
                measure = resolved_measures_by_id.get(str(measure_id))
                if measure is None:
                    # An unshown input carries the binder's stable semantic
                    # id. Resolve it through the existing pinned-ID owner,
                    # just like a bound measure predicate; never by its name.
                    measure = _measure_for_id(measure_id)
                if not is_virtual_row_count(measure):
                    measures.append(measure)
                continue
            if complete_lineage:
                required_bound_column_ids.append(item.column_id)
                continue
            name = getattr(item, "logical_name", None)
            select_aliases = {
                str(getattr(expression, "alias", "") or "").strip().casefold()
                for expression in (getattr(logical_query, "select_expressions", None) or [])
                if str(getattr(expression, "alias", "") or "").strip()
            }
            alias_token = str(name or getattr(item, "physical_column", "") or "").strip().casefold()
            if alias_token in select_aliases:
                # A derived leaf referring to a SELECT alias reads the already
                # bound projection inputs, not a model column named by the alias.
                continue
            dimension = _lookup_named_dependency(
                list(dimensions_by_name.values()), name,
                kind="dimension", model_label=model_label,
            ) or _lookup_named_dependency(
                list(filter_dimensions.values()), name,
                kind="dimension", model_label=model_label,
            )
            if dimension is not None:
                required_dimension_families.append(_families_of(dimension))
                source_column_id = _shape_row_value(dimension, "source_column_id")
                if source_column_id is not None:
                    required_bound_column_ids.append(source_column_id)
                continue
            measure = _lookup_named_dependency(
                list(_bound_items("resolved_measures")), name,
                kind="measure", model_label=model_label,
            )
            if measure is None:
                raise _fact_group_membership._composed_refusal(
                    model_label,
                    "the question names something that is neither a measure nor a field of the model. "
                    "Ask with the model's measures and fields.",
                )
            if not is_virtual_row_count(measure):
                measures.append(measure)
    for projection in _bound_items("bound_group_key_projections"):
        column_id = getattr(projection, "column_id", None)
        if column_id is not None:
            required_bound_column_ids.append(column_id)
        dimension_id = getattr(projection, "query_dimension_id", None)
        if dimension_id:
            dimension = (
                getattr(shape, "dimensions_by_id", {}) or {}
            ).get(str(dimension_id))
            if dimension is None:
                raise _fact_group_membership._composed_refusal(model_label, "bound group-key dimension is missing")
            required_dimension_families.append(
                _families_of(dimension)
            )

    required_column_table_ids = [
        (_column_family(shape, column_id, model_label=model_label, canonical=False), str(column_id))
        for column_id in required_bound_column_ids
    ]
    # Bug-11709 / constitution 1.6a: a raw fact input belongs to its own
    # table occurrence. An alias copy in another group supplies no membership.
    required_fact_table_ids = {
        str(_shape_row_value(shape.columns_by_id[str(column_id)], "model_table_id"))
        for column_id in required_bound_column_ids
        if _graph_order.is_fact_table(shape.tables_by_id[str(_shape_row_value(
            shape.columns_by_id[str(column_id)], "model_table_id"))])
    }
    # Keep the identities selected by the HAVING bind, including fields used
    # only in the predicate. ORDER BY and the complex SQL path retain their
    # existing dependency lookup.
    resolved_having = getattr(bound_query, "resolved_having", None)
    semantic_names = []
    if resolved_having is not None and getattr(logical_query, "having_raw", None):
        required_dimension_families.extend(
            _families_of(dimension) for dimension in resolved_having.dimensions.values()
        )
        measures.extend(resolved_having.measures.values())
    else:
        semantic_names.extend(_logical_items("having_columns"))
    has_order = bool(
        _logical_items("order_by")
        or getattr(logical_query, "has_unresolvable_order", False)
    )
    resolved_order = getattr(bound_query, "resolved_order", None) if has_order else None
    if resolved_order is not None:
        required_dimension_families.extend(
            _families_of(dimension) for dimension in resolved_order.dimensions.values()
        )
        measures.extend(resolved_order.measures.values())
    else:
        semantic_names.extend(
            name for name, _direction in (_logical_items("order_by"))
        )
    for name in semantic_names:
        if _dimension_for_name(name) is not None:
            dimension = _dimension_for_name(name)
            required_dimension_families.append(
                _families_of(dimension)
            )
            continue
        measure = _measure_for_name(name)
        if measure is None:
            # An output alias is not a physical dependency; the already-bound
            # measure/filter inventories remain the authority for it.
            continue
        measures.append(measure)

    if complex_fields is not None:
        complex_dimensions, complex_measures = complex_fields
        for dimension in complex_dimensions:
            required_dimension_families.append(
                _families_of(dimension)
            )
        measures.extend(
            measure for measure in complex_measures if not is_virtual_row_count(measure)
        )

    # Apply all collected requirements together.  The group declaration only
    # says which table occurrences may participate; it does not require every
    # member table to be referenced by this particular query.
    for group_id in list(candidate_ids):
        group = next(g for g in shape.fact_groups if str(_shape_row_value(g, "id")) == group_id)
        bound_table_ids = group_table_ids[str(_shape_row_value(group, "id"))]
        if not required_fact_table_ids.issubset(bound_table_ids):
            candidate_ids.discard(group_id)
            continue
        if any(
            not _fact_group_membership.measure_belongs_to_fact_group(
                shape, measure, group_id, model_label=model_label,
                allow_parent_alias_lineage=preselected is not None,
            )
            for measure in measures
        ):
            candidate_ids.discard(group_id)
            continue
        if any(
            not families.issubset(groups[group_id])
            for families in required_dimension_families
        ):
            candidate_ids.discard(group_id)
            continue
        # A group does not hold a field finer than the level it is held at:
        # a monthly figure asked by day has no value of its own.
        if asked_time_ranks:
            level = group_time_level(
                shape,
                next(g for g in shape.fact_groups if str(_shape_row_value(g, "id")) == group_id),
                model_label=model_label,
            )
            if level is not None and min(asked_time_ranks) < level:
                candidate_ids.discard(group_id)
                continue
        if any(
            not _group_has_table_occurrence(group_id, table_id, column_id)
            for table_id, column_id in required_column_table_ids
        ):
            candidate_ids.discard(group_id)

    if security_column_owners or security_owners_by_group is not None:
        # Resolve within each declared group using source execution's physical
        # owner uniqueness and ordered fallback rules. Canonical and alias
        # occurrences share physical names; model-wide lookup is ambiguous.
        from types import SimpleNamespace
        from src.rewrite.source_sql import (
            _resolve_security_owner_table_ids,
            _row_preserving_reachable,
        )

        all_tables = {
            str(table_id): SimpleNamespace(**row) if isinstance(row, Mapping) else row
            for table_id, row in shape.tables_by_id.items()
        }
        all_columns = {
            str(column_id): SimpleNamespace(**row) if isinstance(row, Mapping) else row
            for column_id, row in shape.columns_by_id.items()
        }
        all_joins = tuple(
            SimpleNamespace(**row) if isinstance(row, Mapping) else row
            for row in shape.join_rows
        )
        for group in shape.fact_groups:
            group_id = str(_shape_row_value(group, "id"))
            if group_id not in candidate_ids:
                continue
            if security_owners_by_group is not None and group_id not in security_owners_by_group:
                # No row security was compiled for this group (the caller asked
                # for another one): it cannot be selected.
                candidate_ids.discard(group_id)
                continue
            owners = security_column_owners if security_owners_by_group is None else security_owners_by_group[group_id]
            if not owners:
                # A candidate with no applicable security owners needs no
                # owner-reachability walk. In particular, a linked multi-fact
                # group is not required to have exactly one fact table here.
                continue
            member_ids = {
                str(_shape_row_value(binding, "model_table_id"))
                for binding in _shape_row_value(group, "table_bindings")
            }
            fact_ids = [
                table_id for table_id in member_ids
                if _shape_row_value(all_tables.get(table_id), "table_type") == "fact"
            ]
            if not fact_ids:
                candidate_ids.discard(group_id)
                continue
            if len(fact_ids) > 1:
                # A linked FactGroup intentionally owns several fact tables.
                # Its explicit table membership is the scope for resolving the
                # compiled security owner; do not reject the group merely for
                # lacking one universal fact anchor. Any duplicate/absent owner
                # inside this declared scope still fails closed.
                member_tables = {
                    key: all_tables[key] for key in member_ids if key in all_tables
                }
                try:
                    resolved_owners = _resolve_security_owner_table_ids(owners, member_tables)
                    if owners and not resolved_owners:
                        candidate_ids.discard(group_id)
                except SemanticBindingError:
                    candidate_ids.discard(group_id)
                continue
            fact_table_id = fact_ids[0]
            fact_table = all_tables[fact_table_id]
            # A selected alias is its own table occurrence. If the deployed
            # graph carries occurrence-specific join rows, prove security-owner
            # reachability from that alias, not from its canonical parent. Only
            # when no alias edge exists may the parent's graph be used, and then
            # an owner outside this FactGroup's explicit membership is not
            # inherited through the parent occurrence.
            alias_parent = getattr(fact_table, "alias_of_table_id", None)
            alias_specific_joins = bool(alias_parent) and any(
                str(getattr(join, "left_table_id", "")) == fact_table_id
                or str(getattr(join, "right_table_id", "")) == fact_table_id
                for join in all_joins
            )
            base_table_id = (
                fact_table_id if alias_specific_joins else
                str(alias_parent).strip() if alias_parent else fact_table_id
            )
            reachable = _row_preserving_reachable(
                base_table_id, all_joins, all_tables, all_columns,
            )
            # Security owners need not themselves be FactGroup bindings when a
            # row-preserving join from this exact occurrence reaches them.
            # Restrict the candidate graph before checking physical-name
            # uniqueness so duplicate owners in unrelated groups cannot win.
            scoped_ids = set(member_ids) | set(reachable)
            tables = {key: table for key, table in all_tables.items() if key in scoped_ids}
            try:
                resolved_owners = _resolve_security_owner_table_ids(
                    owners, tables, joins=all_joins, base_table_id=base_table_id,
                    columns_by_id=all_columns, preferred_owner_table_ids=member_ids,
                )
                if owners and not resolved_owners:
                    candidate_ids.discard(group_id)
                if alias_parent and not alias_specific_joins and owners:
                    # The fallback graph uses the canonical parent's joins, but
                    # that must not make a field-only alias group inherit an RLS
                    # owner the group never bound. Such an owner is usable only
                    # when explicitly present in this group's occurrence set.
                    if not set(resolved_owners).issubset(member_ids):
                        candidate_ids.discard(group_id)
            except SemanticBindingError:
                candidate_ids.discard(group_id)

    if requested_fact_group_id is not None:
        # Narrow only after the complete persona/default-filter/security
        # requirements. Never substitute a different covered group.
        candidate_ids.intersection_update({requested_fact_group_id})
        if not candidate_ids:
            raise _fact_group_membership._composed_refusal(
                model_label,
                "the chosen fact group does not hold every field of this question. "
                "Choose another fact group, or ask with fields this fact group holds.",
            )
    return candidate_ids



def _choose_fact_group(
    bound_query: Any, candidate_ids: set[str] | None, *, model_label: Any,
    allow_exact_source: bool = False,
) -> str | None:
    if candidate_ids is None:
        return None
    logical_query = bound_query.logical_query
    shape = bound_query.deployed_shape
    preselected = getattr(logical_query, "composed_fact_group_id", None)
    if len(candidate_ids) == 0:
        if preselected is not None:
            raise _fact_group_membership._composed_refusal(
                model_label,
                "the chosen fact group does not hold every field of this question. "
                "Choose another fact group, or ask with fields this fact group holds.",
            )
        raise UnsupportedComposedQueryError(
            f'No fact group of model "{model_label}" holds every field of this question together. '
            "Ask with the model's measures and plain fields."
        )
    if len(candidate_ids) > 1:
        raise _fact_group_membership._composed_refusal(
            model_label,
            "more than one fact group holds every field of this question, and they are not "
            "declared to hold the same rows. Choose one fact group (in Excel, its own catalogue) "
            "and ask again.",
        )

    selected = next(iter(candidate_ids))
    logical_query.composed_fact_group_id = selected
    ensure_fact_group_execution_supported(
        shape,
        model_label=model_label,
        logical_query=logical_query,
        # Bug-13093: a preselected group was chosen with exact source SQL (see
        # the candidate check above); binding its child again keeps that.
        allow_exact_source=allow_exact_source or preselected is not None,
    )
    return selected


def _requested_fields(logical_query: Any, measure_names: list[str], shape: snapshot_resolver.DeployedShape) -> list[str]:
    """Requested dimension names; a measure named bare is one of the figures, not a field."""
    figures = {name.casefold() for name in measure_names} & {
        str(getattr(measure, "name", "")).casefold() for measure in shape.measures}
    return [
        str(name).strip()
        for name in (getattr(logical_query, "requested_dimensions", None) or [])
        if isinstance(name, str) and name.strip() and str(name).strip().casefold() not in figures
    ]


def _alignment_names(dimension_names: list[str], logical_query: Any) -> list[str]:
    """Requested and filtered dimension names, once each whatever the letter case."""
    names: dict[str, str] = {}
    for name in [
        *dimension_names,
        *(str(getattr(item, "dimension_name", "") or "").strip()
          for item in (getattr(logical_query, "filters", None) or [])),
    ]:
        if name:
            names.setdefault(name.casefold(), name)
    return list(names.values())


def select_fact_group_for_bound_query(
    bound_query: Any, *, model_label: Any,
    security_column_owners: tuple[SecurityColumnOwner, ...] = (),
    requested_fact_group_id: str | None = None,
) -> str | None:
    """Select an unambiguous field-covered group for a bound request."""
    return _choose_fact_group(
        bound_query,
        _fact_group_candidates_for_bound_query(
            bound_query, model_label=model_label,
            security_column_owners=security_column_owners,
            requested_fact_group_id=requested_fact_group_id,
        ),
        model_label=model_label,
    )


async def select_governed_fact_group_for_bound_query(
    bound_query: Any, db: AsyncSession, *, model_label: Any,
    security_column_owners: tuple[SecurityColumnOwner, ...] = (),
    requested_fact_group_id: str | None = None,
    row_security_by_group: Mapping[str, Any] | None = None,
) -> str | None:
    """Check source row preservation before selecting a governed group.

    Candidate copies share the pinned semantic objects but own their selection
    marker. Source dependency preparation and base/owner resolution are the
    production source path; this does not define another join planner.
    """
    owners_by_group = None if row_security_by_group is None else {
        key: getattr(value, "security_column_owners", ()) if value is not None else ()
        for key, value in row_security_by_group.items()
    }
    candidate_ids = _fact_group_candidates_for_bound_query(
        bound_query, model_label=model_label,
        security_column_owners=security_column_owners,
        requested_fact_group_id=requested_fact_group_id,
        security_owners_by_group=owners_by_group,
    )
    if candidate_ids and (security_column_owners or any((owners_by_group or {}).values()) or len(candidate_ids) > 1):
        from copy import copy
        # Bug-12393: an outer CTE/subquery is not a direct model scan. For
        # one covered group, prove the actual source model-relation render,
        # including its security owners, without executing any query.
        if len(candidate_ids) == 1 and bound_query.logical_query.has_complex_sql:
            from src.rewrite.source_sql import rewrite_for_source

            group_id = next(iter(candidate_ids))
            candidate = copy(bound_query)
            candidate.logical_query = copy(bound_query.logical_query)
            candidate.logical_query.composed_fact_group_id = group_id
            await rewrite_for_source(
                candidate, db, target_dialect="postgres",
                security_column_owners=(
                    security_column_owners if owners_by_group is None else owners_by_group[group_id]
                ),
            )
            return _choose_fact_group(
                bound_query, candidate_ids, model_label=model_label, allow_exact_source=True,
            )
        from src.rewrite.source_sql import (
            _bind_no_column_source_graph,
            _bind_source_dependency_graph,
            _build_no_columns_sql,
            _prepare_source_dependencies,
        )
        from src.rewrite.table_resolution import _load_model_graph
        from src.rewrite.fact_grain_sql import selected_group_requires_exact_grain

        dependencies = await _prepare_source_dependencies(bound_query, db)
        has_physical_dependencies = bool(
            dependencies.col_ids or dependencies.uda_ids
            or dependencies.calc_expression_table_ids
        )
        graph = await _load_model_graph(bound_query, db, dependencies.uda_ids)
        source_graphs: dict[str, Any] = {}
        for group_id in tuple(candidate_ids):
            owners = security_column_owners if owners_by_group is None else owners_by_group[group_id]
            candidate = copy(bound_query)
            candidate.logical_query = copy(bound_query.logical_query)
            candidate.logical_query.composed_fact_group_id = group_id
            exact_grain = selected_group_requires_exact_grain(candidate)
            try:
                if has_physical_dependencies:
                    source_graphs[group_id] = _bind_source_dependency_graph(
                        candidate, dependencies, *graph,
                        security_column_owners=owners,
                        allow_fanout=exact_grain,
                    )
                else:
                    # COUNT/constants have their own existing base resolution.
                    # Generate that source statement without executing it.
                    await _build_no_columns_sql(
                        candidate, db, "postgres",
                        security_column_owners=owners,
                        allow_fanout=exact_grain,
                    )
                    from src.rewrite.snapshot_graph_resolvers import resolve_base_table

                    base = await resolve_base_table(
                        candidate.model, db, deployed_shape=candidate.deployed_shape,
                        bound_query=candidate,
                    )
                    source_graphs[group_id] = _bind_no_column_source_graph(
                        candidate, base, graph[0], graph[1], graph[2],
                        security_column_owners=owners,
                        allow_fanout=exact_grain,
                    )
            except SemanticBindingError:
                candidate_ids.discard(group_id)
        if (
            len(candidate_ids) > 1
            and candidate_ids.issubset(source_graphs)
            and not getattr(bound_query.logical_query, "drill_join_path_ids", None)
            and (row_security_by_group is None or len({
                getattr(row_security_by_group[group_id], "policy_hash", "") for group_id in candidate_ids
            }) == 1)
        ):
            from src.semantic.fact_group_population import source_candidates_have_same_population

            if source_candidates_have_same_population(
                [source_graphs[group_id] for group_id in sorted(candidate_ids)],
                tables_by_id=graph[0], columns_by_id=graph[2],
            ):
                # Deterministic choice is allowed only after every candidate
                # has passed the existing population and physical-leaf proof.
                candidate_ids = {min(candidate_ids)}
    return _choose_fact_group(
        bound_query, candidate_ids, model_label=model_label, allow_exact_source=True,
    )



def row_security_binding_scope(bound_query: Any, group_id: str | None, *, model_label: Any) -> dict[str, Any] | None:
    """The selected group's pinned backing namespace for the policy compiler.

    These private backing fields form the secured model; they are never a
    user-reference namespace or an additional visibility decision. The scope
    reads only the deployed shape and the group, so it is worked out once per
    shape and group (Bug-11288); each caller receives its own copy.
    """
    shape = getattr(bound_query, "deployed_shape", None)
    if shape is None or not hasattr(shape, "fact_groups") or group_id is None:
        return None
    memo = deployed_shape_memo(shape)
    scopes = memo.setdefault("row_security_scopes", {}) if memo is not None else None
    key = str(group_id)
    if scopes is not None and key in scopes:
        scope = scopes[key]
    else:
        scope = _resolve_row_security_binding_scope(shape, group_id, model_label=model_label)
        if scopes is not None:
            scopes[key] = scope
    if scope is None:
        return None
    return {
        "group_id": scope["group_id"],
        "groups": {name: set(tables) for name, tables in scope["groups"].items()},
        "dimensions": {name: {**binding, "families": set(binding["families"])}
                       for name, binding in scope["dimensions"].items()},
    }


def _resolve_row_security_binding_scope(shape: Any, group_id: str, *, model_label: Any) -> dict[str, Any] | None:
    groups = _fact_group_families(shape, model_label=model_label)
    if not groups:
        return None
    from shared.security.predicate_compiler import _physical_table_token

    selected_groups = [
        group for group in shape.fact_groups
        if str(_shape_row_value(group, "id")) == str(group_id)
    ]
    if len(selected_groups) != 1:
        raise _fact_group_membership._composed_refusal(
            model_label, "row-security scope has no unique selected fact group",
        )
    selected_table_ids = {
        str(_shape_row_value(binding, "model_table_id"))
        for binding in (_shape_row_value(selected_groups[0], "table_bindings") or [])
    }

    dimensions = {}
    for dimension in shape.dimensions:
        name = str(_shape_row_value(dimension, "name") or "")
        column_id = _shape_row_value(dimension, "source_column_id")
        column = shape.columns_by_id.get(str(column_id))
        if not name or column is None:
            continue  # a rule naming an unsupported backing shape refuses
        table = shape.tables_by_id.get(str(_shape_row_value(column, "model_table_id")))
        physical = _shape_row_value(table, "physical_name") if table is not None else None
        if not physical:
            continue
        column_name = _shape_row_value(column, "column_name")
        if not column_name:
            continue
        owner_table_id = str(_shape_row_value(column, "model_table_id"))
        owner_column_id = str(column_id)
        owner_column_name = str(column_name)
        owner_table = table
        # A FactGroup may select a declared alias occurrence of the dimension's
        # source table. Bind the policy owner to that exact occurrence only when
        # the deployed snapshot pins the selected column back to this source
        # column; never inherit an owner from a merely similar physical name.
        if owner_table_id not in selected_table_ids:
            alias_matches = []
            for candidate_table_id in selected_table_ids:
                candidate_table = shape.tables_by_id.get(candidate_table_id)
                if candidate_table is None:
                    continue
                if (
                    str(_shape_row_value(candidate_table, "alias_of_table_id"))
                    != owner_table_id
                    or _shape_row_value(candidate_table, "source_id")
                    != _shape_row_value(table, "source_id")
                    or _shape_row_value(candidate_table, "physical_name")
                    != _shape_row_value(table, "physical_name")
                    or _shape_row_value(candidate_table, "table_type")
                    != _shape_row_value(table, "table_type")
                ):
                    continue
                alias_columns = [
                    candidate for candidate in shape.columns_by_id.values()
                    if str(_shape_row_value(candidate, "model_table_id")) == candidate_table_id
                    and str(_shape_row_value(candidate, "alias_of_column_id")) == str(column_id)
                ]
                if len(alias_columns) > 1:
                    raise _fact_group_membership._composed_refusal(
                        model_label, "row-security alias column binding is ambiguous",
                    )
                if alias_columns:
                    alias_matches.append((candidate_table, alias_columns[0]))
            if len(alias_matches) > 1:
                raise _fact_group_membership._composed_refusal(
                    model_label, "row-security alias table binding is ambiguous",
                )
            if alias_matches:
                owner_table, column = alias_matches[0]
                owner_table_id = str(_shape_row_value(owner_table, "id"))
                owner_column_id = str(_shape_row_value(column, "id"))
                owner_column_name = str(_shape_row_value(column, "column_name") or "")
                if not owner_column_name:
                    raise _fact_group_membership._composed_refusal(
                        model_label, "row-security alias column has no physical name",
                    )
                physical = _shape_row_value(owner_table, "physical_name")
        dimensions[name] = {
            "dimension_id": str(_shape_row_value(dimension, "id")),
            "column_id": owner_column_id,
            "families": _dimension_families(shape, dimension, model_label=model_label),
            "column_name": owner_column_name,
            "data_type": _shape_row_value(column, "data_type"),
            "owners": ((owner_column_name, _physical_table_token(str(physical))),),
            "owner_table_id": owner_table_id,
        }
    return {"group_id": str(group_id), "groups": groups, "dimensions": dimensions}
