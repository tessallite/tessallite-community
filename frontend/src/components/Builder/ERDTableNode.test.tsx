// A table card's ways into the table editor follow one availability rule, and
// a failed row count tells the user why there is no count (Bug-14685,
// Bug-14890).
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ReactFlowProvider } from "reactflow";

const { allowed, columns, preview } = vi.hoisted(() => ({
  columns: { data: [] as unknown[] },
  allowed: { table: true },
  preview: vi.fn(),
}));

vi.mock("../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/hooks")>(),
  useTargetAvailability: () => ({
    scoped: false, ready: true, working: { contextKey: "unscoped" },
    allows: (kind: string) => (kind === "table" ? allowed.table : true),
    reason: () => "Not part of this view",
    assertAvailable: () => {}, assertCurrent: () => {},
  }),
  useCanvasTableAttributes: () => ({ data: columns.data, isLoading: false, isError: false }),
  useSources: () => ({ data: [] }),
}));
vi.mock("../../auth/explorerPrivileges", () => ({ canPerform: () => true }));
vi.mock("../../api/client", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/client")>(),
  modelTablesApi: { preview: (...args: unknown[]) => preview(...args) },
}));
vi.mock("../Panels/TableEditDialog", () => ({
  default: () => <div>table editor open</div>,
}));

import ERDTableNode from "./ERDTableNode";

function renderCard() {
  const table = {
    id: "fact_payroll", source_id: "src-1", alias: "fact_payroll", display_name: "fact_payroll",
    physical_name: "fact_payroll", table_type: "fact",
  };
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ReactFlowProvider>
        <ERDTableNode id="fact_payroll" data={{ table, projectId: "p", modelId: "m" } as never} />
      </ReactFlowProvider>
    </QueryClientProvider>,
  );
}

describe("table card", () => {
  beforeEach(() => {
    allowed.table = true;
    columns.data = [];
    preview.mockReset();
  });

  it("does not open the editor from the header name of a table the view marks unavailable", () => {
    allowed.table = false;
    renderCard();
    fireEvent.click(screen.getByText("fact_payroll", { selector: "span span" }));
    expect(screen.queryByText("table editor open")).toBeNull();
    expect(screen.getByRole("button", { name: "Edit table" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Classify table" })).toBeDisabled();
  });

  it("opens the editor from the header name of an available table", () => {
    renderCard();
    fireEvent.click(screen.getByText("fact_payroll", { selector: "span span" }));
    expect(screen.getByText("table editor open")).toBeInTheDocument();
  });

  it("says why there is no count when the row count fails, and allows a retry", async () => {
    preview.mockImplementation((_p, _m, _t, _page, _size, count?: boolean) =>
      count
        ? Promise.reject({ response: { data: { detail: "The source is not reachable." } } })
        : Promise.resolve({ columns: [], rows: [], page: 0, page_size: 50, has_more: false, total_rows: null }),
    );
    renderCard();
    fireEvent.click(screen.getByLabelText("View table data"));
    fireEvent.click(await screen.findByText("Get total row count"));

    expect(await screen.findByText("The row count could not be read: The source is not reachable."))
      .toBeInTheDocument();
    await waitFor(() => expect(screen.getByText("Get total row count").closest("button")).toBeEnabled());
  });

  // Each connection point listens to every change of the canvas, so points for
  // each column made a 300-table model take many seconds to open.
  it("has the same few connection points however many columns the table has", () => {
    const points = () => document.querySelectorAll(".react-flow__handle").length;
    const empty = renderCard();
    const base = points();
    empty.unmount();
    columns.data = Array.from({ length: 12 }, (_, i) => ({ id: `c${i}`, name: `col_${i}`, kind: "physical", data_type: "text" }));
    renderCard();
    expect(screen.getByText("col_11")).toBeInTheDocument();
    expect(points()).toBe(base);
  });
});
