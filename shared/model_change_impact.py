"""Which recorded workload a change between two served definitions affects.

Constitution 4.13: after a redeploy only queries valid for the deployed model
count as optimiser demand. This module owns that judgment. It compares two
served definitions (snapshots) and names the fields, joins and default
aggregations whose value binding changed; a workload that uses one of them is
not valid demand for the newer definition.

Two callers apply the same judgment:

* publication (deploy and deployed revert, model service) annotates the existing
  miss records it affects;
* the query-router miss logger judges a miss bound to an earlier definition than
  the one deployed when it is logged (an in-flight query).

What counts as value-defining follows the definition closure
(``shared/definition_closure.py``): every field it compares, that is every field
except ``NON_DEFINING_FIELDS``. A measure's display format is excluded. Its
default is proven per query by the bind trace, except when it changes the row
contribution of a referenced operand in a per-row calculation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Iterable, Mapping
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import QueryLog, RouteLog
from shared.definition_closure import _strip_nested_hierarchy, strip_non_defining
from shared.deployed_definition_drift import _expand_measure_closure
from shared.model_snapshot.differ import diff_snapshots
from shared.miss_reason_taxonomy import current_demand_history_sql
from shared.semantic.calculated_columns import per_row_operand_kind
from shared.semantic.canonical_dimensions import build_canonical_dimension_list_from_snapshot
from shared.semantic.join_population_serving import population_defining_join_rows
from shared.semantic.join_predicate import JoinPredicateGraph

# A field's display format is presentation; its default aggregation is proven
# per query by the trace witness, never by the field name alone.
_NOT_VALUE_DEFINING_FIELD_SETTINGS = frozenset({"format", "default_agg"})
_JOIN_SHAPE = frozenset({
    "left_table_id", "right_table_id", "left_column_id", "right_column_id",
    "join_type", "population_participation", "key_pairs",
})


@dataclass(frozen=True)
class ModelChangeImpact:
    """The workload-relevant difference between two served definitions."""

    dimensions: frozenset[str] = frozenset()
    measures: frozenset[str] = frozenset()
    join_changes: frozenset[Any] = frozenset()
    changed_defaults: frozenset[Any] = frozenset()
    added_join_tables: frozenset[Any] = frozenset()
    prior_join_tables: Mapping[Any, frozenset[Any]] = field(default_factory=dict)
    conformed_groups: Mapping[str, frozenset[str] | None] = field(default_factory=dict)
    population_groups: frozenset[str] = frozenset()

    @property
    def needs_trace_witness(self) -> bool:
        """A join, default or selected population may own no requested field."""
        return bool(self.join_changes or self.changed_defaults or self.population_groups)

    @property
    def is_empty(self) -> bool:
        return not (self.dimensions or self.measures or self.needs_trace_witness or self.conformed_groups)

    def names_affected(self, dimensions: Iterable[str], measures: Iterable[str]) -> bool:
        return bool(self.dimensions.intersection(dimensions or ())
                    or self.measures.intersection(measures or ()))

    def conformed_affected(self, dimensions: Iterable[str], fact_group_id: Any) -> bool:
        """Whether a shared dimension name changed meaning in the query's fact group."""
        for name in dimensions or ():
            groups = self.conformed_groups.get(str(name).casefold(), frozenset())
            if groups is None or (groups and (fact_group_id is None or str(fact_group_id) in groups)):
                return True
        return False

    def trace_affected(self, trace: Any) -> bool:
        """Whether the bound workload used a changed join, default or population."""
        if not isinstance(trace, dict):
            return False
        used_joins = trace.get("source_join_ids") or ()
        joined_tables = set().union(*(self.prior_join_tables.get(join_id, ()) for join_id in used_joins))
        return bool(
            self.changed_defaults.intersection(trace.get("default_aggregation_measure_ids") or ())
            or self.join_changes.intersection(used_joins)
            or self.added_join_tables.intersection(joined_tables)
            or ((trace.get("resolved_measures") == []
                 or "__row_count" in (trace.get("resolved_measures") or ()))
                and str(trace.get("fact_group_id")) in self.population_groups)
        )


def _value_changed(rows: list[dict]) -> set:
    """Ids of changed rows whose change touches a closure-compared field."""
    return {row["id"] for row in rows if strip_non_defining(row["changes"])}


