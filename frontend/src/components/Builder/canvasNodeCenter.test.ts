import { describe, expect, it } from "vitest";
import { canvasNodeCenter } from "./canvasNodeCenter";

describe("search canvas centering", () => {
  it.each([
    [{ position: { x: 10, y: 20 }, width: 200, height: 100 }, { x: 110, y: 70 }],
    [{ position: { x: 10, y: 20 }, width: 600, height: 400 }, { x: 310, y: 220 }],
  ] as const)("centers the actual node bounds", (node, expected) => {
    expect(canvasNodeCenter(node)).toEqual(expected);
  });

  it("uses explicit style bounds until React Flow has measured the node", () => {
    expect(canvasNodeCenter({ position: { x: 10, y: 20 }, width: 0, height: 0, style: { width: 600, height: "400px" } })).toEqual({ x: 310, y: 220 });
  });

  it("waits for real bounds instead of inventing a center", () => {
    expect(canvasNodeCenter({ position: { x: 10, y: 20 } })).toBeNull();
  });
});
