/**
 * Card geometry and the route a relationship is actually drawn with.
 *
 * Relocated out of `CrowsFootEdge.tsx` (spec section 7: this layer owns the
 * shared route results and the edge carries "no per-edge full-node scan/
 * router"). Three callers depend on it: the edge renderer draws from it, the
 * route lock freezes what it returns, and the locked-route guard tests moved
 * cards against it.
 *
 * The docking maths is NOT here. `layout/docking.ts` owns it for the worker,
 * and this module used to carry a second copy of `alignedSideRatios`,
 * `pointOnSide`, `ratioWithParallelOffset`, the automatic side rule, the anchor
 * clamp and the parallel spacing — one contract with two implementations kept
 * in step by a comment. They are imported from that module now, which is the
 * single authority for where a relationship docks, and `Rect` from
 * `layout/types` is the one rectangle shape the whole canvas uses.
 */
import { Position } from "reactflow";
import {
  asAnchorSide,
  resolveDisplayedDocking,
  savedRouteBends,
  oppositeSide,
  parallelOffsetFor,
  pointOnSide,
  ratioWithParallelOffset,
  type DisplayedDocking,
} from "./layout/docking";
import type { AnchorSide, Rect, StraightAnchors } from "./layout/types";
import { completeManualDocking, connectionScore, elbowCandidates, routeConnection, terminalFaults, type ConnectionRoute } from "./layout/connectionRouting";
import { routeHasRepeatedPoint } from "./layout/geometry";
import { type Pt, awayVec, sameX, sameY } from "./edgeRouting";

export type { AnchorSide, Rect };

export const SIDE_TO_POSITION: Record<AnchorSide, Position> = {
  left: Position.Left,
  right: Position.Right,
  top: Position.Top,
  bottom: Position.Bottom,
};

export { asAnchorSide, resolveDisplayedDocking, type DisplayedDocking };

/**
 * At most two turns, using the same finite candidates as batch routing.
 * Coincident heels have no candidate; the result is then no bends, and the
 * heel-to-heel line is degenerate for the caller to recognise.
 */
export function autoOrthogonalRouteAvoiding(
  sx: number, sy: number, sp: Position,
  tx: number, ty: number, tp: Position,
  obstacles: Rect[],
): Pt[] {
  const start = { x: sx, y: sy }, end = { x: tx, y: ty };
  const score = (points: Pt[]) => terminalFaults(points, sp as unknown as AnchorSide, tp as unknown as AnchorSide) * 1e10
    + connectionScore(points, obstacles);
  const candidates = elbowCandidates(start, end, obstacles);
  if (!candidates.length) return [];
  return candidates.reduce((best, candidate) => score(candidate) < score(best) ? candidate : best).slice(1, -1);
}

// ---------------------------------------------------------------------------
// The route as actually drawn
// ---------------------------------------------------------------------------
//
// Two steps, because the edge component resolves them at two different points
// in its render (docking before it knows its marker extents, bends after), and
// `resolveDisplayedRoute` composes the same two for callers that just want the
// finished geometry — notably "lock this relationship", which must freeze the
// path the user can see. One implementation per decision, called twice.

/**
 * The bends actually drawn between the two marker heels.
 *
 * Stored bends win. With none, an orthogonal route falls back to the
 * obstacle-aware auto route; a straight route is the direct heel-to-heel line,
 * because engine-generated orthogonal bends are not valid straight geometry and
 * only manual free-angle bends survive a switch to Straight (F08).
 */
export function resolveDisplayedWaypoints(input: {
  heelSource: Pt;
  heelTarget: Pt;
  sourcePosition: Position;
  targetPosition: Position;
  pathMode: "orthogonal" | "straight";
  routeMode?: "auto" | "manual";
  stored: Pt[];
  obstacles: Rect[];
}): Pt[] {
  const routeMode = input.routeMode ?? (input.stored.length ? "manual" : "auto");
  if (input.pathMode === "orthogonal") {
    return input.stored.length === 0
      ? autoOrthogonalRouteAvoiding(
          input.heelSource.x, input.heelSource.y, input.sourcePosition,
          input.heelTarget.x, input.heelTarget.y, input.targetPosition,
          input.obstacles,
        )
      : input.stored;
  }
  return routeMode === "manual" ? input.stored : [];
}