def _changed_conformed_groups(
    old: dict, new: dict, changed_dimensions: set,
) -> dict[str, frozenset[str] | None]:
    """The fact groups in which a recorded shared dimension name lost its meaning.

    Keys are casefolded names; ``None`` means every group. A binding belongs to
    one group, so another group's queries on the same name keep their demand. A
    name that was removed, renamed, introduced or shares its spelling with other
    fields than before has no group whose earlier meaning is certain.
    """
    def namespace(snapshot, name):
        fields = {family: {row["id"] for row in snapshot.get(family, [])
                           if str(row.get("name") or "").casefold() == name}
                  for family in ("dimensions", "measures")}
        fields["aliases"] = {
            dimension.backing_key
            for dimension in build_canonical_dimension_list_from_snapshot(
                snapshot.get("dimensions", []), snapshot.get("hierarchies", []))
            if any(alias.casefold() == name for alias in dimension.all_names)
        }
        return fields

    def identities(snapshot):
        return {row["id"]: (str(row.get("name") or "").strip().casefold(),
                            {str(binding.get("fact_group_id")): binding.get("dimension_id")
                             for binding in row.get("bindings") or ()})
                for row in snapshot.get("conformed_dimensions", [])}

    before, after = identities(old), identities(new)
    changed: dict[str, frozenset[str] | None] = {}
    for key in before.keys() | after.keys():
        prior_name, prior = before.get(key, ("", {}))
        name, selected = after.get(key, ("", {}))
        if prior_name != name or namespace(old, name) != namespace(new, name):
            changed.update({spelling: None for spelling in (prior_name, name) if spelling})
            continue
        groups = frozenset(group for group, dimension in prior.items()
                           if selected.get(group) != dimension or dimension in changed_dimensions)
        if groups and changed.get(name, groups) is not None:
            changed[name] = groups | changed.get(name, frozenset())
    return changed


