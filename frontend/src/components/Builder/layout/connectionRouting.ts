/** Bounded route candidates shared by batch layout and the live edge renderer. */
import type { AnchorSide, PathMode, Point, Rect, StraightAnchors } from "./types";
import {
  ANCHOR_RATIO_MIN, ANCHOR_RATIO_MAX, alignedSideRatios, clampAnchorRatio,
  outwardVector, pointOnSide, resolveDocking, savedRouteBends,
} from "./docking";
import { isOrthogonalSegment, routeEntersRect, routeHasDiagonal, routeHasRepeatedPoint, segmentIntersectsRect } from "./geometry";

export interface ConnectionRoute {
  sourceSide: AnchorSide;
  targetSide: AnchorSide;
  sourceRatio: number;
  targetRatio: number;
  points: Point[];
}

export interface ConnectionInput {
  source: Rect;
  target: Rect;
  pathMode: PathMode;
  straightAnchors?: StraightAnchors;
  sourceMarkerExtent?: number;
  targetMarkerExtent?: number;
  offsetIndex?: number;
  totalEdges?: number;
  frozenParallelOffset?: number;
  obstacles?: readonly Rect[];
  otherRoutes?: readonly Point[][];
  /** Explicit side/ratio constraints are used for manual intent or batch slots. */
  sourceSide?: AnchorSide;
  targetSide?: AnchorSide;
  sourceRatio?: number;
  targetRatio?: number;
}

const EPS = 0.5;
const centre = (r: Rect): Point => ({ x: r.x + r.width / 2, y: r.y + r.height / 2 });
const vertical = (s: AnchorSide) => s === "left" || s === "right";

/** Remove only redundant points on the same directed segment. */
export function simplifyConnection(points: readonly Point[]): Point[] {
  const out: Point[] = [];
  for (const p of points) {
    const last = out[out.length - 1];
    if (last && Math.hypot(p.x - last.x, p.y - last.y) < EPS) continue;
    while (out.length > 1) {
      const a = out[out.length - 2], b = out[out.length - 1];
      const cross = (b.x - a.x) * (p.y - b.y) - (b.y - a.y) * (p.x - b.x);
      const dot = (b.x - a.x) * (p.x - b.x) + (b.y - a.y) * (p.y - b.y);
      if (Math.abs(cross) > EPS || dot < 0) break;
      out.pop();
    }
    out.push({ x: p.x, y: p.y });
  }
  return out;
}

const SIDES: readonly AnchorSide[] = ["right", "left", "bottom", "top"];

/**
 * The side pairs to try. Unconstrained routing tries only the sides that face
 * each other. A side the modeller chose for one end is kept whichever way it
 * faces, so the other end is tried on every side, facing pairs first.
 */
function sidePairs(input: ConnectionInput): Array<[AnchorSide, AnchorSide]> {
  if (input.sourceSide && input.targetSide) return [[input.sourceSide, input.targetSide]];
  const a = centre(input.source), b = centre(input.target);
  const horizontal: [AnchorSide, AnchorSide] = b.x >= a.x ? ["right", "left"] : ["left", "right"];
  const down: [AnchorSide, AnchorSide] = b.y >= a.y ? ["bottom", "top"] : ["top", "bottom"];
  const pairs = input.pathMode === "straight" ? [horizontal, down]
    : [horizontal, down, [horizontal[0], down[1]], [down[0], horizontal[1]]] as Array<[AnchorSide, AnchorSide]>;
  const { sourceSide, targetSide } = input;
  if (sourceSide) pairs.push(...SIDES.map((side): [AnchorSide, AnchorSide] => [sourceSide, side]));
  if (targetSide) pairs.push(...SIDES.map((side): [AnchorSide, AnchorSide] => [side, targetSide]));
  return pairs.filter(([s, t], index) => (!sourceSide || sourceSide === s) && (!targetSide || targetSide === t)
    && pairs.findIndex(([ps, pt]) => ps === s && pt === t) === index);
}

function band(rect: Rect, side: AnchorSide): [number, number] {
  const origin = vertical(side) ? rect.y : rect.x;
  const size = vertical(side) ? rect.height : rect.width;
  return [origin + size * ANCHOR_RATIO_MIN, origin + size * ANCHOR_RATIO_MAX];
}

function atCoordinate(rect: Rect, side: AnchorSide, value: number): number {
  return clampAnchorRatio((value - (vertical(side) ? rect.y : rect.x)) / (vertical(side) ? rect.height : rect.width));
}

