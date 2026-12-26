"""Impact Analysis read-only API (Bug-7787, spec §9).

Two endpoints on a new router:

- ``GET  .../impact-analysis/objects`` — paginated, searchable object catalogue
  for the explorer (safe object refs only).
- ``POST .../impact-analysis/query`` — inspect / delete / change what-if against
  the LIVE DRAFT, returning the full transitive impact set grouped by type with
  witness paths, severity, and a guard decision.

Both are PURE METADATA: no source/target DB access, no mutation. The engine
computes the complete reachable set for enforcement; only display paths are
capped (spec §7.5). ``analysis_id`` is a content hash safe to log (spec §9.3).

The catalogue and previews require modeller authority.
"""
from __future__ import annotations

from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from shared.config.settings import get_settings
from shared.db.session import get_tenant_db
from shared.model_dependency.graph import build_graph
from shared.model_dependency.impact import inspect as engine_inspect
from shared.model_dependency.impact import simulate_delete
from shared.model_dependency.snapshot import ModelDependencySnapshot
from shared.model_dependency.types import (
    ImpactedObject,
    ImpactPath,
    ImpactResult,
    ImpactSummary,
    NodeKey,
    ObjectType,
)
from shared.schemas.domains.model_impact import (
    ImpactCatalogueItem,
    ImpactCatalogueResponse,
    ImpactQueryRequest,
    ImpactResponse,
)
from shared.schemas.measure_kinds import is_calculated, is_composite, is_time_variant
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role
from src.dependencies.loader import ModelDependencyLoader
from src.dependencies.relationships import (
    relationship_impact_edges,
    relationship_impacts,
    relationship_removal_graph,
)
from src.dependencies.presentation import build_response, guard_decision as _guard_decision
from src.api._scope import ensure_model_in_project

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/impact-analysis",
    tags=["impact-analysis"],
    dependencies=[require_role("modeler")],
)

settings = get_settings()

# Object types whose deletion the guard treats as security-critical (mirror of the
# engine's SECURITY_OBJECT_TYPES; a hard/unresolved edge into these fails closed).
_VALID_OBJECT_TYPES = frozenset(t.value for t in ObjectType)


def _not_found(msg: str = "Not found") -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=msg)


# ---------------------------------------------------------------------------
# GET /objects — catalogue
# ---------------------------------------------------------------------------


@router.get("/objects", response_model=ImpactCatalogueResponse)
async def list_objects(
    project_id: UUID,
    model_id: UUID,
    object_types: Optional[str] = Query(
        None, description="Comma-separated object types to filter (e.g. measure,kpi)."
    ),
    search: Optional[str] = Query(None, description="Case-insensitive name substring filter."),
    cursor: Optional[str] = Query(None, description="Opaque pagination cursor from a prior page."),
    limit: Optional[int] = Query(None, ge=1),
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ImpactCatalogueResponse:
    type_filter: Optional[set[str]] = None
    if object_types:
        requested = {t.strip() for t in object_types.split(",") if t.strip()}
        unknown = requested - _VALID_OBJECT_TYPES
        if unknown:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"unknown object_type(s): {sorted(unknown)}",
            )
        type_filter = requested

    page_limit = min(
        limit or settings.IMPACT_CATALOGUE_PAGE_LIMIT,
        settings.IMPACT_CATALOGUE_MAX_LIMIT,
    )

    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        loader = ModelDependencyLoader(db)
        snapshot = await loader.load(project_id, model_id)
        graph = build_graph(snapshot)

        # Deterministic order over all real nodes (exclude synthetic unresolved
        # nodes and cross-model foreign nodes — the catalogue lists THIS model's
        # objects the user can act on).
        nodes = [
            n for n in graph.nodes.values()
            if n.key.object_type != ObjectType.UNRESOLVED_REFERENCE
            and n.key.model_id == snapshot.model_id
        ]
        if type_filter is not None:
            nodes = [n for n in nodes if n.key.object_type.value in type_filter]
        if search:
            needle = search.lower()
            nodes = [
                n for n in nodes
                if needle in (n.name or "").lower() or needle in (n.display_name or "").lower()
            ]
        nodes.sort(key=lambda n: (n.key.object_type.value, n.display_name.lower(), n.key.object_id))

        total = len(nodes)
        start = _decode_cursor(cursor)
        page = nodes[start:start + page_limit]
        next_cursor = (
            _encode_cursor(start + page_limit) if start + page_limit < total else None
        )

        compound_ids = {r.id for r in snapshot.relationships if r.key_pairs is not None}
        items = [
            ImpactCatalogueItem(
                object_type=n.key.object_type.value,
                object_id=n.key.object_id,
                model_id=n.key.model_id,
                name=n.name,
                display_name=n.display_name,
                container_ids=dict(n.container_ids),
                supported_changes=_supported_changes(
                    n.key.object_type.value,
                    compound=n.key.object_id in compound_ids,
                    measure=(
                        loader.loaded_measure(n.key.object_id)
                        if n.key.object_type == ObjectType.MEASURE else None
                    ),
                ),
                route=n.route,
            )
            for n in page
        ]
        return ImpactCatalogueResponse(
            project_id=str(project_id),
            model_id=str(model_id),
            dependency_revision=snapshot.dependency_revision,
            total=total,
            items=items,
            next_cursor=next_cursor,
        )
    raise _not_found()


