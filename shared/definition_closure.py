"""Canonical projection of a model's build-relevant definitions (Bug-8250).

An aggregate CTAS is materialised from the LIVE model graph, while the
query-router binds every query to the DEPLOYED SNAPSHOT. Those two must agree
or the artifact holds numbers the router will label as the deployed version's —
a silent wrong number over JDBC/XMLA.

This module owns the *comparison shape*: it projects both sides into the same
canonical structure so they can be diffed field-for-field, and it computes a
digest of that structure so a caller can detect the live side moving during a
build. It performs no I/O; :mod:`shared.deployed_definition_drift` supplies the
live rows and :mod:`shared.artifact_definition_binding` owns the build-window
lifecycle.

Why a whole-row projection instead of a field list
--------------------------------------------------
The predecessor guard compared four hand-picked ``Measure`` attributes. That
list was, by construction, blind to everything not on it: grain-dimension
bindings, the join graph, table/column physical identity — every one of which
determines the numbers a CTAS produces. A hand-picked list also silently stops
covering a field the moment someone adds a column to the ORM.

So both sides are normalised with ``model_snapshot.serialiser.row_to_snapshot_dict``
— the SAME function that wrote the snapshot — and compared whole, minus an
explicit, justified exclusion set. Adding an ORM column extends the comparison
automatically instead of quietly leaving a hole.

Comparison tiers
----------------
**Tier A — bidirectional.** Presence on exactly one side is drift, because an
ADDITION can change what the build produces:

* ``joins`` — a new edge changes path-finding and therefore the FROM clause.
* ``fact_groups`` — Tessallite 2.0 multi-fact population boundaries (group row +
  nested ``table_bindings``). Query-router binds the deployed FactGroup
  membership; a live draft remembership that is invisible to drift would let a
  refresh stamp numbers the deployed catalogue does not describe (EXT-R1 §5.5).
* ``conformed_dimensions`` — pinned project identity + nested
  ``FactGroupDimensionBinding`` rows used for separate-group alignment. A live
  remapping of which dimension participates in a common identity changes the
  composed answer without a redeploy (EXT-R1 §5.5b).
* ``measures`` (closure-scoped) — the measures this aggregate materialises plus
  their transitive calculated-measure dependencies.
* ``dimensions`` (grain-scoped) — the dimensions the aggregate's grain names
  resolve against.

Measures and dimensions are scoped to the closure so that editing an unrelated
measure does not refuse every refresh on the model. Within the closure the
comparison is bidirectional, so a rename that collides with a closure name is
still caught.

**Tier B — snapshot-authoritative.** Everything the snapshot names must exist
live and match; live-only rows are ignored:

* ``columns`` — the source-schema scan/stats sweep legitimately ADDS columns
  with no modelling act, and an unreferenced new column cannot change a CTAS
  that names its columns. A removed or renamed column is still drift.
* ``tables`` — additions are handled by the fact-anchor rule below rather than
  bidirectionally, because a table can only enter the FROM clause through a
  join (Tier A) or by becoming the BFS anchor.
* ``user_defined_attributes`` / ``uda_column_refs`` — auto-generated UDAs exist;
  an added UDA is inert unless a Tier-A dimension/measure references it, and
  that reference is itself compared.
* ``hierarchies`` (with nested levels and attributes) — content changes are
  drift. Live-only hierarchies are normally ignored (Tier B), except under the
  hierarchy-grain-collision rule below.
* ``data_sources`` — ``resolve_source_connection`` resolves the database the
  CTAS reads FROM, so a live re-point of ``project_connection_id`` sends the
  same SQL at different data. The whole row is compared, which also covers
  ``default_schema``; that field is compared for completeness rather than
  because it moves a number — no builder or serve path reads it (the CTAS
  qualifies from ``ModelTable.physical_name``), so over-comparing it costs a
  rebuild and can never produce a wrong one. Round-4 review corrected the
  earlier claim that ``default_schema`` re-points the read. This closure covers
  the DataSource ROW; the ``ProjectConnection`` ENDPOINT behind it (host / port
  / database, or BigQuery project / dataset, and the persisted
  ``source_db.fallback_*`` chain) is deliberately NOT compared here — a
  row-versus-row diff cannot see an endpoint that moved without the row
  changing. Both endpoint sides are covered by
  ``shared/artifact_target_binding.py``: the TARGET by
  ``built_for_storage_binding`` (Bug-8473) and the SOURCE by
  ``built_for_source_binding`` (Bug-8602).
* ``calendar_tables`` — the query router binds a deployed model's calendar row
  from the deployed snapshot, so a live calendar edit does not reach the build
  SQL on its own. The declared period keys and calendar settings are still
  compared as a conservative check: a refresh after a live calendar edit waits
  for the deploy, which can refuse a refresh but never allow a build the
  deployed calendar does not describe.

**The hierarchy-grain-collision rule.** Grain resolution can bind a bare
hierarchy LEVEL name that matches a grain dimension name. A hierarchy that
exists live but not in the deployed snapshot (by id) and whose nested levels
include such a name can therefore change which column a grain resolves to
without the snapshot naming that hierarchy. That specific live-only addition is
drift (EXT-R1 §5.5c). A live-only hierarchy whose levels do not collide with any
grain name is not: treating every hierarchy addition as drift would refuse
refreshes for inert draft hierarchies.

**The fact-anchor rule.** The shared graph anchor prefers a canonical table whose
``table_type`` is ``fact``, so a live-only FACT table can move the anchor and
change every row the CTAS produces. That specific addition is drift. A live-only
non-fact table is not: it can only reach the FROM clause via a join, and joins
are Tier A. Treating every table addition as drift instead would refuse every
scheduled refresh on a model the moment a modeller adds a table to a draft.

Additions and removals are asymmetric on purpose: a removal is always drift on
both tiers, because the snapshot names something the build can no longer
resolve.

Fields excluded from comparison
-------------------------------
See ``NON_DEFINING_FIELDS``. Only timestamps, statistics telemetry, validation
status, and pure display text are excluded — nothing that can change a value.
In the ``columns`` group only, ``SOURCE_OBSERVED_COLUMN_FIELDS`` is excluded as
well: see that constant.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from shared.schemas.measure_kinds import effective_is_additive
from shared.semantic.calendar_types import DEFAULT_RETAIL_WEEK_PATTERN
from shared.semantic.graph_order import is_fact_table

#: Fields that cannot change the numbers a CTAS produces, and that move without
#: any modelling act — so comparing them would refuse refreshes for no
#: correctness gain. Everything NOT listed here is compared.
NON_DEFINING_FIELDS: frozenset[str] = frozenset({
    # Row lifecycle timestamps.
    "created_at",
    "updated_at",
    # Statistics/telemetry written by the stats collector and the drift sweep,
    # asynchronously and without a user edit.
    "last_stats_at",
    "cardinality_estimate",
    "row_count_estimate",
    # Written by the SCHEDULED schema-drift sweep (scheduler/jobs/schema_drift.py
    # sets it on removal and clears it on re-add), never by a modeller, and read
    # by no builder — grep across shared/semantic, optimizer/src and both refresh
    # writers returns no consumer. Comparing it meant an unattended nightly job
    # refused every refresh on the model until a human redeployed: an
    # availability and cost regression with no correctness gain, which is
    # exactly what this list exists to prevent. A column that actually
    # disappeared still shows up as a ``column_name`` change or as a snapshot
    # row missing live. Round-3 review, proven by execution.
    "drift_removed",
    # Validation status written by the model validator, not by the modeller.
    "is_invalid",
    "invalid_reason",
    "validated",
    "validation_error",
    # Author preference for future edits. Current additivity is compared via is_additive.
    "non_additive_declared",
    # Retired fields (Bug-10630 / Bug-10631, owner decision 2026-10-01): the
    # columns were dropped, so live rows no longer carry them while snapshots
    # deployed earlier still do. No builder ever read them for a CTAS, so a
    # snapshot that still names them must not refuse every refresh.
    "display_column_id",
    "detail_of_relationship_id",
    "detail_of_dimension_id",
    # Pure display text. Never reaches generated SQL.
    "description",
    "effective_description",
    "display_name",
    "display_folder",
    "hidden_reason",
})

#: Column fields that record what the source currently reports, compared in
#: every group except ``columns``. The scheduled drift job writes a column's new
#: source type into the draft without a modelling act; the build reads the
#: source as it is either way, so comparing the recorded type only refused
#: every refresh of the model until someone redeployed. A type change that
#: no longer fits a measure's aggregation is reported where it is detected:
#: the drift job marks the measure invalid in the draft and raises an error
#: alert. ``source_collation`` is NOT listed: routing
#: parity reads it from the deployed snapshot, so a live change stays drift.
#: Not part of ``NON_DEFINING_FIELDS``, because a type change between two
#: versions does change what a deploy compiles (``shared.model_change_impact``).
SOURCE_OBSERVED_COLUMN_FIELDS: frozenset[str] = frozenset({"data_type"})

#: Snapshot keys and how each is compared. ``identity`` names the dict key that
#: identifies a row; ``bidirectional`` marks Tier A.
_TIER_A = True
_TIER_B = False


@dataclass(frozen=True)
class ClosureSpec:
    """Which measures and grain names an artifact build depends on.

    ``measure_names`` is the aggregate's own measures BEFORE calculated-measure
    expansion; the loader expands the transitive closure and passes the expanded
    set in ``closure_measure_names``.
    """

    closure_measure_names: frozenset[str]
    grain_names: frozenset[str]

    @staticmethod
    def of(
        closure_measure_names: Iterable[str],
        grain_names: Iterable[str],
    ) -> "ClosureSpec":
        return ClosureSpec(
            closure_measure_names=frozenset(n for n in closure_measure_names if n),
            grain_names=frozenset(n for n in grain_names if n),
        )


@dataclass(frozen=True)
class DefinitionClosure:
    """One side (live or deployed) of the comparison, already normalised.

    Every value is a list of plain JSON-ready dicts produced by
    ``row_to_snapshot_dict`` with ``NON_DEFINING_FIELDS`` removed.
    """

    measures: list[dict[str, Any]] = field(default_factory=list)
    dimensions: list[dict[str, Any]] = field(default_factory=list)
    tables: list[dict[str, Any]] = field(default_factory=list)
    joins: list[dict[str, Any]] = field(default_factory=list)
    fact_groups: list[dict[str, Any]] = field(default_factory=list)
    conformed_dimensions: list[dict[str, Any]] = field(default_factory=list)
    columns: list[dict[str, Any]] = field(default_factory=list)
    user_defined_attributes: list[dict[str, Any]] = field(default_factory=list)
    uda_column_refs: list[dict[str, Any]] = field(default_factory=list)
    hierarchies: list[dict[str, Any]] = field(default_factory=list)
    calendar_tables: list[dict[str, Any]] = field(default_factory=list)
    data_sources: list[dict[str, Any]] = field(default_factory=list)


def strip_non_defining(row: Mapping[str, Any]) -> dict[str, Any]:
    """Drop the excluded fields from an already-normalised row dict."""
    return {k: v for k, v in row.items() if k not in NON_DEFINING_FIELDS}


def parameter_definitions(
    snapshot: Mapping[str, Any], references: set[str],
) -> dict[str, dict[str, Any]]:
    """Resolve query placeholders by name and compare their definitions by stable id."""
    selected = {}
    missing = set(references)
    for row in snapshot.get("model_parameters") or ():
        name = row["name"].lower()
        if name not in references:
            continue
        if name not in missing or not row.get("id") or str(row["id"]) in selected:
            raise ValueError("Ambiguous parameter dependency")
        missing.remove(name)
        selected[str(row["id"])] = strip_non_defining(row)
    if missing:
        raise ValueError("Unresolved parameter dependency")
    return selected


def strip_source_observed(row: Mapping[str, Any]) -> dict[str, Any]:
    """Drop ``SOURCE_OBSERVED_COLUMN_FIELDS`` from a stripped column row dict."""
    return {k: v for k, v in row.items() if k not in SOURCE_OBSERVED_COLUMN_FIELDS}


def calendar_definition_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    result = strip_non_defining(row)
    # Older snapshots omit the generated retail setting. They already mean 4-5-4.
    if result.get("calendar_type") == "retail_445":
        result["retail_week_pattern"] = result.get("retail_week_pattern") or DEFAULT_RETAIL_WEEK_PATTERN
    else:
        result.pop("retail_week_pattern", None)
    return result


def _strip_nested_hierarchy(row: Mapping[str, Any]) -> dict[str, Any]:
    """Strip a hierarchy row and its nested levels/level-attributes."""
    out = strip_non_defining(row)
    levels = []
    for lvl in row.get("levels") or []:
        if not isinstance(lvl, Mapping):
            continue
        lvl_out = strip_non_defining(lvl)
        lvl_out["attributes"] = sorted(
            (
                strip_non_defining(a)
                for a in (lvl.get("attributes") or [])
                if isinstance(a, Mapping)
            ),
            key=lambda a: str(a.get("id") or ""),
        )
        levels.append(lvl_out)
    out["levels"] = sorted(levels, key=lambda l: str(l.get("id") or ""))
    return out


def _referenced_calendar_ids(table_rows: Iterable[Mapping[str, Any]]) -> set[str]:
    """The calendar ids the model's tables actually point at."""
    return {
        str(t.get("calendar_table_id"))
        for t in table_rows
        if t.get("calendar_table_id")
    }


