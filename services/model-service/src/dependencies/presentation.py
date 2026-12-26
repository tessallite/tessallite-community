"""Dependency impact decisions and wire projection shared by API adapters."""
from __future__ import annotations

import hashlib
import json

from shared.model_dependency.graph import DependencyGraph
from shared.model_dependency.types import CONTRACT_VERSION, ImpactResult, ObjectType
from shared.schemas.domains.model_impact import (
    ImpactChange, ImpactGuard, ImpactItem, ImpactObjectRef, ImpactPathEdge, ImpactPathModel,
    ImpactResponse, ImpactSummaryModel,
)


def object_ref(node) -> ImpactObjectRef:
    return ImpactObjectRef(
        object_type=node.key.object_type.value,
        object_id=node.key.object_id,
        model_id=node.key.model_id,
        name=node.name,
        display_name=node.display_name,
        route=node.route,
    )


def _impact_id(imp) -> str:
    """Stable id for one impacted object within an analysis (its node token)."""
    return imp.node.key.token()


def _all_unresolved(result: ImpactResult, hard_ids: list[str]) -> bool:
    hard_set = set(hard_ids)
    for imp in result.all_impacts or result.impacts:
        if _impact_id(imp) in hard_set and imp.node.key.object_type != ObjectType.UNRESOLVED_REFERENCE:
            return False
    return True


def guard_decision(result: ImpactResult) -> ImpactGuard:
    """Compute the guard decision from the impact result (spec §10.1).

    - block on any surviving hard_break (including unresolved refs, which fail
      closed as hard) — read from the impacts, not summary.unresolved;
    - require acknowledgement for soft_degrade / detach / invalidate / recompute;
    - allow pure cleanup / cascade without a separate acknowledgement.

    ``blocked_unresolved`` is surfaced when any unresolved reference is present
    (spec §9.4 IMPACT_UNRESOLVED_REFERENCE), so the caller can show the precise
    fail-closed reason. This is READ-ONLY — it never changes a delete outcome.
    """
    hard_ids: list[str] = []
    ack_needed = False
    has_unresolved = False
    for imp in result.all_impacts or result.impacts:
        if imp.node.key.object_type == ObjectType.UNRESOLVED_REFERENCE:
            has_unresolved = True
        if imp.severity == "hard_break":
            hard_ids.append(_impact_id(imp))
        elif imp.severity == "soft_degrade":
            ack_needed = True
        elif imp.effect in ("detached", "stale") or imp.delete_policy in (
            "detach", "invalidate", "recompute"
        ):
            # cascade_deleted / cleanup do not by themselves require ack.
            if imp.effect not in ("cascade_deleted", "cleanup"):
                ack_needed = True

    if hard_ids:
        decision = "blocked_unresolved" if has_unresolved and _all_unresolved(result, hard_ids) else "blocked"
        return ImpactGuard(
            decision=decision, blocking_impact_ids=hard_ids, acknowledgement_required=False
        )
    if ack_needed:
        return ImpactGuard(
            decision="acknowledgement_required", blocking_impact_ids=[],
            acknowledgement_required=True,
        )
    return ImpactGuard(decision="allowed", blocking_impact_ids=[], acknowledgement_required=False)


def impact_item(impact) -> ImpactItem:
    return ImpactItem(
        impact_id=impact.node.key.token(),
        object=object_ref(impact.node),
        severity=impact.severity,
        effect=impact.effect,
        delete_policy=impact.delete_policy,
        direct=impact.direct,
        min_depth=impact.min_depth,
        reason_key=impact.reason_key,
        reason_params=dict(impact.reason_params),
        paths=[
            ImpactPathModel(nodes=list(path.nodes), edges=[
                ImpactPathEdge(kind=edge.kind.value, source_field=edge.source_field)
                for edge in path.edges
            ])
            for path in impact.paths
        ],
        scc_id=impact.scc_id,
    )


def analysis_identifier(
    result: ImpactResult, revision: int, change: ImpactChange | None = None,
    *, include_cross_model: bool = True,
) -> str:
    """Identify the exact analysis, including dependencies past the display cap."""
    data = {
        "contract": CONTRACT_VERSION,
        "target": result.target.key.sort_key,
        "operation": result.operation,
        "revision": revision,
        "change": change.model_dump(mode="json") if change else None,
        "effects": [
            (item.node.key.sort_key, item.node.display_name, item.severity, item.effect,
             item.delete_policy, item.reason_key, item.reason_params)
            for item in result.all_impacts or result.impacts
        ],
        "diagnostics": sorted(result.diagnostics, key=lambda value: sorted(value.items())),
        "cycles": result.cycles,
        "include_cross_model": include_cross_model or result.operation != "inspect",
    }
    return analysis_digest(data)


def analysis_digest(data) -> str:
    digest = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode())
    return f"sha256:{digest.hexdigest()}"


def build_response(
    result, snapshot, project_id: str, model_id: str,
    *, graph: DependencyGraph, change: ImpactChange | None = None,
    guard: ImpactGuard | None = None, include_cross_model: bool = True,
) -> ImpactResponse:
    """Map engine ImpactResult to the wire contract ImpactResponse."""
    impacts = [
        impact_item(imp) for imp in result.impacts
        if include_cross_model or result.operation != "inspect"
        or imp.node.key.model_id == snapshot.model_id
    ]
    summary = ImpactSummaryModel(
        total=result.summary.total,
        hard_break=result.summary.hard_break,
        soft_degrade=result.summary.soft_degrade,
        cascade_deleted=result.summary.cascade_deleted,
        direct=result.summary.direct,
        max_depth=result.summary.max_depth,
        by_object_type=dict(result.summary.by_object_type),
        truncated=result.summary.truncated,
        unresolved=result.summary.unresolved,
    )
    target_ref = object_ref(result.target)
    tokens = {token for item in impacts for path in item.paths for token in path.nodes}
    tokens.update(item["owner"] for item in result.diagnostics if "owner" in item)
    labels = {
        key.token(): node.display_name for key, node in graph.nodes.items()
        if key.token() in tokens and (
            include_cross_model or result.operation != "inspect" or key.model_id == snapshot.model_id
        )
    }
    return ImpactResponse(
        analysis_id=analysis_identifier(
            result, snapshot.dependency_revision, change, include_cross_model=include_cross_model,
        ),
        authority="live_draft",
        project_id=project_id,
        model_id=model_id,
        dependency_revision=snapshot.dependency_revision,
        operation=result.operation,
        target=target_ref,
        guard=guard if guard is not None else ImpactGuard(decision="allowed", blocking_impact_ids=[], acknowledgement_required=False),
        summary=summary,
        impacts=impacts,
        path_node_labels=labels,
        cycles=[list(c) for c in result.cycles],
        diagnostics=[dict(d) for d in result.diagnostics],
    )