def _encode_cursor(offset: int) -> str:
    return str(offset)


def _decode_cursor(cursor: Optional[str]) -> int:
    if not cursor:
        return 0
    try:
        offset = int(cursor)
        return max(0, offset)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="invalid cursor"
        )


# ---------------------------------------------------------------------------
# POST /query — inspect / delete / change what-if
# ---------------------------------------------------------------------------


@router.post("/query", response_model=ImpactResponse)
async def query_impact(
    project_id: UUID,
    model_id: UUID,
    body: ImpactQueryRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ImpactResponse:
    # Validate the request shape (spec §9.2).
    if body.target.object_type not in _VALID_OBJECT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"unknown target object_type: {body.target.object_type}",
        )
    if body.operation == "change" and body.change is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="change is required for operation=change",
        )
    if body.operation in ("inspect", "delete") and body.change is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="change is forbidden for inspect/delete",
        )

    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)

        loader = ModelDependencyLoader(db)
        snapshot = await loader.load(project_id, model_id)

        max_paths = settings.IMPACT_MAX_PATHS_PER_OBJECT
        max_display = settings.IMPACT_MAX_DISPLAY_IMPACTS

        def _target(snap: ModelDependencySnapshot) -> NodeKey:
            return NodeKey(
                tenant_id=snap.tenant_id, project_id=snap.project_id,
                model_id=snap.model_id,
                object_type=ObjectType(body.target.object_type),
                object_id=str(body.target.object_id),
            )

        if body.operation == "change":
            # §7.3: apply the validated delta, build the proposed graph, and DIFF it
            # against the baseline. A rename shows current dependents, while a
            # rebind or definition edit compares the proposed bindings.
            baseline_graph = build_graph(snapshot)
            target_key = _target(snapshot)
            if baseline_graph.node(target_key) is None:
                raise _not_found("target object not found in model")
            proposed = await _apply_change_delta(snapshot, body, loader, db)
            # §7.4 structural reachability: a relationship change can make a
            # required table unreachable without touching any ID edge, so the
            # loader supplies each object's required-table set and the change
            # simulator runs a differential reachability pass for it.
            if body.change.change_kind == "rename":
                result = engine_inspect(
                    baseline_graph, target_key,
                    max_paths_per_object=max_paths, max_display_impacts=max_display,
                    current_dependents=True,
                )
                return _to_response(result, snapshot, body, str(project_id), str(model_id), baseline_graph)
            proposed_graph = build_graph(proposed)
            required_tables = (
                await loader.object_required_tables(baseline_graph)
                if target_key.object_type == ObjectType.RELATIONSHIP else None
            )
            result = _simulate_change(
                baseline_graph, proposed_graph, target_key,
                baseline_snapshot=snapshot, proposed_snapshot=proposed,
                object_required_tables=required_tables,
                max_paths=max_paths, max_display=max_display,
            )
            return _to_response(result, proposed, body, str(project_id), str(model_id), proposed_graph)

        graph = build_graph(snapshot)
        target_key = _target(snapshot)
        if graph.node(target_key) is None:
            raise _not_found("target object not found in model")
        if target_key.object_type == ObjectType.RELATIONSHIP:
            graph = relationship_removal_graph(
                snapshot, graph, target_key, await loader.object_required_tables(graph),
            )
        if body.operation == "inspect":
            result = engine_inspect(
                graph, target_key,
                max_paths_per_object=max_paths, max_display_impacts=max_display,
            )
        else:  # delete
            result = simulate_delete(
                graph, target_key,
                max_paths_per_object=max_paths, max_display_impacts=max_display,
            )
        return _to_response(result, snapshot, body, str(project_id), str(model_id), graph)
    raise _not_found()


