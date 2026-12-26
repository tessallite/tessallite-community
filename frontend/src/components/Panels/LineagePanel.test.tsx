import type { ComponentType } from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { useBuilderStore } from "../../store/builderStore";
import LineagePanel from "./LineagePanel";

const { exportModel } = vi.hoisted(() => ({ exportModel: vi.fn() }));

vi.mock("../../api/client", () => ({
  default: {},
  modelsApi: {
    get: async () => ({ caller_can_author: true }),
    lineage: async () => ({
      nodes: [
        { id: "sales", label: "Sales", type: "semantic" },
        { id: "col:order", column_id: "order", label: "Date", type: "column" },
        { id: "col:ship", column_id: "ship", label: "Date", type: "column" },
      ],
      edges: [{ id: "sales-order", source: "sales", target: "col:order" }],
    }),
  },
  dataTagsApi: {
    list: async () => [
      { columns: [{ column_id: "order", table_name: "calendar", column_name: "date" }] },
      { columns: [{ column_id: "order", table_name: "calendar", column_name: "date" }] },
    ],
  },
}));

vi.mock("../../api/importExportApi", async (load) => ({
  ...(await load<typeof import("../../api/importExportApi")>()),
  importExportApi: { exportModel },
}));

vi.mock("reactflow", async () => {
  const { useState } = await import("react");
  type Node = { id: string; type: string; data: unknown };
  return {
    default: ({ nodes, nodeTypes }: {
      nodes: Node[]; nodeTypes: Record<string, ComponentType<{ data: unknown }>>;
    }) => nodes.map(({ id, type, data }) => {
      const NodeComponent = nodeTypes[type];
      return <div key={id} data-testid={id}><NodeComponent data={data} /></div>;
    }),
    Background: () => null,
    Controls: () => null,
    Handle: () => null,
    MiniMap: () => null,
    Position: { Left: "left", Right: "right" },
    useNodesState: (initial: Node[]) => [...useState(initial), vi.fn()],
    useEdgesState: (initial: unknown[]) => [...useState(initial), vi.fn()],
  };
});

function renderLineage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/p/project/model"]}>
        <Routes>
          <Route path="/p/:projectId/:modelId" element={<LineagePanel />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("LineagePanel", () => {
  it("counts distinct tagged column identities for a read-only modeller", async () => {
    useBuilderStore.getState().setReadOnly(true);
    try {
      renderLineage();
      const order = await screen.findByTestId("col:order");
      expect(screen.getByText("3 nodes, 1 edge")).toBeVisible();
      await waitFor(() => expect(within(order).getByText("1 tagged column")).toBeVisible());
      expect(within(screen.getByTestId("sales")).getByText("1 tagged column")).toBeVisible();
      expect(within(screen.getByTestId("col:ship")).queryByText(/tagged column/)).toBeNull();
    } finally {
      useBuilderStore.getState().setReadOnly(false);
    }
  });

  it("downloads an importable model bundle with its connection references", async () => {
    const bundle = { model_slug: "sales", export_format: "tessallite-model", snapshot: { measures: [] } };
    const connections = [{ id: "connection", role: "source", connection_type: "postgres" }];
    exportModel.mockResolvedValueOnce({ bundle, connections_required: connections });
    const create = vi.fn((_file: Blob) => "blob:sales");
    vi.stubGlobal("URL", class extends URL {
      static createObjectURL = create;
      static revokeObjectURL = vi.fn();
    });
    const clicked = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    try {
      renderLineage();
      await userEvent.setup().click(await screen.findByRole("button", { name: "Export JSON" }));
      await waitFor(() => expect(clicked).toHaveBeenCalledTimes(1));
      expect((clicked.mock.contexts[0] as HTMLAnchorElement).download).toBe("sales.tessallite.json");
      const blob = create.mock.calls[0][0];
      const reader = new FileReader();
      const contents = new Promise<string>((resolve, reject) => {
        reader.onload = () => resolve(String(reader.result));
        reader.onerror = () => reject(reader.error);
      });
      reader.readAsText(blob);
      expect(JSON.parse(await contents)).toEqual({ ...bundle, connections_required: connections });
    } finally {
      clicked.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it("shows a model bundle refusal", async () => {
    exportModel.mockRejectedValueOnce({ response: { data: { detail: "Bundle could not be generated." } } });
    renderLineage();
    await userEvent.setup().click(await screen.findByRole("button", { name: "Export JSON" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Bundle could not be generated.");
  });
});