def _strip_nested_fact_group(row: Mapping[str, Any]) -> dict[str, Any]:
    """Strip a FactGroup row and its nested table_bindings (snapshot shape)."""
    out = strip_non_defining(row)
    bindings = []
    for binding in row.get("table_bindings") or []:
        if not isinstance(binding, Mapping):
            continue
        bindings.append(strip_non_defining(binding))
    out["table_bindings"] = sorted(
        bindings, key=lambda b: (str(b.get("model_table_id") or ""), str(b.get("id") or ""))
    )
    return out


def _strip_nested_conformed_dimension(row: Mapping[str, Any]) -> dict[str, Any]:
    """Strip a conformed-dimension identity and its nested bindings."""
    out = strip_non_defining(row)
    bindings = []
    for binding in row.get("bindings") or []:
        if not isinstance(binding, Mapping):
            continue
        bindings.append(strip_non_defining(binding))
    out["bindings"] = sorted(
        bindings,
        key=lambda b: (
            str(b.get("fact_group_id") or ""),
            str(b.get("dimension_id") or ""),
            str(b.get("id") or ""),
        ),
    )
    return out


def closure_from_snapshot(
    snapshot: Mapping[str, Any],
    spec: ClosureSpec,
) -> DefinitionClosure:
    """Project a deployed ``snapshot_json`` into the comparison structure."""

    def rows(key: str) -> list[Mapping[str, Any]]:
        value = snapshot.get(key)
        return [r for r in value if isinstance(r, Mapping)] if isinstance(value, list) else []

    return DefinitionClosure(
        measures=[
            strip_non_defining(r)
            for r in rows("measures")
            if r.get("name") in spec.closure_measure_names
        ],
        dimensions=[
            strip_non_defining(r)
            for r in rows("dimensions")
            if r.get("name") in spec.grain_names
        ],
        tables=[strip_non_defining(r) for r in rows("tables")],
        joins=[strip_non_defining(r) for r in rows("joins")],
        fact_groups=[_strip_nested_fact_group(r) for r in rows("fact_groups")],
        conformed_dimensions=[
            _strip_nested_conformed_dimension(r) for r in rows("conformed_dimensions")
        ],
        columns=[strip_source_observed(strip_non_defining(r)) for r in rows("columns")],
        user_defined_attributes=[
            strip_non_defining(r) for r in rows("user_defined_attributes")
        ],
        uda_column_refs=[strip_non_defining(r) for r in rows("uda_column_refs")],
        hierarchies=[_strip_nested_hierarchy(r) for r in rows("hierarchies")],
        # Scoped to the calendars the snapshot's OWN tables point at, mirroring
        # how the live side is scoped. The snapshot carries every calendar of
        # every data source the model touches, most of which no ModelTable
        # references and no CTAS can reach; comparing those would report a
        # difference the build cannot possibly be affected by. A table changing
        # WHICH calendar it points at is caught by the ``tables`` comparison,
        # since ``calendar_table_id`` is one of its fields.
        calendar_tables=[
            calendar_definition_fields(r)
            for r in rows("calendar_tables")
            if str(r.get("id") or "") in _referenced_calendar_ids(rows("tables"))
        ],
        data_sources=[strip_non_defining(r) for r in rows("data_sources")],
    )


