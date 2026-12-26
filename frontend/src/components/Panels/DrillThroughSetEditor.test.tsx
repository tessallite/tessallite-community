import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useBuilderStore } from "../../store/builderStore";
import type { Measure, ModelTable } from "../../api/types";

const reset = vi.fn();
const update = vi.fn();
const confirm = vi.fn();
const surface = vi.fn();
const loadSet = vi.fn();

vi.mock("../Confirm", () => ({ useConfirm: () => confirm }));
vi.mock("../../api/client", () => ({
  authApi: { me: vi.fn(async () => ({ id: "author" })) },
  modelsApi: { get: vi.fn(async () => ({ id: "m1", deployed_version_id: "v1" })) },
  personasApi: { list: vi.fn(async () => []) },
  factGroupsApi: { list: vi.fn(async () => [{ id: "g1" }, { id: "g2" }]) },
  fieldCompatibilityApi: { surface: (...args: unknown[]) => surface(...args) },
  tableAttributesApi: { list: vi.fn(async () => [
    { id: "c1", kind: "physical", name: "Amount", table_id: "table1" },
    { id: "c2", kind: "physical", name: "Amount", table_id: "table1" },
  ]) },
  dimensionsApi: { list: vi.fn(async () => [
    { id: "d1", name: "Amount", source_table_id: "table1", source_column_id: "c1" },
    { id: "d2", name: "Amount", source_table_id: "table1", source_column_id: "c2" },
  ]) },
  measuresApi: {
    getDrillThroughSet: (...args: unknown[]) => loadSet(...args),
    listDrillJoinPaths: vi.fn(async () => ({ paths: [] })),
    resetDrillThroughSet: (...args: unknown[]) => reset(...args),
    updateDrillThroughSet: (...args: unknown[]) => update(...args),
  },
}));

import DrillThroughSetEditor from "./DrillThroughSetEditor";

function renderEditor(measureType: Measure["measure_type"] = "standard") {
  return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <DrillThroughSetEditor projectId="p1" modelId="m1"
      measure={{ id: "measure1", measure_type: measureType, source_table_id: "table1" } as Measure}
      tables={[{ id: "table1", physical_name: "Sales" } as ModelTable]} />
  </QueryClientProvider>);
}

describe("drill attachment actions consume current declared target verdicts", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useBuilderStore.getState().reset();
    useBuilderStore.getState().setWorkingPrincipal(JSON.stringify(["", "author"]));
    useBuilderStore.getState().setWorkingSelection("p1", "m1", { factGroupId: "g1" });
    surface.mockImplementation(async (_p, _m, scope) => ({
      model_id: "m1", deployed_version_id: "v1", fact_group_id: scope.factGroupId,
      targets: [
        { kind: "measure", id: "measure1", status: "available" },
        { kind: "table", id: "table1", status: "partial" },
        { kind: "column", id: "c1", status: "available" },
        { kind: "column", id: "c2", status: "unavailable" },
      ],
    }));
    loadSet.mockResolvedValue({ id: "set1", source_table_id: null,
      detail_columns: ["c1"], joined_dimension_ids: null, source_join_path: null });
    reset.mockResolvedValue({});
    update.mockResolvedValue({});
  });

  it("does not reinterpret an old reset confirmation under a new group even when its targets are available", async () => {
    let finish!: (ok: boolean) => void;
    confirm.mockImplementation(() => new Promise<boolean>((resolve) => { finish = resolve; }));
    renderEditor();
    // The first load runs six queries; under a loaded gate it exceeds the one-second default.
    await waitFor(() => expect(screen.getByRole("button", { name: "Reset to defaults" })).not.toBeDisabled(), { timeout: 10_000 });
    await userEvent.click(screen.getByRole("button", { name: "Reset to defaults" }));
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    act(() => useBuilderStore.getState().setWorkingSelection("p1", "m1", { factGroupId: "g2" }));
    await waitFor(() => expect(surface).toHaveBeenLastCalledWith("p1", "m1", expect.objectContaining({ factGroupId: "g2" }), expect.anything()));
    await waitFor(() => expect(screen.getByRole("button", { name: "Save" })).not.toBeDisabled());
    await act(async () => finish(true));
    expect(reset).not.toHaveBeenCalled();
    expect(update).not.toHaveBeenCalled();
    expect(await screen.findByText(/selected view changed/i)).toBeVisible();
  });

  it("does not load writable detail settings for a composite measure", () => {
    renderEditor("composite");
    expect(screen.getByRole("alert")).toHaveTextContent("A composite measure has no detail columns");
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    expect(loadSet).not.toHaveBeenCalled();
  });

  it("keeps excluded saved attachment IDs blocked instead of substituting the available same-caption column", async () => {
    loadSet.mockResolvedValue({ id: "set1", source_table_id: null,
      detail_columns: ["c2"], joined_dimension_ids: null, source_join_path: null });
    renderEditor();
    await waitFor(() => expect(surface).toHaveBeenCalled());
    expect(await screen.findByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reset to defaults" })).toBeDisabled();
    expect(update).not.toHaveBeenCalled();
    expect(reset).not.toHaveBeenCalled();
  });
});
