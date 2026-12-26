import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { Measure } from "../../api/types";
import { createTheme, getContrastRatio, ThemeProvider } from "@mui/material";
import type { PaletteMode } from "@mui/material";
import { ConfirmProvider } from "../Confirm";
import { darkPalette } from "../../theme/tokens";
import { effectiveBackground } from "../../test/contrast";

const deleteMeasure = vi.fn();
const createMeasure = vi.fn();
let storedVariant: Measure | undefined;
const updateMeasure = vi.fn();
const validateExpression = vi.fn();
const validateComposite = vi.fn();
const recordDelete = vi.fn();
const recordUpdate = vi.fn();
const { assertCurrent } = vi.hoisted(() => ({ assertCurrent: vi.fn() }));

vi.mock("../../api/client", () => ({
  factGroupsApi: { list: async () => [] },
  measuresApi: {
    list: async () => [MEASURE],
    delete: (...args: unknown[]) => deleteMeasure(...args),
    create: (...args: unknown[]) => createMeasure(...args),
    update: (...args: unknown[]) => updateMeasure(...args),
    validateExpression: (...args: unknown[]) => validateExpression(...args),
    validateComposite: (...args: unknown[]) => validateComposite(...args),
    listDefaultDateDimensions: async () => ({ eligible: [], ineligible: [] }),
    listAvailableVariants: async () => ({ variants: [
      { kind: "ytd", eligible: true }, { kind: "prior_year", eligible: true, existing_measure_id: storedVariant?.id },
      { kind: "trailing_n", eligible: true },
    ] }),
  },
}));
vi.mock("../Builder/emitDrawerHistory", () => ({
  recordCreate: vi.fn(),
  recordUpdate: (...args: unknown[]) => recordUpdate(...args),
  recordDelete: (...args: unknown[]) => recordDelete(...args),
}));
vi.mock("../../auth/useCanAuthorModel", () => ({ useCanAuthorModel: () => true }));
vi.mock("./DrillThroughSetEditor", () => ({ default: () => null }));
vi.mock("../Persona/PersonaPicker", () => ({ default: () => null }));

const MEASURE: Measure = {
  id: "meas-1", name: "revenue", display_name: "Revenue", description: null, display_folder: null,
  measure_type: "standard", default_agg: "sum", data_type: "numeric", format: null,
  is_additive: true, semi_additive_behavior: null, source_table_id: "t1", source_column_id: "amount-id", source_column_name: "amount", variant_of_measure_id: null, variant_kind: null, variant_n: null,
  calc_expression: null, validation_status: "valid",
};

const useMeasuresMock = vi.fn(() => ({
  data: storedVariant ? [...listedMeasures, storedVariant] : listedMeasures,
  isLoading: false,
}));
const useModelSourceStatisticsMock = vi.fn(
  (): { columnStatsMap: Record<string, unknown> } => ({ columnStatsMap: {} }),
);

vi.mock("../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/hooks")>(),
  useTargetAvailability: () => ({
    working: { personaId: null, setPersonaId: vi.fn(), factGroupId: null,
      setFactGroupId: vi.fn(), ready: true, scope: {} },
    scoped: false, ready: true, contextKey: "unscoped",
    allows: () => true, reason: () => "", assertAvailable: () => {},
    assertCurrent,
  }),
  useMeasures: () => useMeasuresMock(),
  useDimensions: () => ({ data: [], isLoading: false }),
  useSources: () => ({ data: [{ id: "src1" }] }),
  useAllModelTables: () => ({ data: [{ id: "t1", table_type: "fact", physical_name: "sales" }] }),
  useModelSourceStatistics: () => useModelSourceStatisticsMock(),
  useTableAttributes: () => ({ data: [{ id: "amount-id", name: "amount", data_type: "numeric" }], isLoading: false }),
  useModels: () => ({ data: [] }),
  useFieldCompatibility: () => ({ data: undefined, isLoading: false }),
  useFactGroups: () => ({ data: [], isLoading: false }),
}));

import MeasuresPanel from "./MeasuresPanel";

