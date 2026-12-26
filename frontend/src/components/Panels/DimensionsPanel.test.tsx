import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ConfirmProvider } from "../Confirm";

// ---------------------------------------------------------------------------
// API client mocks (create/update capture the submitted payload).
// ---------------------------------------------------------------------------
const createDimMock = vi.fn();
const updateDimMock = vi.fn();
const deleteDimMock = vi.fn();
const associateCalendarMock = vi.fn();
const listJoinsMock = vi.fn((): unknown[] => []);

vi.mock("../../api/client", () => ({
  authApi: { me: vi.fn(async () => ({ id: "author" })) },
  modelsApi: { get: vi.fn(async (_p: string, id: string) => ({ id, deployed_version_id: "v1" })) },
  personasApi: { list: vi.fn(async () => []) },
  factGroupsApi: { list: vi.fn(async () => []) },
  fieldCompatibilityApi: { surface: vi.fn(async () => { throw new Error("No scoped fixture requested"); }) },

  dimensionsApi: {
    create: (...args: unknown[]) => createDimMock(...args),
    update: (...args: unknown[]) => updateDimMock(...args),
    delete: (...args: unknown[]) => deleteDimMock(...args),
  },
  calendarApi: {
    associate: (...args: unknown[]) => associateCalendarMock(...args),
    list: async () => [
      { id: "cal-1", table_name: "order_calendar", date_column: "date_key", calendar_type: "standard" },
      { id: "cal-2", table_name: "shipping_calendar", date_column: "date_key", calendar_type: "standard" },
    ],
  },
}));

vi.mock("../../auth/currentUser", () => ({
  canEditModelConfig: () => true,
}));


// ---------------------------------------------------------------------------
// Hooks mocks — feed controlled tables / attributes / dimensions.
// ---------------------------------------------------------------------------
const SAMPLE_TABLE = {
  id: "t1",
  alias: "customer",
  display_name: "Customer",
  physical_name: "customer",
  source_id: "src1",
  calendar_table_id: null,
};

const SAMPLE_ATTRS = [
  { id: "a1", name: "customer_key", data_type: "integer", is_user_defined: false },
  { id: "a2", name: "customer_name", data_type: "text", is_user_defined: false },
  { id: "a3", name: "fx_calc", data_type: "text", is_user_defined: true },
  { id: "a4", name: "order_date", data_type: "date", is_user_defined: false },
];

const FLAT_DIM = {
  id: "d1",
  name: "customer",
  display_name: "Customer",
  description: null,
  display_folder: null,
  source_column_id: "a1",
  source_column_name: "customer_key",
  data_type: "integer",
  source_table_id: "t1",
  source_table_alias: "customer",
  source_table_display_name: "Customer",
  user_defined_attribute_id: null,
  user_defined_attribute_name: null,
  is_time_dim: false,
  time_grain: null,
  calc_expression: null,
  redundant_partner: null,
};

const useDimensionsMock = vi.fn();
const useModelSourceStatisticsMock = vi.fn(
  (): { columnStatsMap: Record<string, unknown> } => ({ columnStatsMap: {} }),
);

vi.mock("../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/hooks")>(),
  useDimensions: (...args: unknown[]) => useDimensionsMock(...args),
  useConformedDimensions: () => ({ data: [], isLoading: false }),
  useFactGroups: () => ({ data: [], isLoading: false }),
  useMeasures: () => ({ data: [], isLoading: false }),
  useSources: () => ({ data: [{ id: "src1" }] }),
  useAllModelTables: () => ({ data: [
    SAMPLE_TABLE,
    { id: "calendar-table", calendar_table_id: "cal-1", table_type: "calendar", alias: "order calendar", physical_name: "order_calendar" },
    { id: "shipping-table", source_id: "src2", alias: "shipping", physical_name: "shipping" },
  ] }),
  useModelSourceStatistics: () => useModelSourceStatisticsMock(),
  useTableAttributes: (_project: string, _model: string, table: string) => ({
    data: table === "shipping-table"
      ? [{ id: "s1", name: "ship_date", data_type: "date", is_user_defined: false }]
      : SAMPLE_ATTRS,
    isLoading: false,
  }),
  useJoins: () => ({ data: listJoinsMock(), isLoading: false, isError: false }),
}));