def model_change_impact(old: dict, new: dict) -> ModelChangeImpact:
    """Compare served snapshots by definition; no recorded query is bound again.

    Demand is valid for the deployed model (constitution 4.13), not for one
    persona, so a change of who may see a field is no part of the impact. Every
    query a user runs is bound over that user's own persona model.
    """
    # Workload impact compares definitions and does not read publication certification.
    diff = diff_snapshots(old, new, use_named_set_certification_baseline=False)
    affected: dict[str, set[str]] = {"dimensions": set(), "measures": set()}
    changed_ids: dict[str, set] = {"dimensions": set(), "measures": set()}
    # Physical addresses are part of a declared field's value binding too. A
    # table, column, attribute or data source changes value when any field the
    # definition closure compares changes (Bug-11733).
    table_ids = {row["id"] for row in diff["tables"]["removed"]}
    table_ids.update(_value_changed(diff["tables"]["changed"]))
    # A calendar's content, such as its fiscal start, defines every column of
    # the model table that substitutes it (Bug-11626).
    calendar_ids = {row["id"] for row in diff["calendar_tables"]["removed"]}
    calendar_ids.update(_value_changed(diff["calendar_tables"]["changed"]))
    table_ids.update(row["id"] for row in old.get("tables", []) if row.get("calendar_table_id") in calendar_ids)
    source_ids = {row["id"] for row in diff["data_sources"]["removed"]}
    source_ids.update(_value_changed(diff["data_sources"]["changed"]))
    table_ids.update(row["id"] for row in old.get("tables", []) if row.get("source_id") in source_ids)
    column_ids = {row["id"] for row in diff["columns"]["removed"]}
    column_ids.update(_value_changed(diff["columns"]["changed"]))
    column_ids.update(row["id"] for row in old.get("columns", []) if row.get("model_table_id") in table_ids)
    # A changed mandatory edge changes the entire declared row population,
    # even for a query that selects no field from its far table. The shared
    # serving owner selects those edges; FactGroup bindings bound their scope.
    population_tables: dict[str, set] = {"dimensions": set(), "measures": set()}
    population_groups: set[str] = set()

    def scope_population(snapshot, group_matches) -> None:
        groups = snapshot.get("fact_groups", [])
        if not groups:
            for family in population_tables:
                population_tables[family].update(row["id"] for row in snapshot.get("tables", []))
            return
        memberships: dict[Any, set] = {}
        for group in groups:
            for binding in group.get("table_bindings", []):
                memberships.setdefault(binding["model_table_id"], set()).add(group["id"])
        for group in groups:
            members = {binding["model_table_id"] for binding in group.get("table_bindings", [])}
            if group_matches(group, members):
                population_groups.add(str(group["id"]))
                # A shared dimension alone does not identify which group's
                # population that query selected. Require unique declared
                # ownership for a measure; dimension-only evidence is
                # decisive only for the single-group model.
                population_tables["measures"].update(t for t in members if len(memberships[t]) == 1)
                if len(groups) == 1:
                    population_tables["dimensions"].update(members)

    join_changes = {row["id"] for kind in ("added", "removed") for row in diff["joins"][kind]}
    join_changes.update(row["id"] for row in diff["joins"]["changed"] if _JOIN_SHAPE.intersection(row["changes"]))
    # A join binds physical tables and key columns. Their value definitions
    # may change while the edge row stays identical. Use this same dependency
    # closure for both mandatory population and optional source-plan witnesses.
    join_changes.update(edge["id"] for snapshot in (old, new) for edge in snapshot.get("joins", [])
                        if {edge.get("left_table_id"), edge.get("right_table_id")}.intersection(table_ids)
                        or {edge.get("left_column_id"), edge.get("right_column_id")}.intersection(column_ids))
    extended_predicates = []
    for snapshot in (old, new):
        predicates = {}
        extended = [edge for edge in snapshot.get("joins", []) if edge.get("key_pairs") is not None]
        if extended:
            graph = JoinPredicateGraph(snapshot.get("tables", []), snapshot.get("columns", []),
                                       snapshot.get("user_defined_attributes", []))
            for edge in extended:
                try:
                    pairs = graph.resolve(edge)
                except ValueError:
                    join_changes.add(edge["id"])
                    continue
                predicates[edge["id"]] = pairs
                if any(set(operand.referenced_column_ids) & column_ids for pair in pairs for operand in pair):
                    join_changes.add(edge["id"])
        extended_predicates.append(predicates)
    before, after = extended_predicates
    join_changes.update(edge_id for edge_id in before.keys() | after.keys() if before.get(edge_id) != after.get(edge_id))
    # A fact group's table membership decides which population a query over
    # its tables selects; its name and slug are presentation only.
    group_changes = {row["id"] for kind in ("added", "removed") for row in diff["fact_groups"][kind]}
    group_changes.update(row["id"] for row in diff["fact_groups"]["changed"]
                         if "table_bindings" in row["changes"])
    for snapshot in (old, new):
        mandatory = population_defining_join_rows(snapshot.get("joins", []))
        for edge in mandatory or ():
            if edge["id"] in join_changes:
                endpoints = {edge["left_table_id"], edge["right_table_id"]}
                scope_population(snapshot, lambda _group, members: endpoints <= members)
        if group_changes:
            scope_population(snapshot, lambda group, _members: group["id"] in group_changes)
    # A user-defined attribute is owned through ``table_id`` (Bug-11732).
    attribute_ids = {row["id"] for row in diff["user_defined_attributes"]["removed"]}
    attribute_ids.update(_value_changed(diff["user_defined_attributes"]["changed"]))
    attribute_ids.update(row["id"] for row in old.get("user_defined_attributes", [])
                         if row.get("table_id") in table_ids)
    for row in [*old.get("uda_column_refs", []), *new.get("uda_column_refs", [])]:
        if row.get("column_id") in column_ids:
            attribute_ids.add(row.get("attribute_id"))

    # A hierarchy defines its level fields and the periods of the measures
    # that name it (Bug-11626). Compare the closure's stripped nested shape so
    # level descriptions stay presentation.
    def hierarchies(snapshot) -> dict:
        return {row["id"]: _strip_nested_hierarchy(row)
                for row in snapshot.get("hierarchies", []) if isinstance(row, dict) and "id" in row}

    new_hierarchies = hierarchies(new)
    hierarchy_ids = {key for key, row in hierarchies(old).items() if new_hierarchies.get(key) != row}
    for row in old.get("hierarchies", []):
        if not isinstance(row, dict) or "id" not in row:
            continue
        for level in row.get("levels") or ():
            keys = {level.get("key_attribute_id")} | {a.get("attribute_id") for a in level.get("attributes") or ()}
            if (keys - {None}).intersection(column_ids | attribute_ids):
                hierarchy_ids.add(row["id"])
    # Use the serving vocabulary for qualified levels and unambiguous bare
    # aliases. Explicit dimensions have precedence over hierarchy aliases.
    def dimension_bindings(snapshot):
        return {name: dimension.backing_key
                for dimension in build_canonical_dimension_list_from_snapshot(
                    snapshot.get("dimensions", []), snapshot.get("hierarchies", []))
                for name in dimension.all_names}

    prior_bindings, selected_bindings = dimension_bindings(old), dimension_bindings(new)
    # An added hierarchy or flat field can remove or shadow a previously
    # unambiguous alias without changing the original hierarchy's own row.
    affected["dimensions"].update(name for name, backing in prior_bindings.items()
                                  if selected_bindings.get(name) != backing)
    hierarchy_names = prior_bindings.keys() - {row.get("name") for row in old.get("dimensions", [])}
    for hierarchy in old.get("hierarchies", []):
        if hierarchy.get("id") not in hierarchy_ids:
            continue
        hname = (hierarchy.get("name") or "").strip()
        for level in hierarchy.get("levels") or ():
            lname = (level.get("name") or "").strip()
            affected["dimensions"].update(hierarchy_names.intersection({lname, f"{hname}.{lname}"}))
    # Every reference a field carries binds part of its value: the source,
    # semi-additive account, date and calendar columns and attributes, the
    # calendar table and the period hierarchy (Bug-11624, Bug-11626).
    references = (
        (column_ids, ("source_column_id", "semi_additive_account_column_id", "resolved_date_col_id",
                      "date_dimension_column_id")),
        (attribute_ids, ("user_defined_attribute_id", "date_dimension_uda_id")),
        (table_ids, ("calendar_model_table_id",)),
        (calendar_ids, ("resolved_calendar_id",)),
        (hierarchy_ids, ("hierarchy_id",)),
    )
    for family in ("dimensions", "measures"):
        prior = {row["id"]: row for row in old.get(family, []) if isinstance(row, dict) and "id" in row}
        section = diff[family]
        ids = {row["id"] for row in section["removed"]}
        ids.update(row["id"] for row in section["changed"]
                   if set(strip_non_defining(row["changes"])) - _NOT_VALUE_DEFINING_FIELD_SETTINGS)
        ids.update(key for key, row in prior.items()
                   if any(row.get(name) is not None and row.get(name) in pool
                          for pool, names in references for name in names)
                   or (family == "dimensions" and set(row.get("calc_expression_tables") or ()).intersection(table_ids)))
        population_columns = {row["id"] for row in old.get("columns", [])
                              if row.get("model_table_id") in population_tables[family]}
        population_attributes = {row["id"] for row in old.get("user_defined_attributes", [])
                                 if row.get("table_id") in population_tables[family]}
        ids.update(key for key, row in prior.items()
                   if row.get("source_column_id") in population_columns
                   or row.get("user_defined_attribute_id") in population_attributes
                   or (family == "dimensions" and set(row.get("calc_expression_tables") or ()).intersection(population_tables[family])))
        changed_ids[family] = ids
        affected[family].update(prior[key]["name"] for key in ids if prior[key].get("name"))
    # COUNT(*) and dimension-only reports depend on their selected population.
    # Shared dimension names cannot identify that group; the recorded bound
    # fact-group identity does, without excluding the unchanged group.
    fact_tables = {row["id"] for snapshot in (old, new)
                   for row in snapshot.get("tables", []) if row.get("table_type") == "fact"}
    fact_tables.update(row["id"] for row in diff["tables"]["changed"] if "table_type" in row["changes"])
    if fact_tables.intersection(table_ids | population_tables["measures"] | population_tables["dimensions"]):
        groups = [group for snapshot in (old, new) for group in snapshot.get("fact_groups", [])]
        if len({group["id"] for group in groups}) > 1:
            population_groups.update(str(group["id"]) for group in groups
                                     if any(binding["model_table_id"] in fact_tables.intersection(table_ids)
                                            for binding in group.get("table_bindings", [])))
        else:
            affected["measures"].add("__row_count")
            population_groups.clear()
    else:
        population_groups.clear()
    default_changes = {row["id"]: row["changes"]["default_agg"]
                       for row in diff["measures"]["changed"] if "default_agg" in row["changes"]}
    changed_per_row_operands = {key for key, change in default_changes.items()
                                if per_row_operand_kind(change["from"]) != per_row_operand_kind(change["to"])}
    # A per-row operand kind is part of the calculation's value definition.
    # The closure also covers historical workloads without a default witness.
    for snapshot in (old, new):
        by_name = {row["name"]: SimpleNamespace(**row)
                   for row in snapshot.get("measures", []) if row.get("name")}
        changed_names = {row["name"] for row in snapshot.get("measures", [])
                         if row.get("id") in changed_ids["measures"] and row.get("name")}
        changed_operand_names = {name for name, measure in by_name.items() if measure.id in changed_per_row_operands}
        for measure in snapshot.get("measures", []):
            name = measure.get("name")
            dependent = measure.get("variant_of_measure_id") in changed_ids["measures"]
            refs = _expand_measure_closure(by_name, [name])
            dependent = dependent or bool(refs.intersection(changed_names))
            if measure.get("calc_agg_mode") == "per_row_then_aggregate":
                dependent = dependent or bool(changed_operand_names.intersection(refs - {name}))
            if dependent and name:
                affected["measures"].add(name)
    changed_defaults = {key for key, change in default_changes.items()
                        if str(change["from"] or "sum").lower() != str(change["to"] or "sum").lower()}
    # An added edge has no historical use, yet it can change the path of a
    # query that joined either endpoint table (Bug-11625). The recorded joins
    # identify the tables a source plan joined.
    added_join_tables = {table for row in diff["joins"]["added"]
                         for table in (row.get("left_table_id"), row.get("right_table_id")) if table}
    prior_join_tables = {row["id"]: frozenset({row.get("left_table_id"), row.get("right_table_id")})
                         for row in old.get("joins", []) if isinstance(row, dict) and "id" in row}
    # A field added under a name that recorded queries already used, such as a
    # measure named like a physical column, gives those queries another meaning.
    for family in ("dimensions", "measures"):
        affected[family].update(
            {row["name"] for row in new.get(family, []) if row.get("name")}
            - {row.get("name") for row in old.get(family, [])})
    return ModelChangeImpact(
        dimensions=frozenset(affected["dimensions"]),
        measures=frozenset(affected["measures"]),
        join_changes=frozenset(join_changes),
        changed_defaults=frozenset(changed_defaults),
        added_join_tables=frozenset(added_join_tables),
        prior_join_tables=prior_join_tables,
        conformed_groups=_changed_conformed_groups(old, new, changed_ids["dimensions"]),
        population_groups=frozenset(population_groups),
    )


