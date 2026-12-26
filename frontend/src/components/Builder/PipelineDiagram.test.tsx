import { render, screen } from "@testing-library/react";
import type { Node } from "reactflow";
import { expect, it, vi } from "vitest";
import type { PipelineTrace } from "../../api/types";
import PipelineDiagram from "./PipelineDiagram";

vi.mock("reactflow", async (importOriginal) => {
  const actual = await importOriginal<typeof import("reactflow")>();
  return {
    ...actual,
    default: ({ nodes }: { nodes: Node<{ title: string; detail: string }>[] }) => (
      <ul>
        {nodes.map(({ id, data }) => <li key={id}>{data.title}<p>{data.detail}</p></li>)}
      </ul>
    ),
  };
});

/** Bug-14461: the consumer's logical trace still describes how the answer ran. */
it.each(["aggregate", "pocket", "source"])(
  "explains a %s route without physical diagnostics",
  (routeType) => {
    const trace: PipelineTrace = {
      steps: [
        {
          stage: "router", title: `Route to ${routeType}`, detail: "Selected route",
          status: "ok", data: { route_type: routeType },
        },
        {
          stage: "executor", title: "Execute on source system", detail: "Read rows",
          status: "ok", data: {},
        },
      ],
    };
    render(<PipelineDiagram trace={trace} />);

    expect(screen.getByText(`Route to ${routeType}`)).toBeVisible();
    if (routeType === "source") {
      expect(screen.getByText("Execute on source system")).toBeVisible();
    } else {
      expect(screen.getByText("Execute on source (bypassed)")).toBeVisible();
    }
  },
);
