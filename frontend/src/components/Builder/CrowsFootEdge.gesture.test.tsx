// A press on a selected relationship either drags (edits the route) or is a
// click (saves nothing); the second press of a double click opens the
// relationship's detail. Rendered directly because React Flow draws no edges in
// jsdom.
import { Profiler } from "react";
import { describe, it, expect, vi } from "vitest";
import { render, fireEvent, act } from "@testing-library/react";
import { ReactFlowProvider, Position, useStoreApi } from "reactflow";
import CrowsFootEdge from "./CrowsFootEdge";

function renderEdge(selected: boolean, pathing: "straight" | "orthogonal" = "straight") {
  const onWaypointsChange = vi.fn();
  const onOpenDetail = vi.fn();
  const view = render(
    <ReactFlowProvider>
      <svg>
        <CrowsFootEdge
          {...({
            id: "join-1",
            source: "a",
            target: "b",
            sourceX: 0,
            sourceY: 0,
            targetX: 400,
            targetY: 0,
            sourcePosition: Position.Right,
            targetPosition: Position.Left,
            selected,
            data: { pathing, onWaypointsChange, onOpenDetail },
          } as never)}
        />
      </svg>
    </ReactFlowProvider>,
  );
  const hit = view.container.querySelector('path[stroke="transparent"]') as SVGPathElement;
  return { hit, onWaypointsChange, onOpenDetail };
}

describe("relationship line gestures", () => {
  it("saves nothing for a click on a selected line", () => {
    const { hit, onWaypointsChange } = renderEdge(true);
    fireEvent.mouseDown(hit, { clientX: 200, clientY: 0, detail: 1 });
    fireEvent.mouseUp(window, { clientX: 200, clientY: 0 });
    expect(onWaypointsChange).not.toHaveBeenCalled();
  });

  it("saves the route when the line is actually dragged", () => {
    const { hit, onWaypointsChange } = renderEdge(true);
    fireEvent.mouseDown(hit, { clientX: 200, clientY: 0, detail: 1 });
    fireEvent.mouseMove(window, { clientX: 200, clientY: 40 });
    fireEvent.mouseUp(window, { clientX: 200, clientY: 40 });
    expect(onWaypointsChange).toHaveBeenCalledTimes(1);
  });

  it("keeps a zero-turn elbowed link editable without moving its endpoints", () => {
    // Bug-13035: dropping redundant auto bends must not remove manual dragging.
    const { hit, onWaypointsChange } = renderEdge(true, "orthogonal");
    fireEvent.mouseDown(hit, { clientX: 200, clientY: 0, detail: 1 });
    fireEvent.mouseMove(window, { clientX: 200, clientY: 40 });
    fireEvent.mouseUp(window, { clientX: 200, clientY: 40 });
    expect(onWaypointsChange).toHaveBeenCalledTimes(1);
    const points = [{ x: 0, y: 0 }, ...onWaypointsChange.mock.calls[0][0], { x: 400, y: 0 }];
    expect(points.some((point) => point.y === 40)).toBe(true);
    for (let i = 1; i < points.length; i++) {
      expect(points[i].x === points[i - 1].x || points[i].y === points[i - 1].y).toBe(true);
    }
  });

  it("opens the relationship's detail on the second press of a double click", () => {
    const { hit, onWaypointsChange, onOpenDetail } = renderEdge(true);
    fireEvent.mouseDown(hit, { clientX: 200, clientY: 0, detail: 1 });
    fireEvent.mouseUp(window, { clientX: 200, clientY: 0 });
    fireEvent.mouseDown(hit, { clientX: 200, clientY: 0, detail: 2 });
    fireEvent.mouseUp(window, { clientX: 200, clientY: 0 });
    expect(onOpenDetail).toHaveBeenCalledTimes(1);
    expect(onWaypointsChange).not.toHaveBeenCalled();
  });
});

// Other cards are obstacles only for an orthogonal route the renderer computes
// itself. A line re-renders, and re-scores its route, only when one of its own
// cards moves: never because an unrelated card moved (Bug-8196, Bug-14686).
describe("relationship line subscriptions", () => {
  function card(id: string, x: number, y: number) {
    return [id, { id, position: { x, y }, positionAbsolute: { x, y }, width: 80, height: 80, data: {} }] as const;
  }

  function renderWithCards(data: Record<string, unknown>) {
    let storeApi!: ReturnType<typeof useStoreApi>;
    const StoreHandle = () => { storeApi = useStoreApi(); return null; };
    const onRender = vi.fn();
    const view = render(
      <ReactFlowProvider>
        <StoreHandle />
        <svg>
          <Profiler id="edge" onRender={onRender}>
            <CrowsFootEdge
              {...({
                id: "join-1", source: "a", target: "b",
                sourceX: 0, sourceY: 0, targetX: 400, targetY: 0,
                sourcePosition: Position.Right, targetPosition: Position.Left,
                selected: false, data: { pathing: "orthogonal", ...data },
              } as never)}
            />
          </Profiler>
        </svg>
      </ReactFlowProvider>,
    );
    act(() => {
      storeApi.setState({
        nodeInternals: new Map([card("a", -80, -40), card("b", 400, -40), card("c", 150, -200)]) as never,
      });
    });
    return { storeApi, onRender, view };
  }

  function renderAndMove(data: Record<string, unknown>, moved: "a" | "c") {
    const { storeApi, onRender } = renderWithCards(data);
    const rendersBefore = onRender.mock.calls.length;
    act(() => {
      storeApi.setState({
        nodeInternals: new Map([
          moved === "a" ? card("a", -80, 60) : card("a", -80, -40),
          card("b", 400, -40),
          moved === "c" ? card("c", 150, -40) : card("c", 150, -200),
        ]) as never,
      });
    });
    return onRender.mock.calls.length - rendersBefore;
  }

  it("keeps a partial manual preview clear of the card across its saved bends", () => {
    const data = { sourceSide: "right", sourceRatio: 0.5, routeMode: "manual",
      waypoints: [{ x: 0, y: -160 }, { x: 200, y: -160 }, { x: 200, y: 0 }] };
    const { view } = renderWithCards(data);
    const path = view.container.querySelector('path[stroke="transparent"]')!.getAttribute("d")!;
    const heights = Array.from(path.matchAll(/,(-?[\d.]+)/g), match => Number(match[1]));
    expect(heights.length).toBeGreaterThanOrEqual(2);
    expect(Math.min(...heights)).toBeGreaterThanOrEqual(-120);
    expect(renderAndMove(data, "c")).toBe(0);
  });

  it("does not re-render a line with a stored route when another card moves", () => {
    expect(renderAndMove({ waypoints: [{ x: 200, y: 100 }], routeMode: "auto" }, "c")).toBe(0);
  });

  it("does not re-render a computed route when an unrelated card moves", () => {
    expect(renderAndMove({}, "c")).toBe(0);
  });

  it("re-renders a computed route when one of its own cards moves", () => {
    expect(renderAndMove({}, "a")).toBeGreaterThan(0);
  });
});
