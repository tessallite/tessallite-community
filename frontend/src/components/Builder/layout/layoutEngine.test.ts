/**
 * Real-engine layout tests.
 *
 * These run the actual `computeLayout` pipeline with the installed `elkjs` and
 * bounded route geometry — no engine mocks — so they prove the placement, coordinated
 * routing and geometry validation agree with each other and with the renderer's
 * docking contract. Route *quality* is asserted as measurable metrics, not as a
 * shape assertion.
 */
import { describe, expect, it } from "vitest";
import { lockedRouteIntrusions } from "./lockedRoutes";
import { computeLayout } from "./layout.worker";
import { applyRouteLock, type PersistedEdgeLayout } from "./routeLock";
import { displayedRouteFor, routePolyline } from "./displayedRoutes";
import { buildLayoutSnapshot } from "./layoutSnapshot";
import { toElkGraph } from "./elkLayout";
import { resolveMarkerKinds, markerExtent, outwardVector, pointOnSide } from "./docking";
import { layoutRadial, rectsOverlap, segmentIntersectsRect, routeTouchesUnrelatedNode } from "./geometry";
import type {
  LayoutEdgeSnapshot,
  LayoutNodeSnapshot,
  LayoutSnapshot,
  Point,
} from "./types";

const NOTATION = "crowsfoot" as const;

function node(
  id: string,
  x: number,
  y: number,
  width: number,
  height: number,
  overrides: Partial<LayoutNodeSnapshot> = {},
): LayoutNodeSnapshot {
  return { id, x, y, width, height, tableType: "dimension", pinned: false, fixed: false, selected: false, measured: true, ...overrides };
}

/** Build a declared many-to-one relationship with the marker extents the renderer would draw. */
function edge(
  id: string,
  source: LayoutNodeSnapshot,
  target: LayoutNodeSnapshot,
  overrides: Partial<LayoutEdgeSnapshot> = {},
): LayoutEdgeSnapshot {
  const kinds = resolveMarkerKinds("many_to_one");
  return {
    id,
    source: source.id,
    target: target.id,
    pathMode: "orthogonal",
    routeMode: "auto",
    waypoints: [],
    locked: false,
    sourceMarkerExtent: markerExtent(kinds.source, NOTATION),
    targetMarkerExtent: markerExtent(kinds.target, NOTATION),
    ...overrides,
  };
}

function snapshot(
  nodes: LayoutNodeSnapshot[],
  edges: LayoutEdgeSnapshot[],
  overrides: Partial<LayoutSnapshot> = {},
): LayoutSnapshot {
  return {
    scope: { projectId: "p1", modelId: "m1" },
    revision: 1,
    nodes,
    edges,
    options: { preset: "hierarchical", direction: "DOWN", spacing: "normal" },
    ...overrides,
  };
}

/** Single star: one fact plus eight dimensions with variable card sizes. */
function starFixture() {
  const fact = node("fact_sales", 0, 0, 320, 420, { tableType: "fact" });
  const dims = Array.from({ length: 8 }, (_, index) =>
    node(`dim_${index}`, 0, 0, 180 + index * 12, 160 + index * 20),
  );
  const edges = dims.map((dim, index) => edge(`join_${index}`, fact, dim));
  return snapshot([fact, ...dims], edges);
}

