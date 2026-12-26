import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { FactGroupAssistantApplyRequest } from "../../api/types";

const createMock = vi.fn();
const updateMock = vi.fn();
const deleteMock = vi.fn();
const conformedListMock = vi.fn();
const groupsState = {
  isError: false,
  error: null as unknown,
  data: [] as Array<{
    id: string;
    model_id: string;
    name: string;
    slug: string;
    table_bindings: Array<{
      id: string;
      fact_group_id: string;
      model_table_id: string;
      created_at: string;
      updated_at: string;
    }>;
    created_at: string;
    updated_at: string;
  }>,
};

const applyMock = vi.fn();
const aliasCreateMock = vi.fn();
const joinCreateMock = vi.fn();
const assistantState: { data: unknown } = { data: undefined };
const joinsState: { data: unknown[] } = { data: [] };

vi.mock("../../api/client", () => ({
  authApi: { me: vi.fn(async () => ({ id: "author" })) },
  modelsApi: { get: vi.fn(async (_p: string, id: string) => ({ id, deployed_version_id: "v1" })) },
  personasApi: { list: vi.fn(async () => []) },
  fieldCompatibilityApi: { surface: vi.fn(async () => { throw new Error("No scoped fixture requested"); }) },

  factGroupsApi: {
    list: vi.fn(async () => groupsState.data),
    create: (...args: unknown[]) => createMock(...args),
    update: (...args: unknown[]) => updateMock(...args),
    delete: (...args: unknown[]) => deleteMock(...args),
  },
  conformedDimensionsApi: { list: (...args: unknown[]) => conformedListMock(...args) },
  factGroupAssistantApi: {
    get: vi.fn(),
    apply: (...args: unknown[]) => applyMock(...args),
    preview: vi.fn(),
  },
  joinsApi: { create: (...args: unknown[]) => joinCreateMock(...args), update: vi.fn(), delete: vi.fn() },
  modelTablesApi: { create: (...args: unknown[]) => aliasCreateMock(...args) },
}));

vi.mock("../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/hooks")>(),
  useSources: () => ({
    data: [{ id: "source-1" }],
    isLoading: false,
  }),
  useAllModelTables: () => ({
    data: [
      {
        id: "table-orders",
        alias: "orders",
        display_name: "Orders",
        table_type: "fact",
      },
      {
        id: "table-budget",
        alias: "budget",
        display_name: "Budget",
        table_type: "fact",
      },
      {
        id: "table-shipments",
        alias: "orders_shipments",
        display_name: "Orders shipments",
        table_type: "fact",
        alias_of_table_id: "table-orders",
      },
      {
        id: "table-customers",
        alias: "customers",
        display_name: "Customers",
        table_type: "dim_detail",
      },
    ],
    isLoading: false,
  }),
  useFactGroups: () => ({
    data: groupsState.data,
    isLoading: false,
    isError: groupsState.isError,
    error: groupsState.error,
  }),
  useFactGroupAssistant: () => ({ data: assistantState.data, isLoading: false, isError: false }),
  useJoins: () => ({ data: joinsState.data }),
}));

const confirmMock = vi.fn();

vi.mock("../Confirm", () => ({
  useConfirm: () => confirmMock,
}));

import FactGroupsPanel from "./FactGroupsPanel";
import { useBuilderStore } from "../../store/builderStore";
import { useConformedDimensions } from "../../api/hooks";

function ConformedBindingsView() {
  const { data } = useConformedDimensions("project-1", "model-1");
  return <output aria-label="Shared dimension bindings">{data?.[0]?.bindings.length ?? "loading"}</output>;
}