def _index(rows: Sequence[Mapping[str, Any]], key: str) -> tuple[dict[str, Any], list[str]]:
    """Index rows by ``key``; report any duplicate key as its own drift signal.

    A duplicate is load-bearing, not cosmetic: two live dimensions sharing a
    grain name means the layout resolver's choice is ambiguous, so the build's
    output is not determined by the snapshot alone.
    """
    out: dict[str, Any] = {}
    duplicates: list[str] = []
    for row in rows:
        k = row.get(key)
        k = str(k) if k is not None else ""
        if k in out:
            duplicates.append(k)
            continue
        out[k] = row
    return out, duplicates


def _compare_group(
    label: str,
    live_rows: Sequence[Mapping[str, Any]],
    deployed_rows: Sequence[Mapping[str, Any]],
    *,
    key: str,
    bidirectional: bool,
) -> list[str]:
    """Diff one group. Returns human-readable drift reasons; empty = no drift."""
    reasons: list[str] = []
    live, live_dupes = _index(live_rows, key)
    deployed, deployed_dupes = _index(deployed_rows, key)
    for dupe in sorted(set(live_dupes)):
        reasons.append(f"{label} {dupe!r}: duplicated in the live model (ambiguous)")
    for dupe in sorted(set(deployed_dupes)):
        reasons.append(f"{label} {dupe!r}: duplicated in the deployed snapshot")

    for k in sorted(deployed):
        d_row = deployed[k]
        l_row = live.get(k)
        if l_row is None:
            reasons.append(
                f"{label} {k!r}: present in the deployed snapshot but missing live"
            )
            continue
        # Compare only the fields the SNAPSHOT carries. A field added to the ORM
        # after this snapshot was written is absent here and is not treated as
        # drift: the router rehydrates that snapshot, so it never sees the new
        # field either. Without this, every model deployed before a schema
        # addition would have all of its refreshes refused forever.
        for fname in sorted(d_row):
            if fname not in l_row:
                reasons.append(
                    f"{label} {k!r}: field {fname!r} present in the deployed "
                    f"snapshot but absent live"
                )
                continue
            if l_row[fname] != d_row[fname]:
                reasons.append(
                    f"{label} {k!r}: {fname} changed "
                    f"(live={l_row[fname]!r} vs deployed={d_row[fname]!r})"
                )

    if bidirectional:
        for k in sorted(set(live) - set(deployed)):
            reasons.append(
                f"{label} {k!r}: present live but not in the deployed snapshot"
            )
    return reasons