describe("computeLayout — real placement and bounded routing", () => {
  it("arranges a single star without overlapping cards and routes every join", async () => {
    const input = starFixture();
    const result = await computeLayout(input, "arrange-all");

    expect(result.kind).toBe("success");
    if (result.kind !== "success") return;

    // Every card received a finite position and no card overlaps another.
    expect(Object.keys(result.positions).sort()).toEqual(input.nodes.map((n) => n.id).sort());
    expect(result.metrics.nodeOverlapCount).toBe(0);
    expect(result.metrics.throughNodeSegmentCount).toBe(0);

    // Every relationship has a route with at least one segment.
    for (const relationship of input.edges) {
      const route = result.routes[relationship.id];
      expect(route, `route for ${relationship.id}`).toBeTruthy();
      expect(route.points.length).toBeGreaterThanOrEqual(2);
      expect(route.locked).toBe(false);
      // Provenance: the engine computed these bends, and that is what the apply
      // path must persist (spec 5).
      expect(route.routeMode).toBe("auto");
    }
    expect(result.metrics.totalBends).toBeGreaterThan(0);
  }, 60000);

  it("produces an identical result on an identical repeat (deterministic)", async () => {
    const first = await computeLayout(starFixture(), "arrange-all");
    const second = await computeLayout(starFixture(), "arrange-all");
    expect(first.kind).toBe("success");
    expect(second.kind).toBe("success");
    if (first.kind !== "success" || second.kind !== "success") return;

    expect(second.positions).toEqual(first.positions);
    expect(second.routes).toEqual(first.routes);
  }, 60000);

  const hub = node("F", 0, 0, 200, 160, { tableType: "fact" });
  const leaves = ["D1", "D2", "D3"].map((id) => node(id, 0, 0, 200, 160));
  it.each([
    { name: "variable-size star", model: starFixture() },
    { name: "small straight-link star", model: snapshot([hub, ...leaves],
      leaves.map((dim) => edge(`J${dim.id}`, hub, dim, { pathMode: "straight" }))) },
  ])("centres the fact in a radial $name from the first checkpoint", async ({ model }) => {
    const input = { ...model, options: { preset: "radial", direction: "DOWN", spacing: "normal" } };
    let first: Record<string, Point> | undefined;
    const result = await computeLayout(input, "arrange-all", {
      onCheckpoint: (candidate) => { first ??= candidate.positions; },
    });
    expect(first).toEqual(result.positions);
    expect(Object.keys(result.routes)).toHaveLength(input.edges.length);
    expect(result.kind).toBe("success");
    if (result.kind !== "success") return;
    const positions = Object.values(result.positions);
    const xs = positions.map((p) => p.x);
    const ys = positions.map((p) => p.y);
    const bbox = Math.max(...xs) - Math.min(...xs) + Math.max(...ys) - Math.min(...ys);
    expect(result.metrics.nodeOverlapCount).toBe(0);
    expect(result.metrics.throughNodeSegmentCount).toBe(0);
    expect(bbox).toBeLessThan(2600);

    // The fact's centre must lie inside the convex hull of its dimensions'
    // centres and closer to the centroid than any dimension.
    const fact = input.nodes.find((n) => n.tableType === "fact")!;
    const factPos = result.positions[fact.id];
    const factCentre = { x: factPos.x + fact.width / 2, y: factPos.y + fact.height / 2 };
    const dims = input.nodes.filter((n) => n.tableType !== "fact");
    const dimCentres = dims.map((n) => {
      const p = result.positions[n.id];
      return { x: p.x + n.width / 2, y: p.y + n.height / 2 };
    });
    const centroid = {
      x: dimCentres.reduce((s, c) => s + c.x, 0) / dimCentres.length,
      y: dimCentres.reduce((s, c) => s + c.y, 0) / dimCentres.length,
    };
    const factDistance = Math.hypot(factCentre.x - centroid.x, factCentre.y - centroid.y);
    const minDimDistance = Math.min(...dimCentres.map((c) => Math.hypot(c.x - centroid.x, c.y - centroid.y)));
    expect(factDistance).toBeLessThan(minDimDistance);
    // No semicircle around the fact contains all the dimensions.
    const angles = dimCentres.map((p) => Math.atan2(p.y - factCentre.y, p.x - factCentre.x)).sort((a, b) => a - b);
    angles.push(angles[0] + 2 * Math.PI);
    for (let i = 1; i < angles.length; i++) expect(angles[i] - angles[i - 1]).toBeLessThan(Math.PI);
  });

  it("lays out multiple shared facts on a compact centre with dimensions around them (F04)", async () => {
    const facts = [
      node("fact_orders", 0, 0, 300, 260, { tableType: "fact" }),
      node("fact_invoices", 0, 0, 300, 260, { tableType: "fact" }),
    ];
    const dims = [
      node("dim_customer", 0, 0, 220, 300),
      node("dim_date", 0, 0, 200, 200),
      node("dim_product", 0, 0, 240, 320),
    ];
    const edges = [
      edge("o_c", facts[0], dims[0]),
      edge("o_d", facts[0], dims[1]),
      edge("o_p", facts[0], dims[2]),
      edge("i_c", facts[1], dims[0]),
      edge("i_d", facts[1], dims[1]),
    ];
    const result = await computeLayout(
      snapshot([...facts, ...dims], edges, { options: { preset: "radial", direction: "DOWN", spacing: "normal" } }),
      "arrange-all",
    );
    expect(result.kind).toBe("success");
    if (result.kind !== "success") return;
    expect(result.metrics.nodeOverlapCount).toBe(0);

    // Fact-centred rule for the multi-fact model (F04): both facts share the
    // centre cluster, so every dimension's centre is farther from the facts'
    // centroid than either fact is.
    const factsCentroid = {
      x: facts.reduce((s, f) => s + result.positions[f.id].x + f.width / 2, 0) / facts.length,
      y: facts.reduce((s, f) => s + result.positions[f.id].y + f.height / 2, 0) / facts.length,
    };
    const factDistances = facts.map((f) => {
      const p = result.positions[f.id];
      return Math.hypot(p.x + f.width / 2 - factsCentroid.x, p.y + f.height / 2 - factsCentroid.y);
    });
    const dimDistances = dims.map((d) => {
      const p = result.positions[d.id];
      return Math.hypot(p.x + d.width / 2 - factsCentroid.x, p.y + d.height / 2 - factsCentroid.y);
    });
    expect(Math.max(...factDistances)).toBeLessThan(Math.min(...dimDistances));
  }, 60000);

  it("spreads radial ring cards evenly around the centre without overlap (R2-01)", () => {
    // Placement only: `layoutRadial` is asserted directly because the worker's
    // rectangle separation stage would repair an overlapping ring and hide the
    // defect this guards.
    const fact = node("fact_sales", 0, 0, 320, 420, { tableType: "fact" });
    // Two oversized cards followed by four small ones. The previous ring
    // advanced the cursor by each card's own angular span and placed the card
    // at its mid-angle, so two adjacent centres ended up separated by half the
    // sum of two spans instead of by the span the larger card's chord required.
    // Where the extents drop sharply (dim_b to dim_c) that deficit exceeded the
    // half-diagonal margin and the two cards genuinely overlapped.
    const dims = [
      node("dim_a", 0, 0, 700, 700),
      node("dim_b", 0, 0, 700, 700),
      node("dim_c", 0, 0, 120, 80),
      node("dim_d", 0, 0, 120, 80),
      node("dim_e", 0, 0, 120, 80),
      node("dim_f", 0, 0, 120, 80),
    ];
    const nodes = [fact, ...dims];
    const edges = dims.map((dim, index) => edge(`join_${index}`, fact, dim));
    const nodeGap = 40;

    const positions = layoutRadial(nodes, edges, new Set(nodes.map((n) => n.id)), nodeGap);
    expect(Object.keys(positions).sort()).toEqual(nodes.map((n) => n.id).sort());

    // No card overlaps another, at the requested separation.
    for (let i = 0; i < nodes.length; i++) {
      for (let j = i + 1; j < nodes.length; j++) {
        const a = { ...positions[nodes[i].id], width: nodes[i].width, height: nodes[i].height };
        const b = { ...positions[nodes[j].id], width: nodes[j].width, height: nodes[j].height };
        expect(rectsOverlap(a, b), `${nodes[i].id} overlaps ${nodes[j].id}`).toBe(false);
      }
    }

    // The ring surrounds the centre: consecutive ring centres are one equal
    // angular step apart, so a dominating clearance radius cannot leave the
    // unused circumference bunched on one side.
    const angles = dims
      .map((dim) => {
        const p = positions[dim.id];
        return Math.atan2(p.y + dim.height / 2, p.x + dim.width / 2);
      })
      .sort((a, b) => a - b);
    const step = (Math.PI * 2) / dims.length;
    for (let index = 0; index < angles.length; index++) {
      const next = index + 1 === angles.length ? angles[0] + Math.PI * 2 : angles[index + 1];
      expect(next - angles[index]).toBeCloseTo(step, 6);
    }

    // …and the ring's own centroid stays on the fact at the origin.
    const centroid = dims.reduce(
      (sum, dim) => {
        const p = positions[dim.id];
        return { x: sum.x + (p.x + dim.width / 2) / dims.length, y: sum.y + (p.y + dim.height / 2) / dims.length };
      },
      { x: 0, y: 0 },
    );
    const ringRadius = Math.hypot(
      positions[dims[0].id].x + dims[0].width / 2,
      positions[dims[0].id].y + dims[0].height / 2,
    );
    expect(Math.hypot(centroid.x, centroid.y)).toBeLessThan(ringRadius * 0.01);
  });

  it("re-orients auto docking when direction changes after a save (F03)", async () => {
    const input = starFixture();
    const down = await computeLayout(input, "arrange-all");
    expect(down.kind).toBe("success");
    if (down.kind !== "success") return;

    // Persist the DOWN result (auto docking), then arrange the same saved state
    // with direction RIGHT.
    const savedNodes = input.nodes.map((n) => ({ ...n, ...down.positions[n.id] }));
    const savedEdges = input.edges.map((rel) => {
      const route = down.routes[rel.id];
      return {
        ...rel,
        sourceSide: route.sourceSide,
        targetSide: route.targetSide,
        sourceRatio: route.sourceRatio,
        targetRatio: route.targetRatio,
        waypoints: route.waypoints,
      };
    });
    const saved = snapshot(savedNodes, savedEdges, {
      options: { preset: "hierarchical", direction: "RIGHT", spacing: "normal" },
    });
    const fromSaved = await computeLayout(saved, "arrange-all");
    expect(fromSaved.kind).toBe("success");
    if (fromSaved.kind !== "success") return;

    // A fresh RIGHT arrange is the reference: saved auto docking must not bind
    // the router, so the saved-then-RIGHT result must match fresh-RIGHT exactly
    // (same final positions, same docking). If the saved DOWN sides were still
    // treated as constraints, the two would differ.
    const freshRight = await computeLayout(
      { ...input, options: { preset: "hierarchical", direction: "RIGHT", spacing: "normal" } },
      "arrange-all",
    );
    expect(freshRight.kind).toBe("success");
    if (freshRight.kind !== "success") return;
    // Positions may translate differently (the saved state's "original" block
    // sits elsewhere), but the docking sides are a pure function of the final
    // relative geometry, so they must be identical: saved auto docking did not
    // bind the router.
    for (const rel of input.edges) {
      expect(fromSaved.routes[rel.id].sourceSide).toBe(freshRight.routes[rel.id].sourceSide);
      expect(fromSaved.routes[rel.id].targetSide).toBe(freshRight.routes[rel.id].targetSide);
    }
  }, 60000);

  it("keeps every table coordinate and size unchanged for reroute-links", async () => {
    const input = starFixture();
    // Give the model a real hand-placed layout first.
    const arranged = await computeLayout(input, "arrange-all");
    expect(arranged.kind).toBe("success");
    if (arranged.kind !== "success") return;

    const placed = snapshot(
      input.nodes.map((n) => ({ ...n, x: arranged.positions[n.id].x, y: arranged.positions[n.id].y })),
      input.edges,
      { revision: 2 },
    );
    const rerouted = await computeLayout(placed, "reroute-links");
    expect(rerouted.kind).toBe("success");
    if (rerouted.kind !== "success") return;

    for (const original of placed.nodes) {
      expect(rerouted.positions[original.id], original.id).toEqual({ x: original.x, y: original.y });
    }
    // Rerouting still produced a usable route for every relationship.
    for (const relationship of placed.edges) {
      expect(rerouted.routes[relationship.id]?.points.length ?? 0).toBeGreaterThanOrEqual(2);
    }
  }, 60000);

  it("gives parallel joins between the same pair distinct docking points", async () => {
    const fact = node("fact_a", 0, 0, 300, 400, { tableType: "fact" });
    const dim = node("dim_a", 0, 0, 220, 300);
    const edges = [0, 1, 2].map((index) =>
      edge(`p_${index}`, fact, dim, { offsetIndex: index, totalEdges: 3 }),
    );
    const result = await computeLayout(snapshot([fact, dim], edges), "arrange-all");
    expect(result.kind).toBe("success");
    if (result.kind !== "success") return;

    const heels = edges.map((relationship) => {
      const route = result.routes[relationship.id];
      return `${route.points[0].x},${route.points[0].y}`;
    });
    expect(new Set(heels).size).toBe(3);
    // Distinct docking must also mean distinct stored base ratios.
    const ratios = edges.map((relationship) => result.routes[relationship.id].sourceRatio);
    expect(new Set(ratios).size).toBe(3);
  }, 60000);

  it("treats a pinned card as immovable during arrange-all", async () => {
    const input = starFixture();
    const pinnedId = "dim_3";
    const pinned = { ...input.nodes.find((n) => n.id === pinnedId)!, x: 2500, y: 1800, pinned: true };
    const nodes = input.nodes.map((n) => (n.id === pinnedId ? pinned : n));

    const result = await computeLayout(snapshot(nodes, input.edges), "arrange-all");
    expect(result.kind).toBe("success");
    if (result.kind !== "success") return;
    expect(result.positions[pinnedId]).toEqual({ x: 2500, y: 1800 });
  }, 60000);

  it("maps saved canvas docking sides to valid ELK port sides (F02)", () => {
    const fact = node("fact_sales", 0, 0, 320, 420, { tableType: "fact" });
    const dim = node("dim_0", 0, 0, 180, 160);
    const sides: Array<[LayoutEdgeSnapshot["sourceSide"], LayoutEdgeSnapshot["targetSide"]]> = [
      ["left", "right"],
      ["right", "left"],
      ["top", "bottom"],
      ["bottom", "top"],
    ];
    const edges = sides.map(([sourceSide, targetSide], index) =>
      edge(`join_${index}`, fact, dim, { sourceSide, targetSide, routeMode: "manual" }),
    );
    const graph = toElkGraph(
      snapshot([fact, dim], edges),
      new Set([fact.id, dim.id]),
      { nodeSpacing: 64, layerSpacing: 96, direction: "DOWN" },
    );
    const emitted = new Set<string>();
    for (const child of graph.children ?? []) {
      for (const port of child.ports ?? []) {
        const side = port.layoutOptions?.["elk.port.side"];
        if (side) emitted.add(side);
      }
    }
    // Saved canvas sides must never reach ELK as LEFT/RIGHT/TOP/BOTTOM.
    expect([...emitted].sort()).toEqual(["EAST", "NORTH", "SOUTH", "WEST"]);
  });

  it("arranges a saved diagram a second time across all four sides and both directions (F02 round-trip)", async () => {
    const input = starFixture();
    const first = await computeLayout(input, "arrange-all");
    expect(first.kind).toBe("success");
    if (first.kind !== "success") return;

    // Persist the first result the way Canvas does: arranged positions plus the
    // engine's sides/ratios/waypoints, then feed it back in as saved state.
    const savedNodes = input.nodes.map((n) => ({ ...n, ...first.positions[n.id] }));
    const savedEdges = input.edges.map((rel) => {
      const route = first.routes[rel.id];
      return {
        ...rel,
        sourceSide: route.sourceSide,
        targetSide: route.targetSide,
        sourceRatio: route.sourceRatio,
        targetRatio: route.targetRatio,
        waypoints: route.waypoints,
      };
    });

    for (const direction of ["DOWN", "RIGHT"] as const) {
      const again = await computeLayout(
        snapshot(savedNodes, savedEdges, { options: { preset: "hierarchical", direction, spacing: "normal" } }),
        "arrange-all",
      );
      expect(again.kind, `direction ${direction}`).toBe("success");
    }
  }, 60000);

  it("leaves unselected cards untouched during arrange-selected", async () => {
    const input = starFixture();
    const arranged = await computeLayout(input, "arrange-all");
    expect(arranged.kind).toBe("success");
    if (arranged.kind !== "success") return;

    // Two selected cards are deliberately stacked on one spot in free space, so
    // the operation must genuinely place them apart to satisfy the contract.
    const selectedIds = ["dim_1", "dim_2"];
    const stackX = -2000;
    const stackY = -2000;
    const nodes = input.nodes.map((n) => ({
      ...n,
      x: selectedIds.includes(n.id) ? stackX : arranged.positions[n.id].x,
      y: selectedIds.includes(n.id) ? stackY : arranged.positions[n.id].y,
      selected: selectedIds.includes(n.id),
    }));
    const result = await computeLayout(snapshot(nodes, input.edges, { revision: 3 }), "arrange-selected");
    expect(result.kind).toBe("success");
    if (result.kind !== "success") return;

    // Every unselected card keeps bit-for-bit its original coordinates.
    for (const original of nodes) {
      if (selectedIds.includes(original.id)) continue;
      expect(result.positions[original.id], original.id).toEqual({ x: original.x, y: original.y });
    }

    // The stacked selection is now genuinely placed apart.
    const [first, second] = selectedIds.map((id) => {
      const card = nodes.find((n) => n.id === id)!;
      const position = result.positions[id];
      return { x: position.x, y: position.y, width: card.width, height: card.height };
    });
    expect(result.positions[selectedIds[0]]).not.toEqual({ x: stackX, y: stackY });
    expect(rectsOverlap(first, second)).toBe(false);
    expect(result.metrics.nodeOverlapCount).toBe(0);
  }, 60000);

  it("reroutes a valid connector while two unrelated cards overlap (F06)", async () => {
    // Hand-arranged model with two overlapping cards far from the routed pair.
    const a = node("a", 0, 0, 200, 200);
    const b = node("b", 600, 0, 200, 200);
    const c = node("c", -4000, -4000, 300, 300);
    const d = node("d", -3900, -3900, 300, 300); // overlaps c
    const result = await computeLayout(
      snapshot([a, b, c, d], [edge("j", a, b)]),
      "reroute-links",
    );
    expect(result.kind).toBe("success");
    if (result.kind !== "success") return;
    // Reroute never moves a card, so the overlap stays; it must not fail.
    for (const n of [a, b, c, d]) {
      expect(result.positions[n.id]).toEqual({ x: n.x, y: n.y });
    }
    expect(result.routes["j"].points.length).toBeGreaterThanOrEqual(2);
  }, 60000);

  it("repair-routes recomputes auto routes but keeps manual and locked geometry (F05)", async () => {
    const pairs = [
      [node("a1", 0, 0, 200, 200), node("b1", 600, 0, 200, 200)],
      [node("a2", 0, 400, 200, 200), node("b2", 600, 400, 200, 200)],
      [node("a3", 0, 800, 200, 200), node("b3", 600, 800, 200, 200)],
    ] as const;
    const auto = edge("auto", pairs[0][0], pairs[0][1], { routeMode: "auto", waypoints: [] });
    const manual = edge("manual", pairs[1][0], pairs[1][1], {
      routeMode: "manual",
      waypoints: [{ x: 400, y: 500 }],
    });
    const locked = edge("locked", pairs[2][0], pairs[2][1], {
      locked: true,
      routeMode: "manual",
      waypoints: [{ x: 400, y: 900 }],
    });
    const allNodes = pairs.flatMap(([s, t]) => [s, t]);
    const input = snapshot(allNodes, [auto, manual, locked]);
    const result = await computeLayout(input, "repair-routes");
    expect(result.kind).toBe("success");
    if (result.kind !== "success") return;

    // repair-routes never moves a card.
    for (const n of allNodes) {
      expect(result.positions[n.id]).toEqual({ x: n.x, y: n.y });
    }
    // The auto route was recomputed (auto provenance retained).
    expect(result.routes["auto"].routeMode).toBe("auto");
    // Manual and locked routes keep their stored waypoints bit-for-bit.
    expect(result.routes["manual"].waypoints).toEqual([{ x: 400, y: 500 }]);
    expect(result.routes["locked"].waypoints).toEqual([{ x: 400, y: 900 }]);
    expect(result.routes["locked"].locked).toBe(true);
  }, 60000);

  it("repair-routes keeps a dragged attachment and completes the other end to match", async () => {
    const a = node("a", 0, 0, 200, 160);
    const b = node("b", 400, 0, 200, 160);
    for (const authored of [
      { sourceSide: "right", sourceRatio: 0.75 },
      { targetSide: "left", targetRatio: 0.75 },
    ] as const) {
      const manual = edge("j", a, b, { routeMode: "manual", waypoints: [], ...authored });
      const result = await computeLayout(snapshot([a, b], [manual]), "repair-routes");
      expect(result.positions).toEqual({ a: { x: 0, y: 0 }, b: { x: 400, y: 0 } });
      expect(result.routes.j).toMatchObject({
        routeMode: "manual", locked: false,
        sourceSide: "right", sourceRatio: 0.75, targetSide: "left", targetRatio: 0.75,
        points: [{ x: 214, y: 120 }, { x: 392, y: 120 }],
      });
    }
    // A side that does not face the other card is still the modeller's choice.
    for (const [authored, end, heel] of [
      [{ sourceSide: "top", sourceRatio: 0.5 }, 0, { x: 100, y: -14 }],
      [{ targetSide: "bottom", targetRatio: 0.5 }, -1, { x: 500, y: 168 }],
    ] as const) {
      const manual = edge("j", a, b, { routeMode: "manual", waypoints: [], ...authored });
      const result = await computeLayout(snapshot([a, b], [manual]), "repair-routes");
      expect(result.kind).toBe("success");
      expect(result.positions).toEqual({ a: { x: 0, y: 0 }, b: { x: 400, y: 0 } });
      const route = result.routes.j;
      expect(route).toMatchObject({ routeMode: "manual", locked: false, ...authored });
      expect(route.points.at(end)).toEqual(heel);
      expect(route.points.every((p, i, all) => !i || p.x === all[i - 1].x || p.y === all[i - 1].y)).toBe(true);
    }
  }, 60000);

  it("repair-routes re-routes a manual route whose endpoint card moved (no stale absolute bends)", async () => {
    // A valid manual orthogonal route: source right heel at y=100, one bend at
    // (350,100), target left heel at y=100 — all horizontal.
    const a = node("a", 0, 0, 200, 200);
    const b = node("b", 500, 0, 200, 200);
    const manual = edge("j", a, b, {
      routeMode: "manual",
      sourceSide: "right",
      targetSide: "left",
      sourceRatio: 0.5,
      targetRatio: 0.5,
      waypoints: [{ x: 350, y: 100 }],
    });
    // The source card moved down 300px; its heel now sits at y=400, so the
    // stored bend would draw a diagonal from (200,400) to (350,100).
    const moved = node("a", 0, 300, 200, 200);
    const result = await computeLayout(snapshot([moved, b], [manual]), "repair-routes");
    expect(result.kind).toBe("success");
    if (result.kind !== "success") return;
    // The route was recomputed against the new geometry — no diagonal, and the
    // stale bend was not retained.
    expect(result.routes["j"].points.some((point, index) =>
      index > 0 && Math.abs(point.x - result.routes["j"].points[index - 1].x) > 0.5 &&
        Math.abs(point.y - result.routes["j"].points[index - 1].y) > 0.5,
    )).toBe(false);
  }, 60000);

  it("repair-routes repairs a manual route whose terminal now points into the card", async () => {
    // A stored bend can land in the gap between the target heel and the card
    // border after the card moves: still orthogonal and still outside the card
    // interior, but the arriving segment now points back into the card. The
    // retained route must be repaired, not kept as "enters target card".
    const a = node("a", 0, 0, 200, 200);
    const b = node("b", 500, 0, 200, 200); // card 500..700, left heel at 492
    const manual = edge("j", a, b, {
      routeMode: "manual",
      sourceSide: "right",
      targetSide: "left",
      sourceRatio: 0.5,
      targetRatio: 0.5,
      waypoints: [{ x: 435, y: 100 }],
    });
    // Move the target left by 60: card 440..640, heel at 432, so the stored
    // bend at x=435 sits between the heel and the card border — the arriving
    // segment points into the card.
    const moved = node("b", 440, 0, 200, 200);
    const result = await computeLayout(snapshot([a, moved], [manual]), "repair-routes");
    expect(result.kind).toBe("success");
    if (result.kind !== "success") return;
    // The stale bend was dropped and the route was recomputed cleanly.
    expect(result.routes["j"].waypoints).toEqual([]);
    expect(result.routes["j"].points.length).toBe(2);
  }, 60000);

  it("drops engine orthogonal bends from a straight-mode auto route (F08)", async () => {
    // A route previously arranged orthogonally now carries stale orthogonal
    // bends, but the global preference is straight: the retained straight
    // geometry must be the direct heel-to-heel line, not the old bends.
    const a = node("a", 0, 0, 200, 200);
    const b = node("b", 500, 0, 200, 200);
    const straight = edge("j", a, b, {
      pathMode: "straight",
      routeMode: "auto",
      sourceSide: "right",
      targetSide: "left",
      sourceRatio: 0.5,
      targetRatio: 0.5,
      waypoints: [{ x: 350, y: 100 }],
    });
    const result = await computeLayout(snapshot([a, b], [straight]), "arrange-all");
    expect(result.kind).toBe("success");
    if (result.kind !== "success") return;
    expect(result.routes["j"].pathMode).toBe("straight");
    // No interior bends remain: a straight auto route is exactly two points.
    expect(result.routes["j"].waypoints).toEqual([]);
    expect(result.routes["j"].points.length).toBe(2);
  }, 60000);

  it("rejects a route that leaves then re-enters its source card (F07)", () => {
    const source = node("s", 0, 0, 100, 100);
    const target = node("t", 400, 0, 100, 100);
    // Straight route that exits the source, loops left and comes back through
    // the source interior before heading to the target.
    const points = [
      { x: 50, y: 100 },   // source bottom heel
      { x: 50, y: 200 },
      { x: -200, y: 200 },
      { x: -200, y: 50 },
      { x: 50, y: 50 },    // back inside the source card
      { x: 400, y: 50 },
      { x: 450, y: 0 },    // target left heel
    ];
    const rel = edge("j", source, target, { pathMode: "straight", routeMode: "manual" });
    expect(
      routeTouchesUnrelatedNode(points, rel, [source, target], {
        s: { x: 0, y: 0 },
        t: { x: 400, y: 0 },
      }),
    ).toBe(true);
  });

  it("accepts a straight route whose bounding box merely overlaps an unrelated card (F07)", () => {
    // The diagonal from (0,0) to (100,100) never enters the rect x=0..20,
    // y=70..90, but their bounding boxes overlap — the old predicate rejected
    // this valid straight route.
    expect(
      segmentIntersectsRect(
        { x: 0, y: 0 },
        { x: 100, y: 100 },
        { x: 0, y: 70, width: 20, height: 20 },
        false,
      ),
    ).toBe(false);
    // A genuine diagonal crossing is still detected.
    expect(
      segmentIntersectsRect(
        { x: 0, y: 0 },
        { x: 100, y: 100 },
        { x: 30, y: 45, width: 20, height: 10 },
        false,
      ),
    ).toBe(true);
  });
});

