"""
Lineage graph routes.

Returns nodes + edges for the ReactFlow canvas in the frontend.
"""
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy import func, select

from shared.db.models import (
    AggregateDefinition,
    DataSource,
    DataTarget,
    DownstreamAsset,
    LineageMapping,
    ModelColumn,
    ModelTable,
    ProjectConnection,
)
from shared.db.session import get_tenant_db
from shared.schemas.connection_type import normalize_connection_type
from shared.model_dependency.graph import build_graph
from src.dependencies.loader import ModelDependencyLoader
from shared.schemas.pydantic_models import LineageEdge, LineageGraphResponse, LineageNode
from src.api.lineage_derive import build_semantic_lineage
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role
from src.api._scope import ensure_model_in_project

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/lineage", tags=["lineage"]
)


def _config_location(config: dict | None) -> str:
    """Pick the most relevant location label from a connection config."""
    if not config:
        return ""
    for key in ("schema", "dataset", "database", "host"):
        value = config.get(key)
        if value:
            return str(value)
    return ""


@router.get("", response_model=LineageGraphResponse, dependencies=[require_role("modeler")])
async def get_lineage_graph(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> LineageGraphResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)

        sources_result = await db.execute(
            select(DataSource, ProjectConnection.connection_type)
            .join(ProjectConnection, DataSource.project_connection_id == ProjectConnection.id)
            .where(DataSource.model_id == model_id)
        )
        source_rows = sources_result.all()
        sources = [src for src, _connector in source_rows]
        # The connector type is the connection's, not the source's stored copy.
        connector_by_source = {
            src.id: normalize_connection_type(connector) for src, connector in source_rows
        }

        targets_result = await db.execute(
            select(DataTarget).where(DataTarget.model_id == model_id)
        )
        targets = targets_result.scalars().all()

        aggs_result = await db.execute(
            select(AggregateDefinition).where(
                AggregateDefinition.model_id == model_id
            )
        )
        aggs = aggs_result.scalars().all()

        lineage_result = await db.execute(
            select(LineageMapping).where(LineageMapping.model_id == model_id)
        )
        lineage_rows = lineage_result.scalars().all()

        loader = ModelDependencyLoader(db)
        graph = build_graph(await loader.load(project_id, model_id))

        # Per-source table count for the source tooltip
        table_counts_result = await db.execute(
            select(ModelTable.source_id, func.count(ModelTable.id))
            .where(ModelTable.model_id == model_id)
            .group_by(ModelTable.source_id)
        )
        table_counts: dict[UUID, int] = {row[0]: row[1] for row in table_counts_result.all()}

        asset_count_result = await db.execute(
            select(func.count(DownstreamAsset.id))
            .where(DownstreamAsset.model_id == model_id)
        )
        downstream_asset_count: int = asset_count_result.scalar() or 0
        # Every column of this model, so a derived reference can resolve without
        # a second round trip per field. A referenced id absent from this map is
        # skipped rather than emitted as a dangling node.
        source_columns_result = await db.execute(
            select(ModelColumn, ModelTable)
            .join(ModelTable, ModelColumn.model_table_id == ModelTable.id)
            .where(ModelTable.model_id == model_id)
        )
        source_column_rows: dict[str, tuple[ModelColumn, ModelTable]] = {
            str(column.id): (column, table)
            for column, table in source_columns_result.all()
        }

        nodes: list[LineageNode] = []
        edges: list[LineageEdge] = []

        # Model node (rendered as "semantic" in the frontend graph)
        nodes.append(
            LineageNode(
                id=str(model_id),
                type="semantic",
                label=model.display_name or model.slug,
                description="Semantic model — single source of truth for dimensions and measures.",
                meta={
                    "Slug": model.slug or "",
                    "Status": getattr(model, "status", "") or "",
                    "Sources": str(len(sources)),
                    "Aggregates": str(len(aggs)),
                },
                downstream_asset_count=downstream_asset_count,
            )
        )

        # Source nodes + edges to model
        for src in sources:
            nid = f"source:{src.id}"
            location = _config_location(src.config)
            nodes.append(
                LineageNode(
                    id=nid,
                    type="source",
                    label=src.display_name,
                    description="Upstream data source feeding the semantic model.",
                    meta={
                        "Type": connector_by_source.get(src.id) or "",
                        "Location": location,
                        "Tables": str(table_counts.get(src.id, 0)),
                    },
                )
            )
            edges.append(
                LineageEdge(source=nid, target=str(model_id), label="feeds")
            )

        # Target nodes — destination connection where aggregates are materialised
        for tgt in targets:
            nid = f"target:{tgt.id}"
            nodes.append(
                LineageNode(
                    id=nid,
                    type="target",
                    label=tgt.display_name,
                    description="Destination connection where aggregate tables are written.",
                    meta={
                        "Type": tgt.target_type,
                        "Location": _config_location(tgt.config),
                    },
                )
            )

        # Aggregate nodes + edges from model and to target
        target_ids = {target.id for target in targets}
        for agg in aggs:
            nid = f"agg:{agg.id}"
            grain_label = ", ".join(
                str(item.get("dimension") or item.get("name") or "—") if isinstance(item, dict) else str(item)
                for item in (agg.grain or ())
            ) or "—"
            agg_meta: dict[str, str] = {
                "Grain": grain_label,
                "Status": agg.status,
                "Generator": agg.creation_reason,
            }
            if agg.last_refreshed_at:
                agg_meta["Last refresh"] = agg.last_refreshed_at.isoformat()
            if agg.estimated_hit_rate is not None:
                agg_meta["Hit rate"] = f"{agg.estimated_hit_rate * 100:.0f}%"
            if agg.is_stale:
                agg_meta["Stale"] = "yes"

            nodes.append(
                LineageNode(
                    id=nid,
                    type="aggregate",
                    label=agg.physical_table_name,
                    description="Pre-computed aggregate table accelerating model queries.",
                    meta=agg_meta,
                    creation_reason=agg.creation_reason,
                    status=agg.status,
                    last_refreshed_at=agg.last_refreshed_at,
                )
            )
            edges.append(
                LineageEdge(source=str(model_id), target=nid, label="produces")
            )
            if agg.target_id in target_ids:
                edges.append(LineageEdge(source=nid, target=f"target:{agg.target_id}", label="writes to"))

        semantic_nodes, semantic_edges = build_semantic_lineage(
            graph=graph,
            columns_by_id=source_column_rows,
            field_metadata=loader.lineage_field_metadata(),
            lineage_rows=lineage_rows,
        )
        nodes.extend(semantic_nodes)
        edges.extend(semantic_edges)

        return LineageGraphResponse(
            nodes=nodes, edges=edges,
            unresolved=any(diagnostic.get("type") in {"unresolved_reference", "unresolved_definition"} for diagnostic in graph.diagnostics),
        )
