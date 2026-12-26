"""Apply the shared join comparison to a model dependency preview."""
from __future__ import annotations

from shared.model_dependency.graph import DependencyGraph, build_graph
from shared.model_dependency.snapshot import ModelDependencySnapshot
from shared.model_dependency.structural_paths import (
    RelationshipImpact,
    TablePathRequirement,
    relationship_change_impact,
    relationship_removal_impact,
)
from shared.model_dependency.types import DependencyEdge, EdgeKind, NodeKey, ObjectType


def relationship_impacts(
    snapshot: ModelDependencySnapshot,
    target: NodeKey,
    required_tables: dict[NodeKey, tuple[TablePathRequirement, ...]],
    *,
    proposed: ModelDependencySnapshot | None = None,
) -> RelationshipImpact[NodeKey]:
    if proposed is None:
        return relationship_removal_impact(
            snapshot, target.object_id, object_required_tables=required_tables,
        )
    return relationship_change_impact(
        snapshot.relationships, proposed.relationships, object_required_tables=required_tables,
    )


def relationship_removal_graph(
    snapshot: ModelDependencySnapshot,
    graph: DependencyGraph,
    target: NodeKey,
    required_tables: dict[NodeKey, tuple[TablePathRequirement, ...]],
) -> DependencyGraph:
    """Add only the join-path dependencies exposed by removing this relationship."""
    impacts = relationship_impacts(snapshot, target, required_tables)
    edges = relationship_impact_edges(target, impacts)
    return build_graph(snapshot, additional_edges=edges) if edges else graph


def relationship_impact_edges(
    target: NodeKey, impacts: RelationshipImpact[NodeKey],
) -> tuple[DependencyEdge, ...]:
    """Classify join losses consistently in removal and change previews."""
    hard_keys = set(impacts.hard_break_object_ids)
    edges: list[DependencyEdge] = []
    for key in (*impacts.hard_break_object_ids, *impacts.soft_degrade_object_ids):
        hard = key in hard_keys and key.object_type != ObjectType.AGGREGATE
        edges.append(DependencyEdge(
            target, key, EdgeKind.RELATIONSHIP_PATH, "relationships",
            strength="hard" if hard else "soft",
            delete_policy="restrict" if hard else "recompute",
            effect="breaks_reference" if hard else "loses_coverage",
            resolution="derived",
        ))
    return tuple(edges)
