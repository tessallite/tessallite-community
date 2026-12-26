"""Canonical governance graph shared by Solidatus, Collibra, and future
governance-platform integrations.

Produces an intermediate representation (nodes + edges) that each
adapter maps to its target platform's payload format.

Reviewer note (2026-06-13):  extracted from the nearly-identical copies
in the Solidatus and Collibra architecture plans so there is a single
source of truth for the Tessallite-governance export shape.
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class GovernanceNode(BaseModel):
    """One asset/object in the Tessallite governance graph."""

    stable_key: str
    """Human-readable compound key, e.g. ``sales.revenue.measure.gross_revenue``."""

    object_type: str
    """Tessallite domain type: domain, semantic_model, source_system, table,
    column, dimension, measure, kpi, glossary_term, downstream_asset,
    aggregate, data_tag, data_target."""

    object_id: str
    """UUID of the backing database row."""

    label: str
    """Display name for UI / governance tools."""

    description: str | None = None
    """Business description, if present."""

    owner: str | None = None
    """Owner identifier (email / user id), if available."""

    steward: str | None = None
    """Steward / data-owner identifier, if available."""

    status: str | None = None
    """Lifecycle status: active, draft, deprecated, certified, invalid, etc."""

    properties: dict[str, Any] = {}
    """All other non-sensitive fields from the ORM row (keyed by column name)."""


class GovernanceEdge(BaseModel):
    """One relationship between two governance-graph nodes."""

    stable_key: str
    """Human-readable edge key, e.g.
    ``sales.revenue.model->measure.gross_revenue``."""

    source_key: str
    """``GovernanceNode.stable_key`` of the source."""

    target_key: str
    """``GovernanceNode.stable_key`` of the target."""

    relationship_type: str
    """Tessallite domain type: contains, contains_table, contains_column,
    defines_dimension, defines_measure, derived_from, governed_by_term,
    produces_aggregate, materialized_to, consumed_by_model, consumed_by_column,
    feeds_semantic_field, uses_measure, classified_by, stored_in."""

    label: str | None = None
    """Optional human-readable edge label."""

    properties: dict[str, Any] = {}
    """Additional edge metadata."""


class GovernanceSnapshotIdentity(BaseModel):
    """Identity of the exact model snapshot a governance graph was built from.

    Lets sync-history rows prove which deployed model version produced a
    preview or (future) remote change — the audit property F-035-06 requires.
    """

    deployed_version_id: str | None = None
    """UUID of the ``ModelVersion`` exported, or ``None`` for a draft export."""

    export_draft: bool = False
    """True when the graph was built from live draft state, not a deployed version."""

    content_hash: str
    """Stable SHA-256 over the exported snapshot payload — identifies the exact
    content even for a draft export that has no version id."""


class GovernanceGraph(BaseModel):
    """Complete governance export for one Tessallite model."""

    nodes: list[GovernanceNode]
    edges: list[GovernanceEdge]

    snapshot: GovernanceSnapshotIdentity | None = None
    """Identity of the snapshot the graph was built from (F-035-06). ``None``
    only for synthetic graphs that were not produced by the exporter."""

    export_warnings: list[dict[str, Any]] = []
    """Governance warnings raised while building the graph (F-035-01) — e.g. a
    calculated-measure or KPI expression that could not be parsed or whose
    referenced measure could not be resolved. Surfaced alongside the structural
    warnings from ``validate_governance_graph`` so incomplete lineage is
    disclosed rather than silent."""


#: Node fields / properties that carry each metadata property (Lane 9). The
#: format property is listed for completeness; the exporter does not emit it yet.
_AUTHORITY_FIELDS: dict[str, tuple[str, ...]] = {
    "description": ("description",),
    "owner": ("owner",),
}
_AUTHORITY_PROPERTIES: dict[str, tuple[str, ...]] = {
    "formula": ("expression", "calc_expression"),
    "format": ("format_string",),
}


def catalog_managed_properties(authority: dict[str, str], catalog: str) -> frozenset[str]:
    """The metadata properties (description/owner/formula/format) ``catalog`` owns."""
    return frozenset(prop for prop, owner in authority.items() if owner == catalog)


def withhold_catalog_managed(
    graph: GovernanceGraph, authority: dict[str, str], catalog: str,
) -> GovernanceGraph:
    """Drop every metadata property whose authority is ``catalog`` from a push to it.

    ``authority`` maps description/owner/formula/format to the owning system
    (``shared.config.registry.METADATA_AUTHORITIES``). The graph is not mutated.
    """
    managed = catalog_managed_properties(authority, catalog)
    if not managed:
        return graph
    fields = [f for prop in managed for f in _AUTHORITY_FIELDS.get(prop, ())]
    props = {p for prop in managed for p in _AUTHORITY_PROPERTIES.get(prop, ())}
    nodes = [
        node.model_copy(update={
            **{f: None for f in fields},
            "properties": {k: v for k, v in node.properties.items() if k not in props},
        })
        for node in graph.nodes
    ]
    return graph.model_copy(update={"nodes": nodes})