// The service answers 409 IMPACT_ACKNOWLEDGEMENT_REQUIRED when other objects
// depend on the measure (aggregates that were built for it).
const CONFIRM_FIRST = {
  response: {
    status: 409,
    data: {
      detail: {
        code: "IMPACT_ACKNOWLEDGEMENT_REQUIRED",
        impact: {
          analysis_id: "sha256:reviewed",
          summary: {
            total: 9, hard_break: 0, soft_degrade: 7, cascade_deleted: 2,
            by_object_type: { aggregate: 7, measure: 2 },
          },
        },
      },
    },
  },
};

let listedMeasures = [MEASURE];

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <ConfirmProvider>
        <MemoryRouter initialEntries={["/p/proj-1/m/model-1"]}>
          <Routes>
            <Route path="/p/:projectId/m/:modelId" element={<MeasuresPanel />} />
          </Routes>
        </MemoryRouter>
      </ConfirmProvider>
    </QueryClientProvider>,
  );
}

async function deleteTheMeasure(user: ReturnType<typeof userEvent.setup>) {
  renderPanel();
  await user.click(await screen.findByTestId("DeleteIcon"));
  // The panel's own "delete this measure" question.
  await user.click(await screen.findByTestId("confirm-action-button"));
  await screen.findByText("Aggregates: 7");
}