/** Intersection of the centroid line with a chosen legal card side. */
function centroidRatio(rect: Rect, other: Rect, side: AnchorSide): number {
  const a = centre(rect), b = centre(other);
  if (vertical(side)) {
    const x = side === "right" ? rect.x + rect.width : rect.x;
    return atCoordinate(rect, side, Math.abs(b.x - a.x) < EPS ? a.y : a.y + (x - a.x) * (b.y - a.y) / (b.x - a.x));
  }
  const y = side === "bottom" ? rect.y + rect.height : rect.y;
  return atCoordinate(rect, side, Math.abs(b.y - a.y) < EPS ? a.x : a.x + (y - a.y) * (b.x - a.x) / (b.y - a.y));
}

function anchorCandidates(input: ConnectionInput, s: AnchorSide, t: AnchorSide): Array<{ source: number; target: number }> {
  if (input.sourceRatio !== undefined || input.targetRatio !== undefined) {
    const base = alignedSideRatios(input.source, s, input.target, t);
    if (vertical(s) === vertical(t)) {
      if (input.sourceRatio !== undefined && input.targetRatio === undefined) {
        const point = pointOnSide(input.source, s, input.sourceRatio);
        base.target = atCoordinate(input.target, t, vertical(t) ? point.y : point.x);
      } else if (input.targetRatio !== undefined && input.sourceRatio === undefined) {
        const point = pointOnSide(input.target, t, input.targetRatio);
        base.source = atCoordinate(input.source, s, vertical(s) ? point.y : point.x);
      }
    }
    return [{ source: input.sourceRatio ?? base.source, target: input.targetRatio ?? base.target }];
  }
  if (input.pathMode === "straight" && input.straightAnchors === "centroid") {
    return [{ source: centroidRatio(input.source, input.target, s), target: centroidRatio(input.target, input.source, t) }];
  }
  if (vertical(s) === vertical(t)) {
    const a = band(input.source, s), b = band(input.target, t);
    const low = Math.max(a[0], b[0]), high = Math.min(a[1], b[1]);
    if (low <= high) {
      const mid = (low + high) / 2;
      const boundaries = (input.obstacles ?? []).flatMap((rect) => vertical(s)
        ? [rect.y - 12, rect.y + rect.height + 12] : [rect.x - 12, rect.x + rect.width + 12])
        .filter((value) => value >= low && value <= high)
        .sort((a, b) => Math.abs(a - mid) - Math.abs(b - mid)).slice(0, 8);
      return [mid, low, high, ...boundaries].map((p) => ({
        source: atCoordinate(input.source, s, p), target: atCoordinate(input.target, t, p),
      }));
    }
    // The nearest ends of the two usable intervals minimize the direct distance.
    return [{
      source: atCoordinate(input.source, s, a[1] < b[0] ? a[1] : a[0]),
      target: atCoordinate(input.target, t, a[1] < b[0] ? b[0] : b[1]),
    }];
  }
  return [alignedSideRatios(input.source, s, input.target, t)];
}

/** A finite set: direct, two one-corner routes and bounded two-corner detours. */
export function elbowCandidates(start: Point, end: Point, obstacles: readonly Rect[] = []): Point[][] {
  const candidates: Point[][] = [];
  if (Math.abs(start.x - end.x) < EPS || Math.abs(start.y - end.y) < EPS) candidates.push([start, end]);
  candidates.push([start, { x: end.x, y: start.y }, end], [start, { x: start.x, y: end.y }, end]);
  const mx = (start.x + end.x) / 2, my = (start.y + end.y) / 2;
  const xs = [mx], ys = [my];
  for (const r of obstacles) {
    // Only nearby card boundaries can improve a corridor between these heels.
    // Unrelated components must not crowd useful channels out of the bound.
    if (r.x > Math.max(start.x, end.x) + 12 || r.x + r.width < Math.min(start.x, end.x) - 12
      || r.y > Math.max(start.y, end.y) + 12 || r.y + r.height < Math.min(start.y, end.y) - 12) continue;
    xs.push(r.x - 12, r.x + r.width + 12);
    ys.push(r.y - 12, r.y + r.height + 12);
  }
  // Bound the work per link even for large models. No visibility graph/search.
  xs.sort((a, b) => Math.abs(a - mx) - Math.abs(b - mx));
  ys.sort((a, b) => Math.abs(a - my) - Math.abs(b - my));
  const xChannels = [...new Set([...xs.slice(0, 16), start.x + (end.x - start.x) / 4, start.x + (end.x - start.x) * 3 / 4])];
  const yChannels = [...new Set([...ys.slice(0, 16), start.y + (end.y - start.y) / 4, start.y + (end.y - start.y) * 3 / 4])];
  for (const x of xChannels) candidates.push([start, { x, y: start.y }, { x, y: end.y }, end]);
  for (const y of yChannels) candidates.push([start, { x: start.x, y }, { x: end.x, y }, end]);
  return candidates.map(simplifyConnection).filter((p) => p.length >= 2);
}

