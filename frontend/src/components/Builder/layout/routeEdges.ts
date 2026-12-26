/**
 * One batch owner for complete relationship routing. The same bounded geometry
 * is used by the renderer for a local shape redraw; no worker/engine is needed
 * to change one relationship. Automatic elbowed paths contain at most 2 bends.
 */
import type { AnchorSide, LayoutEdgeSnapshot, LayoutNodeSnapshot, LayoutRoute, Point, Rect, StraightAnchors } from "./types";
import {
  rectForNode, rectsOverlap, routeQualityFaults,
} from "./geometry";
import {
  ANCHOR_RATIO_MIN, ANCHOR_RATIO_MAX, clampAnchorRatio,
  resolveDisplayedDocking, resolveDocking, savedRouteBends,
} from "./docking";
import { completeManualDocking, manualRouteValid, routeConnection, tryRouteConnection, type ConnectionInput, type ConnectionRoute } from "./connectionRouting";

/**
 * The neighbourhood a relationship's route is judged in: the box spanning its
 * two cards, widened by the larger card's own extent on every side. A route's
 * candidates stay within that box except for detours around a card that
 * overlaps it, so cards and routes wholly outside it cannot change the choice
 * in practice. Bounding the search this way keeps one relationship's cost
 * proportional to its surroundings rather than to the whole model, which is
 * what lets a few hundred tables finish within the worker's time limit.
 */
function neighbourhood(source: Rect, target: Rect): Rect {
  const margin = Math.max(source.width, source.height, target.width, target.height);
  const x = Math.min(source.x, target.x) - margin, y = Math.min(source.y, target.y) - margin;
  return {
    x, y,
    width: Math.max(source.x + source.width, target.x + target.width) + margin - x,
    height: Math.max(source.y + source.height, target.y + target.height) + margin - y,
  };
}

function touches(area: Rect, points: readonly Point[]): boolean {
  let left = Infinity, top = Infinity, right = -Infinity, bottom = -Infinity;
  for (const p of points) {
    left = Math.min(left, p.x); right = Math.max(right, p.x);
    top = Math.min(top, p.y); bottom = Math.max(bottom, p.y);
  }
  return left <= area.x + area.width && right >= area.x && top <= area.y + area.height && bottom >= area.y;
}