# Severity ordering (mirror of the engine's _RESULT_SEVERITY_RANK): lower = more
# severe. Used to sort the change set hard-first and to merge by max severity.
_SEV_RANK = {"hard_break": 0, "soft_degrade": 1, "informational": 2}


# A change that leaves the target with a newly-invalid OWN binding fails closed:
# the target itself is hard_break so the guard blocks (spec §5.5, §7.6). Reason
# key for that synthesized target impact.
_TARGET_BROKEN_REASON = "impactAnalysis.reason.targetBindingBroken"


def _simulate_change(
    baseline_graph,
    proposed_graph,
    target: NodeKey,
    *,
    baseline_snapshot: Optional[ModelDependencySnapshot] = None,
    proposed_snapshot: Optional[ModelDependencySnapshot] = None,
    object_required_tables: Optional[dict] = None,
    max_paths: int,
    max_display: int,
) -> ImpactResult:
    """Change what-if (spec §7.3): DIFF the proposed graph against the baseline.

    The target SURVIVES a change (it is not deleted), so the simulator must
    capture two dimensions the delete-sim cannot:

    1. The target's dependents with changed results in the proposed graph.
    2. The target's OWN resulting validity: a rebind/definition that leaves the
       target pointing at a missing binding makes the TARGET itself hard_break.
       inspect() seeds the target as ``removed`` and cascade-absorbs the target's
       owned unresolved node, so it alone would report that as informational and
       the guard would NOT block. Inspect the target's own unresolved edges in
       the proposed graph to report a hard break for a binding that still
       cannot resolve.

    Rename previews use the current dependency graph separately."""
    from dataclasses import replace as _replace

    # Guard-complete: diff over the FULL reachable set (large display cap) so
    # truncation can never drop a hard break from the change guard (§7.5). Display
    # is capped afterwards.
    guard_cap = max(max_display, 10 ** 9)
    base = engine_inspect(
        baseline_graph, target, max_paths_per_object=max_paths,
        max_display_impacts=guard_cap,
    )
    prop = engine_inspect(
        proposed_graph, target, max_paths_per_object=max_paths,
        max_display_impacts=guard_cap,
    )
    base_by_key = {i.node.key: i for i in base.impacts}
    changed = [
        impact for impact in prop.impacts
        if impact.node.key not in base_by_key
        or impact.severity != base_by_key[impact.node.key].severity
    ]

    unresolved_fields = sorted({
        edge.source_field for edge in proposed_graph.dependents_of(target)
        if edge.dependent.object_type == ObjectType.UNRESOLVED_REFERENCE
    })
    if unresolved_fields:
        tnode = proposed_graph.node(target)
        changed.insert(0, ImpactedObject(
            node=tnode, severity="hard_break", effect="breaks_reference",
            delete_policy="restrict", direct=True, min_depth=0,
            reason_key=_TARGET_BROKEN_REASON,
            reason_params={"field": unresolved_fields[0]},
            paths=(), scc_id=None,
        ))

    # §12.6 / §10.2 CLS weakening: a classification change that REMOVES a column
    # from a CLS-restricted data tag, or REMOVES a tag restriction from a persona,
    # unmasks previously-restricted data. The dependent-severity diff is empty
    # (removing the C -> tag membership edge does not change the tag's dependents),
    # so without this the weakening previews "allowed". Surface it as a
    # soft_degrade so the guard requires acknowledgement (silently weakening a
    # policy is not acceptable, §7.6).
    if (
        target.object_type in (ObjectType.DATA_TAG, ObjectType.PERSONA)
        and baseline_snapshot is not None
        and proposed_snapshot is not None
    ):
        for imp in _classification_weakening_impacts(
            baseline_snapshot, proposed_snapshot, target, proposed_graph
        ):
            if not any(i.node.key == imp.node.key for i in changed):
                changed.append(imp)

    # §7.4 structural reachability: a RELATIONSHIP change can make a required table
    # unreachable (e.g. a re-point or an endpoint rebind to a missing table) without
    # touching any ID edge the inspect diff sees. Compute, per object, whether a
    # required table reachable in the baseline join graph is UNREACHABLE in the
    # proposed one -> hard_break. Fail closed: an object that loses required-table
    # reachability blocks the change (spec §7.4, §7.6).
    if (
        target.object_type == ObjectType.RELATIONSHIP
        and baseline_snapshot is not None
        and proposed_snapshot is not None
    ):
        # Differential join reachability (§7.4): an object whose required table
        # becomes unreachable. Uses the loader's per-object required-table sets;
        # alternate valid join paths are NOT a false hard break.
        if object_required_tables:
            # Merge by MAX severity, not first-come: a reachability hard_break must
            # never be shadowed by a lower-severity entry for the same object.
            by_id = {i.node.key: idx for idx, i in enumerate(changed)}
            for imp in _relationship_reachability_impacts(
                # A predicate that cannot bind supplies no path between its endpoints.
                baseline_snapshot, None if unresolved_fields else proposed_snapshot,
                target, object_required_tables, proposed_graph,
            ):
                oid = imp.node.key
                if oid not in by_id:
                    by_id[oid] = len(changed)
                    changed.append(imp)
                else:
                    existing = changed[by_id[oid]]
                    if _SEV_RANK.get(imp.severity, 3) < _SEV_RANK.get(existing.severity, 3):
                        changed[by_id[oid]] = imp

    # Summary counts over the FULL change set (never truncated), mirroring the
    # engine's ImpactSummary contract.
    hard = sum(1 for i in changed if i.severity == "hard_break")
    soft = sum(1 for i in changed if i.severity == "soft_degrade")
    cascade = sum(1 for i in changed if i.effect == "cascade_deleted")
    by_type: dict[str, int] = {}
    max_depth = 0
    unresolved = 0
    for i in changed:
        by_type[i.node.key.object_type.value] = by_type.get(i.node.key.object_type.value, 0) + 1
        max_depth = max(max_depth, i.min_depth)
        if i.node.key.object_type == ObjectType.UNRESOLVED_REFERENCE:
            unresolved += 1

    # Severity-sort BEFORE truncating (mirror the engine's _impact_sort_key:
    # hard_break < soft_degrade < informational). This guarantees every hard break
    # survives the display cap, so the guard — which reads result.impacts in
    # _to_response — can never miss a blocking hard break to truncation (§7.5:
    # truncation must never change a guard decision). Without the sort, a change
    # that hard-breaks >max_display dependents could push a blocker past the cap.
    changed.sort(key=lambda i: (
        _SEV_RANK.get(i.severity, 3),
        i.min_depth,
        i.node.key.object_type.value,
        i.node.display_name.lower(),
        i.node.key.object_id,
    ))
    truncated = len(changed) > max_display
    display = tuple(changed[:max_display]) if truncated else tuple(changed)
    summary = ImpactSummary(
        total=len(changed), hard_break=hard, soft_degrade=soft,
        cascade_deleted=cascade, direct=sum(1 for i in changed if i.direct),
        max_depth=max_depth, by_object_type=by_type,
        truncated=truncated, unresolved=unresolved,
    )
    return _replace(
        prop, operation="change", impacts=display, summary=summary,
        all_impacts=tuple(changed),
    )