// Bug-13035 / Bug-13036: common finished-geometry contract across every preset.
describe("bounded compact layout", () => {
  for (const preset of ["hierarchical", "compact"] as const) {
    for (const direction of ["DOWN", "RIGHT"] as const) {
      it(`${preset}/${direction}: honors direction when comparing compact candidates`, async () => {
        // Bug-13035: a common compact baseline must not erase the chosen flow.
        const a = node("a", 0, 0, 200, 200, { tableType: "fact" });
        const b = node("b", 0, 0, 200, 200);
        const result = await computeLayout(snapshot([a, b], [edge("j", a, b)], {
          options: { preset, direction, spacing: "normal" },
        }), "arrange-all");
        const axis = direction === "DOWN" ? "y" : "x";
        const cross = direction === "DOWN" ? "x" : "y";
        expect(result.positions.b[axis] - result.positions.a[axis]).toBeGreaterThanOrEqual(224);
        expect(result.positions.b[cross]).toBeCloseTo(result.positions.a[cross]);
        expect(result.metrics.throughNodeSegmentCount).toBe(0);
      });
    }
  }
  for (const preset of ["hierarchical", "compact", "radial"] as const) {
    for (const direction of ["DOWN", "RIGHT"] as const) {
      for (const spacing of ["normal", "dense"] as const) {
        it(`${preset}/${direction}/${spacing}: compact actual cards and at most two turns`, async () => {
          const input = starFixture();
          input.options = { preset, direction, spacing };
          input.edges = input.edges.map((join, index) => ({ ...join, pathMode: index % 2 ? "straight" : "orthogonal" }));
          const result = await computeLayout(input, "arrange-all");
          expect(result.metrics.nodeOverlapCount).toBe(0);
          expect(result.metrics.throughNodeSegmentCount).toBe(0);
          for (const join of input.edges) {
            const route = result.routes[join.id];
            expect(route.waypoints.length).toBeLessThanOrEqual(2);
            if (join.pathMode === "straight") {
              expect(route.points).toHaveLength(2);
              const opposite = { left: "right", right: "left", top: "bottom", bottom: "top" };
              expect(route.targetSide).toBe(opposite[route.sourceSide]);
            }
            const a = input.nodes.find((n) => n.id === join.source)!;
            const b = input.nodes.find((n) => n.id === join.target)!;
            const p = result.positions[a.id], q = result.positions[b.id];
            const dx = Math.max(0, q.x - p.x - a.width, p.x - q.x - b.width);
            const dy = Math.max(0, q.y - p.y - a.height, p.y - q.y - b.height);
            expect(Math.hypot(dx, dy)).toBeLessThanOrEqual(3 * Math.min(a.width, b.width));
          }
        });
      }
    }
  }

  it("retains a complete baseline and stops when the single budget expires", async () => {
    const input = starFixture();
    let now = 0;
    const candidates: Awaited<ReturnType<typeof computeLayout>>[] = [];
    const result = await computeLayout(input, "arrange-all", {
      now: () => now,
      onCheckpoint: (candidate) => { candidates.push(candidate); now = 10_000; },
    });
    expect(candidates).toHaveLength(1);
    expect(result).toEqual(candidates[0]);
    expect(Object.keys(result.positions)).toHaveLength(input.nodes.length);
    expect(Object.keys(result.routes)).toHaveLength(input.edges.length);
    expect(result.metrics.nodeOverlapCount).toBe(0);
  });

  it("preserves saved locks across marker changes and unrelated arrangement", async () => {
    const cards = new Map([
      ["F", { x: 0, y: 0, width: 200, height: 160 }],
      ["D", { x: 400, y: 300, width: 200, height: 160 }],
    ]);
    const join = { id: "J", source: "F", target: "D" };
    const saved: PersistedEdgeLayout = {
      sourceSide: "right", targetSide: "left", sourceRatio: 0.5, targetRatio: 0.5,
      locked: true, lockedParallelOffset: 0, pathing: "orthogonal", routeMode: "auto",
      waypoints: [{ x: 214, y: 380 }],
    };
    type Cards = Map<string, { x: number; y: number; width: number; height: number }>;
    const display = (data: PersistedEdgeLayout, cardinality: string | null, notation: "crowsfoot" | "uml", on: Cards = cards) =>
      displayedRouteFor({ ...join, data: { ...data, joinType: "inner", cardinality } }, on, { notation })!.route;
    const arrange = (on: Cards, entry: PersistedEdgeLayout, cardinality: string | null, notation: "crowsfoot" | "uml",
      operation: "reroute-links" | "arrange-all") => computeLayout(buildLayoutSnapshot({
      projectId: "p", modelId: "m", revision: 1, options: {},
      nodes: Array.from(on, ([id, rect]) => ({ id, position: rect, measuredWidth: rect.width,
        measuredHeight: rect.height, tableType: id === "F" ? "fact" : "dimension" })),
      edges: [{ ...join, ...entry, cardinality, notation }],
    }), operation);
    const original = display(saved, null, NOTATION);
    expect(routePolyline(original)).toEqual([
      { x: 200, y: 80 }, { x: 214, y: 80 }, { x: 214, y: 380 }, { x: 400, y: 380 },
    ]);
    const targetTangent = { ...saved, waypoints: [{ x: 392, y: 80 }] };
    const unmarked = display({ ...saved, locked: false, waypoints: [{ x: 200, y: 380 }] }, null, NOTATION);
    const marked = display({ ...saved, locked: false }, "many_to_one", NOTATION);
    const freeze = (capture: typeof original, routeMode: "auto" | "manual" = "auto") => applyRouteLock({
      locked: true, capture, resolvedPathing: "orthogonal", parallelOffset: 0, routeMode,
    });
    for (const [entry, cardinality, notation, operation, interior] of [
      [saved, null, NOTATION, "reroute-links", original.waypoints],
      [targetTangent, null, NOTATION, "reroute-links", [{ x: 392, y: 80 }, { x: 392, y: 380 }]],
      [freeze(unmarked), "many_to_one", "uml", "reroute-links", unmarked.waypoints],
      [freeze(marked), null, NOTATION, "reroute-links", marked.waypoints],
      [freeze(marked), "many_to_one", "uml", "reroute-links", marked.waypoints],
      [saved, null, NOTATION, "arrange-all", original.waypoints],
    ] as const) {
      if (operation === "arrange-all") cards.set("free", { ...cards.get("F")! });
      const result = await arrange(cards, entry, cardinality, notation, operation);
      expect(result.positions.F).toEqual({ x: 0, y: 0 });
      expect(result.positions.D).toEqual({ x: 400, y: 300 });
      if (operation === "arrange-all") expect(result.positions.free).not.toEqual(result.positions.F);
      const route = result.routes.J;
      expect(route).toMatchObject({ locked: true, sourceSide: "right", targetSide: "left", sourceRatio: 0.5, targetRatio: 0.5 });
      expect(route.points).toEqual(routePolyline(display(entry, cardinality, notation)));
      for (const point of interior) expect(route.points).toContainEqual(point);
      if (cardinality) expect(route.points[0]).toEqual({ x: 212, y: 80 });
    }

    // Close cards 28 px apart: a declared many-to-many puts both current marker
    // heels on one point, so no automatic route exists between them. The saved
    // path is still drawable and must be kept, whether the lock predates heel
    // capture or captured the heels of an earlier many-to-one marker.
    const close: Cards = new Map([
      ["F", { x: 0, y: 0, width: 200, height: 160 }],
      ["D", { x: 228, y: 0, width: 200, height: 160 }],
    ]);
    const direct = { ...saved, locked: false, waypoints: [] };
    for (const [cardinality, source, target] of [
      ["many_to_one", 214, 220], ["one_to_many", 208, 214], ["one_to_one", 208, 220],
    ] as const) {
      const entry = freeze(display(direct, cardinality, NOTATION, close));
      const before = structuredClone(entry);
      expect(entry).toMatchObject({ waypoints: [], lockedHeels: {
        source: { x: source, y: 80 }, target: { x: target, y: 80 },
      } });
      const shown = routePolyline(display(entry, "many_to_many", NOTATION, close));
      const meeting = { x: 214, y: 80 };
      expect(shown).toEqual([meeting, ...[source, target].filter(x => x !== meeting.x).map(x => ({ x, y: 80 })), meeting]);
      for (const operation of ["reroute-links", "arrange-all"] as const) {
        const on = new Map(close);
        if (operation === "arrange-all") on.set("free", { ...close.get("F")! });
        const result = await arrange(on, entry, "many_to_many", NOTATION, operation);
        expect(result.kind).toBe("success");
        expect(result.positions).toMatchObject({ F: { x: 0, y: 0 }, D: { x: 228, y: 0 } });
        if (operation === "arrange-all") expect(result.positions.free).not.toEqual(result.positions.F);
        expect(result.routes.J).toMatchObject({ locked: true, routeMode: "auto", points: shown });
        expect(entry).toEqual(before);
      }
    }
    const checkMeetingLock = async (entry: PersistedEdgeLayout, f: Point, d: Point, meeting: Point) => {
      const { sourceSide, targetSide } = entry;
      const before = structuredClone(entry);
      const on: Cards = new Map([["F", { ...close.get("F")!, ...f }], ["D", { ...close.get("D")!, ...d }]]);
      const points = routePolyline(display(entry, "many_to_many", NOTATION, on));
      expect(points[0]).toEqual(meeting);
      expect(points.at(-1)).toEqual(meeting);
      expect(points.length).toBeGreaterThan(2);
      expect(points.every((p, i) => !i || p.x !== points[i - 1].x || p.y !== points[i - 1].y)).toBe(true);
      if (entry.lockedHeels) {
        expect(points).toContainEqual(entry.lockedHeels.source);
        expect(points).toContainEqual(entry.lockedHeels.target);
      }
      const axis = sourceSide === "bottom" ? "x" : "y";
      expect(points.every(point => point[axis] === meeting[axis])).toBe(true);
      const mid = { x: (points[1].x + meeting.x) / 2, y: (points[1].y + meeting.y) / 2 };
      expect(lockedRouteIntrusions([{ ...join, points }], [
        { id: "free", rect: { x: mid.x - 1, y: mid.y - 1, width: 2, height: 2 } },
      ])).toEqual(["J"]);
      for (const operation of ["reroute-links", "arrange-all"] as const) {
        if (operation === "arrange-all") on.set("free", { ...on.get("F")! });
        const result = await arrange(on, entry, "many_to_many", NOTATION, operation);
        expect(result.kind).toBe("success");
        expect(result.positions).toMatchObject({ F: f, D: d });
        if (operation === "arrange-all") expect(result.positions.free).not.toEqual(f);
        expect(result.routes.J).toMatchObject({ locked: true, sourceSide, targetSide, sourceRatio: 0.5, targetRatio: 0.5, routeMode: entry.routeMode, points });
        expect(entry).toEqual(before);
      }
    };
    for (const [sourceSide, targetSide, f, d, meeting] of [
      ["right", "left", { x: 0, y: 0 }, { x: 228, y: 0 }, { x: 214, y: 80 }],
      ["left", "right", { x: 228, y: 0 }, { x: 0, y: 0 }, { x: 214, y: 80 }],
      ["bottom", "top", { x: 0, y: 0 }, { x: 0, y: 188 }, { x: 100, y: 174 }],
    ] as const) {
      const entry: PersistedEdgeLayout = { ...saved, sourceSide, targetSide, waypoints: [] };
      await checkMeetingLock(entry, f, d, meeting);
    }

    const meeting = { x: 214, y: 80 };
    const manual = display({ ...direct, pathing: "straight", routeMode: "manual", waypoints: [meeting] },
      "one_to_one", NOTATION, close);
    expect(routePolyline(manual)).toEqual([{ x: 208, y: 80 }, meeting, { x: 220, y: 80 }]);
    const straight = applyRouteLock({
      locked: true, capture: manual, resolvedPathing: "straight", parallelOffset: 0, routeMode: "manual",
    });
    expect(straight.waypoints).toEqual([meeting]);
    const oldStraight = { ...straight };
    delete oldStraight.lockedHeels;
    for (const entry of [straight, oldStraight]) {
      await checkMeetingLock(entry, { x: 0, y: 0 }, { x: 228, y: 0 }, meeting);
    }
    const interiorPath = [{ x: 214, y: 180 }, { x: 220, y: 180 }];
    const legacy: PersistedEdgeLayout = { ...saved, routeMode: "manual", waypoints: interiorPath };
    const captured = freeze(display({ ...legacy, locked: false }, "many_to_one", NOTATION, close), "manual");
    expect(captured.lockedHeels).toEqual({ source: { x: 214, y: 80 }, target: { x: 220, y: 80 } });
    for (const entry of [legacy, captured]) {
      const shown = routePolyline(display(entry, "many_to_many", NOTATION, close));
      expect(shown).toEqual([{ x: 214, y: 80 }, ...interiorPath, { x: 220, y: 80 }, { x: 214, y: 80 }]);
      for (const operation of ["reroute-links", "arrange-all"] as const) {
        const result = await arrange(close, entry, "many_to_many", NOTATION, operation);
        expect(result.positions).toEqual({ F: { x: 0, y: 0 }, D: { x: 228, y: 0 } });
        expect(result.routes.J).toMatchObject({ locked: true, sourceSide: "right", targetSide: "left",
          sourceRatio: 0.5, targetRatio: 0.5, routeMode: "manual" });
        expect(result.routes.J.points).toEqual(shown);
        expect(result.routes.J.points.every((p, i, all) => !i || p.x === all[i - 1].x || p.y === all[i - 1].y)).toBe(true);
      }
    }
  });

  it("keeps drawable manual bends and re-routes collapsed unlocked paths after marker changes", async () => {
    // 28 px apart, a declared many-to-many draws a 14 px marker at each end, so
    // the saved right/left docking puts both heels on one point.
    const cards = new Map([
      ["F", { x: 0, y: 0, width: 200, height: 160 }],
      ["D", { x: 228, y: 0, width: 200, height: 160 }],
    ]);
    const join = { id: "J", source: "F", target: "D" };
    const display = (data: PersistedEdgeLayout, cardinality: string, notation: "uml" | "crowsfoot" = NOTATION) =>
      displayedRouteFor({ ...join, data: { ...data, joinType: "inner", cardinality } }, cards, { notation })!;
    const repair = (data: PersistedEdgeLayout, cardinality: string) => computeLayout(buildLayoutSnapshot({
      projectId: "p", modelId: "m", revision: 1, options: {},
      nodes: Array.from(cards, ([id, rect]) => ({ id, position: rect, measuredWidth: rect.width,
        measuredHeight: rect.height, tableType: id === "F" ? "fact" : "dimension" })),
      edges: [{ ...join, ...data, cardinality, notation: NOTATION }],
    }), "repair-routes");
    const drawable = (points: { x: number; y: number }[], orthogonal: boolean) => {
      expect(points.length).toBeGreaterThanOrEqual(2);
      for (let i = 1; i < points.length; i++) {
        expect(points[i]).not.toEqual(points[i - 1]);
        if (orthogonal) expect(points[i].x === points[i - 1].x || points[i].y === points[i - 1].y).toBe(true);
      }
    };
    const heel = (id: string, side: "left" | "right" | "top" | "bottom", ratio: number, extent: number) => {
      const border = pointOnSide(cards.get(id)!, side, ratio), out = outwardVector(side);
      return { x: border.x + out.x * extent, y: border.y + out.y * extent };
    };
    const many = markerExtent("many", NOTATION);

    for (const pathing of ["orthogonal", "straight"] as const) {
      for (const routeMode of ["auto", "manual"] as const) {
        const saved: PersistedEdgeLayout = { sourceSide: "right", targetSide: "left", sourceRatio: 0.5,
          targetRatio: 0.5, locked: false, pathing, routeMode, waypoints: [] };
        const shown = display(saved, "many_to_many").route;
        const polyline = routePolyline(shown);
        drawable(polyline, pathing === "orthogonal");
        expect(polyline[0]).toEqual(heel("F", shown.sourceSide, shown.sourceRatio, many));
        expect(polyline.at(-1)).toEqual(heel("D", shown.targetSide, shown.targetRatio, many));

        const result = await repair(saved, "many_to_many");
        expect(result.kind).toBe("success");
        if (result.kind !== "success") continue;
        expect(result.positions).toEqual({ F: { x: 0, y: 0 }, D: { x: 228, y: 0 } });
        const route = result.routes.J;
        drawable(route.points, pathing === "orthogonal");
        // The canvas stores the repaired docking and bends; the renderer then
        // draws exactly the route the worker validated.
        const stored = display({ ...saved, sourceSide: route.sourceSide, targetSide: route.targetSide,
          sourceRatio: route.sourceRatio, targetRatio: route.targetRatio,
          waypoints: route.waypoints, routeMode: route.routeMode }, "many_to_many");
        expect(routePolyline(stored.route)).toEqual(route.points);
      }
    }

    for (const pathing of ["orthogonal", "straight"] as const) {
      for (const ratio of [{ sourceRatio: 0.5 }, { targetRatio: 0.5 }]) {
        const partial: PersistedEdgeLayout = { sourceSide: "right", targetSide: "left", ...ratio,
          locked: false, pathing, routeMode: "manual", waypoints: [] };
        const result = await repair(partial, "many_to_many");
        expect(result.kind).toBe("success");
        expect(result.positions).toEqual({ F: { x: 0, y: 0 }, D: { x: 228, y: 0 } });
        expect(result.routes.J.routeMode).toBe("auto");
        drawable(result.routes.J.points, pathing === "orthogonal");
        expect(routePolyline(display(partial, "many_to_many").route)).toEqual(result.routes.J.points);
      }
    }

    // Many-to-one leaves a 6 px leg between the heels: the saved route stays.
    const manual: PersistedEdgeLayout = { sourceSide: "right", targetSide: "left", sourceRatio: 0.5,
      targetRatio: 0.5, locked: false, pathing: "orthogonal", routeMode: "manual", waypoints: [] };
    const direct = [{ x: 214, y: 80 }, { x: 220, y: 80 }];
    expect(routePolyline(display(manual, "many_to_one").route)).toEqual(direct);
    const kept = await repair(manual, "many_to_one");
    expect(kept.positions).toEqual({ F: { x: 0, y: 0 }, D: { x: 228, y: 0 } });
    expect(kept.routes.J).toMatchObject({ routeMode: "manual", sourceSide: "right", targetSide: "left", points: direct });

    cards.set("D", { x: 400, y: 0, width: 200, height: 160 });
    // Bug-18945: both attachments are chosen, and moving one leaves a straight
    // leg diagonal. The bends are completed; the attachments and manual intent stay.
    for (const reverse of [false, true]) {
      if (reverse) [join.source, join.target] = [join.target, join.source];
      const fact = { side: "right", ratio: 0.25 } as const, dim = { side: "left", ratio: 0.5 } as const;
      const [from, to] = reverse ? [dim, fact] : [fact, dim];
      const complete: PersistedEdgeLayout = { sourceSide: from.side, sourceRatio: from.ratio,
        targetSide: to.side, targetRatio: to.ratio, pathing: "orthogonal", routeMode: "manual", waypoints: [] };
      const cardinality = reverse ? "one_to_many" : "many_to_one";
      const points = routePolyline(display(complete, cardinality).route);
      drawable(points, true);
      expect(points.at(reverse ? -1 : 0)).toEqual({ x: 214, y: 40 });
      expect(points.at(reverse ? 0 : -1)).toEqual({ x: 392, y: 80 });
      const result = await repair(complete, cardinality);
      expect(result.kind).toBe("success");
      expect(result.routes.J).toMatchObject({ sourceSide: from.side, sourceRatio: from.ratio,
        targetSide: to.side, targetRatio: to.ratio, routeMode: "manual", points });
      if (reverse) [join.source, join.target] = [join.target, join.source];
    }
    for (const reverse of [false, true]) {
      const authored = reverse ? { targetSide: "right", targetRatio: 0.25 } as const
        : { sourceSide: "right", sourceRatio: 0.25 } as const;
      const cardinality = reverse ? "one_to_many" : "many_to_one";
      if (reverse) [join.source, join.target] = [join.target, join.source];
      const consumed = { x: 214, y: 80 }, survivor = { x: 300, y: 150 };
      for (const mode of [{ routeMode: "manual" }, {}] as const) {
        const saved: PersistedEdgeLayout = {
          ...mode, locked: false, pathing: "straight",
          sourceSide: reverse ? "left" : "right", targetSide: reverse ? "right" : "left",
          sourceRatio: 0.5, targetRatio: 0.5,
          waypoints: reverse ? [survivor, consumed] : [consumed, survivor],
        };
        expect(display(saved, cardinality, "uml").route.waypoints).toEqual(saved.waypoints);
        const shown = display(saved, cardinality);
        expect(shown.route.waypoints).toEqual([survivor]);
        const result = await repair(saved, cardinality);
        expect(result.kind).toBe("success");
        expect(result.routes.J).toMatchObject({ routeMode: "manual", points: routePolyline(shown.route) });
        const frozen = applyRouteLock({
          current: saved, locked: true, capture: shown.route, resolvedPathing: shown.pathMode,
          routeMode: shown.routeMode, parallelOffset: 0,
        });
        expect(frozen.waypoints).toEqual([survivor]);
        expect(routePolyline(display(frozen, cardinality).route)).toEqual(result.routes.J.points);
      }
      for (const blocked of [false, true]) {
        if (blocked) cards.set("block", { x: 250, y: 100, width: 80, height: 60 });
        const bends = [{ x: 214, y: 120 }, { x: 300, y: 120 }, { x: 300, y: 80 }];
        const partial: PersistedEdgeLayout = { ...authored, pathing: "orthogonal", routeMode: "manual",
          locked: false, waypoints: reverse ? bends.reverse() : bends };
        const points = routePolyline(display(partial, cardinality).route);
        drawable(points, true);
        expect(points.at(reverse ? -1 : 0)).toEqual({ x: 214, y: 40 });
        if (blocked) expect(points).not.toContainEqual({ x: 300, y: 120 });
        else expect(points).toContainEqual({ x: 300, y: 120 });
        const result = await repair(partial, cardinality);
        expect(result.kind).toBe("success");
        expect(result.routes.J).toMatchObject({ ...authored, routeMode: "manual", points });
        cards.delete("block");
      }
      if (reverse) [join.source, join.target] = [join.target, join.source];
    }

    // The shortest unconstrained path would move the authored end off the short card.
    for (const reverse of [false, true]) {
      cards.set("F", { x: 0, y: 420, width: 200, height: 160 });
      cards.set("D", { x: 228, y: 0, width: 200, height: 1000 });
      if (reverse) [join.source, join.target] = [join.target, join.source];
      const authored = reverse ? { targetSide: "right", targetRatio: 0.5 } as const
        : { sourceSide: "right", sourceRatio: 0.5 } as const;
      const partial: PersistedEdgeLayout = { ...authored, pathing: "orthogonal", routeMode: "manual", waypoints: [] };
      const shown = display(partial, "many_to_many").route;
      expect(shown).toMatchObject(authored);
      const result = await repair(partial, "many_to_many");
      expect(result.routes.J).toMatchObject({ ...authored, routeMode: "manual", points: routePolyline(shown) });
      drawable(result.routes.J.points, true);
    }
  }, 60000);

  it("keeps a locked route's frozen offset when another parallel join appears", async () => {
    const a = node("a", 0, 0, 200, 100), b = node("b", 500, 0, 200, 100);
    const frozen = edge("locked", a, b, { sourceSide: "right", targetSide: "left",
      sourceRatio: 0.5, targetRatio: 0.5, locked: true, lockedParallelOffset: 0,
      offsetIndex: 0, totalEdges: 2 });
    const result = await computeLayout(snapshot([a, b], [frozen, edge("new", a, b,
      { offsetIndex: 1, totalEdges: 2 })]), "reroute-links");
    expect(result.routes.locked.points).toEqual([{ x: 214, y: 50 }, { x: 492, y: 50 }]);
    expect(result.positions.a).toEqual({ x: 0, y: 0 });
    expect(result.positions.b).toEqual({ x: 500, y: 0 });
  });

  it("makes Normal and Dense visibly different in the radial preset", async () => {
    const input = starFixture();
    input.options = { preset: "radial", direction: "DOWN", spacing: "normal" };
    const normal = await computeLayout(input, "arrange-all");
    const dense = await computeLayout({ ...input, options: { ...input.options, spacing: "dense" } }, "arrange-all");
    expect(dense.positions).not.toEqual(normal.positions);
    expect(dense.metrics.nodeOverlapCount).toBe(0);
  });
});

