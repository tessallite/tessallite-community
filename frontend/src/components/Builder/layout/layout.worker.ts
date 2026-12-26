import config from "./config.json";
import {
  defaultOptions,
  compactPlacement,
  joinedGapPenalty,
  layoutCompactGroups,
  layoutRadial,
  metricsForLayout,
  placeBlockAroundOriginal,
  separateRectangles,
  validateLayoutResult,
  validateSnapshot,
} from "./geometry";
import { layoutWithElk, spacingForPreset } from "./elkLayout";
// The movable-table rule lives in its own pure module because the canvas reads
// it too, to decide whether Arrange selected can be offered at all.
import { movableIdsFor } from "./movableSet";
import { routeEdges } from "./routeEdges";
import type {
  LayoutFailure,
  LayoutCheckpoint,
  LayoutNodeSnapshot,
  LayoutOperation,
  LayoutResult,
  LayoutSnapshot,
  LayoutWorkerRequest,
  Point,
} from "./types";
import { failureCodeOf, invalidInput } from "./layoutErrors";

function failure(snapshot: LayoutSnapshot, code: LayoutFailure["code"], message: string): LayoutFailure {
  return { kind: "failure", scope: snapshot.scope, revision: snapshot.revision, code, message };
}

function currentPositions(nodes: LayoutNodeSnapshot[]): Record<string, Point> {
  return Object.fromEntries(nodes.map((node) => [node.id, { x: node.x, y: node.y }]));
}

export interface LayoutExecution {
  now?: () => number;
  onCheckpoint?: (result: LayoutResult) => void;
}

/**
 * One layout batch. Position ownership is explicit per operation:
 *   - `reroute-links` never changes a table coordinate (R05), so it skips
 *     placement and separation entirely, and route validation does not assert
 *     card non-overlap because the operation does not own the cards.
 *   - `arrange-all` / `arrange-selected` move only their movable set; every
 *     other card is an immovable separation obstacle (R04).
 */