def _classification_weakening_impacts(
    baseline_snapshot: ModelDependencySnapshot,
    proposed_snapshot: ModelDependencySnapshot,
    target: NodeKey,
    proposed_graph,
) -> list[ImpactedObject]:
    """Impacts for a classification change that WEAKENS CLS (§12.6, §10.2).

    - data_tag target: a column REMOVED from a tag that is CLS-restricted by any
      persona unmasks that column for restricted personas.
    - persona target: a tag restriction REMOVED from the persona drops a CLS
      policy target.

    Both are surfaced as ``soft_degrade`` so the guard requires acknowledgement —
    a deliberate policy weakening must never preview as a silent no-op."""
    out: list[ImpactedObject] = []
    tid = target.object_id
    if target.object_type == ObjectType.DATA_TAG:
        base_tag = next((t for t in baseline_snapshot.data_tags if t.id == tid), None)
        prop_tag = next((t for t in proposed_snapshot.data_tags if t.id == tid), None)
        if base_tag is None or prop_tag is None:
            return out
        removed = set(base_tag.column_ids) - set(prop_tag.column_ids)
        cls_restricted = any(
            tid in p.restricted_data_tag_ids for p in proposed_snapshot.personas
        )
        if removed and cls_restricted:
            node = proposed_graph.node(target)
            if node is not None:
                out.append(ImpactedObject(
                    node=node, severity="soft_degrade", effect="loses_visibility",
                    delete_policy="detach", direct=True, min_depth=0,
                    reason_key="impactAnalysis.reason.clsWeakened",
                    reason_params={"removed_column_count": str(len(removed))},
                    paths=(), scc_id=None,
                ))
    elif target.object_type == ObjectType.PERSONA:
        base_p = next((p for p in baseline_snapshot.personas if p.id == tid), None)
        prop_p = next((p for p in proposed_snapshot.personas if p.id == tid), None)
        if base_p is None or prop_p is None:
            return out
        removed = set(base_p.restricted_data_tag_ids) - set(prop_p.restricted_data_tag_ids)
        if removed:
            node = proposed_graph.node(target)
            if node is not None:
                out.append(ImpactedObject(
                    node=node, severity="soft_degrade", effect="loses_visibility",
                    delete_policy="detach", direct=True, min_depth=0,
                    reason_key="impactAnalysis.reason.clsWeakened",
                    reason_params={"removed_restriction_count": str(len(removed))},
                    paths=(), scc_id=None,
                ))
    return out