import DimensionsPanel from "./DimensionsPanel";
import { fieldCompatibilityApi, personasApi } from "../../api/client";
import { useBuilderStore } from "../../store/builderStore";

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ConfirmProvider>
        <MemoryRouter initialEntries={["/p/proj-1/m/model-1"]}>
          <Routes>
            <Route
              path="/p/:projectId/m/:modelId"
              element={<DimensionsPanel />}
            />
          </Routes>
        </MemoryRouter>
      </ConfirmProvider>
    </QueryClientProvider>,
  );
}

it("keeps the physical Dimensions panel separate from conformed dimensions (Bug-13241)", () => {
  useDimensionsMock.mockReturnValue({ data: [], isLoading: false, isError: false });
  renderPanel();
  expect(screen.queryByText("Conformed dimensions")).toBeNull();
});

// The Model Builder Selects render an MUI combobox whose InputLabel is not
// wired via `for`/`aria-labelledby`, so we locate the combobox through the
// FormControl that contains the visible label text.
function comboByLabel(labelText: string | RegExp): HTMLElement {
  const label = screen.getByText(labelText, {
    selector: "label.MuiInputLabel-root",
  });
  const control = label.closest(".MuiFormControl-root");
  const combo = control?.querySelector('[role="combobox"]');
  if (!combo) throw new Error(`No combobox found for label ${labelText}`);
  return combo as HTMLElement;
}

function queryComboByLabel(labelText: string | RegExp): HTMLElement | null {
  const label = screen.queryByText(labelText, {
    selector: "label.MuiInputLabel-root",
  });
  const control = label?.closest(".MuiFormControl-root");
  return (control?.querySelector('[role="combobox"]') as HTMLElement) ?? null;
}

async function selectOption(
  user: ReturnType<typeof userEvent.setup>,
  labelText: string | RegExp,
  optionName: string | RegExp,
) {
  await user.click(comboByLabel(labelText));
  const listbox = await screen.findByRole("listbox");
  await user.click(within(listbox).getByRole("option", { name: optionName }));
}

