import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { useAggregates, useJoins } from "../../../api/hooks";
import { isAggregateRebuildable } from "../../Refresh/eligibility";
import TableEditDialog from "./index";
import { useBuilderStore } from "../../../store/builderStore";
import type { ModelTable, TableAttribute } from "../../../api/types";

const mockUpdateTable = vi.fn();
const mockRenamePreview = vi.fn();
const mockBulkRename = vi.fn();
const mockUpdateColumn = vi.fn();
const mockCreateUda = vi.fn();
const mockUpdateUda = vi.fn();
const mockValidateUda = vi.fn();
const mockListAttrs = vi.fn();
const mockSyncColumns = vi.fn();
const mockListUda = vi.fn();
const mockFunctionCatalog = vi.fn();
const mockSurface = vi.fn();
const mockListDataTags = vi.fn();

const mockListMeasures = vi.fn();
const mockListDimensions = vi.fn();
const mockCreateDimension = vi.fn();
const mockListAggregates = vi.fn();
const mockListJoins = vi.fn();

vi.mock("../../../api/client", () => ({
  authApi: { me: vi.fn(async () => ({ id: "author" })) },
  modelsApi: {
    get: vi.fn(async () => ({ id: "mdl-1", deployed_version_id: "v1", caller_can_author: true })),
    bulkRenameAttributes: (...args: unknown[]) => mockBulkRename(...args),
  },
  personasApi: { list: vi.fn(async () => [{ id: "persona" }]) },
  factGroupsApi: { list: vi.fn(async () => [{ id: "g1" }, { id: "g2" }]) },
  fieldCompatibilityApi: { surface: (...args: unknown[]) => mockSurface(...args) },
  dataTagsApi: { list: (...args: unknown[]) => mockListDataTags(...args) },
  modelTablesApi: {
    update: (...args: unknown[]) => mockUpdateTable(...args),
    analyze: vi.fn(),
    renamePreview: (...args: unknown[]) => mockRenamePreview(...args),
  },
  tableAttributesApi: {
    list: (...args: unknown[]) => mockListAttrs(...args),
    updateColumn: (...args: unknown[]) => mockUpdateColumn(...args),
    delete: vi.fn(),
    syncColumns: (...args: unknown[]) => mockSyncColumns(...args),
  },
  userDefinedAttributesApi: {
    list: (...args: unknown[]) => mockListUda(...args),
    create: (...args: unknown[]) => mockCreateUda(...args),
    update: (...args: unknown[]) => mockUpdateUda(...args),
    validate: (...args: unknown[]) => mockValidateUda(...args),
    functionCatalog: (...args: unknown[]) => mockFunctionCatalog(...args),
  },
  connectionsApi: {
    discoverColumns: vi.fn(),
  },
  measuresApi: {
    list: (...args: unknown[]) => mockListMeasures(...args),
    create: vi.fn(),
  },
  dimensionsApi: {
    list: (...args: unknown[]) => mockListDimensions(...args),
    create: (...args: unknown[]) => mockCreateDimension(...args),
  },
  aggregatesApi: { list: (...args: unknown[]) => mockListAggregates(...args) },
  joinsApi: { list: (...args: unknown[]) => mockListJoins(...args) },
}));

const fakeTable: ModelTable = {
  id: "tbl-1",
  model_id: "mdl-1",
  source_id: "src-1",
  table_type: "fact",
  physical_name: "fct_sales",
  alias: "sales",
  display_name: "Sales",
  description: null,
  row_count_estimate: 1000,
  last_stats_at: null,
  created_at: "2026-04-01T00:00:00Z",
  updated_at: "2026-04-01T00:00:00Z",
};

const fakePhysical: TableAttribute = {
  kind: "physical",
  id: "col-1",
  table_id: "tbl-1",
  name: "amount",
  display_name: null,
  description: null,
  is_hidden: false,
  is_primary_key: false,
  data_type: "numeric",
  is_user_defined: false,
  validated: true,
  validation_error: null,
};

function renderDialog(qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  }), relatedPanel?: ReactNode) {
  const dialog = (table: ModelTable) => (
    <QueryClientProvider client={qc}>
      <TableEditDialog
        open
        onClose={() => {}}
        projectId="proj-1"
        modelId="mdl-1"
        sourceId="src-1"
        table={table}
        connectionId="conn-1"
      />
      {relatedPanel}
    </QueryClientProvider>,
  );
  const view = render(dialog(fakeTable));
  return { ...view, refreshTable: (table: ModelTable) => view.rerender(dialog(table)) };
}