describe("Arrange with shared dimensions and fixed cards", () => {
  it.each(["hierarchical", "compact", "radial"] as const)("routes shared and private dimensions in %s", async (preset) => {
    const facts = Array.from({ length: 4 }, (_, i) => node(`f${i}`, 0, 0, 240, 160, { tableType: "fact" }));
    const shared = Array.from({ length: 3 }, (_, i) => node(`s${i}`, 0, 0, 210, 160));
    const nodes = [...facts, ...shared];
    const edges = facts.flatMap((fact) => {
      const own = Array.from({ length: 6 }, (_, i) => node(`${fact.id}-${i}`, 0, 0, 210, 160));
      nodes.push(...own);
      return [...shared, ...own].map((dim) => edge(fact.id + dim.id, fact, dim));
    });
    const result = await computeLayout(snapshot(nodes, edges, {
      options: { preset, direction: "RIGHT", spacing: "normal" },
    }), "arrange-all");
    expect(result.metrics.nodeOverlapCount).toBe(0);
    expect(Object.keys(result.routes)).toHaveLength(edges.length);
  });

  it.each(["arrange-all", "arrange-selected"] as const)("keeps close fixed cards in place during %s", async (operation) => {
    const pinned = operation === "arrange-all";
    const fixed = [0, 210].map((x) => node(String(x), x, 0, 200, 160, { pinned }));
    const moving = node("moving", 0, 0, 200, 160, { selected: true });
    const result = await computeLayout(snapshot([...fixed, moving], [edge("join", fixed[0], moving)]), operation);
    for (const card of fixed) {
      expect(result.positions[card.id]).toEqual({ x: card.x, y: card.y });
      expect(rectsOverlap(card, { ...moving, ...result.positions.moving })).toBe(false);
    }
  });

  it("separates movable cards around a central pin when the whole block cannot shift clear", async () => {
    const pin = node("pin", 0, 0, 420, 640, { pinned: true });
    const free = Array.from({ length: 121 }, (_, i) => node(String(i), 0, 0, 420, 640));
    const result = await computeLayout(snapshot([pin, ...free], []), "arrange-all");
    expect(result.positions.pin).toEqual({ x: 0, y: 0 });
    for (const card of free) {
      expect(rectsOverlap(pin, { ...card, ...result.positions[card.id] })).toBe(false);
    }
    expect(result.metrics.nodeOverlapCount).toBe(0);
  });

  it.each(["orthogonal", "straight", "mixed"] as const)("keeps %s joins flowing through fact layers", async (mode) => {
    const f = node("F", 0, 0, 200, 160, { tableType: "fact" });
    const a = node("A", 0, 0, 200, 160), b = node("B", 0, 0, 200, 160);
    const chain = snapshot([f, a, b], [edge("FA", f, a), edge("AB", a, b)]);
    for (const input of [chain, starFixture()]) {
      input.edges.forEach((join, index) => {
        join.pathMode = mode === "mixed" ? (index % 2 ? "orthogonal" : "straight") : mode;
      });
      for (const preset of ["hierarchical", "compact"] as const) {
        for (const direction of ["DOWN", "RIGHT"] as const) {
          const result = await computeLayout({ ...input, options: { preset, direction, spacing: "normal" } }, "arrange-all");
          expect(result.metrics.nodeOverlapCount).toBe(0);
          const axis = direction === "DOWN" ? "y" : "x";
          for (const join of input.edges) {
            expect(result.routes[join.id].pathMode).toBe(join.pathMode);
            expect(result.positions[join.target][axis]).toBeGreaterThan(result.positions[join.source][axis]);
          }
        }
      }
    }
  });

  it.each([false, true])("applies preset and flow to a single fact with snowflake depth %s", async (snowflake) => {
    const input = starFixture();
    if (snowflake) {
      for (const parent of input.nodes.slice(1)) {
        const child = node(parent.id + "-child", 0, 0, 200, 160);
        input.nodes.push(child);
        input.edges.push(edge(child.id, parent, child));
      }
    }
    const layouts = new Set<string>();
    for (const preset of ["hierarchical", "compact", "radial"] as const) {
      for (const direction of (preset === "radial" ? ["DOWN"] as const : ["DOWN", "RIGHT"] as const)) {
        const result = await computeLayout({ ...input, options: { preset, direction, spacing: "normal" } }, "arrange-all");
        const p = result.positions;
        if (preset !== "radial") {
          const axis = direction === "DOWN" ? "y" : "x";
          for (const join of input.edges) expect(p[join.target][axis]).toBeGreaterThan(p[join.source][axis]);
        }
        layouts.add(JSON.stringify(input.nodes.map((card) => p[card.id])));
      }
    }
    expect(layouts.size).toBe(5);
  });
});
