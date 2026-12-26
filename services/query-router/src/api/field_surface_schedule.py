"""What a grouped field-list build asks, and how one governed check is asked.

Split out of ``field_surface_groups`` (Bug-11288) so the full field list and
the fact-group answer (``fact_group_answer``) schedule the same candidates and
ask each check through the same probe. Metadata here only partitions work; the
governed explain of each probe is the only proof that a field binds.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from sqlglot import exp

from shared.schemas.measure_kinds import default_aggregation, is_composite
from shared.semantic.sql_nodes import fragment
from src.api.field_surface_groups import _log_omission, probe_sql, split_refused_batches


def merge_surfaces(target: Any, added: Any, *, filters_only: bool = False) -> None:
    """Add the identities one proof bound to ``target`` (first seen order)."""
    if added is None:
        return
    target.filter_dimensions = list(dict.fromkeys(target.filter_dimensions + added.filter_dimensions))
    if filters_only:
        return
    for ids, names in (("measures", "measure_names"), ("dimensions", "dimension_names")):
        seen = set(getattr(target, ids))
        for identity, name in zip(getattr(added, ids), getattr(added, names), strict=True):
            if identity not in seen:
                getattr(target, ids).append(identity)
                getattr(target, names).append(name)
                seen.add(identity)
    target._join_ids.update(added._join_ids)
    target.columns = sorted(set(target.columns) | set(added.columns))
    target.user_defined_attributes = sorted(set(target.user_defined_attributes) | set(added.user_defined_attributes))


@dataclass
class GroupSchedule:
    """The candidates of one build per fact group, and its governed probe.

    ``slots`` maps each scheduled group id (``None`` for a model without
    declared groups) to its candidate measures and dimensions;
    ``measure_groups`` maps each candidate measure to the groups it belongs to.
    """
    model: Any
    shape: Any
    db: Any
    principal: Any
    current_user: Any
    persona: Any
    persona_id: str | None
    include_hidden: bool
    fact_group_id: str | None
    model_fact_groups: dict[str, str] | None
    native: list[Any]
    dimensions: list[Any]
    measure_groups: dict[str, set[str | None]]
    slots: dict[str | None, tuple[list[Any], list[Any]]]

    async def probe(self, sql: str, group_id: str | None, *, raw: bool = False,
                    refused: Callable[[Any], None] | None = None) -> Any | None:
        """One governed, nonexecuting check: its bound field surface, or None if refused."""
        from fastapi import HTTPException
        from src.api import field_surface as field_surface_mod
        from src.api.query_contracts import ExecuteRequest

        body = ExecuteRequest(
            model_id=str(self.model.id), raw_query=sql, protocol="jdbc",
            persona_id=self.persona_id, include_hidden=self.include_hidden,
            fact_group_id=group_id, model_fact_groups=self.model_fact_groups,
            force_route="raw" if raw else "source",
        )
        try:
            result = await field_surface_mod._field_surface_explain(
                body, self.db, principal=self.principal, persona_id=self.persona_id,
                persona=self.persona, include_bound_field_surface=True,
                current_user=self.current_user, include_trace=False,
            )
            return result.field_surface
        except HTTPException as exc:
            if exc.status_code == 403 or field_surface_mod._is_plain_bind_refusal(exc):
                if refused is not None:
                    refused(exc)
                return None
            raise

    def measure_sql(self, field: Any) -> str:
        # The existing owner renders default aggregations (including distinct
        # count and quantiles). Only reuse its projection; do not copy that rule.
        from sqlglot import parse_one
        from src.composition.semantic_program import _canonical_operand_sql

        return parse_one(_canonical_operand_sql(
            model_slug=self.model.slug, measure_name=field.name,
            aggregation=default_aggregation(field),
        ), read="postgres").expressions[0].unalias().sql(dialect="postgres")

    def scalar_sql(self, fields: list[Any]) -> str:
        return probe_sql(self.model.slug, [fragment(self.measure_sql(field)) for field in fields])

    async def prove(self, fields: list[Any], group_id: str | None, render: Callable[[list[Any]], str], *,
                    raw: bool = False, filters_only: bool = False,
                    on_refused: Callable[[list[Any], Any], None] | None = None) -> Any | None:
        """Every proved batch of ``fields`` merged, or None when none binds."""
        from src.api.query_contracts import FieldSurface

        batches = await split_refused_batches(
            fields, lambda part: self.probe(render(part), group_id, raw=raw, refused=None if on_refused is None
                                            else lambda exc: on_refused(part, exc)),
        )
        if not batches:
            return None
        combined = FieldSurface(measures=[], dimensions=[], hierarchies=[])
        for _, proved in batches:
            merge_surfaces(combined, proved, filters_only=filters_only)
        return combined


async def group_schedule(
    *, model: Any, shape: Any, db: Any, principal: Any,
    current_user: Any, persona: Any, include_hidden: bool,
    unbindable_field_ids: frozenset[str], fact_group_id: str | None,
    model_fact_groups: dict[str, str] | None,
) -> GroupSchedule:
    """Schedule the caller's candidate fields by the existing group owner.

    The persona namespace, invalid user-defined attributes and hidden fields
    narrow the candidates exactly as the binder will; group membership comes
    from the deployed shape's own owner (``snapshot_resolver``).
    """
    from types import SimpleNamespace

    from src.api import field_compatibility as field_compat
    from src.api import field_surface as field_surface_mod
    from src.api import query_parameters
    from src.api.query_contracts import ExecuteRequest
    from src.ir.logical_query import SemanticBindingError
    from src.security import persona_gate
    from src.semantic.binder import _explicitly_hidden_columns, _is_semantic_object_hidden
    from src.semantic.snapshot_resolver import (
        _dimension_families, _fact_group_families, measure_belongs_to_fact_group,
    )

    persona_id = str(persona.id) if persona is not None else None
    measures, dimensions = shape.measures, shape.dimensions
    namespace = None
    if persona is not None or shape.hierarchy_rows:
        namespace_body = ExecuteRequest(
            model_id=str(model.id), raw_query=probe_sql(model.slug, [exp.Star()]),
            protocol="jdbc", persona_id=persona_id, include_hidden=True,
        )
        namespace = await persona_gate.bind_query_with_persona_surface(
            query_parameters._parse(namespace_body), db, persona=persona, persona_id=persona_id,
            include_hidden=True, defer_fact_group_selection=True,
            preparation_memo=field_compat.request_preparation_memo.get(),
        )
        measures, dimensions = namespace.resolved_measures, namespace.resolved_dimensions
    namespace_fields = list(getattr(namespace, "resolved_dimensions_by_name", {}).values())
    invalid = set(unbindable_field_ids) | set(await field_surface_mod._fields_over_invalid_attributes(
        db, SimpleNamespace(measures=measures, dimensions=[*dimensions, *namespace_fields]),
    ))
    native = [field for field in measures if not is_composite(field)
              and str(field.id) not in invalid
              and (include_hidden or not _is_semantic_object_hidden(field, shape.hidden_column_ids))]
    dimensions = [field for field in dimensions if str(field.id) not in invalid]
    if not include_hidden and shape.hidden_column_ids:
        # Bug-11708: the binder refuses an explicitly hidden dimension in any
        # clause, so it is not asked as a filter either (the binder's own split).
        explicit_ids, _, _ = await _explicitly_hidden_columns(shape, shape.hidden_column_ids)
        dimensions = [field for field in dimensions if not _is_semantic_object_hidden(field, explicit_ids)]
    families = _fact_group_families(shape, model_label=model.id)
    if fact_group_id is not None:
        families = {key: value for key, value in families.items() if key == fact_group_id}
    # Every question of a persona carries its default filters. A group that does
    # not hold their fields can answer none of them, so nothing is asked of it.
    default_filters = getattr(persona, "default_filters", None) or {}
    for field in shape.dimensions if families and default_filters else ():
        if str(field.id) in default_filters:
            try:
                required = _dimension_families(shape, field, model_label=model.id)
            except SemanticBindingError as exc:
                _log_omission(str(model.id), "default filter", str(field.id), exc)
                continue
            families = {key: value for key, value in families.items() if required.issubset(value)}
    if not shape.fact_groups:
        # No declared group: the whole model is one group. Its fields are
        # scheduled together; the governed projections decide what binds.
        measure_groups = {str(field.id): {None} for field in native}
        slots = {None: (native, dimensions)}
    else:
        dimension_families = {}
        for field in dimensions:
            try:
                dimension_families[str(field.id)] = _dimension_families(shape, field, model_label=model.id)
            except SemanticBindingError as exc:
                _log_omission(str(model.id), "dimension", str(field.id), exc)
        dimensions = [field for field in dimensions if str(field.id) in dimension_families]
        measure_groups = {}
        for field in native:
            try:
                measure_groups[str(field.id)] = {key for key in families if measure_belongs_to_fact_group(
                    shape, field, key, model_label=model.id)}
            except SemanticBindingError as exc:
                _log_omission(str(model.id), "measure", str(field.id), exc)
        native = [field for field in native if str(field.id) in measure_groups]
        slots = {}
        for group_id, group_families in families.items():
            slots[group_id] = (
                [field for field in native if group_id in measure_groups[str(field.id)]],
                [field for field in dimensions if dimension_families[str(field.id)].issubset(group_families)],
            )
    return GroupSchedule(
        model=model, shape=shape, db=db, principal=principal, current_user=current_user,
        persona=persona, persona_id=persona_id, include_hidden=include_hidden,
        fact_group_id=fact_group_id, model_fact_groups=model_fact_groups,
        native=native, dimensions=dimensions, measure_groups=measure_groups, slots=slots,
    )