describe("TableEditDialog", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockSyncColumns.mockReset();
    useBuilderStore.getState().reset();
    mockSurface.mockResolvedValue({ model_id: "mdl-1", deployed_version_id: "v1", persona_id: "persona", fact_group_id: "g1",
      targets: [{ kind: "table", id: "tbl-1", status: "partial" }, { kind: "column", id: "col-1", status: "unavailable" }] });
    mockListAttrs.mockResolvedValue([fakePhysical]);
    mockListDataTags.mockResolvedValue([]);
    mockListUda.mockResolvedValue([]);
    mockFunctionCatalog.mockResolvedValue([]);
    mockUpdateTable.mockResolvedValue(undefined);
    mockUpdateColumn.mockImplementation(async (_project, _model, _table, _column, patch) => ({
      ...fakePhysical, ...patch,
    }));
    mockRenamePreview.mockResolvedValue([]);
    mockCreateUda.mockResolvedValue(undefined);
    mockListMeasures.mockResolvedValue([]);
    mockListDimensions.mockResolvedValue([]);
  });

  it("renders all four tabs and opens on Table Details by default", () => {
    renderDialog();
    expect(screen.getByRole("tab", { name: /table details/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /classification/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /business description/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /attributes/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /table details/i })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByLabelText(/^alias$/i)).toBeInTheDocument();
  });

  it("keeps the alias draft while refreshed details update untouched fields", async () => {
    const user = userEvent.setup();
    const { refreshTable } = renderDialog();
    const aliasInput = screen.getByLabelText(/^alias$/i) as HTMLInputElement;
    await user.clear(aliasInput);
    await user.type(aliasInput, "sales_v2");
    expect(aliasInput.value).toBe("sales_v2");

    await user.click(screen.getByRole("tab", { name: /business description/i }));
    await waitFor(() =>
      expect(screen.getByRole("tab", { name: /business description/i })).toHaveAttribute(
        "aria-selected",
        "true",
      ),
    );
    refreshTable({ ...fakeTable, display_name: "Sales from source" });

    await user.click(screen.getByRole("tab", { name: /table details/i }));
    const aliasAfter = screen.getByLabelText(/^alias$/i) as HTMLInputElement;
    expect(aliasAfter.value).toBe("sales_v2");
    expect(screen.getByLabelText(/^display name$/i)).toHaveValue("Sales from source");
  });

  it("shows data tags on table attributes in a read-only Builder", async () => {
    useBuilderStore.getState().setReadOnly(true);
    mockListDataTags.mockResolvedValue([{
      id: "tag-1",
      tag_name: "Financial",
      columns: [{ column_id: fakePhysical.id, table_name: "sales", column_name: "amount" }],
    }]);
    try {
      renderDialog();
      await userEvent.click(screen.getByRole("tab", { name: /attributes/i }));
      expect(await screen.findByText("Financial")).toBeVisible();
      expect(screen.queryByRole("button", { name: /^add$|remove from metadata/i })).toBeNull();
    } finally {
      act(() => useBuilderStore.getState().setReadOnly(false));
    }
  });

  it("Table Details Save calls modelTablesApi.update only", async () => {
    const user = userEvent.setup();
    renderDialog();
    const aliasInput = screen.getByLabelText(/^alias$/i);
    await user.clear(aliasInput);
    await user.type(aliasInput, "sales_v2");
    const saveBtn = screen.getByRole("button", { name: /^save$/i });
    await user.click(saveBtn);
    await waitFor(() => expect(mockUpdateTable).toHaveBeenCalledTimes(1));
    expect(mockUpdateTable).toHaveBeenCalledWith(
      "proj-1",
      "mdl-1",
      "src-1",
      "tbl-1",
      expect.objectContaining({ alias: "sales_v2" }),
    );
    expect(mockUpdateColumn).not.toHaveBeenCalled();
    expect(mockCreateUda).not.toHaveBeenCalled();
  });

  it("Business Description tab Save calls tableAttributesApi.updateColumn only", async () => {
    const user = userEvent.setup();
    renderDialog();
    await user.click(screen.getByRole("tab", { name: /business description/i }));

    // Both tabs are kept mounted, so disambiguate the per-column display name
    // field by its placeholder (the physical column name).
    const displayInput = await screen.findByPlaceholderText("amount");
    await user.type(displayInput, "Amount");

    // The bottom-of-tab Save button triggers updateColumn for every dirty draft.
    const saveAllBtn = await screen.findByRole("button", { name: /^save$/i });
    await user.click(saveAllBtn);

    await waitFor(() => expect(mockUpdateColumn).toHaveBeenCalledTimes(1));
    expect(mockUpdateColumn).toHaveBeenCalledWith(
      "proj-1",
      "mdl-1",
      "tbl-1",
      "col-1",
      expect.objectContaining({ display_name: "Amount" }),
    );
    expect(mockUpdateTable).not.toHaveBeenCalled();
    expect(mockCreateUda).not.toHaveBeenCalled();
  });

  it("retains failed column edits after refetch and retries only the unsaved fields", async () => {
    const quantity = { ...fakePhysical, id: "col-2", name: "quantity" };
    const savedAmount = { ...fakePhysical, display_name: "Amount label" };
    mockListAttrs.mockResolvedValue([fakePhysical, quantity]);
    mockUpdateColumn.mockImplementationOnce(async () => {
      mockListAttrs.mockResolvedValue([savedAmount, { ...quantity, is_primary_key: true }]);
      return savedAmount;
    }).mockRejectedValueOnce({ response: { data: { detail: "Could not save quantity yet." } } });
    const user = userEvent.setup();
    renderDialog();
    await user.click(screen.getByRole("tab", { name: /business description/i }));
    await user.type(await screen.findByPlaceholderText("amount"), "Amount label");
    await user.type(screen.getByPlaceholderText("quantity"), "Quantity label");
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    expect(await screen.findByText("Could not save quantity yet.")).toBeVisible();
    await waitFor(() => expect(screen.getByRole("checkbox", { name: /declare quantity as primary key/i })).toBeChecked());
    expect(screen.getByPlaceholderText("amount")).toHaveValue("Amount label");
    expect(screen.getByPlaceholderText("quantity")).toHaveValue("Quantity label");
    mockUpdateColumn.mockImplementationOnce(async () => {
      const savedQuantity = { ...quantity, display_name: "Quantity label", is_primary_key: true };
      mockListAttrs.mockResolvedValue([savedAmount, savedQuantity]);
      return savedQuantity;
    });
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(screen.getByPlaceholderText("quantity")).toBeEnabled());
    expect(screen.getByRole("button", { name: /^save$/i })).toBeDisabled();
    expect(mockUpdateColumn).toHaveBeenCalledTimes(3);
    expect(mockUpdateColumn).toHaveBeenLastCalledWith(
      "proj-1", "mdl-1", "tbl-1", "col-2", { display_name: "Quantity label" },
    );
  });

  it("shows errors for denied renames and alias reverts and keeps the rename draft for retry", async () => {
    const user = userEvent.setup();
    mockRenamePreview.mockResolvedValueOnce([
      { type: "measure", id: "measure-1", source_column_name: "amount", current_name: "sales_amount", suggested_name: "orders_amount" },
    ]);
    mockUpdateTable.mockResolvedValueOnce(undefined)
      .mockRejectedValueOnce({ response: { data: { detail: "The original alias is already in use." } } });
    mockBulkRename.mockRejectedValueOnce({ response: { data: { detail: { message: "The measure name is already in use." } } } })
      .mockResolvedValueOnce(undefined);
    renderDialog();
    fireEvent.change(screen.getByLabelText(/^alias$/i), { target: { value: "orders" } });
    await user.click(screen.getByRole("button", { name: /^save$/i }));
    const renameDialog = within(await screen.findByRole("dialog", { name: "Review attribute renames" }));
    const editedName = renameDialog.getByRole("textbox");
    fireEvent.change(editedName, { target: { value: "my_orders_amount" } });
    await user.click(renameDialog.getByRole("button", { name: "Apply renames" }));
    expect(await renameDialog.findByText("The measure name is already in use.")).toBeVisible();
    await user.click(renameDialog.getByRole("button", { name: "Revert alias change" }));
    expect(await renameDialog.findByText("The original alias is already in use.")).toBeVisible();
    expect(editedName).toHaveValue("my_orders_amount");
    await user.click(renameDialog.getByRole("button", { name: "Apply renames" }));
    expect(await screen.findByText(/Attribute names updated/)).toBeVisible();
    expect(mockBulkRename).toHaveBeenLastCalledWith(
      "proj-1", "mdl-1", [{ type: "measure", id: "measure-1", name: "my_orders_amount" }],
    );
  });

  it("explains when the alias was saved but the rename preview failed", async () => {
    const user = userEvent.setup();
    mockRenamePreview.mockRejectedValueOnce({ response: { data: { detail: "Preview is temporarily unavailable." } } });
    renderDialog();
    fireEvent.change(screen.getByLabelText(/^alias$/i), { target: { value: "orders" } });
    await user.click(screen.getByRole("button", { name: /^save$/i }));
    expect(await screen.findByText(/The alias was saved.*Preview is temporarily unavailable/)).toBeVisible();
    expect(screen.queryByRole("dialog", { name: "Review attribute renames" })).toBeNull();
  });

  it("shows newly synced columns and expires cached fields for the synced model", async () => {
    mockListAttrs.mockResolvedValue([]);
    mockSyncColumns.mockImplementationOnce(async () => {
      mockListAttrs.mockResolvedValue([{ ...fakePhysical, name: "customer_key" }]);
      mockListAggregates.mockResolvedValue([{ id: "agg-1", status: "pending" }]);
      mockListJoins.mockResolvedValue([{ id: "join-1", warnings: [] }]);
    });
    const user = userEvent.setup();
    const qc = new QueryClient({ defaultOptions: { queries: { staleTime: 30_000 } } });
    const relatedKeys = [
      ["tableAttributes", "proj-1", "mdl-1", "alias-table"],
      ["modelTablesWithAttributes", "proj-1", "mdl-1"],
      ["userDefinedAttributes", "proj-1", "mdl-1", "alias-table"],
      ["dimensions", "proj-1", "mdl-1", { factGroupId: "another-fact" }],
      ["measures", "proj-1", "mdl-1", { factGroupId: "another-fact" }],
    ];
    const otherModelKeys = ["measures", "aggregates", "joins"].map((key) => [key, "proj-1", "mdl-2"]);
    for (const key of [...relatedKeys, ...otherModelKeys]) qc.setQueryData(key, []);
    qc.setQueryData(["aggregates", "proj-1", "mdl-1"], [{ id: "agg-1", status: "disabled" }]);
    qc.setQueryData(["joins", "proj-1", "mdl-1"], [{ id: "join-1", warnings: ["Join column types differ"] }]);
    function DependentState() {
      const aggregate = useAggregates("proj-1", "mdl-1").data?.[0];
      const join = useJoins("proj-1", "mdl-1").data?.[0];
      return (
        <>
          <span>{aggregate && (isAggregateRebuildable(aggregate) ? "Can rebuild" : "Cannot rebuild")}</span>
          <span>{join?.warnings?.[0] ?? "Join has no warnings"}</span>
        </>
      );
    }
    renderDialog(qc, <DependentState />);
    expect(screen.getByText("Cannot rebuild")).toBeInTheDocument();
    expect(screen.getByText("Join column types differ")).toBeInTheDocument();
    await user.click(screen.getByRole("tab", { name: /business description/i }));
    await user.click(await screen.findByRole("button", { name: /^sync columns from source$/i }));
    expect(await screen.findByPlaceholderText("customer_key")).toBeVisible();
    expect(await screen.findByText("Can rebuild")).toBeInTheDocument();
    expect(await screen.findByText("Join has no warnings")).toBeInTheDocument();
    for (const key of relatedKeys) expect(qc.getQueryState(key)?.isInvalidated).toBe(true);
    for (const key of otherModelKeys) expect(qc.getQueryState(key)?.isInvalidated).toBe(false);
  });

  it("classifies a new calculated field in the same step, as the Classification tab does (Bug-10642)", async () => {
    const user = userEvent.setup();
    mockCreateUda.mockResolvedValue({ id: "uda-new", name: "year_month" });
    mockCreateDimension.mockResolvedValue({});
    renderDialog();
    await user.click(screen.getByRole("tab", { name: /attributes/i }));

    await user.type(await screen.findByLabelText(/^name/i), "year_month");
    await user.type(screen.getByLabelText(/expression/i), "1");
    await user.click(screen.getByRole("button", { name: /^add$/i }));

    await waitFor(() =>
      expect(mockCreateDimension).toHaveBeenCalledWith("proj-1", "mdl-1", {
        name: "year_month",
        display_name: "Year Month",
        user_defined_attribute_id: "uda-new",
      }),
    );
  });

  it("refreshes the functions offered when the table editor is reopened after a source change", async () => {
    const user = userEvent.setup();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    mockFunctionCatalog.mockResolvedValue([
      { name: "SIND", signature: "sind(angle)", template: "sind(amount)", description: "Sine in degrees" },
    ]);
    const firstEditor = renderDialog(qc);
    await user.click(screen.getByRole("tab", { name: /attributes/i }));
    await waitFor(() => expect(screen.getByRole("combobox", { name: "Function" })).not.toHaveAttribute("aria-disabled"));
    await user.click(screen.getByRole("combobox", { name: "Function" }));
    expect(await screen.findByRole("option", { name: "SIND" })).toBeVisible();
    firstEditor.unmount();

    mockFunctionCatalog.mockResolvedValue([
      { name: "SIN", signature: "sin(angle)", template: "sin(amount)", description: "Sine in radians" },
    ]);
    renderDialog(qc);
    await user.click(screen.getByRole("tab", { name: /attributes/i }));
    await waitFor(() => expect(screen.getByRole("combobox", { name: "Function" })).not.toHaveAttribute("aria-disabled"));
    await user.click(screen.getByRole("combobox", { name: "Function" }));
    expect(await screen.findByRole("option", { name: "SIN" })).toBeVisible();
    expect(screen.queryByRole("option", { name: "SIND" })).toBeNull();
  });

  it("keeps a generated formula locked and asks for repair only after Validate passes", async () => {
    const user = userEvent.setup();
    const expression = "CAST(EXTRACT(YEAR FROM (payment_date)) AS INTEGER)";
    const generatedAttr: TableAttribute = {
      kind: "user_defined",
      id: "uda-gen-1",
      table_id: "tbl-1",
      name: "payment_date_year",
      display_name: null,
      description: null,
      is_hidden: false,
      is_primary_key: false,
      data_type: "integer",
      is_user_defined: true,
      is_generated: true,
      expression,
      validated: false,
      validation_error: "Source type changed",
    };
    mockListAttrs.mockResolvedValue([fakePhysical, generatedAttr]);
    mockListUda.mockResolvedValue([
      {
        id: "uda-gen-1",
        table_id: "tbl-1",
        model_id: "mdl-1",
        name: "payment_date_year",
        expression,
        output_data_type: "integer",
        description: null,
        validated: false,
        validation_error: generatedAttr.validation_error,
        is_generated: true,
        referenced_columns: ["payment_date"],
        created_at: "2026-04-01T00:00:00Z",
        updated_at: "2026-04-01T00:00:00Z",
      },
    ]);
    mockUpdateUda.mockResolvedValue({});
    mockValidateUda.mockResolvedValue({
      parse_valid: true,
      columns_resolved: true,
      live_validation: { executed: true, success: true, error: null, sample_value: "2026" },
    });

    renderDialog();
    await user.click(screen.getByRole("tab", { name: /attributes/i }));

    const editBtn = await screen.findByRole("button", { name: /edit formula/i });
    await user.click(editBtn);

    // The expression textarea is disabled for generated UDAs; name stays editable.
    const exprField = await screen.findByDisplayValue(expression);
    expect(exprField).toBeDisabled();
    const nameField = screen.getByDisplayValue("payment_date_year");
    expect(nameField).not.toBeDisabled();

    await user.type(screen.getByLabelText(/^description$/i), "Calendar year");
    await user.click(screen.getByRole("button", { name: /^update$/i }));
    await waitFor(() => expect(mockUpdateUda).toHaveBeenCalledTimes(1));
    expect(mockUpdateUda.mock.calls[0][4]).toEqual(expect.objectContaining({
      description: "Calendar year",
    }));
    expect(mockUpdateUda.mock.calls[0][4]).not.toHaveProperty("revalidate");
    await waitFor(() => expect(screen.queryByRole("button", { name: /^update$/i })).toBeNull());

    await user.click(await screen.findByRole("button", { name: /edit formula/i }));
    await user.click(screen.getByRole("button", { name: /^validate$/i }));
    await screen.findByText(/validation passed/i);
    expect(mockUpdateUda).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: /^update$/i }));
    await waitFor(() => expect(mockUpdateUda).toHaveBeenCalledWith(
      "proj-1", "mdl-1", "tbl-1", generatedAttr.id,
      expect.objectContaining({ expression, revalidate: true }),
    ));
  });

  it("persists declared primary keys from the Business Description tab", async () => {
    const user = userEvent.setup();
    renderDialog();
    await user.click(screen.getByRole("tab", { name: /business description/i }));
    await user.click(await screen.findByRole("checkbox", { name: /declare amount as primary key/i }));
    await user.click(await screen.findByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(mockUpdateColumn).toHaveBeenCalledTimes(1));
    expect(mockUpdateColumn).toHaveBeenCalledWith(
      "proj-1",
      "mdl-1",
      "tbl-1",
      "col-1",
      expect.objectContaining({ is_primary_key: true }),
    );
  });
});
describe("scoped mounted table actions", () => {
  beforeEach(() => {
    useBuilderStore.getState().reset();
    useBuilderStore.getState().setWorkingPrincipal(JSON.stringify(["", "author"]));
    vi.clearAllMocks();
    mockListAttrs.mockResolvedValue([fakePhysical]);
    mockListUda.mockResolvedValue([]);
    mockFunctionCatalog.mockResolvedValue([]);
    mockListMeasures.mockResolvedValue([]);
    mockListDimensions.mockResolvedValue([]);
    mockSurface.mockResolvedValue({ model_id: "mdl-1", deployed_version_id: "v1", persona_id: null, fact_group_id: "g1",
      targets: [{ kind: "table", id: "tbl-1", status: "partial" }, { kind: "column", id: "col-1", status: "unavailable" }] });
  });
  it("stops a bulk action after its first write when context changes, even when the new group also allows the columns", async () => {
    const user = userEvent.setup();
    mockListAttrs.mockResolvedValue([fakePhysical, { ...fakePhysical, id: "col-2", name: "quantity" }]);
    mockSurface.mockImplementation(async (_p, _m, scope) => ({
      model_id: "mdl-1", deployed_version_id: "v1", persona_id: null, fact_group_id: scope.factGroupId,
      targets: [{ kind: "table", id: "tbl-1", status: "available" },
        { kind: "column", id: "col-1", status: "available" }, { kind: "column", id: "col-2", status: "available" }],
    }));
    let finish!: (column: TableAttribute) => void;
    mockUpdateColumn.mockImplementationOnce(() => new Promise<TableAttribute>((resolve) => { finish = resolve; }));
    useBuilderStore.getState().setWorkingSelection("proj-1", "mdl-1", { factGroupId: "g1" });
    renderDialog();
    await user.click(screen.getByRole("tab", { name: /business description/i }));
    const first = await screen.findByPlaceholderText("amount");
    await waitFor(() => expect(first).not.toBeDisabled());
    await user.type(first, "Amount label");
    await user.type(screen.getByPlaceholderText("quantity"), "Quantity label");
    await user.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() => expect(mockUpdateColumn).toHaveBeenCalledWith("proj-1", "mdl-1", "tbl-1", "col-1", expect.any(Object)));
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "mdl-1", { factGroupId: "g2" }));
    await waitFor(() => expect(mockSurface).toHaveBeenCalledWith("proj-1", "mdl-1", expect.objectContaining({ factGroupId: "g2" }), expect.anything()));
    await act(async () => finish({ ...fakePhysical, display_name: "Amount label" }));
    expect(mockUpdateColumn).not.toHaveBeenCalledWith("proj-1", "mdl-1", "tbl-1", "col-2", expect.anything());
    await waitFor(() => expect(screen.getByRole("button", { name: /^save$/i })).not.toBeDisabled());
  });

  it("withdraws a dirty column bulk save when the mounted dialog changes to an excluding group", async () => {
    const user = userEvent.setup();
    renderDialog();
    await user.click(screen.getByRole("tab", { name: /business description/i }));
    await user.type(await screen.findByPlaceholderText("amount"), "Draft label");
    expect(screen.getByRole("button", { name: /^save$/i })).not.toBeDisabled();
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "mdl-1", { factGroupId: "g1" }));
    await waitFor(() => expect(screen.getByRole("button", { name: /^save$/i })).toBeDisabled());
    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));
    expect(mockUpdateColumn).not.toHaveBeenCalled();
    expect(mockUpdateTable).not.toHaveBeenCalled();
    expect(mockCreateUda).not.toHaveBeenCalled();
    await waitFor(() => expect(mockSurface).toHaveBeenCalled());
    expect(screen.getByPlaceholderText("amount")).toBeDisabled();
  });
});
