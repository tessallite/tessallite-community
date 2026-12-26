import { describe, expect, it, vi, beforeEach } from "vitest";
import { CanvasHistoryContext, captureHistoryVisit, useBuilderHistory, useHistoryVisit } from "./useHistoryVisit";
import { useKpiAvailability } from "./useKpiAvailability";
import { restoreModelDraft } from "./modelCacheInvalidation";
import { recordCreate, recordDelete, recordUpdate } from "./emitDrawerHistory";
import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import type { Node } from "reactflow";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const joinsCreateMock = vi.fn();
const joinsDeleteMock = vi.fn();
const tablesUpdateMock = vi.fn();

// Bug-8227: the command-replay registry imports all drawer-entity APIs.
// vi.mock is hoisted, so the mock objects must be created via vi.hoisted to be
// referenceable both inside the factory and in the tests below.
const {
  measuresApiMock,
  dimensionsApiMock,
  hierarchiesApiMock,
  personasApiMock,
  kpisApiMock,
  namedSetsApiMock,
  namedQueriesApiMock,
  pocketsApiMock,
  rowSecurityApiMock,
  parametersApiMock,
  glossaryApiMock,
  calendarApiMock,
  userDefinedAttributesApiMock,
} = vi.hoisted(() => {
  const makeEntityMock = () => ({
    create: vi.fn(async () => ({ id: "new-id" })),
    update: vi.fn(async () => ({ id: "existing-id" })),
    delete: vi.fn(async () => ({})),
    updateDrillThroughSet: vi.fn(async () => ({ id: "drill-id" })),
    resetDrillThroughSet: vi.fn(async () => ({})),
    setPolicy: vi.fn(async () => ({ id: "policy-id" })),
    updateCompound: vi.fn(async () => ({ id: "pocket-id" })),
  });
  const hierarchiesApiMock = makeEntityMock();
  // Bug-8314: the hierarchy command adapter replays drill levels after a
  // header re-create through hierarchiesApi.createLevel.
  hierarchiesApiMock.createLevel = vi.fn(async () => ({ id: "level-new" }));
  return {
    measuresApiMock: makeEntityMock(),
    dimensionsApiMock: makeEntityMock(),
    hierarchiesApiMock,
    personasApiMock: makeEntityMock(),
    kpisApiMock: { ...makeEntityMock(), deleteWithHistory: vi.fn(), list: vi.fn(), evaluateAdhoc: vi.fn() },
    namedSetsApiMock: {
      ...makeEntityMock(),
      deleteForUndo: vi.fn(async () => ({ recovery_token: "second-delete" })),
      restoreDeleted: vi.fn(async () => ({ id: "list" })),
    },
    namedQueriesApiMock: makeEntityMock(),
    pocketsApiMock: makeEntityMock(),
    rowSecurityApiMock: makeEntityMock(),
    parametersApiMock: makeEntityMock(),
    glossaryApiMock: makeEntityMock(),
    calendarApiMock: {
      associate: vi.fn(),
      replayAssociation: vi.fn(),
      create: vi.fn(async () => ({ id: "calendar-id" })),
      bind: vi.fn(async () => ({ id: "calendar-id" })),
      autoCreate: vi.fn(async () => ({ id: "calendar-id" })),
      undoAutoCreate: vi.fn(async () => undefined),
      update: vi.fn(async () => ({ id: "calendar-id" })),
      deleteForUndo: vi.fn(async () => ({ recovery_token: "next-unregister" })),
      restoreDeleted: vi.fn(async () => ({ id: "calendar-id" })),
    },
    userDefinedAttributesApiMock: makeEntityMock(),
  };
});

vi.mock("../../api/client", () => ({
  joinsApi: {
    create: (...args: unknown[]) => joinsCreateMock(...args),
    delete: (...args: unknown[]) => joinsDeleteMock(...args),
  },
  modelTablesApi: {
    update: (...args: unknown[]) => tablesUpdateMock(...args),
  },
  measuresApi: measuresApiMock,
  dimensionsApi: dimensionsApiMock,
  hierarchiesApi: hierarchiesApiMock,
  personasApi: personasApiMock,
  kpisApi: kpisApiMock,
  namedSetsApi: namedSetsApiMock,
  namedQueriesApi: namedQueriesApiMock,
  pocketsApi: pocketsApiMock,
  rowSecurityApi: rowSecurityApiMock,
  parametersApi: parametersApiMock,
  glossaryApi: glossaryApiMock,
  calendarApi: calendarApiMock,
  userDefinedAttributesApi: userDefinedAttributesApiMock,
}));

import { useCanvasHistory, ENTITY_QUERY_KEYS, type NodePositions, type HistoryAction } from "./useCanvasHistory";
import { useModelEditorStore } from "../../store/useModelEditorStore";
import { ConfirmProvider } from "../Confirm";
import { NAMED_SETS_QUERY_KEY_PREFIX } from "../Panels/NamedSetsPanel";
import { NAMED_QUERIES_QUERY_KEY_PREFIX } from "../Panels/NamedQueryEditor";
import { deployedNamedObjectsKey } from "../../api/hooks";

function makeNodes(): Node[] {
  return [
    { id: "A", position: { x: 0, y: 0 }, data: {} },
    { id: "B", position: { x: 100, y: 100 }, data: {} },
  ];
}

function positions(nodes: Node[]): NodePositions {
  const out: NodePositions = {};
  for (const n of nodes) out[n.id] = { x: n.position.x, y: n.position.y };
  return out;
}

function setup(
  onApplyMove = vi.fn(),
  onApplyEdges = vi.fn(),
  onError = vi.fn(),
  onApplyTables = vi.fn(),
  // A provider the hook runs inside (the confirm dialog, where a test needs it).
  wrapper?: React.ComponentType<{ children: React.ReactNode }>,
) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = renderHook(() => {
    const [nodes, setNodes] = useState<Node[]>(makeNodes());
    const history = useCanvasHistory(
      nodes,
      setNodes,
      "p1",
      "m1",
      qc,
      onApplyMove,
      onApplyEdges,
      onApplyTables,
      onError,
    );
    return { nodes, setNodes, history };
  }, wrapper ? { wrapper } : undefined);
  return { view, onApplyMove, onApplyEdges, onApplyTables, onError, qc };
}

/** Simulate one complete drag gesture: capture, move, commit. */
function drag(
  view: ReturnType<typeof setup>["view"],
  nodeId: string,
  to: { x: number; y: number },
) {
  act(() => {
    view.result.current.history.beginMove();
  });
  act(() => {
    view.result.current.setNodes((ns) =>
      ns.map((n) => (n.id === nodeId ? { ...n, position: to } : n)),
    );
  });
  act(() => {
    view.result.current.history.endMove(positions(view.result.current.nodes));
  });
}

describe("useCanvasHistory — move gestures (F-026-02)", () => {
  beforeEach(() => {
    joinsCreateMock.mockReset();
    joinsDeleteMock.mockReset();
    tablesUpdateMock.mockReset();
  });

  it("the very first drag is immediately undoable", () => {
    const { view } = setup();
    expect(view.result.current.history.canUndo).toBe(false);

    drag(view, "A", { x: 50, y: 60 });

    expect(view.result.current.history.canUndo).toBe(true);
  });

  it("undo restores the pre-drag position and persists it; redo restores the move", async () => {
    const { view, onApplyMove } = setup();
    drag(view, "A", { x: 50, y: 60 });

    await act(async () => {
      await view.result.current.history.undo();
    });
    expect(positions(view.result.current.nodes)).toEqual({
      A: { x: 0, y: 0 },
      B: { x: 100, y: 100 },
    });
    // The undone position must flow through the layout-persistence path.
    expect(onApplyMove).toHaveBeenCalledWith({ A: { x: 0, y: 0 } });
    expect(view.result.current.history.canRedo).toBe(true);

    await act(async () => {
      await view.result.current.history.redo();
    });
    expect(positions(view.result.current.nodes)).toEqual({
      A: { x: 50, y: 60 },
      B: { x: 100, y: 100 },
    });
    expect(onApplyMove).toHaveBeenCalledWith({ A: { x: 50, y: 60 } });
  });

  it("two consecutive drags are two distinct undo entries, undone newest-first", async () => {
    const { view } = setup();
    drag(view, "A", { x: 50, y: 60 });
    drag(view, "B", { x: 300, y: 310 });

    await act(async () => {
      await view.result.current.history.undo();
    });
    // Only the second gesture (B) is reverted.
    expect(positions(view.result.current.nodes)).toEqual({
      A: { x: 50, y: 60 },
      B: { x: 100, y: 100 },
    });

    await act(async () => {
      await view.result.current.history.undo();
    });
    expect(positions(view.result.current.nodes)).toEqual({
      A: { x: 0, y: 0 },
      B: { x: 100, y: 100 },
    });
    expect(view.result.current.history.canUndo).toBe(false);
  });

  it("a gesture without movement records nothing", () => {
    const { view } = setup();
    act(() => {
      view.result.current.history.beginMove();
    });
    act(() => {
      view.result.current.history.endMove(positions(view.result.current.nodes));
    });
    expect(view.result.current.history.canUndo).toBe(false);
  });

  it("move entries store only the nodes that changed", async () => {
    const { view, onApplyMove } = setup();
    drag(view, "A", { x: 5, y: 5 });
    await act(async () => {
      await view.result.current.history.undo();
    });
    // B never moved, so undo must not touch (or persist) it.
    expect(onApplyMove).toHaveBeenCalledTimes(1);
    expect(Object.keys(onApplyMove.mock.calls[0][0])).toEqual(["A"]);
  });
});