def _relationship_reachability_impacts(
    baseline_snapshot: ModelDependencySnapshot,
    proposed_snapshot: Optional[ModelDependencySnapshot],
    target: NodeKey,
    object_required_tables: dict,
    proposed_graph,
) -> list[ImpactedObject]:
    """Objects whose join reachability changed after a relationship change (§7.4),
    delegated to the SEALED engine module ``structural_paths.relationship_change_
    impact`` (single source of truth — no re-implemented reachability here). It
    returns hard-break object ids (a required table became unreachable; an
    alternate valid path is NOT a false hard break), soft-degrade object ids (a
    required table stayed reachable but at a changed shortest-path cost, §7.4.7),
    and one deterministic witness table path. The API maps those ids to
    ``ImpactedObject``s and carries the witness path on the first hard break so the
    §11.2 panel can render the lost route."""
    rel_impact = relationship_impacts(
        baseline_snapshot, target, object_required_tables, proposed=proposed_snapshot,
    )
    witness = _table_witness_path(rel_impact.witness_path)
    out: list[ImpactedObject] = []
    for edge in relationship_impact_edges(target, rel_impact):
        node = proposed_graph.node(edge.dependent)
        if node is None:
            continue
        hard = edge.strength == "hard"
        out.append(ImpactedObject(
            node=node,
            severity="hard_break" if hard else "soft_degrade",
            effect=edge.effect,
            delete_policy=edge.delete_policy,
            direct=True, min_depth=1,
            reason_key="impactAnalysis.reason.relationshipPath",
            reason_params={}, paths=(witness,) if hard and witness and not out else (),
            scc_id=None,
        ))
    return out


def _table_witness_path(table_tokens: tuple[str, ...]):
    """Wrap the engine's deterministic table-id witness path (§7.4.8) as an
    ImpactPath of table node tokens so it renders in the impact panel."""
    if not table_tokens:
        return None
    return ImpactPath(
        nodes=tuple(f"{ObjectType.TABLE.value}:{tid}" for tid in table_tokens),
        edges=(),
    )