describe("MeasuresPanel delete that the service wants confirmed", () => {
  beforeEach(() => {
    deleteMeasure.mockReset();
    recordDelete.mockReset();
    assertCurrent.mockReset();
  });

  it("shows the impact and repeats the delete with the confirmation", async () => {
    deleteMeasure.mockRejectedValueOnce(CONFIRM_FIRST).mockResolvedValue({});
    const user = userEvent.setup();
    await deleteTheMeasure(user);
    expect(screen.getByText("Removed with this object: 2")).toBeTruthy();
    await user.click(screen.getByTestId("confirm-action-button"));

    await waitFor(() => expect(deleteMeasure).toHaveBeenCalledTimes(2));
    expect(deleteMeasure).toHaveBeenLastCalledWith("proj-1", "model-1", "meas-1", {
      impactAnalysisIds: ["sha256:reviewed"],
    });
    await waitFor(() => expect(recordDelete).toHaveBeenCalledTimes(1));
  });

  it("deletes nothing and records no undo step when the impact is not confirmed", async () => {
    deleteMeasure.mockRejectedValueOnce(CONFIRM_FIRST);
    const user = userEvent.setup();
    await deleteTheMeasure(user);
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    await waitFor(() => expect(screen.queryByText("Aggregates: 7")).toBeNull());
    expect(deleteMeasure).toHaveBeenCalledTimes(1);
    expect(recordDelete).not.toHaveBeenCalled();
  });

  it("Bug-11142: sends no confirmed delete when the working scope changed during the dialog", async () => {
    deleteMeasure.mockRejectedValueOnce(CONFIRM_FIRST).mockResolvedValue({});
    const user = userEvent.setup();
    await deleteTheMeasure(user);
    assertCurrent.mockImplementation(() => {
      throw new Error("Working scope changed; reload");
    });
    await user.click(screen.getByTestId("confirm-action-button"));

    await waitFor(() => expect(assertCurrent).toHaveBeenCalledWith("unscoped"));
    expect(deleteMeasure).toHaveBeenCalledTimes(1);
    expect(recordDelete).not.toHaveBeenCalled();
  });

  it("shows the service's blocked-delete reason without recording a deletion", async () => {
    deleteMeasure.mockRejectedValue({response: {status: 409, data: {detail: {
      code: "MODEL_DEPENDENCY_CONFLICT", impact: { summary: { by_object_type: { measure: 1 } }, impacts: [{ object: { name: "private_object" } }] },
    }}}});
    const user = userEvent.setup();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={qc}><ConfirmProvider>
      <MemoryRouter initialEntries={["/p/proj-1/m/model-1"]}><Routes>
        <Route path="/p/:projectId/m/:modelId" element={<MeasuresPanel />} />
      </Routes></MemoryRouter>
    </ConfirmProvider></QueryClientProvider>);
    await user.click(await screen.findByTestId("DeleteIcon"));
    await user.click(await screen.findByTestId("confirm-action-button"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Measures: 1");
    expect(deleteMeasure).toHaveBeenCalledTimes(1);
    expect(recordDelete).not.toHaveBeenCalled();
    expect(screen.queryByText("private_object")).toBeNull();
  });

});

it("explains the missing source and blank name until the measure can be added", async () => {
  const user = userEvent.setup();
  renderPanel();
  await user.click(screen.getByRole("button", { name: "Add" }));
  const dialog = within(screen.getByRole("dialog"));
  const add = dialog.getByRole("button", { name: "Add" });
  const name = dialog.getByRole("textbox", { name: "Name (snake_case) *" });
  await user.type(name, "Sales");
  expect(add).toBeDisabled();
  expect(dialog.getByText(/Select a table and attribute/)).toBeVisible();

  await user.click(dialog.getByRole("combobox", { name: "Table" }));
  await user.click(await screen.findByRole("option", { name: /sales/ }));
  expect(add).toBeDisabled();
  await user.click(dialog.getByRole("combobox", { name: "Attribute" }));
  await user.click(await screen.findByRole("option", { name: "amount" }));
  expect(dialog.queryByText(/Select a table and attribute/)).toBeNull();
  expect(add).toBeEnabled();

  await user.clear(name);
  await user.type(name, "   ");
  expect(add).toBeDisabled();
  expect(dialog.getByText("Name is required.")).toBeVisible();
  await user.type(name, "Sales");
  expect(add).toBeEnabled();
});

/** Bug-14347: the time-variant list comes from the service. */
it("keeps authored names across kind changes and refreshes eligibility after creation and deletion", async () => {
  listedMeasures = [{ ...MEASURE, measure_type: "calculated", source_table_id: null, source_column_id: null,
    source_column_name: null, expression: 'measure("Amount") * 2', calc_agg_mode: "expression_as_written" }];
  createMeasure.mockReset().mockImplementationOnce(async (_project, _model, payload) => {
    storedVariant = { ...MEASURE, ...payload, id: "variant-1" };
    return storedVariant;
  });
  deleteMeasure.mockImplementationOnce(async () => {
    storedVariant = undefined;
    return {};
  });
  const user = userEvent.setup();
  renderPanel();
  async function openKinds() {
    await user.click(await screen.findByRole("button", { name: "Add time variant" }));
    const dialog = within(screen.getByRole("dialog"));
    await user.click(dialog.getAllByRole("combobox")[0]);
    await user.click(await screen.findByRole("option", { name: "revenue (Revenue)" }));
    const kinds = dialog.getAllByRole("combobox")[1];
    await waitFor(() => expect(kinds).not.toHaveAttribute("aria-disabled", "true"));
    await user.click(kinds);
    return dialog;
  }
  const dialog = await openKinds();
  // The picker offers exactly the kinds the service returns, in its order.
  expect((await screen.findAllByRole("option")).map((option) => option.textContent)).toEqual([
    "-- select variant --", "Year to Date", "Prior Year", "Trailing N",
  ]);
  await user.click(await screen.findByRole("option", { name: "Year to Date" }));
  const name = dialog.getByRole("textbox", { name: "Name (snake_case) *" });
  const display = dialog.getByRole("textbox", { name: "Display name" });
  expect(name).toHaveValue("revenue_ytd");
  expect(display).toHaveValue("Revenue (Year to Date)");
  await user.clear(name);
  await user.type(name, "revenue_comparison");
  await user.clear(display);
  await user.type(display, "My comparison");
  await user.click(dialog.getAllByRole("combobox")[1]);
  await user.click(await screen.findByRole("option", { name: "Prior Year" }));
  expect(name).toHaveValue("revenue_comparison");
  expect(display).toHaveValue("My comparison");
  await user.click(dialog.getByRole("button", { name: "Add" }));
  await waitFor(() => expect(createMeasure).toHaveBeenCalledWith(
    "proj-1", "model-1", expect.objectContaining({
      measure_type: "standard", variant_of_measure_id: MEASURE.id,
      name: "revenue_comparison", display_name: "My comparison", variant_kind: "prior_year",
    }),
  ));
  expect(createMeasure.mock.calls[0][2].expression).toBeUndefined();

  const reopened = await openKinds();
  expect(await screen.findByRole("option", { name: /Prior Year/ })).toHaveAttribute("aria-disabled", "true");
  await user.keyboard("{Escape}");
  await user.click(reopened.getByRole("button", { name: "Cancel" }));
  const variant = await screen.findByRole("row", { name: /revenue_comparison/ });
  await user.click(within(variant).getByTestId("DeleteIcon"));
  await user.click(await screen.findByTestId("confirm-action-button"));
  await openKinds();
  await user.click(await screen.findByRole("option", { name: "Prior Year" }));
  expect(screen.getByRole("textbox", { name: "Name (snake_case) *" })).toHaveValue("revenue_prior_year");
  listedMeasures = [MEASURE];
});

/** Bug-14187. A derived flag must never be replayed as a modeller choice. */
it.each([false, true])("sends additivity only for an explicit change (%s)", async (changePreference) => {
  listedMeasures = [{ ...MEASURE, default_agg: "avg", is_additive: false,
    is_hidden: true, declared_is_hidden: false, source_is_hidden: true }];
  recordUpdate.mockClear();
  updateMeasure.mockReset().mockResolvedValue(listedMeasures[0]);
  const user = userEvent.setup();
  try {
    renderPanel();
    await user.click(screen.getByTestId("EditIcon"));
    const dialog = within(screen.getByRole("dialog"));
    await user.click(dialog.getByRole("combobox", { name: "Aggregation" }));
    await user.click(await screen.findByRole("option", { name: "sum" }));
    const preference = dialog.getByRole("checkbox", { name: "Allow additive totals when supported" });
    expect(preference).toBeChecked();
    if (changePreference) await user.click(preference);
    await user.click(dialog.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(updateMeasure).toHaveBeenCalledTimes(1));
    const payload = updateMeasure.mock.calls[0][3];
    expect(payload.default_agg).toBe("sum");
    expect(payload).not.toHaveProperty("is_hidden");
    await waitFor(() => expect(recordUpdate).toHaveBeenCalled());
    expect(recordUpdate.mock.calls[0][3]).toHaveProperty("name", "revenue");
    expect(recordUpdate.mock.calls[0][3]).not.toHaveProperty("is_hidden");
    if (changePreference) expect(payload.is_additive).toBe(false);
    else expect(payload).not.toHaveProperty("is_additive");
  } finally {
    listedMeasures = [MEASURE];
  }
});

/** Bug-14192. The modeller must supply the window size. */
it("requires a window size after the suggested value is cleared", async () => {
  createMeasure.mockReset().mockResolvedValue({ ...MEASURE, id: "variant-1" });
  const user = userEvent.setup();
  renderPanel();
  await user.click(screen.getByRole("button", { name: "Add time variant" }));
  const dialog = within(screen.getByRole("dialog"));
  await user.click(dialog.getAllByRole("combobox")[0]);
  await user.click(await screen.findByRole("option", { name: "revenue (Revenue)" }));
  await user.click(dialog.getAllByRole("combobox")[1]);
  await user.click(await screen.findByRole("option", { name: "Trailing N" }));
  const size = dialog.getByRole("spinbutton");
  const add = dialog.getByRole("button", { name: "Add" });
  await user.clear(size);
  expect(add).toBeDisabled();
  expect(createMeasure).not.toHaveBeenCalled();
  await user.type(size, "5");
  expect(add).toBeEnabled();
  await user.click(add);
  await waitFor(() => expect(createMeasure).toHaveBeenCalledWith(
    "proj-1", "model-1", expect.objectContaining({ variant_kind: "trailing_n", variant_n: 5 }),
  ));
});
it("edits the window and custom format in place and records the previous settings for undo", async () => {
  const variant = {
    ...MEASURE,
    id: "variant-1",
    name: "revenue_trailing_n",
    display_name: "Trailing revenue",
    variant_kind: "trailing_n",
    variant_of_measure_id: MEASURE.id,
    variant_n: 12,
  };
  listedMeasures = [MEASURE, variant];
  updateMeasure.mockReset();
  const user = userEvent.setup();
  try {
    const format = "#,##0.00;(#,##0.00)";
    updateMeasure.mockResolvedValue({ ...variant, variant_n: 6, format });
    renderPanel();
    const row = within(screen.getByRole("row", { name: /Trailing revenue/ }));
    await user.click(row.getByTestId("EditIcon"));
    const dialog = within(screen.getByRole("dialog"));
    const periods = dialog.getByRole("spinbutton", { name: "Number of periods" });
    const save = dialog.getByRole("button", { name: "Save" });
    expect(periods).toHaveValue(12);
    await user.clear(periods);
    expect(save).toBeDisabled();
    await user.type(periods, "1001");
    expect(save).toBeDisabled();
    await user.clear(periods);
    await user.type(periods, "6");
    await user.click(dialog.getByRole("combobox", { name: "Format" }));
    await user.click(await screen.findByRole("option", { name: "Custom" }));
    expect(save).toBeDisabled();
    await user.type(dialog.getByRole("textbox", { name: "Numeric format pattern" }), format);
    await user.click(save);
    const patch = {
      name: variant.name,
      display_name: variant.display_name,
      description: null,
      display_folder: null,
      format,
      variant_n: 6,
    };
    await waitFor(() => expect(recordUpdate).toHaveBeenCalledWith(
      null, "measure", variant.id, { ...patch, format: null, variant_n: 12 }, patch,
    ));
    expect(updateMeasure).toHaveBeenCalledExactlyOnceWith("proj-1", "model-1", variant.id, patch);
  } finally {
    listedMeasures = [MEASURE];
  }
});

it("shows a calculated measure sample before save and saves its hidden flag", async () => {
  const calculated = {
    ...MEASURE,
    id: "calc-1",
    name: "margin_pct",
    display_name: "Margin %",
    measure_type: "calculated" as const,
    expression: 'measure("revenue")',
    calc_agg_mode: "per_row_then_aggregate" as const,
    default_agg: "avg",
    source_column_id: null,
    source_column_name: null,
  };
  listedMeasures = [calculated];
  validateExpression.mockImplementation((_p: string, _m: string, data: { sample?: boolean }) =>
    Promise.resolve(data.sample
      ? { valid: true, referenced_measure_ids: [], referenced_measure_names: ["revenue"], error: null, sample_value: "42", sample_error: null }
      : { valid: true, referenced_measure_ids: [], referenced_measure_names: ["revenue"], error: null }),
  );
  updateMeasure.mockReset().mockResolvedValue({ ...calculated, is_hidden: true });
  const user = userEvent.setup();
  try {
    renderPanel();
    await user.click(screen.getByTestId("EditIcon"));
    const dialog = within(screen.getByRole("dialog"));
    await user.click(dialog.getByRole("button", { name: "Show sample value" }));
    expect(await dialog.findByText("42")).toBeVisible();
    expect(validateExpression).toHaveBeenCalledWith("proj-1", "model-1", expect.objectContaining({
      sample: true, default_agg: "avg", calc_agg_mode: "per_row_then_aggregate",
    }));
    const formula = dialog.getByRole("textbox", { name: /Expression/ });
    await user.type(formula, " * 2");
    expect(dialog.queryByText("42")).toBeNull();
    const sample = () => user.click(dialog.getByRole("button", { name: "Show sample value" }));
    await waitFor(() => expect(dialog.getByText("Expression valid.")).toBeVisible());
    validateExpression.mockResolvedValueOnce({ valid: true, sample_value: null, sample_error: null });
    await sample();
    expect(await dialog.findByText("empty (NULL)")).toBeVisible();
    validateExpression.mockResolvedValueOnce({ valid: true, sample_value: null, sample_error: "Sampling failed" });
    await sample();
    expect(await dialog.findByText("Sampling failed")).toBeVisible();
    expect(dialog.queryByText("empty (NULL)")).toBeNull();
    let finish!: () => void;
    validateExpression.mockImplementation((_p, _m, data) => data.sample
      ? new Promise(resolve => { finish = () => resolve({ valid: true, sample_value: null, sample_error: null }); })
      : Promise.resolve({ valid: true, referenced_measure_names: ["revenue"], referenced_measure_ids: [] }));
    await user.click(dialog.getByRole("button", { name: "Show sample value" }));
    await user.type(formula, " + 1");
    await act(async () => finish());
    expect(dialog.queryByText("empty (NULL)")).toBeNull();
    expect(dialog.queryByText("Sampling failed")).toBeNull();
    await user.click(dialog.getByRole("checkbox", { name: "Hidden from reports" }));
    const save = dialog.getByRole("button", { name: "Save" });
    await waitFor(() => expect(save).toBeEnabled());
    await user.click(save);
    await waitFor(() => expect(updateMeasure).toHaveBeenCalledWith(
      "proj-1", "model-1", calculated.id, expect.objectContaining({ is_hidden: true }),
    ));
  } finally {
    listedMeasures = [MEASURE];
    validateExpression.mockReset();
  }
});

describe("MeasuresPanel retained statistics after a failed column probe", () => {
  afterEach(() => {
    useMeasuresMock.mockReset().mockImplementation(() => ({ data: listedMeasures, isLoading: false }));
    useModelSourceStatisticsMock.mockReset().mockReturnValue({ columnStatsMap: {} });
  });

  it("distinguishes retained cardinality shares from current values and clears failure state after a successful refresh", async () => {
    const user = userEvent.setup();
    const measures = [
      { ...MEASURE, id: "meas-1", name: "revenue", display_name: "Revenue", source_column_id: "col-amount" },
      { ...MEASURE, id: "meas-2", name: "cost", display_name: "Cost", source_column_id: "col-cost", source_column_name: "cost_amount" },
      { ...MEASURE, id: "meas-3", name: "margin", display_name: "Margin", source_column_id: "col-margin", source_column_name: "margin_amount" },
      { ...MEASURE, id: "meas-4", name: "tax", display_name: "Tax", source_column_id: "col-tax", source_column_name: "tax_amount" },
    ];
    useMeasuresMock.mockReturnValue({ data: measures, isLoading: false });
    const statsFixture = {
      "col-amount": {
        model_column_id: "col-amount",
        column_name: "amount",
        data_type: "numeric",
        distinct_count: 4,
        null_ratio: 0,
        min_value: "10",
        max_value: "40",
        top_values: [],
        row_count: 10,
        sample_rows: 100,
        sample_covers_table: true,
        distinct_count_estimated: false,
        computed_at: "2025-01-01T00:00:00Z",
        last_error: "Column probe timed out.",
      },
      "col-cost": {
        model_column_id: "col-cost",
        column_name: "cost_amount",
        data_type: "numeric",
        distinct_count: 20,
        null_ratio: 0,
        min_value: "5",
        max_value: "25",
        top_values: [],
        row_count: 100,
        sample_rows: 100,
        sample_covers_table: true,
        distinct_count_estimated: false,
        last_error: null,
      },
      "col-margin": {
        model_column_id: "col-margin",
        column_name: "margin_amount",
        data_type: "numeric",
        distinct_count: 80,
        null_ratio: 0,
        min_value: "1",
        max_value: "50",
        top_values: [],
        row_count: 10,
        sample_rows: null,
        sample_covers_table: null,
        distinct_count_estimated: true,
        computed_at: "2025-01-01T00:00:00Z",
        last_error: "Statement deadline exceeded.",
      },
      "col-tax": {
        model_column_id: "col-tax",
        column_name: "tax_amount",
        data_type: "numeric",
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
              <Route path="/p/:projectId/m/:modelId" element={<MeasuresPanel />} />
            </Routes>
          </MemoryRouter>
        </ConfirmProvider>
      </QueryClientProvider>
    );
    const { rerender } = render(tree());

    const rowOf = (name: string) => screen.getByText(name).closest("tr") as HTMLElement;

    const failedRow = rowOf("revenue");
    expect(failedRow).toHaveTextContent("(4.0%)");
    expect(within(failedRow).getByText("Retained · refresh failed")).toBeInTheDocument();
    await user.hover(within(failedRow).getByText("Retained · refresh failed"));
    const failedTooltip = await screen.findByRole("tooltip");
    expect(failedTooltip).toHaveTextContent("Previous statistics retained.");
    expect(failedTooltip).toHaveTextContent("4 / 100 rows");
    expect(failedTooltip).toHaveTextContent("Last refresh failed: Column probe timed out.");
    await user.unhover(within(failedRow).getByText("Retained · refresh failed"));
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());

    const estimatedFailedRow = rowOf("margin");
    expect(estimatedFailedRow).not.toHaveTextContent("%");
    expect(within(estimatedFailedRow).getByText("Retained · refresh failed")).toBeInTheDocument();

    const initialFailureRow = rowOf("tax");
    expect(within(initialFailureRow).getByText("Refresh failed")).toBeInTheDocument();
    expect(within(initialFailureRow).queryByText("Retained · refresh failed")).toBeNull();

    const healthyRow = rowOf("cost");
    expect(healthyRow).toHaveTextContent("(20.0%)");
    expect(within(healthyRow).queryByText("Retained · refresh failed")).toBeNull();
    expect(within(healthyRow).queryByText("Refresh failed")).toBeNull();

    useModelSourceStatisticsMock.mockReturnValue({
      columnStatsMap: {
        ...statsFixture,
        "col-tax": {
          ...statsFixture["col-tax"],
          distinct_count: 20,
          distinct_count_estimated: true,
          computed_at: null,
          last_error: "Sampling failed.",
        },
      },
    });
    rerender(tree());
    const partialRow = rowOf("tax");
    expect(partialRow).not.toHaveTextContent(/Retained|%/);
    expect(within(partialRow).getByText("Refresh failed")).toBeInTheDocument();

    useModelSourceStatisticsMock.mockReturnValue({
      columnStatsMap: {
        ...statsFixture,
        "col-margin": {
          ...statsFixture["col-margin"],
          distinct_count: 3,
          computed_at: "2025-01-02T00:00:00Z",
          last_error: null,
        },
        "col-amount": {
          ...statsFixture["col-amount"],
          distinct_count: 15,
          sample_rows: 100,
          sample_covers_table: true,
          last_error: null,
        },
      },
    });
    rerender(tree());

    expect(rowOf("margin")).toHaveTextContent("≈ 30.0%");
    expect(rowOf("margin")).not.toHaveTextContent(/refresh failed/i);
    const recoveredRow = rowOf("revenue");
    expect(recoveredRow).toHaveTextContent("(15.0%)");
    expect(within(recoveredRow).queryByText("Retained · refresh failed")).toBeNull();
    expect(within(recoveredRow).queryByText("Refresh failed")).toBeNull();
    await user.hover(within(recoveredRow).getByText("(15.0%)"));
    const recoveredTooltip = await screen.findByRole("tooltip");
    expect(recoveredTooltip).toHaveTextContent("15 / 100 rows");
    expect(recoveredTooltip).not.toHaveTextContent("Last refresh failed");
  });
});

describe("MeasuresPanel status text in light and dark mode", () => {
  afterEach(() => {
    listedMeasures = [MEASURE];
  });

  it("keeps the non-additive and variant status readable on the measures table", async () => {
    listedMeasures = [{ ...MEASURE, is_additive: false, variant_of_measure_id: "meas-0", variant_kind: "ytd" }];
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = (mode: PaletteMode) => (
      <ThemeProvider theme={createTheme({ palette: mode === "dark"
        ? { mode, background: { default: "#1A2820", paper: darkPalette.paper } }
        : { mode } })}>
        <QueryClientProvider client={qc}>
          <ConfirmProvider>
            <MemoryRouter initialEntries={["/p/proj-1/m/model-1"]}>
              <Routes>
                <Route path="/p/:projectId/m/:modelId" element={<MeasuresPanel />} />
              </Routes>
            </MemoryRouter>
          </ConfirmProvider>
        </QueryClientProvider>
      </ThemeProvider>
    );
    const view = render(tree("light"));
    for (const mode of ["light", "dark", "light"] as const) {
      view.rerender(tree(mode));
      const row = (await screen.findByText("revenue")).closest("tr") as HTMLElement;
      for (const status of [...within(row).getAllByText("No"), within(row).getByText("ytd")]) {
        expect(getContrastRatio(getComputedStyle(status).color, effectiveBackground(status))).toBeGreaterThanOrEqual(4.5);
      }
    }
  });
});

it("discards a composite sample when operands or the dialog change", async () => {
  const ref = { operand_id: "operand", measure_id: MEASURE.id };
  listedMeasures = [{ ...MEASURE, id: "combined", name: "combined", measure_type: "composite",
    composite_program: {
      operands: [{ id: "operand", model_id: "model-1", measure_id: MEASURE.id, fact_group_id: null }],
      combine: { ref },
    },
  }, { ...MEASURE, name: "other", measure_type: "calculated", expression: 'measure("Amount") * 2',
    calc_agg_mode: "expression_as_written", source_column_id: null, source_column_name: null }];
  validateExpression.mockResolvedValue({ valid: true, referenced_measure_ids: [], referenced_measure_names: ["Amount"] });
  const user = userEvent.setup();
  let finish!: () => void;
  validateComposite.mockResolvedValueOnce({ valid: true, sample_value: "123" })
    .mockResolvedValueOnce({ valid: true, sample_value: null, sample_error: null })
    .mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve({ valid: true, sample_value: "456" });
    }));
  try {
    renderPanel();
    const open = async (index: number) => {
      await user.click(screen.getAllByTestId("EditIcon")[index]);
      return within(screen.getByRole("dialog"));
    };
    const dialog = await open(0);
    await user.click(dialog.getByRole("button", { name: "Show sample value" }));
    expect(await dialog.findByText("123")).toBeVisible();
    await user.click(dialog.getByRole("button", { name: "Show sample value" }));
    expect(await dialog.findByText("empty (NULL)")).toBeVisible();
    expect(dialog.queryByText("123")).toBeNull();
    await user.click(dialog.getByRole("button", { name: "Add operand" }));
    expect(dialog.queryByText("empty (NULL)")).toBeNull();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const reopened = await open(0);
    await user.click(reopened.getByRole("button", { name: "Show sample value" }));
    await user.click(reopened.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const other = await open(1);
    await act(async () => finish());
    expect(other.queryByText("456")).toBeNull();
  } finally {
    validateExpression.mockReset();
    listedMeasures = [MEASURE];
  }
});