async def trace_witnessed_workloads(
    db: AsyncSession, model_id: UUID, impact: ModelChangeImpact, fingerprints: Any,
) -> dict[UUID | None, set[str]]:
    """Workloads whose newest source-plan bind trace used a changed join or default.

    The query's existing parsed and bound trace is the witness, never a guess
    from text, field names or table membership. Only a trace that compiled a
    source plan records the joins and source defaults it used; an accelerated
    trace is no evidence, so the newest source-plan trace per workload is read
    in one set-based query. ``fingerprints`` is any ``IN`` operand: a list or a
    subquery. Returns ``{persona_id: {fingerprint, ...}}``.
    """
    if not impact.needs_trace_witness:
        return {}
    traces = await db.execute(
        select(QueryLog.query_fingerprint, QueryLog.persona_id, RouteLog.detail)
        .join(QueryLog, QueryLog.id == RouteLog.query_log_id)
        .where(
            QueryLog.model_id == model_id,
            RouteLog.route_stage == "bind",
            current_demand_history_sql(),
            func.jsonb_typeof(RouteLog.detail["source_join_ids"]) == "array",
            QueryLog.query_fingerprint.in_(fingerprints),
        )
        .distinct(QueryLog.query_fingerprint, QueryLog.persona_id)
        .order_by(QueryLog.query_fingerprint, QueryLog.persona_id, QueryLog.created_at.desc())
    )
    witnessed: dict[UUID | None, set[str]] = {}
    for fingerprint, persona_id, trace in traces.all():
        if impact.trace_affected(trace):
            witnessed.setdefault(persona_id, set()).add(fingerprint)
    return witnessed