export async function routeEdges(
  nodes: LayoutNodeSnapshot[], edges: LayoutEdgeSnapshot[], positions: Record<string, Point>,
  retainManual = false,
  straightAnchors: StraightAnchors = "shortest",
  shouldStop: () => boolean = () => false,
): Promise<Record<string, LayoutRoute>> {
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const routes: Record<string, LayoutRoute> = {};
  const retained = new Set<string>();
  const rects = new Map(nodes.map((node) => [node.id, rectForNode(node, positions[node.id])]));
  const areas = new Map<string, Rect>();
  const inputFor = (edge: LayoutEdgeSnapshot, allCards = false): ConnectionInput => {
    const source = rects.get(edge.source), target = rects.get(edge.target);
    if (!source || !target) throw new Error("relationship endpoint disappeared");
    let area = areas.get(edge.id);
    if (!area) areas.set(edge.id, area = neighbourhood(source, target));
    const near = area;
    return {
      source, target,
      pathMode: edge.pathMode, straightAnchors,
      sourceMarkerExtent: edge.sourceMarkerExtent, targetMarkerExtent: edge.targetMarkerExtent,
      offsetIndex: edge.offsetIndex, totalEdges: edge.totalEdges,
      frozenParallelOffset: edge.locked ? edge.lockedParallelOffset : undefined,
      obstacles: nodes.filter((node) => node.id !== edge.source && node.id !== edge.target
        && (allCards || rectsOverlap(rects.get(node.id)!, near))).map((node) => rects.get(node.id)!),
    };
  };
  const routingInput = (edge: LayoutEdgeSnapshot, constrained?: Partial<ConnectionInput>): ConnectionInput => {
    const input = inputFor(edge);
    const area = areas.get(edge.id)!;
    return {
      ...input,
      otherRoutes: Object.values(routes)
        .filter((route) => route.edgeId !== edge.id && touches(area, route.points))
        .map((route) => route.points),
      ...constrained,
    };
  };
  const asRoute = (edge: LayoutEdgeSnapshot, geometry: ConnectionRoute): LayoutRoute => {
    return { ...geometry, edgeId: edge.id, waypoints: geometry.points.slice(1, -1),
      pathMode: edge.pathMode, routeMode: "auto", locked: edge.locked };
  };

  const improve = (edge: LayoutEdgeSnapshot, constrained?: Partial<ConnectionInput>) => {
    const geometry = tryRouteConnection(routingInput(edge, constrained));
    if (!geometry) return; // Optional spread slots can put both heels on the same point.
    const candidate = asRoute(edge, geometry), previous = routes[edge.id];
    // Spreading attachments cannot be bought by routing through a card when a
    // clear complete route already exists. Retain that route as best effort.
    if (!previous || routeQualityFaults(candidate, edge, nodes, positions) <= routeQualityFaults(previous, edge, nodes, positions)) {
      routes[edge.id] = candidate;
    }
  };

  // A saved route is rebuilt from its own geometry, docked exactly as the
  // renderer docks it. It never waits on an automatic route between today's
  // heels: two close locked cards whose markers now meet still have a
  // drawable saved path, and no automatic candidate exists between them.
  const savedRoute = (edge: LayoutEdgeSnapshot): LayoutRoute => {
    const source = rects.get(edge.source), target = rects.get(edge.target);
    if (!source || !target) throw new Error("relationship endpoint disappeared");
    const docking = resolveDisplayedDocking({ source, target,
      sourceSide: edge.sourceSide, targetSide: edge.targetSide,
      sourceRatio: edge.sourceRatio, targetRatio: edge.targetRatio });
    const heel = (rect: Rect, other: Rect, side: AnchorSide, baseRatio: number, markerExtent = 0) => resolveDocking({
      rect, side, baseRatio, markerExtent, toward: { x: other.x + other.width / 2, y: other.y + other.height / 2 },
      offsetIndex: edge.offsetIndex, totalEdges: edge.totalEdges,
      frozenParallelOffset: edge.locked ? edge.lockedParallelOffset : undefined,
    }).heel;
    const start = heel(source, target, docking.sourceSide, docking.sourceRatio, edge.sourceMarkerExtent);
    const end = heel(target, source, docking.targetSide, docking.targetRatio, edge.targetMarkerExtent);
    const waypoints = savedRouteBends(start, end, docking, edge);
    return { ...docking, edgeId: edge.id, points: [start, ...waypoints, end], waypoints,
      pathMode: edge.pathMode, routeMode: edge.routeMode, locked: edge.locked };
  };

  // Manual bends can reach outside the automatic routing neighbourhood.
  // Complete them against the same cards as the preview, before spreading.
  for (const edge of edges) {
    if (edge.locked) {
      routes[edge.id] = savedRoute(edge);
    } else {
      if (!retainManual || edge.routeMode !== "manual") continue;
      const input = {
        ...inputFor(edge, true),
        sourceSide: edge.sourceSide, targetSide: edge.targetSide,
        sourceRatio: edge.sourceRatio, targetRatio: edge.targetRatio, waypoints: edge.waypoints,
      };
      const completion = completeManualDocking(input);
      if (completion.kind === "automatic") continue;
      if (completion.kind === "saved") {
        const saved = savedRoute(edge);
        if (!manualRouteValid(input, saved)) continue;
        routes[edge.id] = saved;
      } else {
        routes[edge.id] = { ...asRoute(edge, completion.route), routeMode: edge.routeMode };
      }
    }
    retained.add(edge.id);
  }
  // Every relationship needs a route. Past the deadline the remaining ones are
  // routed on their own, without weighing other cards and routes, so the batch
  // still completes promptly; the faults that leaves are counted in the metrics.
  for (const edge of edges) {
    if (retained.has(edge.id)) continue;
    const input = routingInput(edge, shouldStop() ? { obstacles: [], otherRoutes: [] } : undefined);
    routes[edge.id] = asRoute(edge, routeConnection(input));
  }
  // Let early links see the completed batch before freezing attachment groups.
  for (let pass = 0; pass < 2; pass++) {
    for (const edge of edges) {
      if (shouldStop()) break;
      if (!retained.has(edge.id)) improve(edge);
    }
  }

  // Orthogonal attachments use the complete available side, ordered by the
  // other card's position. Straight endpoints keep their selected objective.
  interface Member { edge: LayoutEdgeSnapshot; end: "source" | "target"; side: AnchorSide; coord: number }
  const groups = new Map<string, Member[]>();
  for (const edge of edges) {
    if (edge.pathMode !== "orthogonal") continue;
    const route = routes[edge.id];
    for (const end of ["source", "target"] as const) {
      const id = edge[end], other = byId.get(end === "source" ? edge.target : edge.source)!;
      const side = end === "source" ? route.sourceSide : route.targetSide;
      const point = positions[other.id];
      const coord = side === "left" || side === "right" ? point.y + other.height / 2 : point.x + other.width / 2;
      const key = id + ":" + side;
      const group = groups.get(key) ?? [];
      group.push({ edge, end, side, coord });
      groups.set(key, group);
    }
  }
  const slots = new Map<string, number>();
  for (const group of groups.values()) {
    if (group.length < 2) continue;
    group.sort((a, b) => a.coord - b.coord || a.edge.id.localeCompare(b.edge.id));
    group.forEach((member, index) => {
      if (!retained.has(member.edge.id)) slots.set(member.edge.id + ":" + member.end,
        ANCHOR_RATIO_MIN + (ANCHOR_RATIO_MAX - ANCHOR_RATIO_MIN) * index / (group.length - 1));
    });
  }
  for (const edge of edges) {
    if (shouldStop()) break;
    if (retained.has(edge.id) || edge.pathMode !== "orthogonal") continue;
    const route = routes[edge.id];
    const sourceRatio = slots.get(edge.id + ":source"), targetRatio = slots.get(edge.id + ":target");
    if (sourceRatio !== undefined || targetRatio !== undefined) improve(edge, {
      sourceSide: route.sourceSide, targetSide: route.targetSide,
      sourceRatio: sourceRatio === undefined ? undefined : clampAnchorRatio(sourceRatio),
      targetRatio: targetRatio === undefined ? undefined : clampAnchorRatio(targetRatio),
    });
  }
  // Two bounded sweeps let an earlier relationship react to later links. The
  // allocated ratios and side groups stay separated; channels may improve.
  for (let pass = 0; pass < 2; pass++) {
    for (const edge of edges) {
      if (shouldStop()) break;
      if (retained.has(edge.id)) continue;
      improve(edge, edge.pathMode === "orthogonal" ? {
        sourceSide: routes[edge.id].sourceSide, targetSide: routes[edge.id].targetSide,
        sourceRatio: slots.get(edge.id + ":source"), targetRatio: slots.get(edge.id + ":target"),
      } : undefined);
    }
  }
  // The worker validates the complete candidate, including fixed-card ownership.
  return routes;
}