def _fact_anchor_additions(
    live_tables: Sequence[Mapping[str, Any]],
    deployed_tables: Sequence[Mapping[str, Any]],
) -> list[str]:
    """A live-only table that can change the shared graph anchor is drift.

    Tables are otherwise Tier B, because a table normally reaches the FROM
    clause only through a join (Tier A, bidirectional) — and refusing every
    refresh the moment a modeller adds a table to a draft is an availability
    cost with no correctness benefit. The anchor is the exception.

    Which additions can move the anchor depends on whether the DEPLOYED model
    has a fact table at all. Since Bug-8605 the anchor is
    ``shared.semantic.graph_order.pick_anchor_table``: the fact table if the
    model has one, otherwise the first table in canonical ``id`` order.

    * **With a fact table** — only another FACT table can take the legacy
      model-wide anchor. Multi-fact execution uses its declared FactGroup
      anchor instead, but this drift rule must still catch a newly added fact
      before an old model-wide artifact can be refreshed.
    * **Without one** — ANY live-only table can take it. This rule is still
      required after Bug-8605, and deliberately so: canonical order is ``id``,
      which for a random UUID means a table added to a draft can sort AHEAD of
      the existing ones and become the anchor. (``id`` is used rather than
      creation order because it is the only key the deployed snapshot carries
      and ``rehydrate_into_live`` preserves — see the graph_order docstring.)
      Round-2 review proved the exposure by execution: adding an UNJOINED
      ``staging_customer`` to a zero-fact model moved the FROM clause from
      ``dim_customer AS base JOIN dim_region`` to ``staging_customer AS base``
      with the join gone entirely, and the comparison reported no drift.
      A staging copy carrying the same column names then makes the CTAS
      aggregate the wrong table and serve it as the deployed version's numbers.

    Nothing requires an incomplete draft to have a fact table:
    ``table_type`` also takes ``dim_aggregate`` and ``dim_detail``. Publication
    separately requires either the legacy one-fact shape or complete active
    FactGroup boundaries.
    """
    deployed_ids = {str(t.get("id") or "") for t in deployed_tables}
    # Bug-8605 R2 review (finding 1): the SAME fact test the anchor rule uses.
    # These two drifted apart within one commit -- the anchor rule was made
    # case-sensitive to match the read path while this guard still lowercased,
    # so a table stored as "Fact" was a fact here and NOT a fact to the anchor,
    # and the guard skipped a live-only addition that provably took the anchor.
    deployed_has_fact = any(is_fact_table(t) for t in deployed_tables)
    reasons: list[str] = []
    for t in live_tables:
        tid = str(t.get("id") or "")
        if tid in deployed_ids:
            continue
        is_fact = is_fact_table(t)
        if deployed_has_fact and not is_fact:
            continue
        why = (
            "a FACT table present live but not in the deployed snapshot"
            if deployed_has_fact
            else (
                "the deployed model has NO fact table, so the FROM-clause "
                "anchor is whichever table the query returns first and ANY "
                "live-only table can take it"
            )
        )
        reasons.append(
            f"table {tid!r}: {why} can move the FROM-clause anchor"
        )
    return reasons