describe("DimensionsPanel surfaces the server's calendar rejection reason", () => {
  // The calendar binding is a second write issued after the
  // dimension row is already written. When the server refuses it, the modeller
  // used to see one fixed sentence regardless of the reason — so "that calendar
  // belongs to another model" and a transport failure were indistinguishable,
  // and nothing told the modeller what to change. The body-FK guards answer 422
  // with a structured detail; that message must reach the dialog.
  const SERVER_MESSAGE =
    "calendar_table_id does not reference a calendar table in this model.";

  function bodyFkRejection() {
    return {
      response: {
        status: 422,
        data: {
          detail: {
            error_code: "CALENDAR_TABLE_NOT_IN_MODEL",
            field: "calendar_table_id",
            ids: ["cal-1"],
            message: SERVER_MESSAGE,
          },
        },
      },
    };
  }

  beforeEach(() => {
    createDimMock.mockReset().mockResolvedValue({ id: "new" });
    updateDimMock.mockReset().mockResolvedValue({ id: "d1" });
    deleteDimMock.mockReset().mockResolvedValue({});
    associateCalendarMock.mockReset().mockResolvedValue({});
    useDimensionsMock.mockReset();
    listJoinsMock.mockReset().mockReturnValue([]);
  });

  async function openCreateDialogAndPickCalendar(
    user: ReturnType<typeof userEvent.setup>,
  ) {
    await user.click(screen.getByText("Add"));
    await waitFor(() => expect(screen.getByText("Source Column")).toBeTruthy());
    await user.type(screen.getByLabelText(/^Name/), "order_date");
    await selectOption(user, "Table", /customer \(customer\)/);
    await selectOption(user, "Attribute", "order_date");
    await screen.findByText("Add calendar join", { selector: "label" });
    await selectOption(user, "Add calendar join", "order_calendar");
  }

  it("uses the submitted date and calendar after the form changes during save", async () => {
    useDimensionsMock.mockReturnValue({ data: [], isLoading: false });
    let finishDimension!: (dimension: { id: string }) => void;
    createDimMock.mockImplementation(() => new Promise((resolve) => { finishDimension = resolve; }));
    renderPanel();
    const user = userEvent.setup();
    await openCreateDialogAndPickCalendar(user);
    await user.click(screen.getByRole("checkbox", { name: /Create a dedicated alias/ }));
    await user.type(screen.getByLabelText("Alias name"), "orders_by_date");
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Add" }));
    await waitFor(() => expect(createDimMock).toHaveBeenCalledTimes(1));
    await selectOption(user, "Table", /shipping \(shipping\)/);
    await selectOption(user, "Attribute", "ship_date");
    await screen.findByText("Add calendar join", { selector: "label" });
    expect(screen.getByRole("combobox", { name: "Add calendar join" })).not.toHaveTextContent("order_calendar");
    expect(screen.queryByLabelText("Alias name")).not.toBeInTheDocument();
    await selectOption(user, "Add calendar join", "shipping_calendar");

    finishDimension({ id: "new" });
    await waitFor(() => expect(associateCalendarMock).toHaveBeenCalledWith(
      "proj-1", "model-1", "src1", "cal-1", { source_column_id: "a4", create_alias: true, alias: "orders_by_date" },
    ));
  });

  it("shows existing joins and treats clearing a pending addition as keeping them", async () => {
    useDimensionsMock.mockReturnValue({ data: [], isLoading: false });
    listJoinsMock.mockReturnValue([{
      left_column_id: "a4", left_table_id: "t1", right_column_id: "cal-key",
      right_table_id: "calendar-table", right_column_name: "date_key",
    }]);
    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByText("Add"));
    await user.type(screen.getByLabelText(/^Name/), "order_date");
    await selectOption(user, "Table", /customer \(customer\)/);
    await selectOption(user, "Attribute", "order_date");
    expect(await screen.findByText(/order_calendar.*use the joins editor/i)).toBeTruthy();
    await user.click(comboByLabel("Add calendar join"));
    const listbox = within(await screen.findByRole("listbox"));
    expect(listbox.queryByRole("option", { name: "order_calendar" })).toBeNull();
    await user.click(listbox.getByRole("option", { name: "shipping_calendar" }));
    await selectOption(user, "Add calendar join", "Do not add a join");
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Add" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(associateCalendarMock).not.toHaveBeenCalled();
  });

  it("renders the server's 422 message, not just the generic sentence", async () => {
    useDimensionsMock.mockReturnValue({ data: [], isLoading: false });
    associateCalendarMock.mockRejectedValue(bodyFkRejection());
    renderPanel();
    const user = userEvent.setup();

    await openCreateDialogAndPickCalendar(user);
    // The dialog's submit button reads "Add" when creating (and so does the
    // panel toolbar button), so scope the query to the dialog.
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: /^Add$/ }),
    );

    // The dimension row was written and the calendar association was refused.
    await waitFor(() => expect(createDimMock).toHaveBeenCalled());
    await waitFor(() => expect(associateCalendarMock).toHaveBeenCalled());

    // The specific server reason is what the modeller must act on.
    expect(await screen.findByText(SERVER_MESSAGE)).toBeTruthy();
    // The dialog stays open — a refused binding is not a completed save.
    expect(screen.getByText("Source Column")).toBeTruthy();
  });

  it("falls back to the generic sentence when the failure carries no message", async () => {
    useDimensionsMock.mockReturnValue({ data: [], isLoading: false });
    associateCalendarMock.mockRejectedValue({ message: "Network Error" });
    renderPanel();
    const user = userEvent.setup();

    await openCreateDialogAndPickCalendar(user);
    // The dialog's submit button reads "Add" when creating (and so does the
    // panel toolbar button), so scope the query to the dialog.
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: /^Add$/ }),
    );

    await waitFor(() => expect(associateCalendarMock).toHaveBeenCalled());
    expect(
      await screen.findByText(/linking it to the selected calendar failed/i),
    ).toBeTruthy();
    // No server text to show, so the generic sentence is not duplicated.
    expect(screen.queryByText(SERVER_MESSAGE)).toBeNull();
  });
});