# Allow-list of (change_kind -> object_type -> settable snapshot fields) the
# change simulator can apply (spec §7.3). A field outside its class returns 422
# with a stable code — never a misleading generic preview (spec §7.3).
_CHANGE_ALLOW: dict[str, dict[str, set[str]]] = {
    # rename does not move an ID-keyed dependency edge (edges bind IDs, not
    # names); the loader has already resolved every reference to an ID, so a
    # rename produces the same dependency structure. Accepted for the full set of
    # renamable objects (spec §7.3) as a no-op-on-graph preview.
    "rename": {
        "table": {"name"}, "column": {"name"}, "user_defined_attribute": {"name"},
        "dimension": {"name"}, "hierarchy": {"name"}, "measure": {"name"},
        "kpi": {"name"}, "named_list": {"name"},
    },
    "rebind": {
        "measure": {"source_column_id", "user_defined_attribute_id",
                    "calendar_model_table_id", "hierarchy_id", "resolved_calendar_id"},
        "dimension": {"source_column_id", "user_defined_attribute_id"},
    },
    "definition": {
        "measure": {"calc_expression"},
        "dimension": {"calc_expression"},
    },
    "relationship": {
        "relationship": {"left_table_id", "right_table_id",
                         "left_column_id", "right_column_id"},
    },
    "classification": {
        "data_tag": {"column_ids"},
        "persona": {"restricted_data_tag_ids"},
    },
}


def _supported_changes(
    target_type: str,
    *,
    compound: bool = False,
    measure=None,
) -> dict[str, list[str]]:
    changes = {
        kind: sorted(types[target_type])
        for kind, types in _CHANGE_ALLOW.items() if target_type in types
    }
    if target_type == "relationship" and compound:
        changes["relationship"] = ["left_table_id", "right_table_id"]
    if target_type == "measure":
        if measure is None or not is_calculated(measure):
            changes.pop("definition", None)
        if measure is not None:
            if is_time_variant(measure):
                changes.pop("rebind", None)
            elif (
                is_calculated(measure)
                or is_composite(measure)
                or getattr(measure, "cross_model_source_model_id", None) is not None
                or getattr(measure, "cross_model_source_measure_id", None) is not None
            ):
                rebind = [
                    field for field in changes.get("rebind", ())
                    if field not in ("source_column_id", "user_defined_attribute_id")
                ]
                if rebind:
                    changes["rebind"] = rebind
                else:
                    changes.pop("rebind", None)
    return changes