it("replaces the layered calculation verdict when aggregation mode changes", async () => {
  listedMeasures = [{ ...MEASURE, measure_type: "calculated",
    expression: 'measure("LineValue") + measure("Adjustment")',
    calc_agg_mode: "per_row_then_aggregate", source_column_id: null, source_column_name: null }];
  validateExpression.mockImplementation((_project, _model, data) => Promise.resolve(
    data.calc_agg_mode === "per_row_then_aggregate"
      ? { valid: false, error: "The inputs require the same source table." }
      : { valid: true, referenced_measure_names: ["LineValue", "Adjustment"] },
  ));
  const user = userEvent.setup();
  try {
    renderPanel();
    await user.click(screen.getByTestId("EditIcon"));
    const dialog = within(screen.getByRole("dialog"));
    expect(await dialog.findByText(/same source table/)).toBeVisible();
    expect(dialog.getByRole("button", { name: "Save" })).toBeDisabled();
    await user.click(dialog.getByRole("combobox", { name: "Aggregation mode" }));
    await user.click(screen.getByRole("option", { name: "Aggregate the expression" }));
    expect(await dialog.findByText("Expression valid.")).toBeVisible();
    expect(dialog.queryByText(/same source table/)).toBeNull();
    expect(dialog.getByRole("button", { name: "Save" })).toBeEnabled();
  } finally {
    validateExpression.mockReset();
    listedMeasures = [MEASURE];
  }
});