function lineInterference(a: Point, b: Point, c: Point, d: Point): number {
  const cross = (u: Point, v: Point, w: Point) => (v.x - u.x) * (w.y - u.y) - (v.y - u.y) * (w.x - u.x);
  const abC = cross(a, b, c), abD = cross(a, b, d), cdA = cross(c, d, a), cdB = cross(c, d, b);
  if (Math.abs(abC) < EPS && Math.abs(abD) < EPS) {
    const axis = Math.abs(b.x - a.x) >= Math.abs(b.y - a.y) ? "x" : "y";
    const overlap = Math.min(Math.max(a[axis], b[axis]), Math.max(c[axis], d[axis])) - Math.max(Math.min(a[axis], b[axis]), Math.min(c[axis], d[axis]));
    return overlap > EPS ? 8 : 0;
  }
  return abC * abD < -EPS && cdA * cdB < -EPS ? 1 : 0;
}

/**
 * Lower is better; this is a local best-effort decision, not global optimality.
 *
 * Every term is non-negative, so a partial count is a lower bound of the score.
 * With a `limit`, counting stops once that bound reaches the limit and the bound
 * is returned: the candidate can no longer score below the limit, and a caller
 * that keeps only scores below it chooses exactly the route it would without one.
 */
export function connectionScore(
  points: readonly Point[], obstacles: readonly Rect[], others: readonly Point[][] = [], limit = Infinity,
): number {
  let hits = 0, interference = 0, length = 0;
  for (let i = 1; i < points.length; i++) length += Math.hypot(points[i].x - points[i - 1].x, points[i].y - points[i - 1].y);
  const bends = Math.max(0, points.length - 2);
  const score = () => hits * 1e8 + interference * 1e5 + bends * 1000 + length;
  if (score() >= limit) return score();
  for (let i = 1; i < points.length; i++) {
    for (const r of obstacles) if (segmentIntersectsRect(points[i - 1], points[i], r, false)) hits++;
  }
  if (score() >= limit) return score();
  for (const route of others) {
    const before = interference;
    for (let i = 1; i < points.length; i++) {
      for (let j = 1; j < route.length; j++) interference += lineInterference(points[i - 1], points[i], route[j - 1], route[j]);
    }
    if (interference > before && score() >= limit) return score();
  }
  return score();
}

/** A terminal must not turn backwards into its own card. */
export function terminalFaults(points: readonly Point[], sourceSide: AnchorSide, targetSide: AnchorSide): number {
  const source = points[0], target = points[points.length - 1];
  const first = points[1], last = points[points.length - 2];
  const sn = outwardVector(sourceSide), tn = outwardVector(targetSide);
  return Number((first.x - source.x) * sn.x + (first.y - source.y) * sn.y < -EPS)
    + Number((last.x - target.x) * tn.x + (last.y - target.y) * tn.y < -EPS);
}

export function tryRouteConnection(input: ConnectionInput): ConnectionRoute | undefined {
  return searchConnections(input);
}

function searchConnections(input: ConnectionInput, manualBends?: Point[]): ConnectionRoute | undefined {
  let best: ConnectionRoute | undefined, bestScore = Infinity;
  let retained: ConnectionRoute | undefined, retainedScore = Infinity;
  const obstacles = [input.source, input.target, ...(input.obstacles ?? [])];
  for (const [sourceSide, targetSide] of sidePairs(input)) {
    for (const anchors of anchorCandidates(input, sourceSide, targetSide)) {
      const source = resolveDocking({ rect: input.source, side: sourceSide, baseRatio: anchors.source,
        toward: centre(input.target), offsetIndex: input.offsetIndex, totalEdges: input.totalEdges, frozenParallelOffset: input.frozenParallelOffset, markerExtent: input.sourceMarkerExtent ?? 0 });
      const target = resolveDocking({ rect: input.target, side: targetSide, baseRatio: anchors.target,
        toward: centre(input.source), offsetIndex: input.offsetIndex, totalEdges: input.totalEdges, frozenParallelOffset: input.frozenParallelOffset, markerExtent: input.targetMarkerExtent ?? 0 });
      const docking = { sourceSide, targetSide, sourceRatio: source.baseRatio, targetRatio: target.baseRatio };
      if (manualBends?.length) {
        const saved = reconnectBends(input, { ...docking, points: [source.heel, target.heel] }, manualBends);
        if (saved) {
          const score = connectionScore(saved.points, obstacles, input.otherRoutes, retainedScore);
          if (score < retainedScore) { retained = saved; retainedScore = score; }
        }
      }
      if (retained) continue;
      const paths = input.pathMode === "straight" ? [[source.heel, target.heel]]
        : elbowCandidates(source.heel, target.heel, input.obstacles);
      for (const points of paths) {
        // Coincident heels give a zero-length leg, which is not a route.
        if (routeHasRepeatedPoint(points)) continue;
        const enters = terminalFaults(points, sourceSide, targetSide);
        // Only a score below bestScore is kept, so scoring may stop at it.
        const score = enters * 1e10 + connectionScore(points, obstacles, input.otherRoutes, enters ? Infinity : bestScore);
        if (score < bestScore) {
          const candidate = { ...docking, points };
          if (manualBends && !manualRouteValid(input, candidate)) continue;
          bestScore = score;
          best = candidate;
        }
      }
    }
  }
  return retained ?? best;
}

