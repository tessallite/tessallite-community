// A canvas layout save sends only what changed, so it cannot replace layout
// another write stored since the canvas loaded (Bug-14676).
import { describe, expect, it } from "vitest";
import type { CanvasLayout } from "../../../api/types";
import { canvasLayoutChanges } from "./layoutChanges";

const saved = {
  notes: "kept",
  customTheme: { accent: "#123456" },
  layoutOptions: { preset: "hierarchical", direction: "DOWN" },
  tables: { a: { x: 1, y: 2, pinned: true }, b: { x: 3, y: 4 } },
  edges: { j1: { waypoints: [{ x: 5, y: 6 }], routeMode: "manual" } },
} as CanvasLayout;

function copy(layout: CanvasLayout): CanvasLayout {
  return JSON.parse(JSON.stringify(layout)) as CanvasLayout;
}

describe("canvasLayoutChanges", () => {
  it("sends nothing when nothing changed, whatever the key order", () => {
    const reordered = {
      edges: { j1: { routeMode: "manual", waypoints: [{ y: 6, x: 5 }] } },
      tables: { b: { y: 4, x: 3 }, a: { pinned: true, y: 2, x: 1 } },
      layoutOptions: { direction: "DOWN", preset: "hierarchical" },
      customTheme: { accent: "#123456" },
      notes: "kept",
    } as CanvasLayout;
    expect(canvasLayoutChanges(saved, reordered)).toBeNull();
  });

  it("sends a changed entry whole and leaves every other entry out", () => {
    const current = copy(saved);
    current.tables!.a = { ...current.tables!.a, x: 10 };
    expect(canvasLayoutChanges(saved, current)).toEqual({ tables: { a: { x: 10, y: 2, pinned: true } } });
  });

  it("removes a deleted entry and a deleted key with null", () => {
    const current = copy(saved);
    delete current.edges!.j1;
    delete current.notes;
    expect(canvasLayoutChanges(saved, current)).toEqual({ edges: { j1: null }, notes: null });
  });

  it("replaces any other key whole, including keys this build does not know", () => {
    const current = copy(saved) as CanvasLayout & { customTheme: unknown };
    current.layoutOptions = { ...current.layoutOptions, spacing: "dense" };
    current.customTheme = { accent: "#000000" };
    current.tables!.c = { x: 7, y: 8 };
    expect(canvasLayoutChanges(saved, current)).toEqual({
      layoutOptions: { preset: "hierarchical", direction: "DOWN", spacing: "dense" },
      customTheme: { accent: "#000000" },
      tables: { c: { x: 7, y: 8 } },
    });
  });
});