describe("DimensionsPanel surfaces the server's save-failure reason (Bug-8938)", () => {
  // The calendar association already surfaced its server reason;
  // the main create/update save path still rendered a fixed
  // "Failed to create/update dimension." string regardless of why the server
  // refused (e.g. a duplicate name, a body-FK violation on the dimension
  // itself). extractApiError now backs both alerts.
  const SERVER_MESSAGE = "A dimension named \"customer\" already exists on this table.";

  beforeEach(() => {
    createDimMock.mockReset();
    updateDimMock.mockReset();
    deleteDimMock.mockReset().mockResolvedValue({});
    associateCalendarMock.mockReset();
    useDimensionsMock.mockReset();
  });

  async function openCreateDialog(user: ReturnType<typeof userEvent.setup>) {
    await user.click(screen.getByText("Add"));
    await waitFor(() => expect(screen.getByText("Source Column")).toBeTruthy());
    await user.type(screen.getByLabelText(/^Name/), "customer");
    await selectOption(user, "Table", /customer \(customer\)/);
    await selectOption(user, "Attribute", "customer_key");
  }

  it("renders the server's 422 message on a failed create, not the generic sentence", async () => {
    useDimensionsMock.mockReturnValue({ data: [], isLoading: false });
    createDimMock.mockRejectedValue({
      response: { status: 422, data: { detail: SERVER_MESSAGE } },
    });
    renderPanel();
    const user = userEvent.setup();

    await openCreateDialog(user);
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: /^Add$/ }),
    );

    await waitFor(() => expect(createDimMock).toHaveBeenCalled());
    expect(await screen.findByText(SERVER_MESSAGE)).toBeTruthy();
    expect(screen.queryByText("Failed to create dimension.")).toBeNull();
  });

  it("falls back to the generic sentence when the failure carries no server detail", async () => {
    useDimensionsMock.mockReturnValue({ data: [], isLoading: false });
    createDimMock.mockRejectedValue({ message: "Network Error" });
    renderPanel();
    const user = userEvent.setup();

    await openCreateDialog(user);
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: /^Add$/ }),
    );

    await waitFor(() => expect(createDimMock).toHaveBeenCalled());
    expect(await screen.findByText("Failed to create dimension.")).toBeTruthy();
  });
});

describe("DimensionsPanel delete that the service wants confirmed", () => {
  // The service answers 409 IMPACT_ACKNOWLEDGEMENT_REQUIRED when other objects
  // depend on the dimension (aggregates built on it, a hierarchy level).
  const CONFIRM_FIRST = {
    response: {
      status: 409,
      data: {
        detail: {
          code: "IMPACT_ACKNOWLEDGEMENT_REQUIRED",
          message_key: "impactGuard.acknowledgementRequired",
          dependency_revision: 4,
          impact: {
            analysis_id: "sha256:reviewed",
            summary: {
              total: 12, hard_break: 0, soft_degrade: 12, cascade_deleted: 0,
              by_object_type: { aggregate: 11, hierarchy_level: 1 },
            },
          },
        },
      },
    },
  };

  beforeEach(() => {
    deleteDimMock.mockReset();
    useDimensionsMock.mockReset().mockReturnValue({ data: [FLAT_DIM], isLoading: false });
  });

  async function deleteTheDimension(user: ReturnType<typeof userEvent.setup>) {
    await user.click(screen.getByTestId("DeleteIcon"));
    // The panel's own "Delete dimension?" question.
    await screen.findByText("Delete dimension?");
    await user.click(screen.getByTestId("confirm-action-button"));
  }

  it("shows the impact and repeats the delete with the confirmation", async () => {
    deleteDimMock.mockRejectedValueOnce(CONFIRM_FIRST).mockResolvedValue({});
    renderPanel();
    const user = userEvent.setup();

    await deleteTheDimension(user);
    expect(await screen.findByText("Aggregates: 11")).toBeTruthy();
    expect(screen.getByText("Hierarchy levels: 1")).toBeTruthy();
    await user.click(screen.getByTestId("confirm-action-button"));

    await waitFor(() => expect(deleteDimMock).toHaveBeenCalledTimes(2));
    expect(deleteDimMock).toHaveBeenLastCalledWith("proj-1", "model-1", "d1", {
      impactAnalysisIds: ["sha256:reviewed"],
    });
  });

  it("deletes nothing when the modeller does not confirm the impact", async () => {
    deleteDimMock.mockRejectedValueOnce(CONFIRM_FIRST);
    renderPanel();
    const user = userEvent.setup();

    await deleteTheDimension(user);
    await screen.findByText("Aggregates: 11");
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    await waitFor(() => expect(screen.queryByText("Aggregates: 11")).toBeNull());
    expect(deleteDimMock).toHaveBeenCalledTimes(1);
  });

  it("shows the service's blocked-delete reason and retains the dimension", async () => {
    deleteDimMock.mockRejectedValue({response: {status: 409, data: {detail: {
      code: "MODEL_DEPENDENCY_CONFLICT", impact: { summary: { by_object_type: { dimension: 1 } }, impacts: [{ object: { name: "private_object" } }] },
    }}}});
    renderPanel();
    await deleteTheDimension(userEvent.setup());
    expect(await screen.findByRole("alert")).toHaveTextContent("Dimensions: 1");
    expect(deleteDimMock).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Customer")).toBeInTheDocument();
    expect(screen.queryByText("private_object")).toBeNull();
  });

});