export interface DisplayedRouteInput {
  /** Live card geometry, in flow coordinates. */
  source: Rect;
  target: Rect;
  /** Stored docking overrides, if the relationship carries any. */
  sourceSide?: string;
  targetSide?: string;
  sourceRatio?: number;
  targetRatio?: number;
  /** Stored bends between the marker heels. */
  waypoints?: Pt[];
  /** Provenance; absent is resolved the same way the renderer resolves it. */
  routeMode?: "auto" | "manual";
  pathMode: "orthogonal" | "straight";
  /** Drawn marker extents — the heel is border + outward * extent. */
  sourceMarkerExtent: number;
  targetMarkerExtent: number;
  /** Cards that are not this relationship's endpoints. */
  obstacles: Rect[];
  /** Parallel-relationship fan-out, as the renderer applies it. */
  offsetIndex?: number;
  totalEdges?: number;
  /**
   * The fan-out a LOCKED route was frozen with, overriding the recomputed one.
   *
   * Without this a frozen attachment moved whenever a relationship was added or
   * removed between the same two cards, because the offset is derived from the
   * current relationship set while the frozen bends are absolute.
   */
  frozenParallelOffset?: number;
  locked?: boolean;
  lockedHeels?: { source: Pt; target: Pt };
  straightAnchors?: StraightAnchors;
}

export interface DisplayedRoute extends DisplayedDocking {
  /** Bend points between the two marker heels, exactly as drawn. */
  waypoints: Pt[];
  /** The polyline's own endpoints — border + outward * marker extent. */
  heelSource: Pt;
  heelTarget: Pt;
}

/** The complete geometry a relationship is currently drawn with. */
export function resolveDisplayedRoute(input: DisplayedRouteInput): DisplayedRoute {
  const mode = input.routeMode ?? (input.waypoints?.length ? "manual" : "auto");
  const sourceSide = asAnchorSide(input.sourceSide), targetSide = asAnchorSide(input.targetSide);
  const parallel = sourceSide && targetSide === oppositeSide(sourceSide);
  const horizontal = sourceSide === "left" || sourceSide === "right";
  const sourceCentre = horizontal ? input.source.x + input.source.width / 2 : input.source.y + input.source.height / 2;
  const targetCentre = horizontal ? input.target.x + input.target.width / 2 : input.target.y + input.target.height / 2;
  const facing = parallel && ((sourceSide === "right" || sourceSide === "bottom") ? targetCentre >= sourceCentre : targetCentre <= sourceCentre);
  const incompatibleStraight = input.pathMode === "straight" && !facing;
  const automatic = !input.locked && input.frozenParallelOffset === undefined && mode === "auto"
    && (incompatibleStraight || (!input.waypoints?.length && !input.sourceSide && !input.targetSide));
  // Docking and route are chosen together, so the drawn terminals always
  // match the sides and ratios returned with them.
  const displayed = (route: ConnectionRoute): DisplayedRoute => ({
    ...route, waypoints: route.points.slice(1, -1),
    heelSource: route.points[0], heelTarget: route.points[route.points.length - 1],
  });
  const automaticRoute = () => displayed(routeConnection({ ...input,
    sourceSide: undefined, targetSide: undefined, sourceRatio: undefined, targetRatio: undefined,
  }));
  if (automatic) return automaticRoute();
  const completion = !input.locked && mode === "manual" ? completeManualDocking({
    ...input, sourceSide: sourceSide ?? undefined, targetSide: targetSide ?? undefined,
  }) : undefined;
  if (completion?.kind === "automatic") return automaticRoute();
  if (completion?.kind === "completed") return displayed(completion.route);
  const docking = resolveDisplayedDocking(input);
  const offset =
    input.frozenParallelOffset ?? parallelOffsetFor(input.offsetIndex ?? 0, input.totalEdges ?? 1);
  const sourceAnchor = pointOnSide(
    input.source,
    docking.sourceSide,
    ratioWithParallelOffset(input.source, docking.sourceSide, docking.sourceRatio, offset),
  );
  const targetAnchor = pointOnSide(
    input.target,
    docking.targetSide,
    ratioWithParallelOffset(input.target, docking.targetSide, docking.targetRatio, offset),
  );

  const sourcePosition = SIDE_TO_POSITION[docking.sourceSide];
  const targetPosition = SIDE_TO_POSITION[docking.targetSide];
  const [sdx, sdy] = awayVec(sourcePosition);
  const [tdx, tdy] = awayVec(targetPosition);

  const heelSource: Pt = {
    x: sourceAnchor.x + sdx * input.sourceMarkerExtent,
    y: sourceAnchor.y + sdy * input.sourceMarkerExtent,
  };
  const heelTarget: Pt = {
    x: targetAnchor.x + tdx * input.targetMarkerExtent,
    y: targetAnchor.y + tdy * input.targetMarkerExtent,
  };

  const waypoints = input.locked ||
    ((input.pathMode === "orthogonal" || mode === "manual") && input.waypoints?.length)
    ? savedRouteBends(heelSource, heelTarget, docking, input)
    : resolveDisplayedWaypoints({
    heelSource,
    heelTarget,
    sourcePosition,
    targetPosition,
    pathMode: input.pathMode,
    routeMode: input.routeMode,
    stored: input.waypoints ?? [],
    obstacles: input.obstacles,
  });

  // Saved docking of an unlocked relationship can stop being drawable when its
  // markers grow: on two close cards both heels meet and no leg is left. The
  // worker re-routes such a relationship, so the renderer draws the route it
  // will get. A locked route keeps its saved geometry.
  if (!input.locked && routeHasRepeatedPoint([heelSource, ...waypoints, heelTarget])) return automaticRoute();

  return {
    ...docking,
    waypoints: waypoints.map((point) => ({ x: point.x, y: point.y })),
    heelSource,
    heelTarget,
  };
}