def _hierarchy_grain_collision_additions(
    live_hierarchies: Sequence[Mapping[str, Any]],
    deployed_hierarchies: Sequence[Mapping[str, Any]],
    grain_names: Iterable[str],
) -> list[str]:
    """A live-only hierarchy whose level name collides with a grain is drift.

    Hierarchies are otherwise Tier B: a live-only hierarchy that the snapshot
    does not name is ignored, because most draft hierarchies cannot change a
    CTAS. The exception is grain resolution — a bare hierarchy LEVEL name that
    matches a grain dimension name can redirect which column the grain binds
    to. Detecting that collision closes the residual that Tier B alone left
    open (EXT-R1 §5.5c).

    Grain names should be the union of ``name`` from the live and deployed
    grain-scoped dimension lists (empty names ignored). Hierarchies present on
    both sides are left to the ordinary Tier B row compare.
    """
    grains = {str(n) for n in grain_names if n}
    if not grains:
        return []
    deployed_ids = {str(h.get("id") or "") for h in deployed_hierarchies}
    reasons: list[str] = []
    for h in live_hierarchies:
        hid = str(h.get("id") or "")
        if not hid or hid in deployed_ids:
            continue
        for lvl in h.get("levels") or []:
            if not isinstance(lvl, Mapping):
                continue
            lname = lvl.get("name")
            if not lname:
                continue
            lname_s = str(lname)
            if lname_s in grains:
                reasons.append(
                    f"hierarchy {hid!r}: present live but not in the deployed "
                    f"snapshot; level {lname_s!r} collides with a grain name "
                    f"and can change grain resolution"
                )
                break
    return reasons