describe("DimensionsPanel viewer multi-persona scoping", () => {
  afterEach(() => {
    act(() => {
      useBuilderStore.getState().setReadOnly(false);
      useBuilderStore.getState().reset();
    });
    vi.mocked(personasApi.list).mockResolvedValue([] as never);
    vi.mocked(fieldCompatibilityApi.surface).mockImplementation(async () => {
      throw new Error("No scoped fixture requested");
    });
  });

  it("shows a persona picker and defers viewer dimension reads until a persona is selected", async () => {
    const user = userEvent.setup();
    act(() => {
      useBuilderStore.getState().reset();
      useBuilderStore.getState().setReadOnly(true);
    });
    vi.mocked(personasApi.list).mockResolvedValue([
      { id: "p-sales", name: "Sales Viewer", automatic_selection_allowed: false },
      { id: "p-finance", name: "Finance Viewer", automatic_selection_allowed: false },
    ] as never);
    vi.mocked(fieldCompatibilityApi.surface).mockResolvedValue({
      model_id: "model-1",
      deployed_version_id: "v1",
      persona_id: "p-sales",
      fact_group_id: null,
      measures: [],
      dimensions: ["d1"],
      hierarchies: [],
      columns: [],
      user_defined_attributes: [],
      targets: [{ kind: "dimension", id: "d1", status: "available", reason: null }],
    } as never);
    useDimensionsMock.mockReset().mockImplementation((_p: string, m: string) => ({
      data: m ? [FLAT_DIM] : undefined,
      isLoading: false,
      isError: false,
    }));

    renderPanel();
    const picker = await screen.findByRole("combobox", { name: /persona/i });
    await waitFor(() => expect(picker).not.toHaveAttribute("aria-disabled", "true"));
    expect(useDimensionsMock.mock.calls.every((call) => call[1] === "")).toBe(true);
    expect(screen.queryByText("Customer")).toBeNull();

    await user.click(picker);
    await user.click(await screen.findByRole("option", { name: "Sales Viewer" }));

    expect(await screen.findByText("Customer")).toBeInTheDocument();
    expect(useDimensionsMock).toHaveBeenLastCalledWith(
      "proj-1",
      "model-1",
      expect.objectContaining({ personaId: "p-sales", deployedVersionId: "v1" }),
    );
  });
});