async def _apply_change_delta(
    snapshot: ModelDependencySnapshot,
    body: ImpactQueryRequest,
    loader: ModelDependencyLoader,
    db,
) -> ModelDependencySnapshot:
    """Change simulation (spec §7.3): copy the normalized snapshot, apply a
    validated field delta to the target's row, rebuild, and let the caller diff.
    Supports every v1 change class — rename, rebind, definition, relationship,
    classification. A field outside its change_kind's allow-list returns 422 with
    a stable code (never a misleading generic preview)."""
    from dataclasses import replace

    change = body.change
    target_id = str(body.target.object_id)
    target_type = body.target.object_type

    compound = target_type == "relationship" and any(
        r.id == target_id and r.key_pairs is not None for r in snapshot.relationships
    )
    loaded_measure = (
        loader.loaded_measure(target_id)
        if target_type == "measure" and loader is not None else None
    )
    supported = _supported_changes(
        target_type, compound=compound, measure=loaded_measure,
    ).get(change.change_kind, ())
    unsupported = [f for f in change.changed_fields if f not in supported]
    if not change.changed_fields or unsupported:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "IMPACT_CHANGE_UNSUPPORTED",
                "message_key": "impactAnalysis.change.unsupported",
                "message": (
                    f"missing or unsupported {change.change_kind} field(s) for "
                    f"{target_type}: {unsupported}"
                ),
            },
        )
    # Every declared changed_field must carry a proposed value; otherwise the delta
    # would silently null the field (dropping a real binding / producing a None
    # object_id). Reject with the same stable code rather than a misleading preview.
    missing = [f for f in change.changed_fields if f not in change.proposed_values]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "IMPACT_CHANGE_MISSING_VALUE",
                "message_key": "impactAnalysis.change.missingValue",
                "message": f"changed_fields missing a proposed value: {missing}",
            },
        )

    def _proposed(field: str):
        return change.proposed_values.get(field)

    def _proposed_id(field: str) -> Optional[str]:
        val = change.proposed_values.get(field)
        return str(val) if val is not None else None

    # rename: no edge moves; return the snapshot unchanged (the graph structure is
    # identical, so the preview shows the target's current dependents — which is
    # the correct answer: renaming an object breaks nothing structurally).
    if change.change_kind == "rename":
        name = _proposed("name")
        if not isinstance(name, str) or not name.strip():
            raise HTTPException(status_code=422, detail={
                "code": "IMPACT_CHANGE_MISSING_VALUE",
                "message_key": "impactAnalysis.change.missingValue",
                "message": "A rename requires a non-empty name.",
            })
        return snapshot

    if change.change_kind == "definition":
        # Resolve the proposed expression afresh. Diagnostics for the previous
        # expression no longer describe the proposed snapshot.
        expression_fields = {"calc_expression"}
        if target_type == "measure":
            expression_fields.add("expression")
        snapshot = replace(snapshot, unresolved_definitions=tuple(
            diagnostic for diagnostic in snapshot.unresolved_definitions
            if (diagnostic[0], diagnostic[1]) != (target_type, target_id)
            or diagnostic[2] not in expression_fields
        ))

    if target_type == "measure":
        return await _apply_measure_change(snapshot, target_id, change, db, loader, _proposed_id, replace)
    if target_type == "dimension":
        return _apply_dimension_change(snapshot, target_id, change, loader, _proposed_id, replace)
    if target_type == "relationship":
        snapshot = replace(snapshot, unresolved_definitions=tuple(
            diagnostic for diagnostic in snapshot.unresolved_definitions
            if (diagnostic[0], diagnostic[1]) != ("relationship", target_id)
        ))
        rels = list(snapshot.relationships)
        for i, r in enumerate(rels):
            if r.id == target_id:
                updates = {f: _proposed_id(f) for f in change.changed_fields}
                proposed = replace(r, **updates)
                try:
                    loader.validate_relationship(proposed)
                    rels[i] = replace(proposed, predicate_usable=True)
                except ValueError as exc:
                    field = "key_pairs" if compound else change.changed_fields[0]
                    rels[i] = replace(proposed, predicate_usable=False)
                    snapshot = replace(snapshot, unresolved_definitions=(
                        *snapshot.unresolved_definitions, ("relationship", target_id, field, str(exc)),
                    ))
        return replace(snapshot, relationships=tuple(rels))
    if target_type == "data_tag":
        tags = list(snapshot.data_tags)
        for i, t in enumerate(tags):
            if t.id == target_id and "column_ids" in change.changed_fields:
                new_cols = tuple(str(c) for c in (_proposed("column_ids") or []))
                tags[i] = replace(t, column_ids=new_cols)
        return replace(snapshot, data_tags=tuple(tags))
    if target_type == "persona":
        personas = list(snapshot.personas)
        for i, p in enumerate(personas):
            if p.id == target_id and "restricted_data_tag_ids" in change.changed_fields:
                new_tags = tuple(str(x) for x in (_proposed("restricted_data_tag_ids") or []))
                personas[i] = replace(p, restricted_data_tag_ids=new_tags)
        return replace(snapshot, personas=tuple(personas))
    return snapshot


# Required binding fields per object type: a rebind that sets one of these to
# NULL/empty leaves the object with no binding at all and must fail closed (the
# engine only creates an unresolved node for a NON-None dangling id, so an
# explicit null would otherwise slip through with an empty diff, §5.5/§7.6).
# Only a base measure's source_column_id is unconditionally required: a dimension
# may legitimately be calc-backed (no source column), so nulling a dimension's
# source_column_id is a valid unbind, not a fail-closed condition.
_REQUIRED_REBIND_FIELDS = {
    "measure": {"source_column_id"},
}


def _rebind_nulls_required(change, target_type: str) -> Optional[str]:
    """Return the first required binding field a rebind sets to null/empty, else
    None. An explicit ``null`` (or empty string) on a required binding is a
    fail-closed condition, not a valid unbind, for a base measure/dimension."""
    required = _REQUIRED_REBIND_FIELDS.get(target_type, set())
    for f in change.changed_fields:
        if f in required:
            val = change.proposed_values.get(f)
            if val is None or (isinstance(val, str) and not val.strip()):
                return f
    return None