describe("useCanvasHistory — redraw restores edge routing (F-026-11 / LOW-2)", () => {
  beforeEach(() => {
    joinsCreateMock.mockReset();
    joinsDeleteMock.mockReset();
    tablesUpdateMock.mockReset();
  });

  it("undo of a layout redraw restores the manual edge waypoints the redraw cleared", async () => {
    const { view, onApplyEdges } = setup();
    // A modeller hand-routed an edge (waypoints saved), then ran a preset
    // redraw which clears waypoints and overwrites anchors.
    const beforeEdges = {
      e1: { waypoints: [{ x: 40, y: 40 }], pathing: "orthogonal" as const },
    };
    const afterEdges = {
      e1: { sourceSide: "right", targetSide: "left", sourceRatio: 0.5, targetRatio: 0.5 },
    };

    act(() => {
      // handleRedrawLayout records one move entry carrying the edge snapshots.
      view.result.current.history.recordMove(
        { A: { x: 0, y: 0 } },
        { A: { x: 200, y: 200 } },
        { before: beforeEdges, after: afterEdges },
      );
    });
    expect(view.result.current.history.canUndo).toBe(true);

    await act(async () => {
      await view.result.current.history.undo();
    });
    // Undo must hand the BEFORE edge layout (with the waypoints) back to the
    // canvas — not just the table positions.
    expect(onApplyEdges).toHaveBeenCalledWith(beforeEdges);

    onApplyEdges.mockClear();
    await act(async () => {
      await view.result.current.history.redo();
    });
    // Redo re-applies the AFTER (redrawn) edge layout.
    expect(onApplyEdges).toHaveBeenCalledWith(afterEdges);
  });

  it("a redraw that moves no table but rewrites edges is still recorded as one undo step", () => {
    const { view } = setup();
    act(() => {
      view.result.current.history.recordMove(
        { A: { x: 0, y: 0 } },
        { A: { x: 0, y: 0 } }, // tables unchanged
        {
          before: { e1: { waypoints: [{ x: 1, y: 1 }] } },
          after: { e1: {} },
        },
      );
    });
    expect(view.result.current.history.canUndo).toBe(true);
  });

  it("undo of a pin restores the table layout, which a position map cannot carry", async () => {
    // A pin changes no coordinate, so without the table snapshot the entry
    // would either not be recorded at all or would undo nothing.
    const onApplyTables = vi.fn();
    const { view } = setup(vi.fn(), vi.fn(), vi.fn(), onApplyTables);
    const beforeTables = { A: { x: 0, y: 0 } };
    const afterTables = { A: { x: 0, y: 0, pinned: true } };

    act(() => {
      view.result.current.history.recordMove(
        { A: { x: 0, y: 0 } },
        { A: { x: 0, y: 0 } },
        undefined,
        { before: beforeTables, after: afterTables },
      );
    });
    expect(view.result.current.history.canUndo).toBe(true);

    await act(async () => {
      await view.result.current.history.undo();
    });
    expect(onApplyTables).toHaveBeenCalledWith(beforeTables);

    onApplyTables.mockClear();
    await act(async () => {
      await view.result.current.history.redo();
    });
    expect(onApplyTables).toHaveBeenCalledWith(afterTables);
  });

  it("a plain drag with no table snapshot never invokes the table-restore path", async () => {
    const onApplyTables = vi.fn();
    const { view } = setup(vi.fn(), vi.fn(), vi.fn(), onApplyTables);
    drag(view, "A", { x: 9, y: 9 });
    await act(async () => {
      await view.result.current.history.undo();
    });
    expect(onApplyTables).not.toHaveBeenCalled();
  });

  it("a plain drag with no edge snapshot never invokes the edge-restore path", async () => {
    const { view, onApplyEdges } = setup();
    drag(view, "A", { x: 9, y: 9 });
    await act(async () => {
      await view.result.current.history.undo();
    });
    expect(onApplyEdges).not.toHaveBeenCalled();
  });
});

// Bug-7634: verify that navigating from model A to model B clears the
// undo/redo stacks so A's history cannot corrupt B's canvas_layout.
describe("useCanvasHistory — model change resets stacks (Bug-7634)", () => {
  beforeEach(() => {
    joinsCreateMock.mockReset();
    joinsDeleteMock.mockReset();
    tablesUpdateMock.mockReset();
  });

  function setupWithModelSwitch(onApplyMove = vi.fn()) {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = renderHook(
      ({ modelId }: { modelId: string }) => {
        const [nodes, setNodes] = useState<Node[]>(makeNodes());
        const history = useCanvasHistory(
          nodes,
          setNodes,
          "p1",
          modelId,
          qc,
          onApplyMove,
        );
        return { nodes, setNodes, history };
      },
      { initialProps: { modelId: "m1" } },
    );
    return { view, onApplyMove };
  }

  it("clears undo stack when model changes — A's drag cannot be undone on B", () => {
    const { view } = setupWithModelSwitch();

    // Perform a drag on model A (m1)
    act(() => view.result.current.history.beginMove());
    act(() =>
      view.result.current.setNodes((ns) =>
        ns.map((n) => (n.id === "A" ? { ...n, position: { x: 50, y: 60 } } : n)),
      ),
    );
    act(() =>
      view.result.current.history.endMove(positions(view.result.current.nodes)),
    );
    expect(view.result.current.history.canUndo).toBe(true);

    // Navigate to model B (m2)
    view.rerender({ modelId: "m2" });

    // Undo stack should be empty — A's drag must not be undoable in B's context
    expect(view.result.current.history.canUndo).toBe(false);
    expect(view.result.current.history.canRedo).toBe(false);
  });

  it("clears redo stack when model changes — A's redoable action cannot be redone on B", async () => {
    const { view } = setupWithModelSwitch();

    // Drag on model A, then undo it to create a redo entry
    act(() => view.result.current.history.beginMove());
    act(() =>
      view.result.current.setNodes((ns) =>
        ns.map((n) => (n.id === "A" ? { ...n, position: { x: 50, y: 60 } } : n)),
      ),
    );
    act(() =>
      view.result.current.history.endMove(positions(view.result.current.nodes)),
    );
    await act(async () => {
      await view.result.current.history.undo();
    });
    expect(view.result.current.history.canRedo).toBe(true);

    // Navigate to model B
    view.rerender({ modelId: "m2" });

    // Both stacks should be empty
    expect(view.result.current.history.canUndo).toBe(false);
    expect(view.result.current.history.canRedo).toBe(false);
  });

  it("fresh history works correctly on model B after clearing model A state — only B's entry undoes", async () => {
    const { view, onApplyMove } = setupWithModelSwitch();

    // Build up history on model A
    act(() => view.result.current.history.beginMove());
    act(() =>
      view.result.current.setNodes((ns) =>
        ns.map((n) => (n.id === "A" ? { ...n, position: { x: 50, y: 60 } } : n)),
      ),
    );
    act(() =>
      view.result.current.history.endMove(positions(view.result.current.nodes)),
    );

    // Switch to model B
    view.rerender({ modelId: "m2" });

    // New drag on model B should work independently
    act(() => view.result.current.history.beginMove());
    act(() =>
      view.result.current.setNodes((ns) =>
        ns.map((n) => (n.id === "B" ? { ...n, position: { x: 200, y: 200 } } : n)),
      ),
    );
    act(() =>
      view.result.current.history.endMove(positions(view.result.current.nodes)),
    );
    expect(view.result.current.history.canUndo).toBe(true);

    // Undo model B's drag
    onApplyMove.mockClear();
    await act(async () => {
      await view.result.current.history.undo();
    });
    // B was restored — verify the undo applied B's before-position
    expect(onApplyMove).toHaveBeenCalledTimes(1);
    expect(onApplyMove).toHaveBeenCalledWith({ B: { x: 100, y: 100 } });

    // Stack is now empty — model A's history was not carried over
    expect(view.result.current.history.canUndo).toBe(false);
  });

  it("in-flight async undo from model A does not repopulate model B stacks", async () => {
    // Simulate a slow async undo (e.g. join delete) that resolves after
    // the model has changed. The resolved action must not be pushed onto
    // model B's (cleared) redo stack.
    let resolveDelete: () => void;
    const deletePromise = new Promise<void>((r) => { resolveDelete = r; });
    joinsDeleteMock.mockReturnValueOnce(deletePromise);

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const onApplyMove = vi.fn();
    const view = renderHook(
      ({ modelId }: { modelId: string }) => {
        const [nodes, setNodes] = useState<Node[]>(makeNodes());
        const history = useCanvasHistory(
          nodes,
          setNodes,
          "p1",
          modelId,
          qc,
          onApplyMove,
        );
        return { nodes, setNodes, history };
      },
      { initialProps: { modelId: "m1" } },
    );

    // Add a join-delete action to model A's undo stack
    act(() => {
      window.dispatchEvent(
        new CustomEvent("canvas-history-action", {
          detail: {
            visit: captureHistoryVisit(),
            action: {
              type: "deleteLink",
              joinId: "j1",
              createData: {
                left_table_id: "A",
                right_table_id: "B",
                join_type: "inner",
                left_column_name: "id",
                right_column_name: "a_id",
              },
            },
          },
        }),
      );
    });
    expect(view.result.current.history.canUndo).toBe(true);

    // Start the undo (begins the async join recreate)
    let undoPromise: Promise<void>;
    act(() => {
      undoPromise = view.result.current.history.undo();
    });

    // Navigate to model B WHILE the undo is in-flight
    view.rerender({ modelId: "m2" });
    expect(view.result.current.history.canUndo).toBe(false);
    expect(view.result.current.history.canRedo).toBe(false);

    // Now resolve the in-flight delete
    await act(async () => {
      resolveDelete!();
      await undoPromise!;
    });

    // The resolved action must NOT have been pushed onto model B's redo stack
    expect(view.result.current.history.canRedo).toBe(false);
    expect(view.result.current.history.canUndo).toBe(false);
  });
});

describe("useCanvasHistory — distinct operations stay distinct (F-026-02)", () => {
  beforeEach(() => {
    joinsCreateMock.mockReset();
    joinsDeleteMock.mockReset();
    tablesUpdateMock.mockReset();
  });

  it("move + add-join → first undo reverses exactly the join, second exactly the move; redo replays both", async () => {
    const { view } = setup();
    joinsDeleteMock.mockResolvedValue(undefined);
    joinsCreateMock.mockResolvedValue({ id: "j2" });

    // 1) move A
    drag(view, "A", { x: 50, y: 60 });
    // 2) add a join (dispatched by JoinsPanel in production)
    act(() => {
      window.dispatchEvent(
        new CustomEvent("canvas-history-action", {
          detail: {
            visit: captureHistoryVisit(),
            action: {
              type: "addLink",
              joinId: "j1",
              createData: {
                left_table_id: "A",
                right_table_id: "B",
                join_type: "inner",
                left_column_name: "id",
                right_column_name: "a_id",
              },
            },
          },
        }),
      );
    });

    // Undo #1 — reverses ONLY the join add; positions untouched.
    await act(async () => {
      await view.result.current.history.undo();
    });
    expect(joinsDeleteMock).toHaveBeenCalledWith("p1", "m1", "j1");
    expect(positions(view.result.current.nodes).A).toEqual({ x: 50, y: 60 });

    // Undo #2 — reverses ONLY the move.
    await act(async () => {
      await view.result.current.history.undo();
    });
    expect(positions(view.result.current.nodes).A).toEqual({ x: 0, y: 0 });
    expect(joinsDeleteMock).toHaveBeenCalledTimes(1);

    // Redo replays in original order: move first, then join create.
    await act(async () => {
      await view.result.current.history.redo();
    });
    expect(positions(view.result.current.nodes).A).toEqual({ x: 50, y: 60 });
    expect(joinsCreateMock).not.toHaveBeenCalled();

    await act(async () => {
      await view.result.current.history.redo();
    });
    expect(joinsCreateMock).toHaveBeenCalledWith("p1", "m1", {
      left_table_id: "A",
      right_table_id: "B",
      join_type: "inner",
      left_column_name: "id",
      right_column_name: "a_id",
    });
    expect(view.result.current.history.canRedo).toBe(false);
  });
});

