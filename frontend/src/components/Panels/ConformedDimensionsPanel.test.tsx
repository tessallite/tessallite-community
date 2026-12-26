import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const createMock = vi.fn();
const addBindingMock = vi.fn();
const candidatesMock = vi.fn();
let identities: unknown[] = [];
let identitiesError: unknown = null;

vi.mock("../../api/client", () => ({
  authApi: { me: vi.fn(async () => ({ id: "author" })) },
  modelsApi: { get: vi.fn(async (_p: string, id: string) => ({ id, deployed_version_id: "v1" })) },
  personasApi: { list: vi.fn(async () => []) },
  factGroupsApi: { list: vi.fn(async () => []) },
  fieldCompatibilityApi: { surface: vi.fn(async () => { throw new Error("No scoped fixture requested"); }) },

  conformedDimensionsApi: {
    list: vi.fn(),
    create: (...args: unknown[]) => createMock(...args),
    update: vi.fn(),
    delete: vi.fn(),
    candidates: (...args: unknown[]) => candidatesMock(...args),
    addBinding: (...args: unknown[]) => addBindingMock(...args),
    bindingOptions: vi.fn(async () => ({ "group-1": ["dimension-customer"], "group-2": ["dimension-supplier"] })),
  },
}));

vi.mock("../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/hooks")>(),
  useConformedDimensions: () => ({
    data: identities,
    isLoading: false,
    isError: identitiesError != null,
    error: identitiesError,
  }),
  useFactGroups: () => ({
    data: [{ id: "group-1", name: "Orders" }, { id: "group-2", name: "Purchases" }],
    isLoading: false,
  }),
  useDimensions: () => ({
    data: [{
      id: "dimension-customer",
      name: "Customer",
      source_column_id: "column-customer",
      source_column_name: "customer_id",
    }, {
      id: "dimension-supplier",
      name: "Supplier",
      source_column_id: "column-supplier",
      source_column_name: "supplier_id",
    }],
    isLoading: false,
  }),
}));

vi.mock("../Confirm", () => ({
  useConfirm: () => vi.fn().mockResolvedValue(true),
}));

import ConformedDimensionsPanel from "./ConformedDimensionsPanel";