describe("DimensionsPanel retained statistics after a failed column probe", () => {
  afterEach(() => {
    useDimensionsMock.mockReset();
    useModelSourceStatisticsMock.mockReset().mockReturnValue({ columnStatsMap: {} });
  });

  it("distinguishes retained statistics from current values and clears failure state after a successful refresh", async () => {
    const user = userEvent.setup();
    const dims = [
      FLAT_DIM,
      {
        ...FLAT_DIM,
        id: "d2",
        name: "customer_name",
        display_name: "Customer Name",
        source_column_id: "a2",
        source_column_name: "customer_name",
        data_type: "text",
      },
      {
        ...FLAT_DIM,
        id: "d3",
        name: "order_date",
        display_name: "Order Date",
        source_column_id: "a4",
        source_column_name: "order_date",
        data_type: "date",
      },
      {
        ...FLAT_DIM,
        id: "d4",
        name: "region_code",
        display_name: "Region Code",
        source_column_id: "a5",
        source_column_name: "region_code",
        data_type: "text",
      },
    ];
    useDimensionsMock.mockReturnValue({ data: dims, isLoading: false, isError: false });
    const statsFixture = {
      a1: {
        model_column_id: "a1",
        column_name: "customer_key",
        data_type: "integer",
        distinct_count: 4,
        null_ratio: 0,
        min_value: "1",
        max_value: "4",
        top_values: [],
        row_count: 10,
        sample_rows: 100,
        sample_covers_table: true,
        distinct_count_estimated: false,
        computed_at: "2025-01-01T00:00:00Z",
        last_error: "Column probe timed out.",
      },
      a2: {
        model_column_id: "a2",
        column_name: "customer_name",
        data_type: "text",
        distinct_count: 25,
        null_ratio: 0,
        min_value: "a",
        max_value: "z",
        top_values: [],
        row_count: 100,
        sample_rows: 100,
        sample_covers_table: true,
        distinct_count_estimated: false,
        last_error: null,
      },
      a4: {
        model_column_id: "a4",
        column_name: "order_date",
        data_type: "date",
        distinct_count: 80,
        null_ratio: 0,
        min_value: "2025-01-01",
        max_value: "2025-12-31",
        top_values: [],
        row_count: 10,
        sample_rows: null,
        sample_covers_table: null,
        distinct_count_estimated: true,
        computed_at: "2025-01-01T00:00:00Z",
        last_error: "Statement deadline exceeded.",
      },
      a5: {
        model_column_id: "a5",
        column_name: "region_code",
        data_type: "text",
        distinct_count: null,
        null_ratio: null,
        min_value: null,
        max_value: null,
        top_values: [],
        row_count: 10,
        sample_rows: null,
        sample_covers_table: null,
        distinct_count_estimated: null,
        last_error: "Initial probe timed out.",
      },
    };
    useModelSourceStatisticsMock.mockReturnValue({ columnStatsMap: statsFixture });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = () => (
      <QueryClientProvider client={qc}>
        <ConfirmProvider>
          <MemoryRouter initialEntries={["/p/proj-1/m/model-1"]}>
            <Routes>
              <Route path="/p/:projectId/m/:modelId" element={<DimensionsPanel />} />
            </Routes>
          </MemoryRouter>
        </ConfirmProvider>
      </QueryClientProvider>
    );
    const { rerender } = render(tree());

    const rowOf = (name: string) => screen.getByText(name).closest("tr") as HTMLElement;

    const failedRow = rowOf("customer");
    expect(failedRow).toHaveTextContent("4 (4.0%)");
    expect(within(failedRow).getByText("Retained · refresh failed")).toBeInTheDocument();
    await user.hover(within(failedRow).getByText("Retained · refresh failed"));
    const failedTooltip = await screen.findByRole("tooltip");
    expect(failedTooltip).toHaveTextContent("Previous statistics retained.");
    expect(failedTooltip).toHaveTextContent("4 / 100 rows");
    expect(failedTooltip).toHaveTextContent("Last refresh failed: Column probe timed out.");
    await user.unhover(within(failedRow).getByText("Retained · refresh failed"));
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());

    const estimatedFailedRow = rowOf("order_date");
    expect(estimatedFailedRow).toHaveTextContent("≈ 80");
    expect(estimatedFailedRow).not.toHaveTextContent("%");
    expect(within(estimatedFailedRow).getByText("Retained · refresh failed")).toBeInTheDocument();

    const initialFailureRow = rowOf("region_code");
    expect(within(initialFailureRow).getByText("Refresh failed")).toBeInTheDocument();
    expect(within(initialFailureRow).queryByText("Retained · refresh failed")).toBeNull();

    const healthyRow = rowOf("customer_name");
    expect(healthyRow).toHaveTextContent("25 (25.0%)");
    expect(within(healthyRow).queryByText("Retained · refresh failed")).toBeNull();
    expect(within(healthyRow).queryByText("Refresh failed")).toBeNull();

    useModelSourceStatisticsMock.mockReturnValue({
      columnStatsMap: {
        ...statsFixture,
        a5: {
          ...statsFixture["a5"],
          distinct_count: 20,
          distinct_count_estimated: true,
          computed_at: null,
          last_error: "Sampling failed.",
        },
      },
    });
    rerender(tree());
    const partialRow = rowOf("region_code");
    expect(partialRow).toHaveTextContent("≈ 20");
    expect(partialRow).not.toHaveTextContent(/Retained|%/);
    expect(within(partialRow).getByText("Refresh failed")).toBeInTheDocument();

    useModelSourceStatisticsMock.mockReturnValue({
      columnStatsMap: {
        ...statsFixture,
        a4: {
          ...statsFixture["a4"],
          distinct_count: 3,
          computed_at: "2025-01-02T00:00:00Z",
          last_error: null,
        },
        a1: {
          ...statsFixture.a1,
          distinct_count: 12,
          sample_rows: 100,
          sample_covers_table: true,
          last_error: null,
        },
      },
    });
    rerender(tree());

    expect(rowOf("order_date")).toHaveTextContent("≈ 30.0%");
    expect(rowOf("order_date")).not.toHaveTextContent(/refresh failed/i);
    const recoveredRow = rowOf("customer");
    expect(recoveredRow).toHaveTextContent("12 (12.0%)");
    expect(within(recoveredRow).queryByText("Retained · refresh failed")).toBeNull();
    expect(within(recoveredRow).queryByText("Refresh failed")).toBeNull();
    await user.hover(within(recoveredRow).getByText("12 (12.0%)"));
    const recoveredTooltip = await screen.findByRole("tooltip");
    expect(recoveredTooltip).toHaveTextContent("12 / 100 rows");
    expect(recoveredTooltip).not.toHaveTextContent("Last refresh failed");
  });
});