// Bug-7408: the window-level Ctrl/Cmd+Z/Y handler must share the same
// editable-target guard as the global shortcut policy — it must NOT fire undo
// while focus is in a SELECT or contenteditable element (the old local guard
// only excluded INPUT/TEXTAREA and hijacked those controls mid-edit).
describe("useCanvasHistory — keyboard undo target guard (Bug-7408)", () => {
  beforeEach(() => {
    joinsCreateMock.mockReset();
    joinsDeleteMock.mockReset();
    tablesUpdateMock.mockReset();
  });

  function pressUndo(target: EventTarget) {
    const ev = new KeyboardEvent("keydown", {
      key: "z",
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    // jsdom KeyboardEvent has a read-only target until dispatched; dispatch
    // from the intended target so event.target is set correctly.
    (target as HTMLElement).dispatchEvent(ev);
  }

  it("does not undo when focus is in a SELECT element", () => {
    const { view } = setup();
    drag(view, "A", { x: 50, y: 60 });
    expect(view.result.current.history.canUndo).toBe(true);

    const select = document.createElement("select");
    document.body.appendChild(select);
    act(() => pressUndo(select));

    // Undo suppressed — the move entry is still on the stack.
    expect(view.result.current.history.canUndo).toBe(true);
    expect(positions(view.result.current.nodes).A).toEqual({ x: 50, y: 60 });
    document.body.removeChild(select);
  });

  it("does not undo when focus is in a contenteditable element", () => {
    const { view } = setup();
    drag(view, "A", { x: 50, y: 60 });

    const editable = document.createElement("div");
    editable.setAttribute("contenteditable", "true");
    // jsdom does not compute isContentEditable from the attribute, so pin it.
    Object.defineProperty(editable, "isContentEditable", { value: true });
    document.body.appendChild(editable);
    act(() => pressUndo(editable));

    expect(view.result.current.history.canUndo).toBe(true);
    expect(positions(view.result.current.nodes).A).toEqual({ x: 50, y: 60 });
    document.body.removeChild(editable);
  });

  it("undoes when focus is on a non-editable element (canvas surface)", async () => {
    const { view } = setup();
    drag(view, "A", { x: 50, y: 60 });

    const div = document.createElement("div");
    document.body.appendChild(div);
    await act(async () => {
      pressUndo(div);
      // allow the async undo() microtasks to settle
      await Promise.resolve();
    });

    expect(positions(view.result.current.nodes).A).toEqual({ x: 0, y: 0 });
    document.body.removeChild(div);
  });
});

// ---------------------------------------------------------------------------
// Bug-8227 — drawer-edit undo/redo + F-026-02 dirty reconciliation.
// ---------------------------------------------------------------------------

/** Dispatch a drawer-edit command exactly as emitDrawerHistory does. */
function emitCommand(action: unknown) {
  act(() => {
    window.dispatchEvent(
      new CustomEvent("canvas-history-action", { detail: { action, visit: captureHistoryVisit() } }),
    );
  });
}

describe("useCanvasHistory — drawer-edit commands (Bug-8227)", () => {
  beforeEach(() => {
    joinsCreateMock.mockReset();
    joinsCreateMock.mockResolvedValue({ id: "j-recreated" });
    joinsDeleteMock.mockReset();
    for (const m of [measuresApiMock, dimensionsApiMock, hierarchiesApiMock, personasApiMock, kpisApiMock, namedSetsApiMock, namedQueriesApiMock, pocketsApiMock, rowSecurityApiMock, parametersApiMock, glossaryApiMock, userDefinedAttributesApiMock]) {
      m.create.mockClear();
      m.update.mockClear();
      m.delete.mockClear();
    }
    kpisApiMock.deleteWithHistory.mockReset();
    kpisApiMock.evaluateAdhoc.mockReset();
    pocketsApiMock.setPolicy.mockClear();
    pocketsApiMock.updateCompound.mockClear();
    calendarApiMock.bind.mockClear();
    calendarApiMock.autoCreate.mockClear();
    calendarApiMock.undoAutoCreate.mockClear();
    calendarApiMock.update.mockClear();
    calendarApiMock.deleteForUndo.mockClear();
    calendarApiMock.restoreDeleted.mockClear();
    // Reset the editor store to a clean baseline for the open model.
    useModelEditorStore.setState({
      modelId: "m1",
      isDirty: false,
      currentRevision: 0,
      savedRevision: 0,
      lastSavedVersion: 1,
      deployedVersion: 1,
      lastDeployedAt: null,
    });
  });

  it("replays KPI and canvas edits in order across tab changes", async () => {
    const qc = new QueryClient();
    const applyMove = vi.fn();
    let history!: ReturnType<typeof useCanvasHistory>;
    function Canvas() {
      const [nodes, setNodes] = useState<Node[]>(makeNodes());
      history = useCanvasHistory(nodes, setNodes, "p1", "m1", qc, applyMove);
      return null;
    }
    function Builder({ canvas }: { canvas: boolean }) {
      const visit = useHistoryVisit("p1", "m1", false);
      return <CanvasHistoryContext.Provider value={visit}>{canvas && <Canvas />}</CanvasHistoryContext.Provider>;
    }
    const view = render(<Builder canvas />);
    act(() => history.recordMove({ t: { x: 0, y: 1 } }, { t: { x: 4, y: 1 } }));
    view.rerender(<Builder canvas={false} />);
    act(() => {
      useModelEditorStore.getState().markDirty();
      recordUpdate(captureHistoryVisit(), "kpi", "sales", { name: "Old" }, { name: "New" });
    });
    view.rerender(<Builder canvas />);
    await act(async () => history.undo());
    expect(kpisApiMock.update).toHaveBeenCalledWith("p1", "m1", "sales", { name: "Old" }, "replay");
    expect(useModelEditorStore.getState().isDirty).toBe(false);
    await act(async () => history.undo());
    expect(applyMove).toHaveBeenCalledWith({ t: { x: 0, y: 1 } });
    view.rerender(<Builder canvas={false} />);
    view.rerender(<Builder canvas />);
    await act(async () => history.redo());
    await act(async () => history.redo());
    expect(kpisApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "sales", { name: "New" }, "replay");
    expect(useModelEditorStore.getState().isDirty).toBe(true);
  });

  function scopedHistory() {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    const onError = vi.fn();
    const assertAvailable = vi.fn();
    const { result, rerender } = renderHook((group: string) => {
      const [nodes, setNodes] = useState(makeNodes());
      const working = { contextKey: group, ready: true, scope: { factGroupId: group, deployedVersionId: "v1" } };
      const { guardKpiReplay, scopeReady } = useKpiAvailability("p1", "m1", true, working, assertAvailable);
      return { scopeReady, ...useCanvasHistory(nodes, setNodes, "p1", "m1", qc,
        undefined, undefined, undefined, onError, false, guardKpiReplay, working.scope) };
    }, { initialProps: "sales", wrapper: ({ children }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider> });
    const ready = () => waitFor(() => expect(result.current.scopeReady).toBe(true));
    const undo = () => act(async () => result.current.undo());
    const redo = () => act(async () => result.current.redo());
    return { result, rerender, ready, undo, redo, onError, assertAvailable };
  }

  it("keeps a refused composition recovery dirty and uses the fresh snapshot after redo", async () => {
    const { view, onError } = setup();
    const snapshot = (signature: string) => ({
      name: "Score", composition_recovery: { child_ids: ["a", "b"], signature },
    });
    act(() => {
      useModelEditorStore.getState().markDirty();
      recordDelete(captureHistoryVisit(), "kpi", "old", snapshot("first"));
    });
    kpisApiMock.create.mockRejectedValueOnce(new Error("Child reassigned"));
    const undo = () => act(async () => view.result.current.history.undo());
    await undo();
    expect(onError).toHaveBeenCalledOnce();
    expect(view.result.current.history).toMatchObject({ canUndo: true, canRedo: false });
    expect(useModelEditorStore.getState()).toMatchObject({ currentRevision: 1, isDirty: true });
    await undo();
    expect(useModelEditorStore.getState().isDirty).toBe(false);
    kpisApiMock.deleteWithHistory.mockResolvedValueOnce(snapshot("second"));
    await act(async () => view.result.current.history.redo());
    expect(kpisApiMock.deleteWithHistory).toHaveBeenCalledWith("p1", "m1", "new-id", ["a", "b"]);
    await undo();
    expect(kpisApiMock.create).toHaveBeenLastCalledWith("p1", "m1", snapshot("second"), expect.any(Function));
    expect(useModelEditorStore.getState().currentRevision).toBe(0);
  });

  it("rebinds only KPI parent references on both stacks and checks the restored parent", async () => {
    let admitted = false;
    kpisApiMock.list.mockImplementation(async () => [
      { id: "child" }, { id: "other" }, ...(admitted ? [{ id: "new-id" }] : []),
    ]);
    const { ready, undo, redo, rerender } = scopedHistory();
    await ready();
    const linked = { parent_kpi_id: "old", description: "old" };
    const detached = { parent_kpi_id: null, description: "old" };
    act(() => {
      recordUpdate(captureHistoryVisit(), "kpi", "child", { parent_kpi_id: "other" }, linked);
      recordUpdate(captureHistoryVisit(), "kpi", "child", linked, detached);
      recordDelete(captureHistoryVisit(), "kpi", "old", { name: "Parent", expression: "Revenue" });
    });
    await undo();
    await ready();
    await undo();
    expect(kpisApiMock.update).not.toHaveBeenCalled();
    admitted = true;
    rerender("wider");
    await ready();
    await undo();
    const restored = { parent_kpi_id: "new-id", description: "old" };
    expect(kpisApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "child", restored, "replay");
    await ready();
    await undo();
    expect(kpisApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "child", { parent_kpi_id: "other" }, "replay");
    await ready();
    await redo();
    expect(kpisApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "child", restored, "replay");
    await ready();
    await redo();
    expect(kpisApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "child", detached, "replay");
  });

  it("rebinds a child attachment waiting on redo when the parent create is replayed", async () => {
    const { view } = setup();
    act(() => {
      recordCreate(captureHistoryVisit(), "kpi", "old", { name: "Parent" });
      recordUpdate(captureHistoryVisit(), "kpi", "child", { parent_kpi_id: null }, { parent_kpi_id: "old" });
    });
    kpisApiMock.deleteWithHistory.mockResolvedValueOnce({ name: "Parent" });
    for (const action of ["undo", "undo", "redo", "redo"] as const)
      await act(async () => view.result.current.history[action]());
    expect(kpisApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "child", { parent_kpi_id: "new-id" }, "replay");
  });

  it("replays only metadata on a currently admitted child-scored composite", async () => {
    const pending = Promise.withResolvers<unknown[]>();
    const definition = { kpi_type: "composite", expression: null, business_definition: null, direction: "higher_is_better" };
    const before = { ...definition, description: "Before" };
    const after = { ...definition, description: "After" };
    const row = { id: "score", ...after };
    kpisApiMock.list.mockImplementation(async (_p, _m, _persona, _live, scope) =>
      scope.factGroupId === "excluded" ? pending.promise : [row, { id: "a", parent_kpi_id: "score" }, { id: "b", parent_kpi_id: "score" }]);
    const { ready, undo, redo, rerender, result } = scopedHistory();
    await ready();
    act(() => {
      useModelEditorStore.getState().markDirty();
      recordUpdate(captureHistoryVisit(), "kpi", "score", before, after);
    });
    let running!: Promise<void>;
    act(() => { running = result.current.undo(); });
    rerender("excluded");
    await act(async () => running);
    await undo();
    // The governed catalogue withholds the parent when a child is excluded.
    pending.resolve([{ id: "a" }]);
    await ready();
    await undo();
    expect(kpisApiMock.update).not.toHaveBeenCalled();
    expect(useModelEditorStore.getState().currentRevision).toBe(1);
    rerender("sales");
    await ready();
    await undo();
    expect(kpisApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "score", before, "replay");
    expect(useModelEditorStore.getState().isDirty).toBe(false);
    await ready();
    await redo();
    expect(kpisApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "score", after, "replay");
    expect(useModelEditorStore.getState().currentRevision).toBe(1);
    await ready();
    act(() => recordUpdate(captureHistoryVisit(), "kpi", "score", { direction: "lower_is_better" }, after));
    await undo();
    expect(kpisApiMock.update).toHaveBeenCalledTimes(2);
    expect(kpisApiMock.evaluateAdhoc).not.toHaveBeenCalled();
  });

  it("retries KPI changes only under a ready working selection that qualifies the definition", async () => {
    const pending = Promise.withResolvers<unknown[]>();
    kpisApiMock.list.mockImplementation((_p, _m, _persona, _live, scope) => {
      if (scope.factGroupId === "cost") return pending.promise;
      return Promise.resolve([{ id: "k1" }]);
    });
    const { result, rerender, ready, undo, redo, onError, assertAvailable } = scopedHistory();
    await ready();
    act(() => {
      useModelEditorStore.getState().markDirty();
      recordUpdate(captureHistoryVisit(), "kpi", "k1", { expression: "Old" }, { expression: "New" });
    });
    rerender("cost");
    await undo();
    expect(onError).toHaveBeenCalledTimes(1);
    pending.resolve([]);
    await ready();
    await undo();
    expect(kpisApiMock.update).not.toHaveBeenCalled();
    expect(useModelEditorStore.getState().currentRevision).toBe(1);
    rerender("sales");
    const preview = Promise.withResolvers<void>();
    kpisApiMock.evaluateAdhoc.mockReturnValueOnce(preview.promise);
    let running!: Promise<void>;
    act(() => { running = result.current.undo(); });
    expect(kpisApiMock.evaluateAdhoc).toHaveBeenCalledWith("p1", "m1",
      { edit: { kpi_id: "k1", changes: { expression: "Old" } } }, expect.objectContaining({ factGroupId: "sales" }));
    rerender("cost");
    await act(async () => { preview.resolve(); await running; });
    expect(kpisApiMock.update).not.toHaveBeenCalled();
    rerender("sales");
    kpisApiMock.evaluateAdhoc.mockRejectedValueOnce(new Error("Definition unavailable"));
    await undo();
    expect(kpisApiMock.update).not.toHaveBeenCalled();
    await undo();
    expect(kpisApiMock.update).toHaveBeenCalledWith("p1", "m1", "k1", { expression: "Old" }, "replay");
    rerender("cost");
    await ready();
    await redo();
    expect(kpisApiMock.update).toHaveBeenCalledTimes(1);
    expect(useModelEditorStore.getState().isDirty).toBe(false);
    rerender("sales");
    await ready();
    await redo();
    expect(kpisApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "k1", { expression: "New" }, "replay");
    const created = { name: "Revenue", expression: "Revenue", time_dimension_id: "date" };
    kpisApiMock.deleteWithHistory.mockResolvedValueOnce(created);
    act(() => recordCreate(captureHistoryVisit(), "kpi", "k1", created));
    rerender("cost");
    await ready();
    await undo();
    expect(kpisApiMock.deleteWithHistory).not.toHaveBeenCalled();
    rerender("sales");
    await ready();
    await undo();
    expect(kpisApiMock.deleteWithHistory).toHaveBeenCalledTimes(1);
    await ready();
    assertAvailable.mockImplementationOnce(() => { throw new Error("Date unavailable"); });
    await redo();
    expect(kpisApiMock.create).not.toHaveBeenCalled();
    kpisApiMock.evaluateAdhoc.mockRejectedValueOnce(new Error("Unavailable"));
    await redo();
    expect(kpisApiMock.create).not.toHaveBeenCalled();
    await redo();
    expect(kpisApiMock.create).toHaveBeenCalledTimes(1);
  });

  it("keeps both stacks on refusal and drops abandoned commands and late completions after restore", async () => {
    const qc = new QueryClient();
    const applyMove = vi.fn();
    let history!: ReturnType<typeof useCanvasHistory>;
    function Canvas() {
      const [nodes, setNodes] = useState<Node[]>(makeNodes());
      history = useCanvasHistory(nodes, setNodes, "p1", "m1", qc, applyMove);
      return null;
    }
    function Builder({ canvas }: { canvas: boolean }) {
      const visit = useBuilderHistory("p1", "m1", false);
      return <CanvasHistoryContext.Provider value={visit}>{canvas && <Canvas />}</CanvasHistoryContext.Provider>;
    }
    const page = (canvas: boolean) => <QueryClientProvider client={qc}><Builder canvas={canvas} /></QueryClientProvider>;
    const view = render(page(true));
    const old = captureHistoryVisit();
    const lateMove = history.recordMove;
    act(() => {
      history.recordMove({ t: { x: 100, y: 0 } }, { t: { x: 300, y: 0 } });
      useModelEditorStore.getState().markDirty();
      recordUpdate(old, "kpi", "sales", { name: "Old" }, { name: "New" });
      history.recordMove({ t: { x: 300, y: 0 } }, { t: { x: 500, y: 0 } });
    });
    await act(async () => history.undo());
    await act(async () => {
      await expect(restoreModelDraft(qc, "p1", "m1", async () => { throw new Error("refused"); })).rejects.toThrow("refused");
    });
    expect(history.canUndo && history.canRedo).toBe(true);
    expect(useModelEditorStore.getState().isDirty).toBe(true);
    const pending = Promise.withResolvers<{ id: string }>();
    kpisApiMock.update.mockReturnValueOnce(pending.promise);
    let replay!: Promise<void>;
    act(() => { replay = history.undo(); });
    view.rerender(page(false));
    await act(async () => { await restoreModelDraft(qc, "p1", "m1", async () => undefined); });
    await waitFor(() => expect(captureHistoryVisit()).not.toBe(old));
    await act(async () => {
      recordDelete(old, "kpi", "sales", { name: "Old" });
      lateMove({ t: { x: 300, y: 0 } }, { t: { x: 500, y: 0 } });
      pending.resolve({ id: "sales" });
      await replay;
    });
    view.rerender(page(true));
    expect(history.canUndo || history.canRedo).toBe(false);
    await act(async () => { await history.undo(); await history.redo(); });
    expect(kpisApiMock.create).not.toHaveBeenCalled();
    expect(kpisApiMock.update).toHaveBeenCalledTimes(1);
    expect(applyMove).toHaveBeenCalledTimes(1);
    expect(useModelEditorStore.getState()).toMatchObject({ currentRevision: 1, isDirty: false });
  });

  it("keeps an edit that finishes after its visit ended out of the next visit's history", async () => {
    const qc = new QueryClient();
    let history!: ReturnType<typeof useCanvasHistory>;
    function Canvas({ modelId }: { modelId: string }) {
      const [nodes, setNodes] = useState<Node[]>(makeNodes());
      history = useCanvasHistory(nodes, setNodes, "p1", modelId, qc, vi.fn());
      return null;
    }
    function Builder({ modelId, canvas }: { modelId: string; canvas: boolean }) {
      const visit = useHistoryVisit("p1", modelId, false);
      return <CanvasHistoryContext.Provider value={visit}>{canvas && <Canvas modelId={modelId} />}</CanvasHistoryContext.Provider>;
    }
    const finishLate = (startedIn: ReturnType<typeof captureHistoryVisit>) => act(() => {
      recordUpdate(startedIn, "kpi", "sales", { name: "Old" }, { name: "New" });
      recordDelete(startedIn, "kpi", "margin", { name: "margin", expression: "SUM(x)" });
    });
    const expectNothingToUndo = async () => {
      expect(history.canUndo).toBe(false);
      await act(async () => history.undo());
      expect(kpisApiMock.update).not.toHaveBeenCalled();
      expect(kpisApiMock.create).not.toHaveBeenCalled();
      expect(useModelEditorStore.getState().currentRevision).toBe(0);
    };

    // Edits started on model A's KPI tab finish after model B is open.
    const first = render(<Builder modelId="m1" canvas={false} />);
    const startedOnA = captureHistoryVisit();
    first.rerender(<Builder modelId="m2" canvas={false} />);
    finishLate(startedOnA);
    first.rerender(<Builder modelId="m2" canvas />);
    await expectNothingToUndo();
    first.unmount();

    // Reopening the same model is a new visit as well.
    const earlier = render(<Builder modelId="m1" canvas={false} />);
    const startedEarlier = captureHistoryVisit();
    earlier.unmount();
    const reopened = render(<Builder modelId="m1" canvas />);
    finishLate(startedEarlier);
    await expectNothingToUndo();

    finishLate(captureHistoryVisit());
    expect(history.canUndo).toBe(true);
    reopened.unmount();
  });

  it.each([true, false])("keeps existing calendar joins through dimension history (redo creates a join: %s)", async (redoCreates) => {
    const { view } = setup();
    const dimensions = new Set(["dimension"]);
    const joins = new Set(["existing-join", "first-join"]);
    const aliases = new Set(["existing-alias", "first-alias"]);
    const replay = calendarApiMock.replayAssociation;
    replay.mockRejectedValueOnce(new Error("Calendar join is in use"));
    replay.mockImplementation(async (_p, _m, _s, _c, body) => {
      if (body.undo) {
        const { join_id, created_alias_id } = body.undo;
        if (join_id) joins.delete(join_id);
        if (created_alias_id) aliases.delete(created_alias_id);
        dimensions.delete(body.dimension.id);
        return { dimension_id: null };
      }
      dimensions.add("restored-dimension");
      if (redoCreates) {
        joins.add("restored-join");
        aliases.add("restored-alias");
      }
      return {
        dimension_id: "restored-dimension",
        changes: {
          join_id: redoCreates ? "restored-join" : null,
          created_alias_id: redoCreates ? "restored-alias" : null,
          removed_legacy_marker: false,
        },
      };
    });
    act(() => {
      useModelEditorStore.getState().markDirty();
      useModelEditorStore.getState().markDirty();
    });
    emitCommand({
      type: "command",
      entity: "dimension",
      redo: { kind: "create", data: { name: "order_date" } },
      undo: { kind: "delete", id: "dimension" },
      calendarAssociation: {
        sourceId: "source",
        calendarId: "calendar",
        request: { source_column_id: "order-date", create_alias: true, alias: "calendar_for_order" },
        changes: { join_id: "first-join", created_alias_id: "first-alias", removed_legacy_marker: false },
      },
    });

    try {
      await act(async () => { await view.result.current.history.undo(); });
      expect(view.result.current.history.canUndo).toBe(true);
      expect(dimensions).toEqual(new Set(["dimension"]));
      expect(aliases).toEqual(new Set(["existing-alias", "first-alias"]));
      expect(useModelEditorStore.getState().currentRevision).toBe(2);
      expect(dimensionsApiMock.delete).not.toHaveBeenCalled();
      await act(async () => { await view.result.current.history.undo(); });
      expect(dimensions.size).toBe(0);
      expect(joins).toEqual(new Set(["existing-join"]));
      expect(aliases).toEqual(new Set(["existing-alias"]));
      expect(useModelEditorStore.getState().isDirty).toBe(false);

      replay.mockRejectedValueOnce(new Error("Calendar is unavailable"));
      await act(async () => { await view.result.current.history.redo(); });
      expect(view.result.current.history.canRedo).toBe(true);
      expect(dimensions.size).toBe(0);
      expect(useModelEditorStore.getState().isDirty).toBe(false);
      expect(dimensionsApiMock.create).not.toHaveBeenCalled();

      await act(async () => { await view.result.current.history.redo(); });
      expect(dimensions).toEqual(new Set(["restored-dimension"]));
      expect(joins.has("restored-join")).toBe(redoCreates);
      expect(aliases.has("restored-alias")).toBe(redoCreates);

      await act(async () => { await view.result.current.history.undo(); });
      expect(dimensions.size).toBe(0);
      expect(joins).toEqual(new Set(["existing-join"]));
      expect(aliases).toEqual(new Set(["existing-alias"]));
      expect(useModelEditorStore.getState().isDirty).toBe(false);
    } finally {
      replay.mockReset();
    }
  });

  it("refreshes the published catalogue when undo deletes a Named Query", async () => {
    const { view, qc } = setup();
    let published = ["customers", "sales"];
    const catalogue = {
      queryKey: [...deployedNamedObjectsKey("p1", "m1"), { personaId: "retail" }],
      queryFn: async () => published,
      staleTime: 60_000,
    };
    expect(await qc.fetchQuery(catalogue)).toEqual(["customers", "sales"]);
    namedQueriesApiMock.delete.mockImplementationOnce(async () => {
      published = ["sales"];
    });
    emitCommand({
      type: "command",
      entity: "namedQuery",
      redo: { kind: "create", data: { name: "customers" } },
      undo: { kind: "delete", id: "customers" },
    });

    await act(async () => { await view.result.current.history.undo(); });

    expect(await qc.fetchQuery(catalogue)).toEqual(["sales"]);
  });

  it("restores a deleted named set and uses the new recovery token after redo", async () => {
    const { view } = setup();
    act(() => useModelEditorStore.getState().markDirty());
    emitCommand({
      type: "command",
      entity: "namedSet",
      redo: { kind: "delete", id: "list" },
      undo: { kind: "create", data: { __recovery_token: "first-delete" } },
    });

    await act(async () => { await view.result.current.history.undo(); });
    await act(async () => { await view.result.current.history.redo(); });
    await act(async () => { await view.result.current.history.undo(); });

    expect(namedSetsApiMock.restoreDeleted.mock.calls).toEqual([
      ["p1", "m1", "first-delete"],
      ["p1", "m1", "second-delete"],
    ]);
    expect(namedSetsApiMock.create).not.toHaveBeenCalled();
  });

  it("undoing a measure update replays the inverse (prior) payload; redo replays the new one", async () => {
    const { view } = setup();
    // Simulate the panel's write bumping the content revision, then emitting.
    act(() => useModelEditorStore.getState().markDirty());
    emitCommand({
      type: "command",
      entity: "measure",
      redo: { kind: "update", id: "meas-1", data: { expression: "SUM(b)" } },
      undo: { kind: "update", id: "meas-1", data: { expression: "SUM(a)" } },
    });
    expect(view.result.current.history.canUndo).toBe(true);

    await act(async () => {
      await view.result.current.history.undo();
    });
    // Inverse (prior formula) applied.
    expect(measuresApiMock.update).toHaveBeenCalledWith("p1", "m1", "meas-1", { expression: "SUM(a)" });

    await act(async () => {
      await view.result.current.history.redo();
    });
    expect(measuresApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "meas-1", { expression: "SUM(b)" });
  });

  it("Bug-9395 F-026-10 registers model-scoped omitted drawer entities", async () => {
    const { view } = setup();
    act(() => useModelEditorStore.getState().markDirty());
    emitCommand({
      type: "command",
      entity: "parameter",
      redo: { kind: "update", id: "param-1", data: { display_name: "Region" } },
      undo: { kind: "update", id: "param-1", data: { display_name: "Area" } },
    });

    expect(ENTITY_QUERY_KEYS.parameter).toEqual(["parameters"]);
    expect(ENTITY_QUERY_KEYS.pocket).toEqual(["pockets", "pocket-policy", "metrics"]);
    expect(ENTITY_QUERY_KEYS.rowSecurity).toEqual(["row-security"]);
    expect(ENTITY_QUERY_KEYS.glossary).toEqual(["glossary"]);
    expect(ENTITY_QUERY_KEYS.dimension).toEqual([
      "dimensions", "modelTables", "allModelTables", "sources",
    ]);
    expect(ENTITY_QUERY_KEYS.hierarchy).toEqual([
      "hierarchies", "hierarchy", "dimensions", "sources", "modelTables",
      "allModelTables", "joins", "hierarchy-health",
    ]);
    expect(ENTITY_QUERY_KEYS.calendar).toEqual([
      "calendars", "sources", "modelTables", "allModelTables", "joins",
    ]);
    expect(ENTITY_QUERY_KEYS.userDefinedAttribute).toEqual([
      "userDefinedAttributes", "dimensions", "measures",
    ]);
    expect(ENTITY_QUERY_KEYS.drillThroughSet).toEqual(["drillThroughSet", "measures"]);

    await act(async () => {
      await view.result.current.history.undo();
    });
    expect(parametersApiMock.update).toHaveBeenCalledWith(
      "p1",
      "m1",
      "param-1",
      { display_name: "Area" },
    );
  });

  it("replays exact numeric parameter edits and restores deleted parameters", async () => {
    const { view } = setup();
    const exact = "9007199254740993";
    const next = "9007199254740994";
    const definition = {
      name: "@Threshold", param_type: "number",
      default_value: exact, allowed_values: [exact, next],
    };
    const update = (default_value: string) => ({ kind: "update", id: "param-1", data: { default_value } });
    emitCommand({ type: "command", entity: "parameter", undo: update(exact), redo: update(next) });
    await act(async () => { await view.result.current.history.undo(); });
    expect(parametersApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "param-1", { default_value: exact });
    await act(async () => { await view.result.current.history.redo(); });
    expect(parametersApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "param-1", { default_value: next });
    await act(async () => { await view.result.current.history.undo(); });

    emitCommand({
      type: "command", entity: "parameter",
      redo: { kind: "delete", id: "param-1", data: definition },
      undo: { kind: "create", data: definition },
    });
    await act(async () => { await view.result.current.history.undo(); });
    expect(parametersApiMock.create).toHaveBeenCalledWith("p1", "m1", definition, expect.any(Function));
    await act(async () => { await view.result.current.history.redo(); });
    expect(parametersApiMock.delete).toHaveBeenCalledWith("p1", "m1", "new-id", definition);
  });

  it("Bug-9395 F-026-10 routes parent-scoped undo commands without leaking metadata", async () => {
    const { view } = setup();
    act(() => useModelEditorStore.getState().markDirty());
    emitCommand({
      type: "command",
      entity: "userDefinedAttribute",
      redo: {
        kind: "create",
        data: {
          name: "net",
          expression: "amount",
          output_data_type: "numeric",
          __table_id: "table-1",
        },
      },
      undo: {
        kind: "delete",
        id: "uda-1",
        data: { __table_id: "table-1" },
      },
    });
    await act(async () => { await view.result.current.history.undo(); });
    expect(userDefinedAttributesApiMock.delete).toHaveBeenCalledWith("p1", "m1", "table-1", "uda-1");
  });

  it("L13-R1-F6 replays a conditional pocket edit through one atomic revision", async () => {
    const { view } = setup();
    act(() => useModelEditorStore.getState().markDirty());
    emitCommand({
      type: "command",
      entity: "pocket",
      redo: {
        kind: "update",
        id: "pocket-1",
        data: {
          defining_sql: "SELECT 2",
          __policy: { cron_expression: "0 3 * * *", is_enabled: true },
        },
      },
      undo: {
        kind: "update",
        id: "pocket-1",
        data: {
          defining_sql: "SELECT 1",
          __policy: { cron_expression: "0 2 * * *", is_enabled: false },
        },
      },
    });
    await act(async () => { await view.result.current.history.undo(); });
    expect(pocketsApiMock.updateCompound).toHaveBeenCalledWith("p1", "m1", "pocket-1", {
      definition: { defining_sql: "SELECT 1" },
      policy: { cron_expression: "0 2 * * *", is_enabled: false },
    });
    expect(pocketsApiMock.setPolicy).not.toHaveBeenCalledWith(
      "p1",
      "m1",
      "pocket-1",
      { cron_expression: "0 2 * * *", is_enabled: false },
    );
    expect(useModelEditorStore.getState()).toMatchObject({
      currentRevision: 0,
      savedRevision: 0,
      isDirty: false,
    });
    expect(pocketsApiMock.updateCompound).toHaveBeenCalledTimes(1);
  });

  it("L13-R1-F4 undoes and redoes an auto-created calendar with generated aliases", async () => {
    const { view } = setup();
    act(() => useModelEditorStore.getState().markDirty());
    emitCommand({
      type: "command",
      entity: "calendar",
      redo: { kind: "create", data: { __source_id: "source-1", __calendar_flow: "auto-create", __history_provenance: "token-1", table_name: "calendar", dialect: "postgresql", date_column: "date_key", year_column: "year_no", calendar_type: "standard" } },
      undo: { kind: "delete", id: "calendar-1", data: { __source_id: "source-1", __calendar_flow: "auto-create", __history_provenance: "token-1" } },
    });
    await act(async () => { await view.result.current.history.undo(); });
    expect(calendarApiMock.undoAutoCreate).toHaveBeenCalledWith("p1", "m1", "source-1", "calendar-1", "token-1");
    await act(async () => { await view.result.current.history.redo(); });
    expect(calendarApiMock.bind).toHaveBeenCalledWith("p1", "m1", "source-1", { table_name: "calendar", dialect: "postgresql", date_column: "date_key", year_column: "year_no", calendar_type: "standard", history_provenance: "token-1" });
    expect(calendarApiMock.autoCreate).not.toHaveBeenCalled();
  });

  it("restores a calendar using the receipt from its latest unregister", async () => {
    const { view } = setup();
    const data = { __source_id: "source-1", __recovery_token: "first-unregister" };
    emitCommand({
      type: "command",
      entity: "calendar",
      redo: { kind: "delete", id: "calendar-id", data },
      undo: { kind: "create", data },
    });

    await act(async () => { await view.result.current.history.undo(); });
    expect(calendarApiMock.restoreDeleted).toHaveBeenLastCalledWith("p1", "m1", "source-1", "first-unregister");
    await act(async () => { await view.result.current.history.redo(); });
    expect(calendarApiMock.deleteForUndo).toHaveBeenCalledWith("p1", "m1", "source-1", "calendar-id");
    await act(async () => { await view.result.current.history.undo(); });
    expect(calendarApiMock.restoreDeleted).toHaveBeenLastCalledWith("p1", "m1", "source-1", "next-unregister");
  });

  it("in a mixed canvas+drawer sequence, undo restores the most consequential drawer edit (S5)", async () => {
    const { view } = setup();
    // move (layout) — not a content write
    drag(view, "A", { x: 50, y: 60 });
    // measure formula change (content) — the consequential edit
    act(() => useModelEditorStore.getState().markDirty());
    emitCommand({
      type: "command",
      entity: "measure",
      redo: { kind: "update", id: "rev", data: { expression: "SUM(net_amount)" } },
      undo: { kind: "update", id: "rev", data: { expression: "SUM(amount)" } },
    });
    // join delete recorded on top
    emitCommand({ type: "deleteLink", joinId: "j1", createData: { left_table_id: "A", right_table_id: "B", join_type: "inner", left_column_name: "a", right_column_name: "b" } });

    // Undo the join (deleteLink inverse re-creates it)
    await act(async () => { await view.result.current.history.undo(); });
    expect(joinsCreateMock).toHaveBeenCalledTimes(1);
    // Undo the measure formula change — the consequential edit is restored
    await act(async () => { await view.result.current.history.undo(); });
    expect(measuresApiMock.update).toHaveBeenCalledWith("p1", "m1", "rev", { expression: "SUM(amount)" });
    // Undo the move — layout restored
    await act(async () => { await view.result.current.history.undo(); });
    expect(positions(view.result.current.nodes).A).toEqual({ x: 0, y: 0 });
  });

  it("a create command's undo deletes the created row; redo re-creates and rebinds the new id", async () => {
    const { view } = setup();
    act(() => useModelEditorStore.getState().markDirty());
    emitCommand({
      type: "command",
      entity: "dimension",
      redo: { kind: "create", data: { name: "d" } },
      undo: { kind: "delete", id: "dim-created" },
    });
    await act(async () => { await view.result.current.history.undo(); });
    expect(dimensionsApiMock.delete).toHaveBeenCalledWith("p1", "m1", "dim-created");
    // redo re-creates (server returns { id: "new-id" }); undo op must rebind.
    await act(async () => { await view.result.current.history.redo(); });
    expect(dimensionsApiMock.create).toHaveBeenCalledWith("p1", "m1", { name: "d" }, expect.any(Function));
    await act(async () => { await view.result.current.history.undo(); });
    expect(dimensionsApiMock.delete).toHaveBeenLastCalledWith("p1", "m1", "new-id");
  });

  describe("a delete the service wants confirmed", () => {
    // The service answers 409 IMPACT_ACKNOWLEDGEMENT_REQUIRED when other
    // objects depend on the row (aggregates built on it since it was created).
    const confirmFirst = () => ({
      response: {
        status: 409,
        data: {
          detail: {
            code: "IMPACT_ACKNOWLEDGEMENT_REQUIRED",
            impact: {
              analysis_id: "sha256:reviewed",
              summary: {
                total: 3, hard_break: 0, soft_degrade: 3, cascade_deleted: 0,
                by_object_type: { aggregate: 3 },
              },
            },
          },
        },
      },
    });

    async function undoACreatedDimension() {
      const onError = vi.fn();
      const { view } = setup(vi.fn(), vi.fn(), onError, vi.fn(), ConfirmProvider);
      act(() => useModelEditorStore.getState().markDirty());
      emitCommand({
        type: "command",
        entity: "dimension",
        redo: { kind: "create", data: { name: "d" } },
        undo: { kind: "delete", id: "dim-created" },
      });
      dimensionsApiMock.delete.mockRejectedValueOnce(confirmFirst());
      let undone: Promise<void> = Promise.resolve();
      act(() => { undone = view.result.current.history.undo(); });
      await screen.findByText("Aggregates: 3");
      return { view, onError, undone: () => undone };
    }

    it("undo shows the impact and repeats the delete with the confirmation", async () => {
      const { view, onError, undone } = await undoACreatedDimension();
      fireEvent.click(screen.getByTestId("confirm-action-button"));
      await act(async () => { await undone(); });

      expect(dimensionsApiMock.delete).toHaveBeenCalledTimes(2);
      expect(dimensionsApiMock.delete).toHaveBeenLastCalledWith("p1", "m1", "dim-created", {
        impactAnalysisIds: ["sha256:reviewed"],
      });
      expect(onError).not.toHaveBeenCalled();
      expect(view.result.current.history.canRedo).toBe(true);
    });

    it("undo that is not confirmed deletes nothing and stays available", async () => {
      const { view, onError, undone } = await undoACreatedDimension();
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      await act(async () => { await undone(); });

      expect(dimensionsApiMock.delete).toHaveBeenCalledTimes(1);
      expect(onError).not.toHaveBeenCalled();
      expect(view.result.current.history.canUndo).toBe(true);
      expect(view.result.current.history.canRedo).toBe(false);
    });
  });

  // Bug-8314: undoing a hierarchy delete used to restore the header only; the
  // drill levels (separate rows) were lost. The delete record now carries a
  // level snapshot under __levels (non-wire) and the hierarchy adapter replays
  // the level creates in ordinal order after the header create.
  it("undoing a hierarchy delete re-creates the header AND its drill levels in ordinal order", async () => {
    const { view } = setup();
    act(() => useModelEditorStore.getState().markDirty());
    emitCommand({
      type: "command",
      entity: "hierarchy",
      redo: { kind: "delete", id: "h-1", data: { name: "Calendar", type: "date_embedded" } },
      undo: {
        kind: "create",
        data: {
          name: "Calendar",
          type: "date_embedded",
          dimension_kind: "time",
          // Deliberately out of ordinal order — replay must sort.
          __levels: [
            {
              name: "Month",
              ordinal: 1,
              key_attribute_id: "attr-month",
              key_attribute_source: "physical_column",
              time_unit: "month",
              allowed_time_calcs: [],
              attributes: [],
            },
            {
              name: "Year",
              ordinal: 0,
              key_attribute_id: "attr-year",
              key_attribute_source: "physical_column",
              time_unit: "year",
              allowed_time_calcs: [],
              attributes: [
                { attribute_id: "attr-name", attribute_source: "physical_column", role: "display" },
              ],
            },
          ],
        },
      },
    });

    await act(async () => { await view.result.current.history.undo(); });
    // Header re-created without the __levels metadata leaking onto the wire.
    expect(hierarchiesApiMock.create).toHaveBeenCalledWith("p1", "m1", {
      name: "Calendar",
      type: "date_embedded",
      dimension_kind: "time",
    });
    // Levels replayed under the fresh id, ordered by ordinal.
    expect(hierarchiesApiMock.createLevel).toHaveBeenCalledTimes(2);
    expect(hierarchiesApiMock.createLevel).toHaveBeenNthCalledWith(1, "p1", "m1", "new-id", {
      name: "Year",
      ordinal: 0,
      key_attribute_id: "attr-year",
      key_attribute_source: "physical_column",
      time_unit: "year",
      allowed_time_calcs: [],
      attributes: [{ attribute_id: "attr-name", attribute_source: "physical_column", role: "display" }],
    });
    expect(hierarchiesApiMock.createLevel).toHaveBeenNthCalledWith(2, "p1", "m1", "new-id", {
      name: "Month",
      ordinal: 1,
      key_attribute_id: "attr-month",
      key_attribute_source: "physical_column",
      time_unit: "month",
      allowed_time_calcs: [],
      attributes: [],
    });
    // The redo (delete again) is rebound to the re-created id.
    await act(async () => { await view.result.current.history.redo(); });
    expect(hierarchiesApiMock.delete).toHaveBeenCalledWith("p1", "m1", "new-id");
  });

  // B1 witness B: a partial level replay must not leave a half-built
  // hierarchy server-side. The adapter compensates by deleting the freshly
  // created header, invalidates the hierarchy query family, and rethrows so
  // the generic catch restores the action to the stack (retryable).
  it("compensates and restores the action when a level replay fails (first level)", async () => {
    const onError = vi.fn();
    const { view, qc } = setup(vi.fn(), vi.fn(), onError);
    vi.mocked(hierarchiesApiMock.createLevel).mockReset();
    vi.mocked(hierarchiesApiMock.delete).mockReset();
    // B1-R2-001: mockReset() turns the delete mock into an undefined-returning
    // stub — restore the PROMISE-shaped implementation so the production
    // .catch() path (compensation then onReplayFailure then rethrow) really runs.
    vi.mocked(hierarchiesApiMock.delete).mockResolvedValue({});
    const createSpy = vi.mocked(hierarchiesApiMock.create).mockResolvedValue({ id: "new-id" });
    const createLevelSpy = vi
      .mocked(hierarchiesApiMock.createLevel)
      .mockRejectedValueOnce(new Error("level create failed"));
    const deleteSpy = vi.mocked(hierarchiesApiMock.delete);
    const invSpy = vi.spyOn(qc, "invalidateQueries");
    act(() => useModelEditorStore.getState().markDirty());
    emitCommand({
      type: "command",
      entity: "hierarchy",
      redo: { kind: "delete", id: "h-1" },
      undo: {
        kind: "create",
        data: {
          name: "Calendar",
          type: "date_embedded",
          __levels: [
            { name: "Month", ordinal: 0, key_attribute_id: "attr-month", time_unit: "month", allowed_time_calcs: [], attributes: [] },
            { name: "Year", ordinal: 1, key_attribute_id: "attr-year", time_unit: "year", allowed_time_calcs: [], attributes: [] },
          ],
        },
      },
    });

    await act(async () => { await view.result.current.history.undo(); });

    expect(createSpy).toHaveBeenCalled();
    expect(createLevelSpy).toHaveBeenCalled();
    // Compensation: the freshly created header is deleted exactly once.
    expect(deleteSpy).toHaveBeenCalledTimes(1);
    expect(deleteSpy).toHaveBeenCalledWith("p1", "m1", "new-id");
    // The hierarchy query family was invalidated (onReplayFailure ran).
    expect(invSpy).toHaveBeenCalledWith({ queryKey: ["hierarchies", "p1", "m1"] });
    // The ORIGINAL level error was surfaced, not a compensation artefact.
    expect(onError).toHaveBeenCalledTimes(1);
    expect((onError.mock.calls[0][0] as Error).message).toBe("level create failed");
    // The action was restored to the undo stack (retryable, not dropped).
    expect(view.result.current.history.canUndo).toBe(true);
  });

  it("compensates and restores the action when a LATER level replay fails", async () => {
    const onError = vi.fn();
    const { view, qc } = setup(vi.fn(), vi.fn(), onError);
    vi.mocked(hierarchiesApiMock.createLevel).mockReset();
    vi.mocked(hierarchiesApiMock.delete).mockReset();
    vi.mocked(hierarchiesApiMock.delete).mockResolvedValue({});
    vi.mocked(hierarchiesApiMock.create).mockResolvedValue({ id: "new-id" });
    const createLevelSpy = vi
      .mocked(hierarchiesApiMock.createLevel)
      .mockResolvedValueOnce({ id: "level-1" })
      .mockRejectedValueOnce(new Error("second level failed"));
    const deleteSpy = vi.mocked(hierarchiesApiMock.delete);
    const invSpy = vi.spyOn(qc, "invalidateQueries");
    act(() => useModelEditorStore.getState().markDirty());
    emitCommand({
      type: "command",
      entity: "hierarchy",
      redo: { kind: "delete", id: "h-1" },
      undo: {
        kind: "create",
        data: {
          name: "Calendar",
          type: "date_embedded",
          __levels: [
            { name: "Month", ordinal: 0, key_attribute_id: "attr-month", time_unit: "month", allowed_time_calcs: [], attributes: [] },
            { name: "Year", ordinal: 1, key_attribute_id: "attr-year", time_unit: "year", allowed_time_calcs: [], attributes: [] },
          ],
        },
      },
    });

    await act(async () => { await view.result.current.history.undo(); });

    // Both levels were attempted.
    expect(createLevelSpy).toHaveBeenCalledTimes(2);
    // The partial hierarchy (header + first level) is compensated away.
    expect(deleteSpy).toHaveBeenCalledTimes(1);
    expect(deleteSpy).toHaveBeenCalledWith("p1", "m1", "new-id");
    // Invalidation ran (onReplayFailure) and the ORIGINAL error was surfaced.
    expect(invSpy).toHaveBeenCalledWith({ queryKey: ["hierarchies", "p1", "m1"] });
    expect(onError).toHaveBeenCalledTimes(1);
    expect((onError.mock.calls[0][0] as Error).message).toBe("second level failed");
    expect(view.result.current.history.canUndo).toBe(true);
  });

  // Bug-8320: undo id-writeback repointed only the paired op. An earlier
  // update entry for the same row still carried the old (now-deleted) id, so
  // the next undo 404ed and blocked the whole stack. The writeback now repairs
  // every sibling command entry for the entity across both stacks.
  it("undoing a delete repoints sibling entries carrying the deleted row id", async () => {
    const { view } = setup();
    act(() => useModelEditorStore.getState().markDirty());
    emitCommand({
      type: "command",
      entity: "measure",
      redo: { kind: "update", id: "meas-1", data: { expression: "SUM(b)" } },
      undo: { kind: "update", id: "meas-1", data: { expression: "SUM(a)" } },
    });
    act(() => useModelEditorStore.getState().markDirty());
    emitCommand({
      type: "command",
      entity: "measure",
      redo: { kind: "delete", id: "meas-1", data: { expression: "SUM(b)" } },
      undo: { kind: "create", data: { name: "Total", expression: "SUM(b)" } },
    });

    // Undo the delete: the row is re-created under a fresh server id.
    await act(async () => { await view.result.current.history.undo(); });
    expect(measuresApiMock.create).toHaveBeenCalledWith("p1", "m1", {
      name: "Total",
      expression: "SUM(b)",
    }, expect.any(Function));

    // The next undo is the pre-delete UPDATE. It must target the re-created
    // row, not the deleted id, or it 404s and the stack stays stuck.
    await act(async () => { await view.result.current.history.undo(); });
    expect(measuresApiMock.update).toHaveBeenCalledWith("p1", "m1", "new-id", {
      expression: "SUM(a)",
    });

    // Redo of that update also targets the live row.
    await act(async () => { await view.result.current.history.redo(); });
    expect(measuresApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "new-id", {
      expression: "SUM(b)",
    });
    // And the final redo (delete again) targets the live row too.
    await act(async () => { await view.result.current.history.redo(); });
    expect(measuresApiMock.delete).toHaveBeenLastCalledWith("p1", "m1", "new-id", {
      expression: "SUM(b)",
    });
  });
});

describe("useModelEditorStore dirty reconciliation via undo (F-026-02)", () => {
  beforeEach(() => {
    for (const m of [measuresApiMock]) {
      m.update.mockClear();
    }
    useModelEditorStore.setState({
      modelId: "m1",
      isDirty: false,
      currentRevision: 0,
      savedRevision: 0,
      lastSavedVersion: 1,
      deployedVersion: 1,
      lastDeployedAt: null,
    });
  });

  it("edit -> undo returns the model to a clean state", async () => {
    const { view } = setup();
    // A content edit marks dirty and bumps the revision.
    act(() => useModelEditorStore.getState().markDirty());
    expect(useModelEditorStore.getState().isDirty).toBe(true);
    emitCommand({
      type: "command",
      entity: "measure",
      redo: { kind: "update", id: "m", data: { expression: "SUM(b)" } },
      undo: { kind: "update", id: "m", data: { expression: "SUM(a)" } },
    });
    await act(async () => { await view.result.current.history.undo(); });
    // Undoing back to the saved baseline clears dirty.
    expect(useModelEditorStore.getState().isDirty).toBe(false);
  });

  it("edit -> save -> edit -> undo returns to clean at the saved baseline", async () => {
    const { view } = setup();
    act(() => useModelEditorStore.getState().markDirty()); // first edit
    emitCommand({
      type: "command",
      entity: "measure",
      redo: { kind: "update", id: "m", data: { expression: "SUM(b)" } },
      undo: { kind: "update", id: "m", data: { expression: "SUM(a)" } },
    });
    act(() => useModelEditorStore.getState().markClean({ lastSavedVersion: 2 }));
    expect(useModelEditorStore.getState().isDirty).toBe(false);

    act(() => useModelEditorStore.getState().markDirty()); // second edit after save
    emitCommand({
      type: "command",
      entity: "measure",
      redo: { kind: "update", id: "m", data: { expression: "SUM(c)" } },
      undo: { kind: "update", id: "m", data: { expression: "SUM(b)" } },
    });
    expect(useModelEditorStore.getState().isDirty).toBe(true);

    await act(async () => { await view.result.current.history.undo(); });
    expect(useModelEditorStore.getState().isDirty).toBe(false);
  });

  it("undoing one edit does NOT clear dirt from an interleaved out-of-band write", async () => {
    const { view } = setup();
    // History edit A (recorded).
    act(() => useModelEditorStore.getState().markDirty());
    emitCommand({
      type: "command",
      entity: "measure",
      redo: { kind: "update", id: "m", data: { expression: "SUM(b)" } },
      undo: { kind: "update", id: "m", data: { expression: "SUM(a)" } },
    });
    // A separate, non-history content write (e.g. a table PATCH) bumps the
    // revision with no history entry to reconcile it.
    act(() => useModelEditorStore.getState().markDirty());
    expect(useModelEditorStore.getState().isDirty).toBe(true);

    // Undoing edit A must leave the model dirty because the out-of-band write
    // is still unsaved — delta-based reconciliation preserves it.
    await act(async () => { await view.result.current.history.undo(); });
    expect(useModelEditorStore.getState().isDirty).toBe(true);
  });
});

describe("F-026-05: undo/redo invalidation keys stay aligned with the panels that read them", () => {
  it("namedSet invalidation key matches NamedSetsPanel's query prefix", () => {
    // Regression guard: the history registry previously invalidated
    // ["named-sets"] (the panel ID), while the query cache is keyed on
    // "namedSets" — so an undo left the open drawer showing pre-undo rows.
    expect(ENTITY_QUERY_KEYS.namedSet).toEqual([NAMED_SETS_QUERY_KEY_PREFIX]);
  });

  it("namedQuery invalidation key matches NamedQueryEditor's query prefix", () => {
    expect(ENTITY_QUERY_KEYS.namedQuery).toEqual([NAMED_QUERIES_QUERY_KEY_PREFIX]);
  });
});

describe("useCanvasHistory — read-only gating (F-026-04)", () => {
  function setupRO(initialReadOnly: boolean) {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const onApplyMove = vi.fn();
    const view = renderHook(
      ({ readOnly }: { readOnly: boolean }) => {
        const [nodes, setNodes] = useState<Node[]>(makeNodes());
        const history = useCanvasHistory(
          nodes,
          setNodes,
          "p1",
          "m1",
          qc,
          onApplyMove,
          undefined, // onApplyEdges
          undefined, // onApplyTables
          undefined, // onError
          readOnly,
        );
        return { nodes, setNodes, history };
      },
      { initialProps: { readOnly: initialReadOnly } },
    );
    return { view, onApplyMove };
  }

  it("flipping to read-only clears a leftover author-session stack", () => {
    const { view } = setupRO(false);
    drag(view, "A", { x: 50, y: 60 });
    expect(view.result.current.history.canUndo).toBe(true);

    // Role flip (viewer / ?readonly=1): the stack must be dropped so it cannot
    // be replayed.
    view.rerender({ readOnly: true });
    expect(view.result.current.history.canUndo).toBe(false);
    expect(view.result.current.history.canRedo).toBe(false);
  });

  it("undo/redo refuse to replay writes while read-only", async () => {
    const { view, onApplyMove } = setupRO(false);
    drag(view, "A", { x: 50, y: 60 });
    view.rerender({ readOnly: true });
    onApplyMove.mockClear();

    await act(async () => { await view.result.current.history.undo(); });
    await act(async () => { await view.result.current.history.redo(); });

    // Nothing was replayed and no layout write was persisted.
    expect(onApplyMove).not.toHaveBeenCalled();
    expect(positions(view.result.current.nodes)).toEqual({
      A: { x: 50, y: 60 },
      B: { x: 100, y: 100 },
    });
  });
});
describe("current target history guard", () => {
  beforeEach(() => vi.clearAllMocks());
  it("keeps a refused command on its stack, makes no write, and applies current verdict on retry", async () => {
    const qc = new QueryClient();
    const onError = vi.fn();
    let blocked = false;
    const beforeContentAction = (_action: HistoryAction) => {
      if (blocked) throw new Error("Unavailable in current context");
    };
    const { result, rerender } = renderHook(() => {
      const [nodes, setNodes] = useState(makeNodes());
      return useCanvasHistory(nodes, setNodes, "p1", "m1", qc,
        undefined, undefined, undefined, onError, false, beforeContentAction);
    });
    act(() => window.dispatchEvent(new CustomEvent("canvas-history-action", {
      detail: { visit: captureHistoryVisit(), action: { type: "command", entity: "measure",
        redo: { kind: "update", id: "m", data: { name: "after" } },
        undo: { kind: "update", id: "m", data: { name: "before" } } } },
    })));
    blocked = true;
    rerender();
    await act(async () => result.current.undo());
    expect(measuresApiMock.update).not.toHaveBeenCalled();
    expect(result.current.canUndo).toBe(true);
    expect(result.current.canRedo).toBe(false);
    expect(onError).toHaveBeenCalledWith(expect.objectContaining({ message: "Unavailable in current context" }));
    blocked = false;
    rerender();
    await act(async () => result.current.undo());
    expect(measuresApiMock.update).toHaveBeenCalledWith("p1", "m1", "m", { name: "before" });
    expect(result.current.canRedo).toBe(true);
  });
});
describe("compound replay current action context", () => {
  beforeEach(() => vi.clearAllMocks());
  it("stops hierarchy level writes and compensates the new header when the starting context changes", async () => {
    let context = "v1";
    let finishHeader!: (value: { id: string }) => void;
    hierarchiesApiMock.create.mockImplementationOnce(() => new Promise((resolve) => { finishHeader = resolve; }));
    const onError = vi.fn();
    const { result } = renderHook(() => {
      const [nodes, setNodes] = useState(makeNodes());
      return useCanvasHistory(nodes, setNodes, "p1", "m1", new QueryClient(),
        undefined, undefined, undefined, onError, false, () => {
          const started = context;
          return () => { if (context !== started) throw new Error("Current action changed"); };
        });
    });
    emitCommand({ type: "command", entity: "hierarchy",
      redo: { kind: "delete", id: "old" },
      undo: { kind: "create", data: { name: "Geo", __levels: [{ name: "City", ordinal: 1 }] } },
    });
    let running!: Promise<void>;
    act(() => { running = result.current.undo(); });
    expect(hierarchiesApiMock.create).toHaveBeenCalled();
    context = "v2";
    await act(async () => { finishHeader({ id: "new" }); await running; });
    expect(hierarchiesApiMock.createLevel).not.toHaveBeenCalled();
    expect(hierarchiesApiMock.delete).toHaveBeenCalledWith("p1", "m1", "new");
    expect(result.current.canUndo).toBe(true);
    expect(onError).toHaveBeenCalledWith(expect.objectContaining({ message: "Current action changed" }));
  });
});
describe("glossary replay request contract", () => {
  it("restores every attachment and sends current scope without replay metadata", async () => {
    vi.mocked(glossaryApiMock.create).mockClear();
    vi.mocked(glossaryApiMock.update).mockClear();
    const scope = {personaId: "p", factGroupId: "g", deployedVersionId: "v",
      modelPersonas: {other: "op"}, modelFactGroups: {other: "og"}};
    const {result, rerender} = renderHook(({working}) => {
      const [nodes, setNodes] = useState(makeNodes());
      return useCanvasHistory(nodes, setNodes, "p1", "m1", new QueryClient(),
        undefined, undefined, undefined, undefined, false, undefined, working);
    }, {initialProps: {working: scope}});
    const attachments = [{target_type: "dimension", target_id: "d"}, {target_type: "column", target_id: "c"}];
    const payload = {term: "Country", definition: "Definition", target_type: "dimension", target_id: "d",
      attachments, __attachments: attachments};
    emitCommand({type: "command", entity: "glossary", redo: {kind: "delete", id: "old", data: payload},
      undo: {kind: "create", data: payload}});
    const current = {...scope, factGroupId: "current"};
    rerender({working: current});
    await act(async () => result.current.undo());
    expect(glossaryApiMock.create).toHaveBeenCalledWith("p1", "m1",
      {term: "Country", definition: "Definition", target_type: "dimension", target_id: "d", attachments}, current);
    await act(async () => result.current.redo());
    expect(glossaryApiMock.delete).toHaveBeenCalledWith("p1", "m1", "new-id", current);
  });
  it("rebinds the versioned glossary row for earlier commands and every undo/redo", async () => {
    vi.mocked(glossaryApiMock.update).mockReset();
    vi.mocked(glossaryApiMock.delete).mockClear();
    glossaryApiMock.update.mockResolvedValueOnce({id: "v3"})
      .mockResolvedValueOnce({id: "v4"}).mockResolvedValueOnce({id: "v4"});
    const {view} = setup();
    const attachments = [{target_type: "column", target_id: "c"}];
    emitCommand({type: "command", entity: "glossary",
      redo: {kind: "create", data: {term: "A", target_type: "column", target_id: "c"}},
      undo: {kind: "delete", id: "v1"}});
    emitCommand({type: "command", entity: "glossary", replacesId: "v1",
      redo: {kind: "update", id: "v2", data: {term: "B", __attachments: attachments}},
      undo: {kind: "update", id: "v2", data: {term: "A", __attachments: attachments}}});
    await act(async () => view.result.current.history.undo());
    expect(glossaryApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "v2", {term: "A"});
    await act(async () => view.result.current.history.redo());
    expect(glossaryApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "v3", {term: "B"});
    await act(async () => view.result.current.history.undo());
    expect(glossaryApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "v4", {term: "A"});
    await act(async () => view.result.current.history.undo());
    expect(glossaryApiMock.delete).toHaveBeenCalledWith("p1", "m1", "v4");
  });

  it("does not finalize a replay under a changed context and retries the truthful returned version", async () => {
    glossaryApiMock.update.mockReset();
    let finish!: (value: {id: string}) => void;
    glossaryApiMock.update.mockImplementationOnce(() => new Promise(resolve => {finish = resolve;}))
      .mockResolvedValueOnce({id: "v3"});
    let context = "g1";
    const onError = vi.fn();
    const {result} = renderHook(() => {
      const [nodes, setNodes] = useState(makeNodes());
      return useCanvasHistory(nodes, setNodes, "p1", "m1", new QueryClient(),
        undefined, undefined, undefined, onError, false, () => {
          const started = context;
          return () => {if (context !== started) throw new Error("Working context changed");};
        });
    });
    emitCommand({type: "command", entity: "glossary",
      redo: {kind: "update", id: "v1", data: {term: "B"}},
      undo: {kind: "update", id: "v1", data: {term: "A"}}});
    let running!: Promise<void>;
    act(() => {running = result.current.undo();});
    context = "g2";
    await act(async () => {finish({id: "v2"}); await running;});
    expect(result.current.canUndo).toBe(true);
    expect(result.current.canRedo).toBe(false);
    expect(onError).toHaveBeenCalledWith(expect.objectContaining({message: "Working context changed"}));
    await act(async () => result.current.undo());
    expect(glossaryApiMock.update).toHaveBeenLastCalledWith("p1", "m1", "v2", {term: "A"});
    expect(result.current.canRedo).toBe(true);
  });

});