function renderPanel() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <MemoryRouter initialEntries={["/projects/project-1/models/model-1"]}>
      <QueryClientProvider client={queryClient}>
        <Routes>
          <Route
            path="/projects/:projectId/models/:modelId"
            element={<ConformedDimensionsPanel />}
          />
        </Routes>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe("ConformedDimensionsPanel", () => {
  beforeEach(() => {
    identities = [];
    identitiesError = null;
    candidatesMock.mockReset();
    createMock.mockReset();
    createMock.mockResolvedValue({ id: "conformed-1" });
    addBindingMock.mockReset();
    addBindingMock.mockResolvedValue({ id: "conformed-2" });
  });

  it("offers physical dimension keys for the selected group and clears a previous choice", async () => {
    const user = userEvent.setup();
    renderPanel();

    await user.click(screen.getByRole("button", { name: /add conformed dimension/i }));
    await user.type(screen.getByLabelText("Name"), "Customer");
    await user.click(screen.getAllByRole("combobox")[0]);
    await user.click(screen.getByRole("option", { name: "Orders" }));
    await user.click(screen.getAllByRole("combobox")[1]);
    expect(screen.queryByRole("option", { name: /Supplier/ })).toBeNull();
    await user.click(screen.getByRole("option", { name: /Customer/ }));
    await user.click(screen.getAllByRole("combobox")[0]);
    await user.click(screen.getByRole("option", { name: "Purchases" }));
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
    await user.click(screen.getAllByRole("combobox")[1]);
    expect(screen.queryByRole("option", { name: /Customer/ })).toBeNull();
    await user.click(screen.getByRole("option", { name: /Supplier/ }));
    await user.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(createMock).toHaveBeenCalledTimes(1));
    expect(createMock).toHaveBeenCalledWith(
      "project-1",
      "model-1",
      expect.objectContaining({
        name: "Customer",
        bindings: [{ fact_group_id: "group-2", dimension_id: "dimension-supplier" }],
      }),
    );
  });

  it("maps a shared dimension from another model using the ranked evidence", async () => {
    identities = [{ id: "shared-region", project_id: "project-1", name: "Region", bindings: [] }];
    candidatesMock.mockResolvedValue({
      conformed_dimension_id: "shared-region",
      reference_model_id: "model-2",
      reference_dimension_id: "dimension-region",
      reference_dimension_name: "Region",
      reference_column_name: "region_id",
      candidates: [{
        dimension_id: "dimension-customer", dimension_name: "Customer", column_name: "customer_id",
        data_type: "integer", type_match: true, level_match: null, overlap: 0.75,
        matched_values: 3, sampled_values: 4, name_hint: false, notes: [],
      }],
    });
    const user = userEvent.setup();
    renderPanel();

    await user.click(screen.getByRole("button", { name: "Map here" }));
    expect(await screen.findByText(/75% of values found \(3 of 4\)/)).toBeTruthy();
    expect(candidatesMock).toHaveBeenCalledWith("project-1", "model-1", "shared-region", expect.anything());
    await waitFor(() => expect(screen.getByRole("radio")).toBeEnabled());
    await user.click(screen.getByRole("combobox"));
    await user.click(screen.getByRole("option", { name: "Purchases" }));
    expect(screen.queryByRole("radio")).toBeNull();
    expect(screen.getByRole("button", { name: "Map" })).toBeDisabled();
    await user.click(screen.getByRole("combobox"));
    await user.click(screen.getByRole("option", { name: "Orders" }));
    await user.click(screen.getByRole("radio"));
    await user.click(screen.getByRole("button", { name: "Map" }));

    await waitFor(() => expect(addBindingMock).toHaveBeenCalledWith(
      "project-1", "model-1", "shared-region",
      { fact_group_id: "group-1", dimension_id: "dimension-customer" },
    ));
  });

  it("names another model's shared dimension model.name and this model's own by name (Bug-13238)", () => {
    identities = [
      { id: "own-region", project_id: "project-1", owner_model_id: "model-1", owner_model_slug: "sales",
        name: "Region", bindings: [{ id: "b1", model_id: "model-1", fact_group_id: "group-1",
          dimension_id: "dimension-customer", conformed_dimension_id: "own-region" }] },
      { id: "their-region", project_id: "project-1", owner_model_id: "model-2", owner_model_slug: "budget",
        name: "Region", bindings: [] },
    ];
    renderPanel();

    expect(screen.getByText("Region")).toBeTruthy();
    expect(screen.getByText("budget.Region")).toBeTruthy();
  });

  it("shows a load failure instead of the empty-list message (Bug-10531)", () => {
    identitiesError = {};
    renderPanel();

    expect(screen.getByText("Conformed dimensions could not be loaded.")).toBeTruthy();
    expect(screen.queryByText("No conformed dimensions defined.")).toBeNull();
  });

  it("pluralises the binding count and labels the row actions (Bug-10531)", () => {
    const binding = (id: string) => ({
      id, fact_group_id: "group-1", dimension_id: "dimension-customer",
      fact_group_name: "Orders", dimension_name: "Customer",
    });
    identities = [
      { id: "one", project_id: "project-1", name: "Customer", bindings: [binding("b1")] },
      { id: "two", project_id: "project-1", name: "Region", bindings: [binding("b2"), binding("b3")] },
    ];
    renderPanel();

    expect(screen.getByText("1 binding")).toBeTruthy();
    expect(screen.getByText("2 bindings")).toBeTruthy();
    expect(screen.queryByText(/binding\(s\)/)).toBeNull();
    expect(screen.getAllByRole("button", { name: "Edit conformed dimension" })).toHaveLength(2);
    expect(screen.getAllByRole("button", { name: "Delete conformed dimension" })).toHaveLength(2);
  });

  it("opens the map dialog for another shared dimension with an empty selection (Bug-10531)", async () => {
    identities = [
      { id: "shared-region", project_id: "project-1", name: "Region", bindings: [] },
      { id: "shared-product", project_id: "project-1", name: "Product", bindings: [] },
    ];
    candidatesMock.mockImplementation((_p: string, _m: string, id: string) => Promise.resolve({
      conformed_dimension_id: id,
      reference_model_id: "model-2",
      reference_dimension_id: "dimension-ref",
      reference_dimension_name: id,
      reference_column_name: "key_id",
      candidates: [{
        dimension_id: "dimension-customer", dimension_name: "Customer", column_name: "customer_id",
        data_type: "integer", type_match: true, level_match: null, overlap: 0.75,
        matched_values: 3, sampled_values: 4, name_hint: false, notes: [],
      }],
    }));
    const user = userEvent.setup();
    renderPanel();

    await user.click(screen.getAllByRole("button", { name: "Map here" })[0]);
    await screen.findByText(/75% of values found/);
    await waitFor(() => expect(screen.getByRole("radio")).toBeEnabled());
    await user.click(screen.getByRole("radio"));
    expect((screen.getByRole("radio") as HTMLInputElement).checked).toBe(true);
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await user.click(screen.getAllByRole("button", { name: "Map here" })[1]);
    await screen.findByText(/75% of values found/);
    await waitFor(() => expect(candidatesMock).toHaveBeenLastCalledWith(
      "project-1", "model-1", "shared-product", expect.anything(),
    ));
    expect((screen.getByRole("radio") as HTMLInputElement).checked).toBe(false);
  });
});