async def _apply_measure_change(snapshot, target_id, change, db, loader, _proposed_id, replace):
    measures = list(snapshot.measures)

    def _fail_closed(reason: str, field: str = "calc_expression"):
        snap = replace(snapshot, measures=tuple(measures))
        return replace(snap, unresolved_definitions=tuple(
            snap.unresolved_definitions
            + (("measure", target_id, field, reason),)
        ))

    for i, m in enumerate(measures):
        if m.id != target_id:
            continue
        if change.change_kind == "definition":
            from src.api.measures import validate_calculated_measure_definition

            loaded = loader.loaded_measure(target_id) if loader is not None else None
            if loaded is None:
                return _fail_closed("expression only applies to calculated measures")
            expr = change.proposed_values.get("calc_expression")
            expr_str = str(expr) if expr is not None else ""
            measures[i] = replace(
                m,
                calc_expression=expr_str if expr_str.strip() else None,
                calc_reference_ids=(),
            )
            try:
                parsed, references = await validate_calculated_measure_definition(
                    db, UUID(snapshot.project_id), UUID(snapshot.model_id), loaded,
                    expression=expr_str,
                    calc_agg_mode=getattr(loaded, "calc_agg_mode", None),
                    check_source_conflict=True,
                )
            except HTTPException as exc:
                if exc.status_code not in (400, 422):
                    raise
                return _fail_closed(str(exc.detail))
            if not loader.measure_references_match(parsed.referenced_names, references):
                return _fail_closed("ambiguous_or_changed_measure_reference")
            measures[i] = replace(
                measures[i], calc_reference_ids=tuple(dict.fromkeys(map(str, references))),
            )
        else:  # rebind
            nulled = _rebind_nulls_required(change, "measure")
            updates = {f: _proposed_id(f) for f in change.changed_fields}
            measures[i] = replace(m, **updates)
            if nulled:
                # Report the actually-nulled binding field, not calc_expression.
                return _fail_closed("proposed_null_required_binding", field=nulled)
    return replace(snapshot, measures=tuple(measures))


def _apply_dimension_change(snapshot, target_id, change, loader, _proposed_id, replace):
    dims = list(snapshot.dimensions)

    def _fail_closed(reason: str):
        snap = replace(snapshot, dimensions=tuple(dims))
        return replace(snap, unresolved_definitions=tuple(
            snap.unresolved_definitions
            + (("dimension", target_id, "calc_expression", reason),)
        ))

    for i, d in enumerate(dims):
        if d.id != target_id:
            continue
        if change.change_kind == "definition":
            expr = change.proposed_values.get("calc_expression")
            expr_str = str(expr) if expr else ""
            # An emptied definition on a CALCULATED dimension (one with no source
            # column backing) leaves it undefined -> fail closed. A dimension that
            # still has a source_column_id survives an emptied calc expression.
            if not expr_str.strip():
                if not d.source_column_id:
                    dims[i] = replace(d, calc_expression=None,
                                      calc_expression_tables=(), calc_expression_column_ids=())
                    return _fail_closed("proposed_empty_definition")
                dims[i] = replace(d, calc_expression=None,
                                  calc_expression_tables=(), calc_expression_column_ids=())
                continue
            resolved = loader.resolve_calc_dimension_expression(expr_str)
            if resolved is None:
                dims[i] = replace(d, calc_expression=expr_str,
                                  calc_expression_tables=(), calc_expression_column_ids=())
                return _fail_closed("proposed_parse_failure")
            table_ids, col_ids = resolved
            dims[i] = replace(d, calc_expression=expr_str,
                              calc_expression_tables=table_ids,
                              calc_expression_column_ids=col_ids)
        else:  # rebind
            updates = {f: _proposed_id(f) for f in change.changed_fields}
            dims[i] = replace(d, **updates)
    return replace(snapshot, dimensions=tuple(dims))


# ---------------------------------------------------------------------------
# Result -> wire contract mapping
# ---------------------------------------------------------------------------


def _to_response(
    result: ImpactResult,
    snapshot: ModelDependencySnapshot,
    body: ImpactQueryRequest,
    project_id: str,
    model_id: str,
    graph,
) -> ImpactResponse:
    # The guard and summary ALWAYS run on the FULL engine result (cross-model
    # included) — a guard decision may never depend on a display flag (spec §9.2).
    # ``include_cross_model=false`` is honoured only as a DISPLAY filter for
    # exploratory inspect: it hides foreign-model impacts from the returned list
    # without changing summary counts or the guard. It is ignored for delete/change
    # (correctness must include cross-model there).
    return build_response(
        result, snapshot, project_id, model_id,
        graph=graph, change=body.change, guard=_guard_decision(result),
        include_cross_model=body.include_cross_model,
    )