def _measure_comparison_rows(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    # Snapshots publish effective additivity. A legacy stored flag cannot
    # change a measure whose definition already makes it non-additive.
    return [
        {**row, "is_additive": False}
        if "is_additive" in row and effective_is_additive(row) is False else row
        for row in rows
    ]


def compare_closures(
    live: DefinitionClosure,
    deployed: DefinitionClosure,
) -> list[str]:
    """Return every way the live closure differs from the deployed one.

    Empty list means the build inputs are provably identical to what the router
    binds. A non-empty list must be treated as a refusal, never a warning.
    """
    reasons: list[str] = []
    # Tier A — bidirectional.
    reasons += _compare_group(
        "measure", _measure_comparison_rows(live.measures),
        _measure_comparison_rows(deployed.measures), key="name", bidirectional=_TIER_A,
    )
    reasons += _compare_group(
        "dimension", live.dimensions, deployed.dimensions, key="name",
        bidirectional=_TIER_A,
    )
    reasons += _compare_group(
        "table", live.tables, deployed.tables, key="id", bidirectional=_TIER_B
    )
    reasons += _fact_anchor_additions(live.tables, deployed.tables)
    reasons += _compare_group(
        "join", live.joins, deployed.joins, key="id", bidirectional=_TIER_A
    )
    reasons += _compare_group(
        "fact group", live.fact_groups, deployed.fact_groups, key="id",
        bidirectional=_TIER_A,
    )
    reasons += _compare_group(
        "conformed dimension", live.conformed_dimensions, deployed.conformed_dimensions,
        key="id", bidirectional=_TIER_A,
    )
    # Tier B — snapshot-authoritative.
    reasons += _compare_group(
        "column", live.columns, deployed.columns, key="id", bidirectional=_TIER_B
    )
    reasons += _compare_group(
        "user-defined attribute", live.user_defined_attributes,
        deployed.user_defined_attributes, key="id", bidirectional=_TIER_B,
    )
    reasons += _compare_group(
        "user-defined attribute column ref", live.uda_column_refs,
        deployed.uda_column_refs, key="id", bidirectional=_TIER_B,
    )
    reasons += _compare_group(
        "hierarchy", live.hierarchies, deployed.hierarchies, key="id",
        bidirectional=_TIER_B,
    )
    grain_names = {
        str(d.get("name") or "")
        for d in (*live.dimensions, *deployed.dimensions)
        if d.get("name")
    }
    reasons += _hierarchy_grain_collision_additions(
        live.hierarchies, deployed.hierarchies, grain_names
    )
    reasons += _compare_group(
        "calendar table", live.calendar_tables, deployed.calendar_tables,
        key="id", bidirectional=_TIER_B,
    )
    reasons += _compare_group(
        "data source", live.data_sources, deployed.data_sources, key="id",
        bidirectional=_TIER_B,
    )
    return reasons


def closure_digest(closure: DefinitionClosure) -> str:
    """A stable digest of a closure, for detecting a mid-build definition move.

    Deterministic across processes: every group is sorted by its identity key
    and serialised with sorted field names. Two closures with the same digest
    describe the same build inputs.
    """
    payload = {
        "measures": sorted(closure.measures, key=lambda r: str(r.get("name") or "")),
        "dimensions": sorted(closure.dimensions, key=lambda r: str(r.get("name") or "")),
        "tables": sorted(closure.tables, key=lambda r: str(r.get("id") or "")),
        "joins": sorted(closure.joins, key=lambda r: str(r.get("id") or "")),
        "fact_groups": sorted(
            closure.fact_groups, key=lambda r: str(r.get("id") or "")
        ),
        "conformed_dimensions": sorted(
            closure.conformed_dimensions, key=lambda r: str(r.get("id") or "")
        ),
        "columns": sorted(closure.columns, key=lambda r: str(r.get("id") or "")),
        "user_defined_attributes": sorted(
            closure.user_defined_attributes, key=lambda r: str(r.get("id") or "")
        ),
        "uda_column_refs": sorted(
            closure.uda_column_refs, key=lambda r: str(r.get("id") or "")
        ),
        "hierarchies": sorted(closure.hierarchies, key=lambda r: str(r.get("id") or "")),
        "calendar_tables": sorted(
            closure.calendar_tables, key=lambda r: str(r.get("id") or "")
        ),
        "data_sources": sorted(
            closure.data_sources, key=lambda r: str(r.get("id") or "")
        ),
    }
    canonical = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