function renderPanel(
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  }),
  showConformedBindings = false,
) {
  return render(
    <MemoryRouter initialEntries={["/projects/project-1/models/model-1"]}>
      <QueryClientProvider client={queryClient}>
        <Routes>
          <Route
            path="/projects/:projectId/models/:modelId"
            element={<><FactGroupsPanel />{showConformedBindings && <ConformedBindingsView />}</>}
          />
        </Routes>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe("FactGroupsPanel", () => {
  beforeEach(() => {
    createMock.mockReset();
    updateMock.mockReset();
    deleteMock.mockReset();
    deleteMock.mockResolvedValue(undefined);
    conformedListMock.mockReset();
    conformedListMock.mockResolvedValue([{ bindings: [{ fact_group_id: "group-1" }] }]);
    confirmMock.mockReset();
    confirmMock.mockResolvedValue(true);
    createMock.mockResolvedValue({ id: "group-1" });
    updateMock.mockResolvedValue({ id: "group-1" });
    groupsState.data = [];
    groupsState.isError = false;
    groupsState.error = null;
    assistantState.data = undefined;
    applyMock.mockReset();
    applyMock.mockResolvedValue({ decision: { id: "decision-1" }, created_tables: {} });
    aliasCreateMock.mockReset();
    aliasCreateMock.mockResolvedValue({ id: "table-orders-alias" });
    joinCreateMock.mockReset();
    joinCreateMock.mockResolvedValue({ id: "join-new" });
    joinsState.data = [];
    useBuilderStore.getState().reset();
  });

  it("creates a combined FactGroup without an anchor or copied table roles", async () => {
    const user = userEvent.setup();
    renderPanel(undefined, true);
    await screen.findByText("1", { selector: "output" });
    createMock.mockImplementationOnce(async () => {
      conformedListMock.mockResolvedValue([{ bindings: [] }]);
      return { id: "group-1" };
    });

    await user.click(screen.getByRole("button", { name: /add fact group/i }));
    await user.type(screen.getByLabelText("Name"), "Orders and budget");
    fireEvent.click(screen.getByLabelText("orders (Fact)"));
    fireEvent.click(screen.getByLabelText("budget (Fact)"));
    fireEvent.click(screen.getByLabelText("customers (Dimension)"));
    await user.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(createMock).toHaveBeenCalledTimes(1));
    expect(createMock).toHaveBeenCalledWith(
      "project-1",
      "model-1",
      expect.objectContaining({
        name: "Orders and budget",
        table_bindings: [
          { model_table_id: "table-orders" },
          { model_table_id: "table-budget" },
          { model_table_id: "table-customers" },
        ],
      }),
    );
    const payload = createMock.mock.calls[0][2];
    expect(payload).not.toHaveProperty("anchor_table_id");
    expect(payload).not.toHaveProperty("measure_ids");
    expect(payload.table_bindings.every((binding: { role?: string }) => binding.role == null)).toBe(true);
    await waitFor(() => expect(screen.getByLabelText("Shared dimension bindings")).toHaveTextContent("0"));
  });

    it("shows a load failure instead of the empty-list message (Bug-10527)", () => {
    groupsState.isError = true;
    groupsState.error = {};
    renderPanel();

    expect(screen.getByText("Fact groups could not be loaded.")).toBeInTheDocument();
    expect(screen.queryByText("No fact groups defined.")).not.toBeInTheDocument();
  });

  it("refreshes the Fact Group Assistant after a fact-group write (Bug-10527)", async () => {
    const user = userEvent.setup();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    renderPanel(queryClient);

    await user.click(screen.getByRole("button", { name: /add fact group/i }));
    await user.type(screen.getByLabelText("Name"), "Orders");
    fireEvent.click(screen.getByLabelText("orders (Fact)"));
    await user.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() =>
      expect(invalidate).toHaveBeenCalledWith({
        queryKey: ["factGroupAssistant", "project-1", "model-1"],
      }),
    );
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["factGroups", "project-1", "model-1"] });
  });

  it("reopens an existing combined group without rewriting a fact as a dimension", async () => {
    const user = userEvent.setup();
    groupsState.data = [
      {
        id: "group-1",
        model_id: "model-1",
        name: "Orders and budget",
        slug: "orders_and_budget",
        table_bindings: [
          {
            id: "bind-1",
            fact_group_id: "group-1",
            model_table_id: "table-orders",
            created_at: "2026-01-01T00:00:00Z",
            updated_at: "2026-01-01T00:00:00Z",
          },
          {
            id: "bind-2",
            fact_group_id: "group-1",
            model_table_id: "table-budget",
            created_at: "2026-01-01T00:00:00Z",
            updated_at: "2026-01-01T00:00:00Z",
          },
        ],
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      },
    ];
    renderPanel();

    expect(screen.getByText(/orders \(Fact\), budget \(Fact\)/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /edit/i }));
    fireEvent.click(screen.getByLabelText("customers (Dimension)"));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(updateMock).toHaveBeenCalledTimes(1));
    expect(updateMock).toHaveBeenCalledWith(
      "project-1",
      "model-1",
      "group-1",
      expect.objectContaining({
        name: "Orders and budget",
        table_bindings: [
          { model_table_id: "table-orders" },
          { model_table_id: "table-budget" },
          { model_table_id: "table-customers" },
        ],
      }),
    );
    const payload = updateMock.mock.calls[0][3];
    expect(payload).not.toHaveProperty("anchor_table_id");
    expect(payload.table_bindings.every((binding: { role?: string }) => binding.role == null)).toBe(true);
  });

  it("creates a second FactGroup from an explicit alias without copying canonical fields", async () => {
    const user = userEvent.setup();
    groupsState.data = [
      {
        id: "group-1",
        model_id: "model-1",
        name: "Orders and budget",
        slug: "orders_and_budget",
        table_bindings: [
          {
            id: "bind-1",
            fact_group_id: "group-1",
            model_table_id: "table-orders",
            created_at: "2026-01-01T00:00:00Z",
            updated_at: "2026-01-01T00:00:00Z",
          },
        ],
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      },
    ];
    renderPanel();

    await user.click(screen.getByRole("button", { name: /add fact group/i }));
    await user.type(screen.getByLabelText("Name"), "Shipment orders");
    fireEvent.click(screen.getByLabelText("orders_shipments (Fact, alias)"));
    fireEvent.click(screen.getByLabelText("customers (Dimension)"));
    await user.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(createMock).toHaveBeenCalledTimes(1));
    expect(createMock).toHaveBeenCalledWith(
      "project-1",
      "model-1",
      expect.objectContaining({
        name: "Shipment orders",
        table_bindings: [
          { model_table_id: "table-shipments" },
          { model_table_id: "table-customers" },
        ],
      }),
    );
    const payload = createMock.mock.calls[0][2];
    expect(payload.table_bindings).not.toEqual(
      expect.arrayContaining([{ model_table_id: "table-orders" }]),
    );
    expect(payload).not.toHaveProperty("measure_ids");
  });

  it("Bug-10504: applies an assistant option and its decision in one call", async () => {
    const user = userEvent.setup();
    groupsState.data = [
      {
        id: "group-1",
        model_id: "model-1",
        name: "Orders",
        slug: "orders",
        table_bindings: [
          {
            id: "bind-1",
            fact_group_id: "group-1",
            model_table_id: "table-orders",
            created_at: "2026-01-01T00:00:00Z",
            updated_at: "2026-01-01T00:00:00Z",
          },
        ],
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      },
    ];
    assistantState.data = {
      blocking: 0,
      decisions: [],
      items: [{
        key: "item-1",
        kind: "table_outside_group",
        severity: "warning",
        blocking: false,
        group_id: "group-1",
        table_ids: ["table-customers"],
        join_ids: [],
        situation: null,
        options: [{ code: "add_tables", table_ids: ["table-customers"] }],
        suggestions: [],
        path_pairs: [],
      }],
    };
    renderPanel(undefined, true);
    await screen.findByText("1", { selector: "output" });
    applyMock.mockImplementationOnce(async () => {
      conformedListMock.mockResolvedValue([{ bindings: [] }]);
      return { decision: { id: "decision-1" }, created_tables: {} };
    });

    expect(screen.getByText("Tables outside Orders")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Add Customers to the group" }));

    await waitFor(() => expect(applyMock).toHaveBeenCalledTimes(1));
    expect(applyMock).toHaveBeenCalledWith("project-1", "model-1", {
      decision: expect.objectContaining({ item_key: "item-1", option_code: "add_tables" }),
      operations: [{
        op: "update_fact_group",
        group_id: "group-1",
        table_bindings: [
          { model_table_id: "table-orders" },
          { model_table_id: "table-customers" },
        ],
      }],
    });
    // No separate per-object write.
    expect(updateMock).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.getByLabelText("Shared dimension bindings")).toHaveTextContent("0"));
  });

  it("warns about a measured path difference without blocking deployment", () => {
    assistantState.data = {
      blocking: 0,
      decisions: [],
      items: [{
        key: "item-2",
        kind: "several_paths",
        severity: "warning",
        blocking: false,
        group_id: null,
        table_ids: ["table-orders", "table-customers"],
        join_ids: ["join-1", "join-2"],
        situation: "direct_vs_indirect",
        options: [{ code: "remove_indirect_join", join_id: "join-2" }],
        suggestions: [],
        path_pairs: [{
          key: "pair-1",
          anchor_table_id: "table-orders",
          target_table_id: "table-customers",
          planned_join_ids: ["join-1"],
          alternative_join_ids: ["join-2"],
          proof: { measured: true, equivalent: false, metrics: { n_differing: 1 }, reason: "measured" },
        }],
      }],
    };
    renderPanel();

    expect(screen.queryByText("Blocks deploy")).not.toBeInTheDocument();
    expect(screen.getByText("Needs attention")).toBeInTheDocument();
    expect(screen.getByText("Differs at the last deploy: 1 unmatched value.")).toBeInTheDocument();
  });

  it.each([
    {
      code: "remove_closing_join",
      action: "closing join",
      cardinality: "many_to_one",
      cardinalityLabel: " (Many to one (many left rows, one right row))",
      situation: "fact_loop",
    },
    {
      code: "remove_indirect_join",
      action: "indirect join",
      cardinality: null,
      cardinalityLabel: "",
      situation: "direct_vs_indirect",
    },
  ])("names the $action before removal and records the action after refresh", async ({
    code, action, cardinality, cardinalityLabel, situation,
  }) => {
    const user = userEvent.setup();
    const joinId = "retired-join-id";
    joinsState.data = [{
      id: joinId,
      left_table_id: "table-orders",
      right_table_id: "table-customers",
      key_pair_labels: ["customer_id = id"],
    }];
    assistantState.data = {
      blocking: 0,
      decisions: [],
      items: [{
        key: "remove-path",
        kind: "several_paths",
        severity: "warning",
        blocking: false,
        group_id: null,
        table_ids: ["table-orders", "table-customers"],
        join_ids: [joinId],
        situation,
        options: [{ code, join_id: joinId, cardinality }],
        suggestions: [],
        path_pairs: [],
      }],
    };
    applyMock.mockImplementationOnce(async (_projectId, _modelId, request: FactGroupAssistantApplyRequest) => {
      const decision = { ...request.decision, id: "decision-1", decided_by: "Alex", decided_at: null };
      joinsState.data = [];
      assistantState.data = { blocking: 0, decisions: [decision], items: [] };
      return { decision, created_tables: {} };
    });
    renderPanel();

    await user.click(screen.getByRole("button", {
      name: `Remove the ${action} Orders ↔ Customers (customer_id = id)${cardinalityLabel}`,
    }));

    expect(await screen.findByText(`Last applied: Removed ${action} by Alex`)).toBeInTheDocument();
    expect(applyMock).toHaveBeenCalledWith("project-1", "model-1", expect.objectContaining({
      decision: expect.objectContaining({ option: { code, join_id: joinId, cardinality } }),
      operations: [{ op: "delete_join", join_id: joinId }],
    }));
  });

  it("keeps current recommendations available when saved action details are incomplete", () => {
    assistantState.data = {
      blocking: 0,
      decisions: [{
        option_code: "add_tables",
        option: { table_ids: null },
        decided_by: "Alex",
        decided_at: null,
      }],
      items: [{
        key: "suggest-groups",
        kind: "suggested_groups",
        severity: "info",
        blocking: false,
        group_id: null,
        table_ids: [],
        join_ids: [],
        options: [{ code: "apply_suggested_groups" }],
        suggestions: [],
        path_pairs: [],
      }],
    };
    renderPanel();

    expect(screen.getByRole("button", { name: "Apply the suggested groups" })).toBeEnabled();
    expect(screen.getByText("Last applied: Assistant recommendation by Alex")).toBeInTheDocument();
  });

  it("replaces a fact bound in a second group with an alias that carries its joins", async () => {
    const user = userEvent.setup();
    const binding = (id: string, group: string, table: string) => ({
      id, fact_group_id: group, model_table_id: table,
      created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
    });
    groupsState.data = [
      { id: "group-a", model_id: "model-1", name: "Orders", slug: "orders",
        table_bindings: [binding("b1", "group-a", "table-orders")],
        created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" },
      { id: "group-b", model_id: "model-1", name: "Customers view", slug: "customers_view",
        table_bindings: [binding("b2", "group-b", "table-orders"), binding("b3", "group-b", "table-customers")],
        created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" },
    ];
    joinsState.data = [{
      id: "join-1", left_table_id: "table-orders", right_table_id: "table-customers",
      join_type: "left", cardinality: "many_to_one", population_participation: "preserve_base_rows",
      left_column_name: "customer_id", right_column_name: "customer_id",
    }];
    assistantState.data = {
      blocking: 1,
      decisions: [],
      items: [{
        key: "item-3", kind: "fact_in_two_groups", severity: "blocking", blocking: true,
        group_id: "group-a", table_ids: ["table-orders"], join_ids: [], situation: null,
        options: [{ code: "alias_fact", table_id: "table-orders", group_ids: ["group-b"] }],
        suggestions: [], path_pairs: [],
      }],
    };
    renderPanel();

    await user.click(screen.getByRole("button", { name: "Use an alias of Orders in the other groups" }));

    await waitFor(() => expect(applyMock).toHaveBeenCalledTimes(1));
    const { operations } = applyMock.mock.calls[0][2];
    expect(operations).toEqual([
      expect.objectContaining({
        op: "create_table_alias",
        ref: "@alias_0",
        table: expect.objectContaining({
          alias_of_table_id: "table-orders", display_name: "Orders (Customers view)",
        }),
      }),
      {
        op: "create_join",
        copy_population_from_join_id: "join-1",
        join: expect.objectContaining({
          left_table_id: "@alias_0", right_table_id: "table-customers",
          left_column_name: "customer_id", right_column_name: "customer_id", join_type: "left",
        }),
      },
      {
        op: "update_fact_group",
        group_id: "group-b",
        table_bindings: [
          { model_table_id: "@alias_0" },
          { model_table_id: "table-customers" },
        ],
      },
    ]);
    expect(aliasCreateMock).not.toHaveBeenCalled();
    expect(joinCreateMock).not.toHaveBeenCalled();
    expect(updateMock).not.toHaveBeenCalled();
  });

  it("Bug-10504: a failed apply names the failed step and reason and says nothing was changed", async () => {
    const user = userEvent.setup();
    const binding = (id: string, group: string, table: string) => ({
      id, fact_group_id: group, model_table_id: table,
      created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
    });
    groupsState.data = [
      { id: "group-a", model_id: "model-1", name: "Orders", slug: "orders",
        table_bindings: [binding("b1", "group-a", "table-orders")],
        created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" },
      { id: "group-b", model_id: "model-1", name: "Customers view", slug: "customers_view",
        table_bindings: [binding("b2", "group-b", "table-orders"), binding("b3", "group-b", "table-customers")],
        created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" },
    ];
    joinsState.data = [{
      id: "join-1", left_table_id: "table-orders", right_table_id: "table-customers",
      join_type: "left", cardinality: "many_to_one", population_participation: "preserve_base_rows",
      left_column_name: "customer_id", right_column_name: "customer_id",
    }];
    assistantState.data = {
      blocking: 1,
      decisions: [],
      items: [{
        key: "item-3", kind: "fact_in_two_groups", severity: "blocking", blocking: true,
        group_id: "group-a", table_ids: ["table-orders"], join_ids: [], situation: null,
        options: [{ code: "alias_fact", table_id: "table-orders", group_ids: ["group-b"] }],
        suggestions: [], path_pairs: [],
      }],
    };
    applyMock.mockRejectedValue({
      response: {
        status: 404,
        data: {
          detail: {
            code: "assistant_apply_step_failed",
            message: "Step 2 of 4 (create_join: ...) failed",
            step: 2,
            step_count: 4,
            operation: "create_join",
            target: "Orders (Customers view) -> Customers (customer_id = customer_id)",
            reason: "Right table not found",
            reason_status: 404,
            changed: false,
          },
        },
      },
    });
    renderPanel(undefined, true);
    await screen.findByText("1", { selector: "output" });

    await user.click(screen.getByRole("button", { name: "Use an alias of Orders in the other groups" }));

    expect(await screen.findByText(
      "Step 2 of 4 failed: creating join Orders (Customers view) -> Customers (customer_id = customer_id). "
      + "Reason: Right table not found. No changes were made: the model is as it was before you pressed Apply.",
    )).toBeInTheDocument();
    expect(screen.queryByText(/already saved/)).not.toBeInTheDocument();
    expect(applyMock).toHaveBeenCalledTimes(1);
    expect(aliasCreateMock).not.toHaveBeenCalled();
    expect(joinCreateMock).not.toHaveBeenCalled();
    expect(updateMock).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Use an alias of Orders in the other groups" })).toBeEnabled(),
    );
    expect(conformedListMock).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText("Shared dimension bindings")).toHaveTextContent("1");
  });
  describe("taking a lookup table out of a group that composite measures use", () => {
    const warning = {
      response: {
        status: 409,
        data: {
          detail: {
            code: "IMPACT_ACKNOWLEDGEMENT_REQUIRED",
            analysis_id: "sha256:reviewed",
            message:
              "Taking 'Customers' out of fact group 'Orders' leaves these composite measures without a measure they are built from: 'Units plus weight' (model 'Logistics').",
          },
        },
      },
    };

    function groupWithLookup() {
      const stamp = "2026-01-01T00:00:00Z";
      groupsState.data = [
        {
          id: "group-1",
          model_id: "model-1",
          name: "Orders",
          slug: "orders",
          table_bindings: ["table-orders", "table-customers"].map((id, i) => ({
            id: `bind-${i}`,
            fact_group_id: "group-1",
            model_table_id: id,
            created_at: stamp,
            updated_at: stamp,
          })),
          created_at: stamp,
          updated_at: stamp,
        },
      ];
    }

    async function untickLookupAndSave() {
      const user = userEvent.setup();
      renderPanel();
      await user.click(screen.getByRole("button", { name: /edit/i }));
      fireEvent.click(screen.getByLabelText("customers (Dimension)"));
      await user.click(screen.getByRole("button", { name: "Save" }));
    }

    it("shows the service's warning and repeats the change once confirmed", async () => {
      groupWithLookup();
      updateMock.mockRejectedValueOnce(warning);
      confirmMock.mockResolvedValue(true);

      await untickLookupAndSave();

      await waitFor(() => expect(updateMock).toHaveBeenCalledTimes(2));
      expect(confirmMock).toHaveBeenCalledWith(
        expect.objectContaining({ message: warning.response.data.detail.message }),
      );
      const bindings = { table_bindings: [{ model_table_id: "table-orders" }] };
      expect(updateMock.mock.calls[0].slice(3)).toEqual([expect.objectContaining(bindings)]);
      expect(updateMock.mock.calls[1].slice(3)).toEqual([
        expect.objectContaining(bindings),
        { impactAnalysisIds: ["sha256:reviewed"] },
      ]);
    });

    it("changes nothing when the warning is not confirmed", async () => {
      groupWithLookup();
      updateMock.mockRejectedValueOnce(warning);
      confirmMock.mockResolvedValue(false);

      const queryClient = new QueryClient();
      const invalidate = vi.spyOn(queryClient, "invalidateQueries");
      const user = userEvent.setup();
      renderPanel(queryClient, true);
      await screen.findByText("1", { selector: "output" });
      await user.click(screen.getByRole("button", { name: /edit/i }));
      fireEvent.click(screen.getByLabelText("customers (Dimension)"));
      await user.click(screen.getByRole("button", { name: "Save" }));

      await waitFor(() => expect(confirmMock).toHaveBeenCalledTimes(1));
      expect(updateMock).toHaveBeenCalledTimes(1);
      expect(invalidate).not.toHaveBeenCalled();
      expect(conformedListMock).toHaveBeenCalledTimes(1);
      expect(screen.getByLabelText("Shared dimension bindings")).toHaveTextContent("1");
      // The edit dialog stays open so the modeller can change the selection.
      expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
    });

    it("refreshes only this model's shared bindings after a committed group update", async () => {
      groupWithLookup();
      const queryClient = new QueryClient({ defaultOptions: { queries: { staleTime: 30_000 } } });
      const otherKey = ["conformedDimensions", "project-1", "model-elsewhere"];
      queryClient.setQueryData(otherKey, [{ bindings: [{ fact_group_id: "other-group" }] }]);
      const user = userEvent.setup();
      renderPanel(queryClient, true);
      await screen.findByText("1", { selector: "output" });
      updateMock.mockImplementationOnce(async () => {
        conformedListMock.mockResolvedValue([{ bindings: [] }]);
        return { id: "group-1" };
      });
      await user.click(screen.getByRole("button", { name: /edit/i }));
      fireEvent.click(screen.getByLabelText("customers (Dimension)"));
      await user.click(screen.getByRole("button", { name: "Save" }));

      await waitFor(() => expect(screen.getByLabelText("Shared dimension bindings")).toHaveTextContent("0"));
      expect(updateMock).toHaveBeenCalledTimes(1);
      expect(queryClient.getQueryState(otherKey)?.isInvalidated).toBe(false);
    });

    it("removes deleted group bindings from the cached shared-dimension view", async () => {
      groupWithLookup();
      const user = userEvent.setup();
      renderPanel(undefined, true);
      await screen.findByText("1", { selector: "output" });
      deleteMock.mockImplementationOnce(async () => {
        conformedListMock.mockResolvedValue([{ bindings: [] }]);
      });
      await user.click(screen.getByRole("button", { name: "Delete" }));

      await waitFor(() => expect(screen.getByLabelText("Shared dimension bindings")).toHaveTextContent("0"));
      expect(deleteMock).toHaveBeenCalledWith("project-1", "model-1", "group-1");
    });
  });
});