export function routeConnection(input: ConnectionInput): ConnectionRoute {
  const best = tryRouteConnection(input);
  if (!best) throw new Error("no compatible card attachment sides");
  return best;
}


function hasPartialDocking(input: {
  sourceSide?: string; targetSide?: string; sourceRatio?: number; targetRatio?: number;
}): boolean {
  const given = [input.sourceSide, input.targetSide, input.sourceRatio, input.targetRatio]
    .filter((value) => value !== undefined).length;
  return given > 0 && given < 4;
}

/**
 * Keep complete saved docking while its orthogonal route has no diagonal leg.
 * A diagonal one, and partial docking, are completed around the saved
 * attachments. Only an exhausted search releases those attachments to the
 * caller's ordinary automatic routing pass.
 */
export function completeManualDocking(input: ConnectionInput & { waypoints?: Point[] }):
  | { kind: "saved" } | { kind: "automatic" } | { kind: "completed"; route: ConnectionRoute } {
  if (!hasPartialDocking(input) && !savedRouteIsDiagonal(input)) return { kind: "saved" };
  const route = searchConnections(input, input.waypoints ?? []);
  return route ? { kind: "completed", route } : { kind: "automatic" };
}

function savedRouteIsDiagonal(input: ConnectionInput & { waypoints?: Point[] }): boolean {
  const { source, target, sourceSide, targetSide, sourceRatio, targetRatio } = input;
  if (input.pathMode !== "orthogonal" || !sourceSide || !targetSide
    || sourceRatio === undefined || targetRatio === undefined) return false;
  const { offsetIndex, totalEdges, frozenParallelOffset } = input;
  const start = resolveDocking({ rect: source, side: sourceSide, baseRatio: sourceRatio, toward: centre(target),
    offsetIndex, totalEdges, frozenParallelOffset, markerExtent: input.sourceMarkerExtent ?? 0 }).heel;
  const end = resolveDocking({ rect: target, side: targetSide, baseRatio: targetRatio, toward: centre(source),
    offsetIndex, totalEdges, frozenParallelOffset, markerExtent: input.targetMarkerExtent ?? 0 }).heel;
  return routeHasDiagonal([start, ...savedRouteBends(start, end, { sourceSide, targetSide }, input), end]);
}

function reconnectBends(input: ConnectionInput, route: ConnectionRoute, waypoints: Point[]): ConnectionRoute | undefined {
  const [start, end] = route.points;
  const points = [start, ...savedRouteBends(start, end, route, { ...input, waypoints }), end];
  const saved = { ...route, points };
  if (manualRouteValid(input, saved)) return saved;
  if (input.pathMode !== "orthogonal" || points.length < 3) return;

  // Slide only a disconnected terminal bend along its neighbouring leg.
  const reconnect = (heel: Point, bend: Point, neighbour: Point) => {
    if (isOrthogonalSegment(heel, bend)) return;
    if (bend.x === neighbour.x) bend.y = heel.y;
    else if (bend.y === neighbour.y) bend.x = heel.x;
  };
  reconnect(start, points[1], points[2]);
  reconnect(end, points[points.length - 2], points[points.length - 3]);
  return manualRouteValid(input, saved) ? saved : undefined;
}

export function manualRouteValid(input: ConnectionInput, route: ConnectionRoute): boolean {
  const { points, sourceSide, targetSide } = route;
  if (routeHasRepeatedPoint(points)) return false;
  if (input.pathMode !== "orthogonal") return true;
  return !routeHasDiagonal(points) && !terminalFaults(points, sourceSide, targetSide)
    && !routeEntersRect(points, input.source, true, input.source === input.target)
    && !routeEntersRect(points, input.target, input.source === input.target, true)
    && !input.obstacles?.some(rect => routeEntersRect(points, rect));
}
