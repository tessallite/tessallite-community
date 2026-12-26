/**
 * Primitive edge-route geometry: points, the axis helpers, the plain
 * SVG path builder and the segment-drag maths.
 *
 * Card geometry and docking live in `edgeGeometry.ts`; manual orthogonal
 * editing lives in `edgeOrthogonal.ts`. Both build on this module.
 */
import { Position } from "reactflow";

export interface Pt {
  x: number;
  y: number;
}

/** Axis-alignment comparisons, at the tolerance every edge module works to. */
export function sameX(a: Pt, b: Pt): boolean {
  return Math.abs(a.x - b.x) < 0.01;
}

export function sameY(a: Pt, b: Pt): boolean {
  return Math.abs(a.y - b.y) < 0.01;
}

export function awayVec(pos: Position): [number, number] {
  switch (pos) {
    case Position.Left:   return [-1, 0];
    case Position.Right:  return [1, 0];
    case Position.Top:    return [0, -1];
    case Position.Bottom: return [0, 1];
  }
}

// ---------------------------------------------------------------------------
// Polyline SVG path — straight line segments with rounded corners at bends
// ---------------------------------------------------------------------------

export function polylinePath(points: Pt[], radius: number = 6): string {
  if (points.length < 2) return "";
  if (points.length === 2) {
    return `M ${points[0].x},${points[0].y} L ${points[1].x},${points[1].y}`;
  }

  let d = `M ${points[0].x},${points[0].y}`;

  for (let i = 1; i < points.length - 1; i++) {
    const prev = points[i - 1];
    const curr = points[i];
    const next = points[i + 1];

    const dx1 = prev.x - curr.x, dy1 = prev.y - curr.y;
    const dx2 = next.x - curr.x, dy2 = next.y - curr.y;
    const len1 = Math.sqrt(dx1 * dx1 + dy1 * dy1);
    const len2 = Math.sqrt(dx2 * dx2 + dy2 * dy2);

    const r = Math.min(radius, len1 / 2, len2 / 2);
    if (r < 1) { d += ` L ${curr.x},${curr.y}`; continue; }

    const p1x = curr.x + (dx1 / len1) * r;
    const p1y = curr.y + (dy1 / len1) * r;
    const p2x = curr.x + (dx2 / len2) * r;
    const p2y = curr.y + (dy2 / len2) * r;

    d += ` L ${p1x},${p1y} Q ${curr.x},${curr.y} ${p2x},${p2y}`;
  }

  d += ` L ${points[points.length - 1].x},${points[points.length - 1].y}`;
  return d;
}

// ---------------------------------------------------------------------------
// Geometry helpers — segment distance and closest-segment index
// ---------------------------------------------------------------------------

export function distToSeg(
  px: number, py: number,
  ax: number, ay: number,
  bx: number, by: number,
): number {
  const dx = bx - ax, dy = by - ay;
  const lenSq = dx * dx + dy * dy;
  if (lenSq < 0.01) return Math.hypot(px - ax, py - ay);
  const t = Math.max(0, Math.min(1, ((px - ax) * dx + (py - ay) * dy) / lenSq));
  return Math.hypot(px - (ax + t * dx), py - (ay + t * dy));
}

export function closestSegIdx(mx: number, my: number, pts: Pt[]): number {
  let best = Infinity, idx = 0;
  for (let i = 0; i < pts.length - 1; i++) {
    const d = distToSeg(mx, my, pts[i].x, pts[i].y, pts[i + 1].x, pts[i + 1].y);
    if (d < best) { best = d; idx = i; }
  }
  return idx;
}

export function segIsHorizontal(a: Pt, b: Pt): boolean {
  return Math.abs(b.y - a.y) <= Math.abs(b.x - a.x);
}

// ---------------------------------------------------------------------------
// Segment drag — updates waypoints based on segment translation
// ---------------------------------------------------------------------------

export function applyOrthoSegmentDrag(
  segIdx: number,
  mousePos: Pt,
  origin: Pt,
  initialWps: Pt[],
  startPt: Pt,
  endPt: Pt,
): Pt[] {
  const allPts: Pt[] = [startPt, ...initialWps, endPt];
  const a = allPts[segIdx];
  const b = allPts[segIdx + 1];
  const isH = segIsHorizontal(a, b);
  // Automatic zero-turn links have no decorative vertices. A real drag still
  // needs movable interior points; the manual editing owner repairs terminals.
  if (initialWps.length === 0) {
    if (isH) {
      const y = startPt.y + mousePos.y - origin.y;
      return [{ x: startPt.x, y }, { x: endPt.x, y }];
    }
    const x = startPt.x + mousePos.x - origin.x;
    return [{ x, y: startPt.y }, { x, y: endPt.y }];
  }

  const newWps = initialWps.map((p) => ({ ...p }));
  const i1 = segIdx - 1;
  const i2 = segIdx;

  if (isH) {
    const dy = mousePos.y - origin.y;
    if (i1 >= 0 && i1 < newWps.length) newWps[i1].y += dy;
    if (i2 >= 0 && i2 < newWps.length) newWps[i2].y += dy;
  } else {
    const dx = mousePos.x - origin.x;
    if (i1 >= 0 && i1 < newWps.length) newWps[i1].x += dx;
    if (i2 >= 0 && i2 < newWps.length) newWps[i2].x += dx;
  }
  return newWps;
}

export function applyFreeSegmentDrag(
  segIdx: number,
  mousePos: Pt,
  origin: Pt,
  initialWps: Pt[],
  startPt: Pt,
  endPt: Pt,
): Pt[] {
  const allPts: Pt[] = [startPt, ...initialWps, endPt];
  const a = allPts[segIdx];
  const b = allPts[segIdx + 1];
  const sdx = b.x - a.x, sdy = b.y - a.y;
  const len = Math.sqrt(sdx * sdx + sdy * sdy);
  if (len < 0.1) return [...initialWps];

  const nx = -sdy / len, ny = sdx / len;
  const dx = mousePos.x - origin.x, dy = mousePos.y - origin.y;
  const perpDist = dx * nx + dy * ny;

  const deltaX = nx * perpDist;
  const deltaY = ny * perpDist;

  const newWps = initialWps.map((p) => ({ ...p }));
  const i1 = segIdx - 1;
  const i2 = segIdx;

  if (i1 >= 0 && i1 < newWps.length) {
    newWps[i1].x += deltaX;
    newWps[i1].y += deltaY;
  }
  if (i2 >= 0 && i2 < newWps.length) {
    newWps[i2].x += deltaX;
    newWps[i2].y += deltaY;
  }
  return newWps;
}

export function midpoints(pts: Pt[]): Pt[] {
  const mids: Pt[] = [];
  for (let i = 0; i < pts.length - 1; i++) {
    mids.push({
      x: (pts[i].x + pts[i + 1].x) / 2,
      y: (pts[i].y + pts[i + 1].y) / 2,
    });
  }
  return mids;
}