export async function computeLayout(
  snapshot: LayoutSnapshot,
  operation: LayoutOperation,
  execution: LayoutExecution = {},
): Promise<LayoutResult> {
  const now = execution.now ?? (() => performance.now());
  const started = now();
  const elapsed = () => now() - started;
  const expired = () => elapsed() >= config.worker.timeoutMs;
  const firstBudget = config.worker.timeoutMs * config.worker.firstCandidateBudgetFraction;
  validateSnapshot(snapshot);

  const options = defaultOptions(snapshot.options);
  const nodeGap = Number(options.spacing === "dense" ? config.routing.denseNodeGap : config.routing.nodeGap);
  const movableIds = movableIdsFor(snapshot.nodes, snapshot.edges, operation);
  // `reroute-links` and `repair-routes` never own table coordinates (R05):
  // they skip placement and separation entirely, and route validation does not
  // assert card non-overlap because the operation does not own the cards.
  const ownsPositions = operation !== "reroute-links" && operation !== "repair-routes";
  // `repair-routes` recomputes only engine-generated auto routes after a card
  // move/resize; user-authored manual geometry stays put (F05).
  const retainManual = operation === "repair-routes";

  if (operation === "arrange-selected" && movableIds.size === 0) {
    throw invalidInput("select at least one movable table before arranging the selection");
  }

  const original = currentPositions(snapshot.nodes);
  const movableNodes = snapshot.nodes.filter((node) => movableIds.has(node.id));
  // Cards this operation may not move. Their own spacing is the user's
  // placement, so validation and metrics judge only pairs involving a moved card.
  const immovable = new Set(snapshot.nodes.filter((node) => !movableIds.has(node.id)).map((node) => node.id));
  const place = (proposed: Record<string, Point>): Record<string, Point> => {
    // A proposal may overlap its own cards (shared dimensions of several facts
    // can land on one spot). Separate the block internally first, so placing it
    // among the fixed cards never depends on the proposal being disjoint.
    const block = separateRectangles(movableNodes, proposed, new Set(), nodeGap);
    const translated = placeBlockAroundOriginal(movableNodes, block, snapshot.nodes, original,
      nodeGap, Number(config.routing.maxCandidateDistance));
    return separateRectangles(snapshot.nodes, { ...original, ...translated }, immovable, nodeGap);
  };
  // Compare the final positions after fixed-card separation. A shorter route
  // must never beat a candidate that preserves every successive fact layer.
  const layers: string[][][] = [];
  const axis = options.direction === "DOWN" ? "y" : "x";
  const preservesLayers = (positions: Record<string, Point>) => layers.every((group) =>
    group.every((rank, index) => !index || Math.min(...rank.map((id) => positions[id][axis]))
      > Math.max(...group[index - 1].map((id) => positions[id][axis]))));
  let bestPreservesLayers = false;
  let best: LayoutResult | undefined, bestScore = Infinity;
  let firstFailure: unknown;
  /**
   * Evaluate one complete candidate and keep the best.
   *
   * A candidate that fails is recorded and skipped: the next proposal may
   * still succeed, and only when every proposal fails does the batch fail.
   */
  const consider = async (proposal: () => Record<string, Point>): Promise<void> => {
    try {
      const positions = proposal();
      // Leave time to finish and publish the first complete candidate before
      // the client deadline, which includes worker startup and message transit.
      const budget = best ? config.worker.timeoutMs : firstBudget;
      const routes = await routeEdges(snapshot.nodes, snapshot.edges, positions,
        retainManual, options.straightAnchors, () => elapsed() >= budget);
      validateLayoutResult(snapshot, positions, routes, nodeGap, ownsPositions, false, immovable);
      const metrics = metricsForLayout(snapshot.nodes, snapshot.edges, positions, routes, now() - started, nodeGap, immovable);
      const byId = new Map(snapshot.nodes.map((node) => [node.id, node]));
      const directionPenalty = options.preset === "radial" ? 0 : snapshot.edges.reduce((sum, edge) => {
        const source = byId.get(edge.source)!, target = byId.get(edge.target)!;
        const a = positions[source.id], b = positions[target.id];
        const dx = b.x + target.width / 2 - a.x - source.width / 2;
        const dy = b.y + target.height / 2 - a.y - source.height / 2;
        const along = options.direction === "DOWN" ? dy : dx;
        const across = Math.abs(options.direction === "DOWN" ? dx : dy);
        return sum + Math.max(0, across - along) / Math.max(source.width, target.width);
      }, 0);
      // Coherent, complete candidates only. Interference is best effort; identities,
      // ownership, finite geometry, locks and route shape remain hard invariants.
      const score = metrics.throughNodeSegmentCount * 1e12
        + joinedGapPenalty(snapshot.nodes, snapshot.edges, positions) * 1e7
        + metrics.edgeCrossingCount * 1e5 + directionPenalty * 1e4
        + metrics.totalBends * 1000 + metrics.totalLength;
      const ordered = preservesLayers(positions);
      if (!best || (ordered !== bestPreservesLayers ? ordered : score < bestScore)) {
        bestPreservesLayers = ordered;
        bestScore = score;
        best = { kind: "success", scope: snapshot.scope, revision: snapshot.revision, positions, routes, options, metrics };
        execution.onCheckpoint?.(best);
      }
    } catch (error) {
      firstFailure ??= error;
    }
  };
  const finish = (): LayoutResult => {
    if (!best) throw firstFailure;
    best.metrics.elapsedMs = now() - started;
    return best;
  };

  if (!ownsPositions || !movableIds.size) {
    await consider(() => original);
    return finish();
  }
  // A grid or independent-axis compaction can move the fact outside its
  // dimensions. Even the first checkpoint must honour the selected preset.
  const { preset } = options;
  if (preset === "radial") {
    await consider(() => place(layoutRadial(snapshot.nodes, snapshot.edges, movableIds, nodeGap)));
    return finish();
  }

  await consider(() => place(layoutCompactGroups(
    snapshot.nodes, snapshot.edges, movableIds, nodeGap, options.direction, preset, layers,
  )));
  if (expired()) return finish();

  // Compaction can move a child back onto its parent's rank. For one fact,
  // the constructive ranks already implement the requested flow and wrapping.
  // Also avoid starting an uninterruptible engine after the first budget.
  const singleFact = movableNodes.filter((node) => node.tableType === "fact").length === 1;
  if (best && (elapsed() >= firstBudget || (singleFact && layers.length && bestPreservesLayers))) return finish();

  // The preset engine's own proposal, compacted and as returned.
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    const spacing = spacingForPreset(options.preset, options.spacing);
    const proposal = await Promise.race([
      layoutWithElk(snapshot, movableIds, { ...spacing, direction: options.direction }).then((out) => out.positions),
      new Promise<undefined>((resolve) => { timer = setTimeout(resolve, Math.max(0, Number(config.worker.timeoutMs) - (now() - started))); }),
    ]);
    if (proposal && !expired()) {
      await consider(() => place(compactPlacement(movableNodes, proposal, nodeGap)));
      if (!expired()) await consider(() => place(proposal));
    }
  } catch (error) {
    firstFailure ??= error;
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
  return finish();
}

function post(response: LayoutResult | LayoutFailure | LayoutCheckpoint): void {
  const scope = globalThis as unknown as { postMessage(message: LayoutResult | LayoutFailure | LayoutCheckpoint): void };
  scope.postMessage(response);
}

const workerScope = globalThis as unknown as {
  onmessage: ((event: MessageEvent<LayoutWorkerRequest>) => void) | null;
};

workerScope.onmessage = (event: MessageEvent<LayoutWorkerRequest>) => {
  const message = event.data;
  void computeLayout(message.snapshot, message.operation, {
    onCheckpoint: (result) => post({ kind: "checkpoint", requestId: message.requestId, result }),
  })
    .then(post)
    .catch((error: unknown) => {
      // The code is established where the rejection is established, not
      // recovered here from an English message. Anything that still arrives
      // unclassified stays `unknown`, and the canvas must treat `unknown` as
      // "the engine failed", never as "the edit is safe to keep".
      post(failure(message.snapshot, failureCodeOf(error), error instanceof Error ? error.message : String(error)));
    });
};
