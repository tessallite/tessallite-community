"""Project the model dependency graph into the native lineage display."""
from __future__ import annotations

from typing import Any, Iterable

from shared.model_dependency.graph import DependencyGraph
from shared.model_dependency.types import NodeKey, ObjectType
from shared.schemas.domains.governance_advanced import LineageEdge, LineageNode

_FIELD_TYPES = frozenset({ObjectType.MEASURE, ObjectType.DIMENSION, ObjectType.KPI})
_VISIBLE_INPUTS = _FIELD_TYPES | {ObjectType.COLUMN}


def build_semantic_lineage(
    *,
    graph: DependencyGraph,
    columns_by_id: dict[str, tuple[Any, Any]],
    field_metadata: dict[tuple[ObjectType, str], dict[str, str]],
    lineage_rows: Iterable[Any] = (),
) -> tuple[list[LineageNode], list[LineageEdge]]:
    """Render stable graph edges and retain explicit physical mapping enrichment."""
    nodes: dict[str, LineageNode] = {}
    edges: dict[tuple[str, str, str], LineageEdge] = {}

    def add_edge(source: str, target: str, label: str) -> None:
        edges[(source, target, label)] = LineageEdge(source=source, target=target, label=label)

    def add_field(field_type: str, name: str, label: str, key: NodeKey | None = None) -> str:
        if key is not None and key.model_id != graph.model_id:
            node_id = f"field:{key.model_id}:{key.object_id}"
        else:
            node_id = f"field:{field_type}:{name}"
        if node_id not in nodes:
            meta = {"Field type": field_type}
            if key is not None:
                meta["Object ID"] = key.object_id
                if key.model_id == graph.model_id:
                    meta.update(field_metadata.get((key.object_type, key.object_id), {}))
            nodes[node_id] = LineageNode(id=node_id, type="field", label=label, meta=meta)
            if key is None or key.model_id == graph.model_id:
                add_edge(node_id, graph.model_id, "defined by")
        return node_id

    def add_column(column_id: str) -> str | None:
        entry = columns_by_id.get(column_id)
        if entry is None:
            return None
        column, table = entry
        node_id = f"col:{column_id}"
        if node_id not in nodes:
            nodes[node_id] = LineageNode(
                id=node_id, type="column", label=column.display_name or column.column_name,
                column_id=column.id,
                meta={
                    "Table": table.display_name or table.alias or table.physical_name,
                    "Column": column.column_name,
                    "Data type": column.data_type or "",
                    "Hidden": "yes" if column.is_hidden else "no",
                },
            )
        return node_id

    for key, node in graph.nodes.items():
        if key.model_id != graph.model_id or key.object_type not in _FIELD_TYPES:
            continue
        field = add_field(key.object_type.value, node.name, node.display_name, key)
        for dependency in sorted(graph.inputs_of(key, _VISIBLE_INPUTS), key=lambda item: item.sort_key):
            dep_node = graph.nodes[dependency]
            if dependency.object_type == ObjectType.COLUMN:
                source = add_column(dependency.object_id)
            else:
                source = add_field(
                    dependency.object_type.value, dep_node.name, dep_node.display_name, dependency,
                )
            if source is not None and source != field:
                add_edge(source, field, "feeds")

    # Mapping rows can document a physical link that is absent from the authored
    # definitions, including a field for which no ordinary definition exists.
    for mapping in lineage_rows:
        field = add_field(
            mapping.semantic_field_type, mapping.semantic_field_name, mapping.semantic_field_name,
        )
        source = add_column(str(mapping.source_column_id)) if mapping.source_column_id else None
        if source is not None:
            add_edge(source, field, "feeds")

    return list(nodes.values()), list(edges.values())