/**
 * Whether a resolved route is geometry a lock can freeze.
 *
 * A lock persists this exact polyline and stops anything from recomputing it,
 * so freezing something undrawable would strand the relationship in a broken
 * shape that no later action is allowed to repair. Freezing is therefore
 * refused for a non-finite coordinate, and — in orthogonal mode — for any leg
 * that is neither horizontal nor vertical.
 */
export function isFreezableRoute(route: DisplayedRoute, pathMode: "orthogonal" | "straight"): boolean {
  return isDrawableRoute([route.heelSource, ...route.waypoints, route.heelTarget], pathMode);
}

/**
 * Whether a heel-to-heel polyline is geometry the canvas can actually draw:
 * finite throughout, and axis-aligned when the relationship is orthogonal.
 *
 * One rule with two callers — the lock refuses to freeze a route that fails it,
 * and a manual edit that produces one is discarded rather than persisted. Spec
 * section 4: restore the pre-gesture layout rather than persisting a broken
 * connector.
 */
export function isDrawableRoute(points: Pt[], pathMode: "orthogonal" | "straight"): boolean {
  for (const point of points) {
    if (!Number.isFinite(point.x) || !Number.isFinite(point.y)) return false;
  }
  if (pathMode !== "orthogonal") return true;
  for (let index = 0; index < points.length - 1; index++) {
    if (!sameX(points[index]!, points[index + 1]!) && !sameY(points[index]!, points[index + 1]!)) return false;
  }
  return true;
}

/**
 * Whether any bend has been dragged inside one of the relationship's own end
 * cards. The route must leave and arrive from outside; a bend in the card
 * interior draws the connector through the table it connects.
 */
export function routeEntersCard(waypoints: Pt[], card: Rect): boolean {
  return waypoints.some(
    (point) =>
      point.x > card.x && point.x < card.x + card.width && point.y > card.y && point.y < card.y + card.height,
  );
}
