/**
 * KpiWizard save-gate tests.
 *
 * A time-intelligence KPI cannot evaluate without a time dimension; the
 * wizard must block save (needsTimeDimension) and show the warning until
 * one is picked. Backend fail-closed behaviour is covered server-side;
 * these tests cover the UI gate the user actually touches.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import type { ComponentProps } from "react";
import userEvent from "@testing-library/user-event";
import { QueryClient } from "@tanstack/react-query";
import { useCanvasHistory } from "../Builder/useCanvasHistory";
import { ConfirmProvider } from "../Confirm";
import { useModelEditorStore } from "../../store/useModelEditorStore";
import { useBuilderStore } from "../../store/builderStore";

const validateExpressionMock = vi.fn();
const versionsMock = vi.fn();
const evaluateAdhocMock = vi.fn();
const updateKpiMock = vi.fn();
const createKpiMock = vi.fn();
const revertKpiMock = vi.fn();
const certifyKpiMock = vi.fn();

vi.mock("../../api/client", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/client")>(),
  kpisApi: {
    validateExpression: (...args: unknown[]) => validateExpressionMock(...args),
    versions: (...args: unknown[]) => versionsMock(...args),
    certify: (...args: unknown[]) => certifyKpiMock(...args),
    evaluateAdhoc: (...args: unknown[]) => evaluateAdhocMock(...args),
    update: (...args: unknown[]) => updateKpiMock(...args),
    create: (...args: unknown[]) => createKpiMock(...args),
    revert: (...args: unknown[]) => revertKpiMock(...args),
  },
}));

const previewEnabled = vi.hoisted(() => ({ value: false }));
vi.mock("./KpiPreviewCard", async (importOriginal) => {
  const {default: Preview} = await importOriginal<typeof import("./KpiPreviewCard")>();
  return {default: (props: ComponentProps<typeof Preview>) => previewEnabled.value ? <Preview {...props} /> : null};
});

import KpiWizard from "./KpiWizard";
import { KPI_TEMPLATES } from "../Panels/templates";
import { KpiBusinessBuilderDialog } from "../KpiBusinessBuilder/KpiBusinessBuilderDialog";

const TI_VALIDATION = {
  valid: true,
  errors: [],
  warnings: [],
  referenced_measures: ["Revenue"],
  referenced_kpis: [],
  referenced_dimensions: [],
  has_time_intelligence: true,
  requires_time_dimension: true,
  detected_agg_mode: null,
  expression_tree: null,
  compiled_sql_preview: null,
};

const MEASURES = [
  { id: "m1", name: "Revenue", display_name: "Revenue", expression: "SUM(revenue)" },
];

const TIME_DIMENSIONS = [
  { id: "d1", name: "order_date", display_name: "Order Date", is_time_dim: true },
];

function tiKpi(overrides: Record<string, unknown> = {}) {
  return {
    id: "k1",
    name: "revenue_growth",
    display_name: "Revenue Growth",
    description: "",
    display_folder: "",
    value_measure_id: null,
    goal_measure_id: null,
    status_expression: null,
    expression: 'pct_change(measure("Revenue"), "year")',
    kpi_type: "growth_rate",
    status_graphic: "Traffic Light",
    trend_graphic: "Standard Arrow",
    weight: null,
    parent_kpi_id: null,
    certification_status: "draft",
    direction: "higher_is_better",
    target_type: null,
    target_value: null,
    target_measure_id: null,
    target_expression: null,
    target_period: null,
    presentation_type: null,
    presentation_meta: null,
    calc_agg_mode: "automatic",
    inner_agg: null,
    inner_grain: null,
    outer_agg: null,
    trend_period: "month",
    trend_threshold: 0.01,
    trend_sparkline_periods: 12,
    format_token: null,
    format_custom: null,
    unit_label: null,
    null_display_value: "N/A",
    indicator_type: "none",
    time_dimension_id: null,
    snapshot_frequency: null,
    snapshot_retention: null,
    owner_user_id: null,
    ...overrides,
  };
}

function renderWizard(editKpi: ReturnType<typeof tiKpi>, props: Partial<ComponentProps<typeof KpiWizard>> = {}) {
  return render(
    <KpiWizard
      open
      onClose={vi.fn()}
      onSaved={vi.fn()}
      projectId="p1"
      modelId="mod1"
      measures={MEASURES as never}
      dimensions={TIME_DIMENSIONS as never}
      kpis={[]}
      editKpi={editKpi as never}
      canEdit
      {...props}
    />,
  );
}

// The update body as the server receives it: JSON leaves out undefined fields.
function sentUpdate(): Record<string, unknown> {
  return JSON.parse(JSON.stringify(updateKpiMock.mock.calls[0][3]));
}

async function goToReviewStep() {
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /review/i }));
  // Validation fires when the review step mounts
  await waitFor(() => expect(validateExpressionMock).toHaveBeenCalled());
}

describe("KpiWizard time-dimension save gate", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    versionsMock.mockResolvedValue([]);
    evaluateAdhocMock.mockResolvedValue({ value: 0.1, formatted_value: "0.10" });
    validateExpressionMock.mockResolvedValue(TI_VALIDATION);
  });

  it("updates the evaluation basis when saving a closer-is-better KPI without editing bands", async () => {
    updateKpiMock.mockResolvedValue({ id: "k1" });
    renderWizard(tiKpi({
      time_dimension_id: "d1",
      target_type: "static",
      target_value: 100,
      presentation_meta: {
        evaluation_type: "absolute_value",
        colorblind: true,
        bands: [
          { label: "Missed", color: "#D32F2F", min: null, max: 100 },
          { label: "Met", color: "#388E3C", min: 100, max: null },
        ],
      },
    }));
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /target & direction/i }));
    await user.click(screen.getByRole("combobox", { name: "Direction" }));
    await user.click(screen.getByRole("option", { name: /^Closer is better/ }));
    await goToReviewStep();
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(updateKpiMock).toHaveBeenCalledTimes(1));
    expect(updateKpiMock.mock.calls[0][3]).toMatchObject({
      direction: "closer_is_better",
      presentation_meta: { evaluation_type: "percentage_of_target", bands: [], colorblind: true },
    });
  });

  it("blocks save and shows the warning when a TI KPI has no time dimension", async () => {
    renderWizard(tiKpi({ time_dimension_id: null }));
    await goToReviewStep();

    // Warning message shown (en.json value for kpis.wizard.v2.timeDimensionRequired)
    expect(
      await screen.findByText(
        "This KPI uses time intelligence. Pick a time dimension in the Display step before saving.",
      ),
    ).toBeInTheDocument();

    // Save is gated
    const saveButton = screen.getByRole("button", { name: "Save" });
    expect(saveButton).toBeDisabled();
  });

  it("enables save and hides the warning once a time dimension is set", async () => {
    renderWizard(tiKpi({ time_dimension_id: "d1" }));
    await goToReviewStep();

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Save" })).toBeEnabled(),
    );
    expect(
      screen.queryByText(
        "This KPI uses time intelligence. Pick a time dimension in the Display step before saving.",
      ),
    ).not.toBeInTheDocument();
  });

  // The error renderer must extract a structured message instead of using
  // `typeof detail === "string" ? detail : JSON.stringify(detail)`, so a
  // structured {message} detail rendered as a raw JSON blob instead of the
  // server's actual reason.
  it("shows the server's structured error message instead of raw JSON on save failure", async () => {
    updateKpiMock.mockRejectedValue({
      response: { data: { detail: { message: "a KPI named revenue_growth already exists" } } },
    });
    renderWizard(tiKpi({ time_dimension_id: "d1" }));
    await goToReviewStep();

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Save" })).toBeEnabled(),
    );
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(
      await screen.findByText("a KPI named revenue_growth already exists"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/error_code|"message":/)).not.toBeInTheDocument();
  });
  it("proves the current scoped draft before writing and refuses a stale positive verdict", async () => {
    let resolve!: (value: unknown) => void;
    evaluateAdhocMock.mockImplementation(() => new Promise(done => {resolve = done;}));
    const scope = {factGroupId: "sales", principalKey: "reader", deployedVersionId: "v1"};
    const kpi = tiKpi({time_dimension_id: "d1", calc_agg_mode: "aggregate_of_aggregate", inner_agg: "sum", inner_grain: "month", outer_agg: "avg"});
    const {rerender} = renderWizard(kpi, {scope});
    await goToReviewStep();
    await userEvent.click(screen.getByRole("button", {name: "Save"}));
    await waitFor(() => expect(evaluateAdhocMock).toHaveBeenCalledWith("p1", "mod1",
      expect.objectContaining({expression: kpi.expression, time_dimension: "d1", inner_agg: "sum", inner_grain: "month", outer_agg: "avg"}), scope));
    rerender(<KpiWizard open onClose={vi.fn()} onSaved={vi.fn()} projectId="p1" modelId="mod1"
      measures={MEASURES as never} dimensions={TIME_DIMENSIONS as never} kpis={[]} editKpi={kpi as never}
      canEdit scope={{...scope, factGroupId: "cost"}} />);
    await act(async () => resolve({value: 123}));
    expect(updateKpiMock).not.toHaveBeenCalled();
  });

  it("offers what the server accepts and clears emptied optional fields on save", async () => {
    updateKpiMock.mockResolvedValue({ id: "k1" });
    validateExpressionMock.mockResolvedValue({ ...TI_VALIDATION, has_time_intelligence: false, requires_time_dimension: false });
    const dimensions = [
      ...TIME_DIMENSIONS,
      { id: "d2", name: "loaded_at", display_name: "Loaded At", is_time_dim: true, data_type: "TIMESTAMP" },
      { id: "d3", name: "ship_date", display_name: "Ship Date", is_time_dim: false, data_type: "date" },
    ];
    renderWizard(tiKpi({
      expression: 'measure("Revenue")', kpi_type: "simple_measure",
      time_dimension_id: "d1", description: "Old text", display_folder: "Finance", unit_label: "EUR",
      indicator_type: "gauge", snapshot_frequency: "0 0 * * *", snapshot_retention: 30,
    }), { dimensions: dimensions as never });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /name & format/i }));

    expect(screen.getByText("Optional folder that groups this KPI in the scorecard and in BI tools, e.g. 'Finance'.")).toBeInTheDocument();
    // A draft KPI can be given the snapshot schedule a z-score needs.
    expect(screen.getByRole("combobox", { name: "Capture frequency" })).toBeInTheDocument();

    await user.click(screen.getByRole("combobox", { name: /time dimension/i }));
    expect(within(screen.getByRole("listbox")).getAllByRole("option").map((o) => o.textContent))
      .toEqual(["None", "Order Date", "Loaded At"]);
    await user.click(within(screen.getByRole("listbox")).getByRole("option", { name: "None" }));
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());

    await user.click(screen.getByRole("combobox", { name: "Indicator type" }));
    expect(within(screen.getByRole("listbox")).getAllByRole("option").map((o) => o.textContent))
      .toEqual(["None", "Traffic light", "Gauge", "Scorecard"]);
    await user.click(screen.getByRole("option", { name: "None" }));

    fireEvent.change(screen.getByRole("textbox", { name: "Description" }), { target: { value: "" } });
    fireEvent.change(screen.getByRole("textbox", { name: "Display folder" }), { target: { value: "" } });
    fireEvent.change(screen.getByRole("textbox", { name: "Unit label" }), { target: { value: "" } });
    await goToReviewStep();
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(updateKpiMock).toHaveBeenCalledTimes(1));
    const payload = sentUpdate();
    expect(payload).toMatchObject({
      description: null, display_folder: null, unit_label: null, indicator_type: "none", time_dimension_id: null,
      snapshot_frequency: "0 0 * * *", snapshot_retention: 30,
    });
    // Fields that were already empty are left out, so the stored value is kept.
    for (const field of ["format_token", "weight", "parent_kpi_id"]) expect(payload).not.toHaveProperty(field);
  });
});

describe("KpiWizard composite type", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    versionsMock.mockResolvedValue([]);
  });

  it("does not offer the composite type for a new KPI and points to the guided builder", async () => {
    renderWizard(null as never);
    await userEvent.click(screen.getByRole("combobox", { name: "KPI type" }));
    const options = within(screen.getByRole("listbox")).getAllByRole("option").map((o) => o.textContent ?? "");
    expect(options.some((label) => label.startsWith("Composite"))).toBe(false);
    expect(screen.getByText(
      "To combine several KPIs into one score, create a Composite score KPI in the guided builder.",
    )).toBeInTheDocument();
  });

  it("saves an unchanged composite KPI without an expression and keeps its empty fields as stored", async () => {
    updateKpiMock.mockResolvedValue({ id: "k1" });
    renderWizard(tiKpi({
      kpi_type: "composite", expression: null, description: "Overall health", display_folder: "", unit_label: "",
    }));
    const user = userEvent.setup();
    expect(screen.getByRole("combobox", { name: "KPI type" })).toHaveTextContent("Composite");
    await user.click(screen.getByRole("button", { name: /review/i }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(updateKpiMock).toHaveBeenCalledTimes(1));
    const payload = sentUpdate();
    expect(payload).toMatchObject({ kpi_type: "composite", description: "Overall health" });
    expect(payload).not.toHaveProperty("expression");
    // An optional field stored as '' or null is not resent as null, which the
    // server would record as a change and use to demote a certified KPI.
    for (const field of ["display_folder", "unit_label", "format_token", "format_custom", "inner_agg",
      "presentation_type", "presentation_meta", "weight", "parent_kpi_id", "snapshot_frequency"]) {
      expect(payload).not.toHaveProperty(field);
    }
    expect(validateExpressionMock).not.toHaveBeenCalled();
  });
});

describe("actual live KPI preview scope", () => {
  it("shows the saved guided target and status in both editor modes", async () => {
    previewEnabled.value = true;
    try {
      evaluateAdhocMock.mockReset().mockImplementation((_project, _model, request) => {
        const reconcilesSavedTarget = request.edit?.kpi_id === "k1"
          && request.edit.changes.target_measure_id === "m1"
          && request.edit.changes.target_expression === undefined;
        return Promise.resolve(reconcilesSavedTarget
          ? {value: 50, formatted_value: "50", formatted_target: "125", status: -1, status_label: "Off Target"}
          : {value: 50, formatted_value: "50", formatted_target: "60", status: 0, status_label: "Near Target"});
      });
      renderWizard(tiKpi({
        expression: 'measure("Revenue")', kpi_type: "simple_measure", target_type: "measure",
        target_measure_id: "m1", target_expression: "literal(125)", business_definition: guidedMeasureDefinition,
      }));
      expect(await screen.findByText("Off Target")).toBeInTheDocument();
      expect(screen.getByText(/125/)).toBeInTheDocument();

      await userEvent.click(screen.getByRole("button", {name: "Formula editor"}));
      expect(await screen.findByText("Off Target")).toBeInTheDocument();
      expect(screen.getByText(/125/)).toBeInTheDocument();
    } finally {
      previewEnabled.value = false;
    }
  });

  it("shows the saved formula KPI's z-score during editing", async () => {
    previewEnabled.value = true;
    try {
      evaluateAdhocMock.mockReset().mockImplementation((_project, _model, request) => Promise.resolve(
        request.edit?.kpi_id === "k1"
          ? {value: 120, status: 1, status_label: "On Track"}
          : {value: 120, status: null, status_label: "No Data"},
      ));
      renderWizard(tiKpi({
        expression: 'measure("Revenue")', kpi_type: "simple_measure",
        presentation_meta: {evaluation_type: "z_score"}, snapshot_frequency: "daily",
      }));
      expect(await screen.findByText("On Track")).toBeInTheDocument();
    } finally {
      previewEnabled.value = false;
    }
  });

  it("shows the fixed-band status alongside a failed target", async () => {
    previewEnabled.value = true;
    try {
      evaluateAdhocMock.mockReset().mockResolvedValue({
        value: 120, target: null, status: 1, status_label: "Above plan",
        evaluation_failed: true, evaluation_failure_reason: "Target query failed",
      });
      renderWizard(tiKpi({
        expression: 'measure("Revenue")', kpi_type: "simple_measure",
        target_type: "expression", target_expression: 'measure("Cost")',
      }));
      expect(await screen.findByText("Above plan")).toBeVisible();
      expect(screen.getByText("Target query failed")).toBeVisible();
    } finally {
      previewEnabled.value = false;
    }
  });

  it("forwards two-level context and never renders a result from the prior group", async () => {
    const {default: Preview} = await vi.importActual<typeof import("./KpiPreviewCard")>("./KpiPreviewCard");
    const {EMPTY_FORM} = await import("./types");
    const form = {...EMPTY_FORM, calc_agg_mode: "aggregate_of_aggregate" as const,
      inner_agg: "sum", inner_grain: "month", outer_agg: "avg", time_dimension_id: "d1"};
    const scope = {personaId: "analyst", factGroupId: "sales", deployedVersionId: "v1"};
    let resolve!: (value: unknown) => void;
    evaluateAdhocMock.mockReset().mockImplementationOnce(() => new Promise(done => {resolve = done;}));
    const view = render(<Preview form={form} expression={'measure("Revenue")'} targetExpression=""
      projectId="p1" modelId="mod1" scope={scope} />);
    await waitFor(() => expect(resolve).toBeTypeOf("function"));
    expect(evaluateAdhocMock).toHaveBeenCalledWith("p1", "mod1",
      expect.objectContaining({calc_agg_mode: "aggregate_of_aggregate", inner_agg: "sum",
        inner_grain: "month", outer_agg: "avg", time_dimension: "d1"}), scope);
    view.rerender(<Preview form={form} expression={'measure("Revenue")'} targetExpression=""
      projectId="p1" modelId="mod1" scope={{...scope, factGroupId: "cost"}} scopeReady={false} />);
    await act(async () => resolve({value: 987654, formatted_value: "987654"}));
    expect(screen.queryByText(/987654/)).toBeNull();
    evaluateAdhocMock.mockClear().mockResolvedValueOnce({
      value: 42, formatted_value: "current scoped value", formatted_target: "125", status: -1, status_label: "Off Target",
    });
    const edit = {kpi_id: "k1", changes: {
      target_type: "measure" as const, target_measure_id: "m1", time_dimension_id: "d1",
    }};
    view.rerender(<Preview form={form} expression={'measure("Revenue")'} targetExpression=""
      projectId="p1" modelId="mod1" scope={{...scope, factGroupId: "cost"}} edit={edit} />);
    expect(await screen.findByText(/current scoped value/)).toBeInTheDocument();
    expect(screen.getByText(/125/)).toBeInTheDocument();
    expect(screen.getByText("Off Target")).toBeInTheDocument();
    expect(evaluateAdhocMock).toHaveBeenCalledWith("p1", "mod1",
      expect.objectContaining({inner_agg: "sum", inner_grain: "month", outer_agg: "avg", edit, time_dimension: undefined}),
      expect.objectContaining({factGroupId: "cost"}));
  });
});

describe("scoped KPI aggregation writes", () => {
  const twoLevel = { calc_agg_mode: "aggregate_of_aggregate", inner_agg: "sum", inner_grain: "month", outer_agg: "avg" };
  const rowFirst = { calc_agg_mode: "row_first", inner_agg: null, inner_grain: null, outer_agg: "avg" };
  const preAggregated = { ...rowFirst, calc_agg_mode: "pre_aggregated" };
  // ``sent`` is the reduction in the update body: a setting stored empty is
  // left out so the stored value is kept; one the edit empties is sent as null.
  it.each([
    { name: "a two-level KPI", saved: twoLevel, expected: twoLevel, sent: twoLevel },
    { name: "a row-first KPI", saved: rowFirst, expected: rowFirst,
      sent: { calc_agg_mode: "row_first", outer_agg: "avg" } },
    { name: "a pre-aggregated KPI", saved: preAggregated, expected: preAggregated,
      sent: { calc_agg_mode: "pre_aggregated", outer_agg: "avg" } },
    { name: "switching from two levels to row-first", saved: twoLevel,
      expected: { ...rowFirst, outer_agg: null }, sent: { ...rowFirst, outer_agg: null } },
  ])("uses the same reduction in preview and save for $name", async ({ saved, expected, sent }) => {
    validateExpressionMock.mockResolvedValue({...TI_VALIDATION, has_time_intelligence: false, requires_time_dimension: false});
    versionsMock.mockResolvedValue([]);
    evaluateAdhocMock.mockReset().mockResolvedValue({value: 42});
    updateKpiMock.mockReset().mockResolvedValue({});
    const kpi = tiKpi({expression: 'measure("Revenue")', time_dimension_id: "d1", ...saved});
    const scope = {personaId: "analyst", factGroupId: "sales", deployedVersionId: "v1",
      modelPersonas: {other: "op"}, modelFactGroups: {other: "og"}};
    renderWizard(kpi, {scope});
    if (saved.calc_agg_mode !== expected.calc_agg_mode) {
      const user = userEvent.setup();
      await user.click(screen.getByRole("button", { name: /name & format/i }));
      await user.click(screen.getByRole("combobox", { name: "Aggregation mode" }));
      await user.click(screen.getByRole("option", { name: "Calculate first, then aggregate" }));
      await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    }
    await goToReviewStep();
    await userEvent.click(screen.getByRole("button", {name: "Save"}));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalledWith("p1", "mod1", "k1",
      expect.anything(), "capture"));
    const body = sentUpdate();
    expect(Object.fromEntries(Object.keys(twoLevel).filter((k) => k in body).map((k) => [k, body[k]])))
      .toEqual(sent);
    expect(evaluateAdhocMock).toHaveBeenCalledWith("p1", "mod1",
      expect.objectContaining({expression: kpi.expression, ...expected, time_dimension: "d1"}), scope);
  });

  it("does not save a two-level draft when the current persona/group owner refuses", async () => {
    validateExpressionMock.mockResolvedValue({...TI_VALIDATION, has_time_intelligence: false, requires_time_dimension: false});
    versionsMock.mockResolvedValue([]);
    evaluateAdhocMock.mockReset().mockRejectedValue({response: {data: {detail: "Outside selected group"}}});
    updateKpiMock.mockReset();
    renderWizard(tiKpi({expression: 'measure("Revenue")', time_dimension_id: "d1",
      calc_agg_mode: "aggregate_of_aggregate", inner_agg: "sum", inner_grain: "month", outer_agg: "avg"}),
      {scope: {personaId: "analyst", factGroupId: "sales"}});
    await goToReviewStep();
    await userEvent.click(screen.getByRole("button", {name: "Save"}));
    expect(await screen.findByText("Outside selected group")).toBeInTheDocument();
    expect(updateKpiMock).not.toHaveBeenCalled();
  });
});

describe("wizard measure edits", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    versionsMock.mockResolvedValue([]);
    validateExpressionMock.mockResolvedValue({
      ...TI_VALIDATION, has_time_intelligence: false, requires_time_dimension: false,
    });
    updateKpiMock.mockResolvedValue({});
  });

  it.each(["Cancel", "Correct scale only", "Repair old wizard preset"])("saves the reviewed percentage bounds after choosing %s", async (action) => {
    const user = userEvent.setup();
    const savedBands = [
      { label: "Needs attention", color: "#A9424F", min: 0, max: 50 },
      { label: "Near Target", color: "#F57C00", min: 50, max: 80 },
      { label: "On Track", color: "#388E3C", min: 80, max: 100 },
    ];
    renderWizard(tiKpi({
      kpi_type: "simple_measure",
      expression: 'measure("Revenue")',
      target_type: "static",
      target_value: 100,
      presentation_meta: { evaluation_type: "percentage_of_target", bands: savedBands },
    }));

    await user.click(screen.getByRole("button", { name: "Thresholds" }));
    expect(screen.getAllByRole("textbox", { name: "Max" })[1]).toHaveValue("8000");
    await user.click(screen.getByRole("button", { name: "Correct saved percentage scale" }));
    const dialog = screen.getByRole("dialog", { name: "Correct saved percentage scale" });
    await user.click(within(dialog).getByRole("button", { name: action }));
    await waitFor(() => expect(dialog).not.toBeInTheDocument());

    const converted = action !== "Cancel";
    const repaired = action === "Repair old wizard preset";
    expect(screen.getAllByRole("textbox", { name: "Max" })[1]).toHaveValue(converted ? "80" : "8000");
    await goToReviewStep();
    expect(screen.getByText((_, el) => el!.matches(".MuiChip-label")
      && el!.textContent === (converted ? "Near Target: 50% – 80%" : "Near Target: 5000% – 8000%"))).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Save" }));
    const expected = converted ? [
      { ...savedBands[0], min: repaired ? null : 0, max: 0.5 },
      { ...savedBands[1], min: 0.5, max: 0.8 },
      { ...savedBands[2], min: 0.8, max: repaired ? null : 1 },
    ] : savedBands;
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalledWith(
      "p1", "mod1", "k1", expect.objectContaining({
        presentation_meta: { evaluation_type: "percentage_of_target", bands: expected },
      }), "capture",
    ));
  });

  it.each([
    ["simple_measure", 'measure("Revenue")', "Value measure", null, 'measure("Net ""Sales""")'],
    ["ratio", 'safe_ratio(measure("Revenue"), measure("Revenue"))', "Numerator measure", "Denominator measure",
      'safe_div(measure("Revenue"), measure("Net ""Sales"""))'],
    ["variance", 'measure("Revenue") - measure("Revenue")', "Value measure", "Comparison measure",
      'measure("Revenue") - measure("Net ""Sales""")'],
  ])("restores and saves the measure choices for %s", async (kpi_type, expression, primary, secondary, expected) => {
    const user = userEvent.setup();
    const measures = [...MEASURES, { id: "m2", name: 'Net "Sales"', display_name: "Net Sales" }];
    const kpi = tiKpi({ kpi_type, expression });
    renderWizard(kpi, { measures: measures as never });
    expect(screen.getByRole("combobox", { name: primary })).toHaveTextContent("Revenue");
    const picker = screen.getByRole("combobox", { name: secondary ?? primary });
    expect(picker).toHaveTextContent("Revenue");
    await user.click(picker);
    await user.click(screen.getByRole("option", { name: "Net Sales" }));

    await goToReviewStep();
    expect(validateExpressionMock).toHaveBeenLastCalledWith("p1", "mod1", expect.objectContaining({ expression: expected }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalledWith(
      "p1", "mod1", "k1", expect.objectContaining({ expression: expected }), "capture",
    ));
  });

  it("preserves a custom ratio expression when saving the KPI", async () => {
    const expression = 'safe_div(measure("Revenue"), literal(100))';
    renderWizard(tiKpi({ kpi_type: "ratio", expression }));
    expect(screen.getByRole("combobox", { name: "Denominator measure" })).toHaveAttribute("aria-disabled", "true");
    await goToReviewStep();
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalledWith(
      "p1", "mod1", "k1", expect.objectContaining({ expression }), "capture",
    ));
  });

  it("keeps the current formula until both ratio inputs resolve to available model measures", async () => {
    const user = userEvent.setup();
    const original = 'measure("Revenue")';
    const edit = tiKpi({ kpi_type: "simple_measure", expression: original });
    const { rerender } = renderWizard(edit, {
      measures: [...MEASURES, { id: "m2", name: "budget", display_name: "Target" }] as never,
    });
    await user.click(screen.getByRole("button", { name: "Formula editor" }));
    await user.click(screen.getByRole("combobox", { name: "Start from a template" }));
    await user.click(screen.getByRole("option", { name: "Safe ratio" }));
    await user.click(screen.getByRole("combobox", { name: "Measure 1" }));
    await user.click(screen.getByRole("option", { name: "Revenue" }));
    const apply = screen.getByRole("button", { name: "Use template" });
    expect(apply).toBeDisabled();
    expect(screen.getByDisplayValue(original)).toBeInTheDocument();
    await user.click(screen.getByRole("combobox", { name: "Measure 2" }));
    await user.click(screen.getByRole("option", { name: "Target" }));
    await user.click(apply);
    expect(screen.getByDisplayValue('safe_div(measure("Revenue"), measure("budget"))')).toBeInTheDocument();
    rerender(<KpiWizard open onClose={vi.fn()} onSaved={vi.fn()} projectId="p1" modelId="mod1"
      measures={MEASURES as never} dimensions={TIME_DIMENSIONS as never} kpis={[]} editKpi={edit as never} canEdit />);
    expect(screen.getByText(/Unavailable.*budget/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  const salesTemplate = {
    ...KPI_TEMPLATES.find(row => row.name === "revenue_vs_target")!,
    display_name: "Revenue vs Target", description: "", display_folder: "Financial",
  };
  const amount = { id: "s1", name: "Sales Amount", display_name: "Sales Amount" };
  const budget = { id: "s2", name: "Sales Budget", display_name: "Sales Budget" };
  const renamed = { ...amount, name: "Net Sales", display_name: "Net Sales" };
  const replacement = { ...amount, id: "s3" };

  async function mapSales(scope?: ComponentProps<typeof KpiWizard>["scope"], formula?: string) {
    const user = userEvent.setup();
    const view = renderWizard(null as never, {
      initialTemplate: salesTemplate, measures: [amount, budget] as never, scope,
    });
    const pickers = () => screen.getAllByRole("combobox", { name: "Your measure" });
    if (formula) {
      await user.click(screen.getByRole("button", { name: "Formula editor" }));
      await user.click(screen.getByRole("combobox", { name: "Start from a template" }));
      await user.click(screen.getByRole("option", { name: formula }));
    }
    for (const [index, measure] of [amount, budget].entries()) {
      await user.click(formula
        ? screen.getByRole("combobox", { name: `Measure ${index + 1}` })
        : pickers()[index]);
      await user.click(screen.getByRole("option", { name: measure.name }));
    }
    if (formula) await user.click(screen.getByRole("button", { name: "Use template" }));
    const refresh = (rows: typeof amount[], measureReasons: Record<string, string> = {}) =>
      view.rerender(<KpiWizard open onClose={vi.fn()} onSaved={vi.fn()} projectId="p1" modelId="mod1"
        measures={rows as never} dimensions={TIME_DIMENSIONS as never} kpis={[]} editKpi={null}
        initialTemplate={salesTemplate} canEdit scope={scope} measureReasons={measureReasons} />);
    return { user, pickers, refresh };
  }

  it.each([
    ["Safe ratio", 'safe_div(measure("Net Sales"), measure("Sales Budget"))'],
    ["Conditional value", 'if_then_else(measure("Net Sales") > literal(0), measure("Sales Budget"), literal(0))'],
  ])("keeps applied %s inputs through name reuse and scope changes", async (template, expected) => {
    createKpiMock.mockResolvedValue({ id: "k-applied" });
    const { user, refresh } = await mapSales(undefined, template);
    const rows = [renamed, budget, replacement];
    refresh(rows);
    expect(screen.getByDisplayValue(expected)).toBeInTheDocument();
    refresh([budget, replacement]);
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
    refresh(rows, { s1: "Outside the selected fact group" });
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
    refresh(rows);
    await user.click(screen.getByRole("button", { name: "Wizard mode" }));
    expect(screen.queryByRole("combobox", { name: "Your measure" })).not.toBeInTheDocument();
    await goToReviewStep();
    await waitFor(() => expect(validateExpressionMock).toHaveBeenLastCalledWith(
      "p1", "mod1", expect.objectContaining({ expression: expected }),
    ));
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(createKpiMock).toHaveBeenCalledWith(
      "p1", "mod1", expect.objectContaining({ expression: expected }),
    ));
  });

  it("keeps a direct edit independent of the applied formula inputs", async () => {
    const { refresh } = await mapSales(undefined, "Safe ratio");
    const edited = 'measure("Sales Budget")';
    fireEvent.change(screen.getByDisplayValue('safe_div(measure("Sales Amount"), measure("Sales Budget"))'),
      { target: { value: edited } });
    refresh([budget, replacement]);
    expect(screen.getByDisplayValue(edited)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeEnabled();
  });

  it("uses current applied inputs when changing one ratio measure in wizard mode", async () => {
    const { user, refresh } = await mapSales(undefined, "Safe ratio");
    await user.click(screen.getByRole("button", { name: "Wizard mode" }));
    refresh([renamed, budget, replacement]);
    await user.click(screen.getByRole("combobox", { name: "Denominator measure" }));
    await user.click(screen.getByRole("option", { name: "Sales Amount" }));
    expect(screen.getByDisplayValue('safe_div(measure("Net Sales"), measure("Sales Amount"))')).toBeInTheDocument();
  });

  it("replaces a conditional preview on rename and ignores a late result", async () => {
    previewEnabled.value = true;
    try {
      evaluateAdhocMock.mockReset().mockResolvedValue({ value: 12, formatted_value: "12.00" });
      const { refresh } = await mapSales(undefined, "Conditional value");
      expect(await screen.findByText(/12\.00/)).toBeInTheDocument();
      let finish!: (value: unknown) => void;
      evaluateAdhocMock.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
      refresh([renamed, budget, replacement]);
      expect(screen.queryByText(/12\.00/)).not.toBeInTheDocument();
      await waitFor(() => expect(evaluateAdhocMock).toHaveBeenLastCalledWith("p1", "mod1",
        expect.objectContaining({
          expression: 'if_then_else(measure("Net Sales") > literal(0), measure("Sales Budget"), literal(0))',
        })));
      refresh([budget, replacement]);
      expect(screen.queryByText("Live preview")).not.toBeInTheDocument();
      evaluateAdhocMock.mockResolvedValue({ value: 15, formatted_value: "15.00" });
      refresh([renamed, budget, replacement]);
      expect(await screen.findByText(/15\.00/)).toBeInTheDocument();
      await act(async () => finish({ value: 9, formatted_value: "9.00" }));
      expect(screen.getByText(/15\.00/)).toBeInTheDocument();
    } finally {
      previewEnabled.value = false;
    }
  });

  it.each([false, true])("keeps the selected measure after a rename (old name reused=%s)", async reuse => {
    createKpiMock.mockResolvedValue({ id: "k-renamed" });
    const { user, pickers, refresh } = await mapSales();
    refresh([renamed, budget, ...(reuse ? [replacement] : [])]);
    const expected = 'safe_div(measure("Net Sales"), measure("Sales Budget"))';
    expect(pickers()[0]).toHaveTextContent("Net Sales");
    expect(screen.getByDisplayValue(expected)).toBeInTheDocument();
    await goToReviewStep();
    expect(validateExpressionMock).toHaveBeenLastCalledWith(
      "p1", "mod1", expect.objectContaining({ expression: expected }),
    );
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(createKpiMock).toHaveBeenCalledWith(
      "p1", "mod1", expect.objectContaining({ expression: expected }),
    ));
  });

  it("blocks a removed or excluded selection even when another measure takes its name", async () => {
    const { user, refresh } = await mapSales();
    refresh([budget, replacement]);
    await user.click(screen.getByRole("button", { name: /review/i }));
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
    refresh([renamed, budget, replacement], { s1: "Outside the selected fact group" });
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
    expect(validateExpressionMock).not.toHaveBeenCalled();
    refresh([renamed, budget, replacement]);
    await waitFor(() => expect(screen.getByRole("button", { name: "Create" })).toBeEnabled());
  });

  it.each([undefined, "Safe ratio"])("discards a pending scoped evaluation on denominator rename (%s)", async template => {
    const { user, refresh } = await mapSales({ factGroupId: "sales" }, template);
    if (template) await user.click(screen.getByRole("button", { name: "Wizard mode" }));
    await user.click(screen.getByRole("button", { name: "Target & direction" }));
    await user.click(screen.getByRole("combobox", { name: "Target type" }));
    await user.click(screen.getByRole("option", { name: "Prior period value" }));
    await goToReviewStep();
    let finish!: (value: unknown) => void;
    evaluateAdhocMock.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    await user.click(screen.getByRole("button", { name: "Create" }));
    expect(evaluateAdhocMock).toHaveBeenCalledTimes(1);
    refresh([amount, { ...budget, name: "New Budget" }, { ...budget, id: "s4" }]);
    await act(async () => finish({ value: 1 }));
    expect(createKpiMock).not.toHaveBeenCalled();
    const expression = 'safe_div(measure("Sales Amount"), measure("New Budget"))';
    expect(validateExpressionMock).toHaveBeenLastCalledWith("p1", "mod1", expect.objectContaining({
      expression, target_expression: `prior_period(${expression}, "month")`,
    }));
  });

  it("copies a template onto differently named measures and saves once every input maps to an in-scope measure", async () => {
    const user = userEvent.setup();
    createKpiMock.mockResolvedValue({ id: "k2" });
    const template = KPI_TEMPLATES.find(tmpl => tmpl.name === "revenue_vs_target")!;
    renderWizard(null as never, {
      initialTemplate: { ...template, display_name: "Revenue vs Target", description: "", display_folder: "Financial" },
      measures: [
        { id: "s0", name: "Revenue", display_name: "Revenue" },
        { id: "s1", name: "Sales Amount", display_name: "Sales Amount" },
        { id: "s2", name: "Sales Budget", display_name: "Sales Budget" },
        { id: "s3", name: "Revenue Target", display_name: "Revenue Target" },
      ] as never,
      measureReasons: { s3: "Outside the selected fact group" },
    });
    const pickers = () => screen.getAllByRole("combobox", { name: "Your measure" });
    const required = (names: string) => screen.getByText(`Choose a model measure for each template input before saving: ${names}.`);
    expect(pickers().map(p => p.textContent?.replace(/\u200b/g, "").trim())).toEqual(["Revenue", ""]);
    expect(required("Revenue Target")).toBeInTheDocument();

    await user.click(pickers()[1]);
    expect(screen.getByRole("option", { name: "Revenue Target" })).toHaveAttribute("aria-disabled", "true");
    await user.keyboard("{Escape}");
    await user.click(pickers()[0]);
    await user.click(screen.getByRole("option", { name: "None" }));
    expect(required("Revenue, Revenue Target")).toBeInTheDocument();
    await user.click(pickers()[0]);
    await user.click(screen.getByRole("option", { name: "Sales Amount" }));
    await user.click(screen.getByRole("button", { name: /review/i }));
    expect(required("Revenue Target")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Type & inputs" }));
    expect(pickers()[0]).toHaveTextContent("Sales Amount");
    await user.click(pickers()[1]);
    await user.click(screen.getByRole("option", { name: "Sales Budget" }));
    await goToReviewStep();
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(createKpiMock).toHaveBeenCalledWith("p1", "mod1", expect.objectContaining({
      expression: 'safe_div(measure("Sales Amount"), measure("Sales Budget"))',
    })));
  });

  it("retires cleared guided template state when a formula template replaces the expression, but not on mode switch alone", async () => {
    const user = userEvent.setup();
    createKpiMock.mockResolvedValue({ id: "k3" });
    const template = KPI_TEMPLATES.find(tmpl => tmpl.name === "revenue_vs_target")!;
    renderWizard(null as never, {
      initialTemplate: { ...template, display_name: "Revenue vs Target", description: "", display_folder: "Financial" },
      measures: [
        { id: "s0", name: "Revenue", display_name: "Revenue" },
        { id: "s1", name: "Revenue Target", display_name: "Revenue Target" },
        { id: "s2", name: "Sales Budget", display_name: "Sales Budget" },
      ] as never,
    });
    const pickers = () => screen.getAllByRole("combobox", { name: "Your measure" });
    expect(pickers().map(p => p.textContent?.replace(/\u200b/g, "").trim())).toEqual(["Revenue", "Revenue Target"]);

    await user.click(pickers()[0]);
    await user.click(screen.getByRole("option", { name: "None" }));
    expect(screen.getByText("Choose a model measure for each template input before saving: Revenue.")).toBeInTheDocument();

    // Switching editor mode without editing must not resolve the cleared input.
    await user.click(screen.getByRole("button", { name: "Formula editor" }));
    expect(screen.getByText("Choose a model measure for each template input before saving: Revenue.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();

    // Applying a resolved formula template takes over ownership and enables Create.
    await user.click(screen.getByRole("combobox", { name: "Start from a template" }));
    await user.click(screen.getByRole("option", { name: "Safe ratio" }));
    await user.click(screen.getByRole("combobox", { name: "Measure 1" }));
    await user.click(screen.getByRole("option", { name: "Revenue" }));
    await user.click(screen.getByRole("combobox", { name: "Measure 2" }));
    await user.click(screen.getByRole("option", { name: "Sales Budget" }));
    await user.click(screen.getByRole("button", { name: "Use template" }));

    const expected = 'safe_div(measure("Revenue"), measure("Sales Budget"))';
    expect(screen.getByDisplayValue(expected)).toBeInTheDocument();
    expect(screen.queryByText(/Choose a model measure for each template input/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeEnabled();

    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(createKpiMock).toHaveBeenCalledWith("p1", "mod1", expect.objectContaining({
      expression: expected,
    })));
  });

  it("retires cleared guided template state on direct formula edit and preserves the replacement when returning to the wizard", async () => {
    const user = userEvent.setup();
    createKpiMock.mockResolvedValue({ id: "k4" });
    const template = KPI_TEMPLATES.find(tmpl => tmpl.name === "revenue_vs_target")!;
    renderWizard(null as never, {
      initialTemplate: { ...template, display_name: "Revenue vs Target", description: "", display_folder: "Financial" },
      measures: [
        { id: "s0", name: "Revenue", display_name: "Revenue" },
        { id: "s1", name: "Revenue Target", display_name: "Revenue Target" },
        { id: "s2", name: "Sales Budget", display_name: "Sales Budget" },
        { id: "s3", name: "Excluded Measure", display_name: "Excluded Measure" },
      ] as never,
      measureReasons: { s3: "Outside the selected fact group" },
    });
    const pickers = screen.getAllByRole("combobox", { name: "Your measure" });
    await user.click(pickers[0]);
    await user.click(screen.getByRole("option", { name: "None" }));

    await user.click(screen.getByRole("button", { name: "Formula editor" }));
    const textarea = screen.getByDisplayValue('safe_div(measure("Revenue"), measure("Revenue Target"))');

    // Referencing an out-of-scope measure stays blocked while keeping the editor usable.
    fireEvent.change(textarea, { target: { value: 'safe_div(measure("Revenue"), measure("Excluded Measure"))' } });
    expect(screen.getByText(/Unavailable.*Excluded Measure/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();

    // Replacing with available measures clears the warning and retires the obsolete template mapping.
    const expected = 'safe_div(measure("Revenue"), measure("Sales Budget"))';
    fireEvent.change(textarea, { target: { value: expected } });
    expect(screen.queryByText(/Choose a model measure for each template input/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Unavailable/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeEnabled();

    // Returning to Wizard mode must not reconstruct or invalidate the replaced expression.
    await user.click(screen.getByRole("button", { name: "Wizard mode" }));
    expect(screen.queryByText("Map Template Measures")).not.toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Numerator measure" })).toHaveTextContent("Revenue");
    expect(screen.getByRole("combobox", { name: "Denominator measure" })).toHaveTextContent("Sales Budget");
    expect(screen.getByDisplayValue(expected)).toBeInTheDocument();

    await goToReviewStep();
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(createKpiMock).toHaveBeenCalledWith("p1", "mod1", expect.objectContaining({
      expression: expected,
    })));
  });

  it("suppresses live preview while a guided template input is cleared and restores it once resolved", async () => {
    previewEnabled.value = true;
    try {
      const user = userEvent.setup();
      evaluateAdhocMock.mockReset().mockImplementation((_p, _m, req) => {
        if (req.expression === 'safe_div(measure("Revenue"), measure("Quota"))') {
          return Promise.resolve({ value: 1.2, formatted_value: "1.20" });
        }
        if (req.expression === 'safe_div(measure("Sales Budget"), measure("Quota"))') {
          return Promise.resolve({ value: 1.5, formatted_value: "1.50" });
        }
        return Promise.resolve({ value: 0, formatted_value: "0.00" });
      });
      const rows = [
        { id: "s0", name: "Revenue", display_name: "Revenue" },
        { id: "s1", name: "Revenue Target", display_name: "Revenue Target" },
        budget,
      ];
      const { rerender } = renderWizard(null as never, {
        initialTemplate: salesTemplate, measures: rows as never,
      });

      const refresh = (name?: string) => rerender(
        <KpiWizard open onClose={vi.fn()} onSaved={vi.fn()} projectId="p1" modelId="mod1"
          measures={[rows[0], { ...rows[1], name: "Quota" }, { ...rows[1], id: "s4" },
            { ...budget, name: name ?? budget.name }, ...(name ? [{ ...budget, id: "s3" }] : [])] as never}
          dimensions={TIME_DIMENSIONS as never} kpis={[]} editKpi={null} initialTemplate={salesTemplate} canEdit />,
      );
      // The automatic target selection must survive name reuse before any picker edit.
      refresh();
      expect(await screen.findByText(/1\.20/)).toBeInTheDocument();
      const callsBeforeClear = evaluateAdhocMock.mock.calls.length;

      // Clearing the Revenue input removes the preview immediately and prevents evaluation.
      const pickers = () => screen.getAllByRole("combobox", { name: "Your measure" });
      await user.click(pickers()[0]);
      await user.click(screen.getByRole("option", { name: "None" }));
      expect(screen.queryByText(/1\.20/)).not.toBeInTheDocument();
      expect(screen.queryByText("Live preview")).not.toBeInTheDocument();

      // Switching to Formula editor without editing keeps preview suppressed.
      await user.click(screen.getByRole("button", { name: "Formula editor" }));
      expect(screen.queryByText(/1\.20/)).not.toBeInTheDocument();
      expect(screen.queryByText("Live preview")).not.toBeInTheDocument();
      expect(evaluateAdhocMock).toHaveBeenCalledTimes(callsBeforeClear);

      // Returning to Wizard mode and resolving the input restores live preview with the new expression.
      await user.click(screen.getByRole("button", { name: "Wizard mode" }));
      await user.click(pickers()[0]);
      await user.click(screen.getByRole("option", { name: "Sales Budget" }));
      expect(await screen.findByText(/1\.50/)).toBeInTheDocument();
      let finish!: (value: unknown) => void;
      evaluateAdhocMock.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
      refresh("Plan");
      await waitFor(() => expect(evaluateAdhocMock).toHaveBeenLastCalledWith(
        "p1", "mod1", expect.objectContaining({ expression: 'safe_div(measure("Plan"), measure("Quota"))' }),
      ));
      refresh("Forecast");
      await act(async () => finish({ value: 9, formatted_value: "9.00" }));
      expect(screen.queryByText(/9\.00/)).not.toBeInTheDocument();
      await waitFor(() => expect(evaluateAdhocMock).toHaveBeenLastCalledWith(
        "p1", "mod1", expect.objectContaining({ expression: 'safe_div(measure("Forecast"), measure("Quota"))' }),
      ));
    } finally {
      previewEnabled.value = false;
    }
  });

  it.each(["guided", "formula"])("keeps a cleared %s formula blank and editable", async (editor) => {
    const user = userEvent.setup();
    const original = 'measure("Revenue")';
    renderWizard(tiKpi({ kpi_type: "simple_measure", expression: original }));
    if (editor === "formula") {
      validateExpressionMock.mockReturnValueOnce(new Promise(() => {}));
      await user.click(screen.getByRole("button", { name: "Formula editor" }));
      expect(screen.getByText("Validating...")).toBeInTheDocument();
    }
    const input = screen.getByDisplayValue(original);
    await user.clear(input);
    expect(input).toBeInTheDocument();
    expect(input).toHaveValue("");
    expect(screen.queryByText("Validating...")).not.toBeInTheDocument();
    await user.type(input, "literal(4)");
    expect(input).toHaveValue("literal(4)");
  });

  it("lets a modeller certify the saved KPI from the review step", async () => {
    certifyKpiMock.mockResolvedValue({});
    const onSaved = vi.fn();
    renderWizard(tiKpi({ kpi_type: "simple_measure", expression: 'measure("Revenue")' }), { onSaved });
    await goToReviewStep();
    await userEvent.click(screen.getByRole("button", { name: "Certify" }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(certifyKpiMock).toHaveBeenCalledWith("p1", "mod1", "k1");
  });
});

describe("KPI scoped historical restore", () => {
  const scope = {personaId: "analyst", factGroupId: "sales", deployedVersionId: "v1",
    principalKey: "reader", modelPersonas: {other: "planner"}, modelFactGroups: {other: "plan"}};
  const version = {id: "old", version_number: 1, changed_at: "2026-10-01", snapshot: {}};
  const kpi = tiKpi({expression: 'measure("Revenue")', kpi_type: "simple_measure", time_dimension_id: "d1"});
  beforeEach(() => {
    vi.clearAllMocks();
    versionsMock.mockResolvedValue([version]);
    validateExpressionMock.mockResolvedValue({...TI_VALIDATION, has_time_intelligence: false, requires_time_dimension: false});
  });

  it("qualifies then restores the recorded definition with matching current context", async () => {
    revertKpiMock.mockResolvedValue(kpi);
    const saved = vi.fn();
    renderWizard(kpi, {scope, scopeReady: true, onSaved: saved});
    await goToReviewStep();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", {name: "Revert"}));
    await waitFor(() => expect(saved).toHaveBeenCalled());
    expect(revertKpiMock.mock.calls).toEqual([
      ["p1", "mod1", "k1", 1, {...scope, validateOnly: true}],
      ["p1", "mod1", "k1", 1, scope],
    ]);
  });

  it("does not write a refused qualification or an old-context positive qualification", async () => {
    revertKpiMock.mockRejectedValueOnce({response: {data: {detail: "Stored target outside group"}}});
    const saved = vi.fn(), closed = vi.fn();
    const view = renderWizard(kpi, {scope, scopeReady: true, onSaved: saved, onClose: closed});
    await goToReviewStep();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", {name: "Revert"}));
    expect(await screen.findByText("Stored target outside group")).toBeInTheDocument();
    expect(revertKpiMock.mock.calls.every(call => call[4]?.validateOnly)).toBe(true);
    let finish!: (value: unknown) => void;
    revertKpiMock.mockImplementationOnce(() => new Promise(resolve => {finish = resolve;}));
    await user.click(screen.getByRole("button", {name: "Revert"}));
    await waitFor(() => expect(finish).toBeDefined());
    view.rerender(<KpiWizard open onClose={closed} onSaved={saved} projectId="p1" modelId="mod1"
      measures={MEASURES as never} dimensions={TIME_DIMENSIONS as never} kpis={[]} editKpi={kpi as never}
      canEdit scope={{...scope, factGroupId: "cost"}} scopeReady={false} />);
    await act(async () => finish(kpi));
    expect(revertKpiMock.mock.calls.every(call => call[4]?.validateOnly)).toBe(true);
    expect(saved).not.toHaveBeenCalled();
    expect(closed).not.toHaveBeenCalled();
    // Scope transition clears the old history, rather than exposing a stale restore target.
    expect(screen.queryByRole("button", {name: "Revert"})).toBeNull();
  });
});

// Bug-12486: editing and saving a target must retain its exact REST digits.
it("preserves exact static target on wizard save", async () => {
  vi.clearAllMocks();
  versionsMock.mockResolvedValue([]);
  validateExpressionMock.mockResolvedValue({ ...TI_VALIDATION, has_time_intelligence: false, requires_time_dimension: false });
  updateKpiMock.mockResolvedValue({});
  renderWizard(tiKpi({ expression: 'literal(1)', target_type: 'static', target_value: '9007199254740993.125' }));
  await goToReviewStep();
  await userEvent.setup().click(screen.getByRole("button", { name: /save/i }));
  await waitFor(() => expect(updateKpiMock).toHaveBeenCalled());
  expect(updateKpiMock.mock.calls[0][3].target_value).toBe('9007199254740993.125');
});

const guidedMeasureDefinition = {
  builder: "business_kpi" as const, version: 1 as const,
  formula: { type: "single_measure" as const, measure_id: "m1" },
  target: { type: "measure" as const, measure_id: "m1" },
};

it.each([
  {
    kind: "prior-period",
    target: { target_type: "prior_period", target_expression: "literal(300)", target_period: "quarter" },
    businessDefinition: null,
    restoredMeasureId: null,
  },
  {
    kind: "guided measure",
    target: { target_type: "measure", target_expression: 'measure("Revenue")', target_period: null },
    businessDefinition: guidedMeasureDefinition,
    restoredMeasureId: "m1",
  },
])("removes the $kind target on save and redo and restores it on undo", async ({
  target, businessDefinition, restoredMeasureId,
}) => {
  vi.clearAllMocks();
  versionsMock.mockResolvedValue([]);
  validateExpressionMock.mockResolvedValue({ ...TI_VALIDATION, has_time_intelligence: false, requires_time_dimension: false });
  updateKpiMock.mockResolvedValue({});
  const queryClient = new QueryClient();
  const { result } = renderHook(() => useCanvasHistory([], vi.fn(), "p1", "mod1", queryClient),
    { wrapper: ConfirmProvider });
  const originalTarget = {
    ...target, target_measure_id: null, target_value: null,
  };
  const removed = { target_type: "none", target_expression: null, target_period: null,
    target_measure_id: null, target_value: null };
  const restored = { ...originalTarget, target_measure_id: restoredMeasureId,
    ...(restoredMeasureId ? { target_expression: null } : {}) };
  updateKpiMock.mockResolvedValueOnce({ canvas_history: { before: restored, after: removed } });
  renderWizard(tiKpi({
    expression: "literal(50)", ...originalTarget, business_definition: businessDefinition,
  }));

  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /target & direction/i }));
  await user.click(screen.getByRole("combobox", { name: "Target type" }));
  await user.click(screen.getByRole("option", { name: /no target/i }));
  await goToReviewStep();
  await user.click(screen.getByRole("button", { name: "Save" }));

  await waitFor(() => expect(result.current.canUndo).toBe(true));
  expect(updateKpiMock.mock.calls[0][3]).toMatchObject(removed);

  await act(async () => { await result.current.undo(); });
  await act(async () => { await result.current.redo(); });
  expect(updateKpiMock).toHaveBeenCalledTimes(3);
  expect(updateKpiMock.mock.calls[1][3]).toMatchObject({
    ...originalTarget, target_measure_id: restoredMeasureId,
    ...(restoredMeasureId ? { target_expression: null } : {}),
  });
  expect(updateKpiMock.mock.calls[2][3]).toMatchObject(removed);
});

it.each([null, "literal(125)"])("retains a guided measure target through advanced save and history replay: %s", async (authored) => {
  vi.clearAllMocks();
  versionsMock.mockResolvedValue([]);
  validateExpressionMock.mockResolvedValue({ ...TI_VALIDATION, has_time_intelligence: false, requires_time_dimension: false });
  evaluateAdhocMock.mockReset().mockResolvedValue({ value: 50 });
  const { result } = renderHook(() => useCanvasHistory([], vi.fn(), "p1", "mod1", new QueryClient()),
    { wrapper: ConfirmProvider });
  const scope = { personaId: "analyst", factGroupId: "sales" };
  const savedDate = authored ? "d1" : null;
  const changedDate = authored ? null : "d1";
  const savedTarget = { target_type: "measure", target_measure_id: "m1", target_expression: authored };
  updateKpiMock.mockResolvedValue({
    canvas_history: {
      before: { ...savedTarget, time_dimension_id: savedDate },
      after: { ...savedTarget, time_dimension_id: changedDate },
    },
  });
  renderWizard(tiKpi({
    expression: "literal(50)", target_type: "measure", target_measure_id: "m1",
    target_expression: authored ?? 'measure("Revenue")', business_definition: guidedMeasureDefinition,
    time_dimension_id: savedDate,
  }), { scope });

  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /name & format/i }));
  await user.click(screen.getByRole("combobox", { name: /time dimension/i }));
  await user.click(within(screen.getByRole("listbox")).getByRole("option", {
    name: changedDate ? "Order Date" : "None",
  }));
  await goToReviewStep();
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(result.current.canUndo).toBe(true));
  await act(async () => { await result.current.undo(); });
  await act(async () => { await result.current.redo(); });

  expect(updateKpiMock).toHaveBeenCalledTimes(3);
  for (const call of updateKpiMock.mock.calls) {
    expect(call[3]).toMatchObject({ target_type: "measure", target_measure_id: "m1" });
  }
  expect(updateKpiMock.mock.calls.map((call) => call[3].target_expression)).toEqual([undefined, authored, authored]);
  expect(updateKpiMock.mock.calls.map((call) => call[3].time_dimension_id)).toEqual([changedDate, savedDate, changedDate]);
  expect(evaluateAdhocMock).toHaveBeenCalledWith("p1", "mod1", expect.objectContaining({
    edit: { kpi_id: "k1", changes: {
      target_type: "measure", target_measure_id: "m1", target_value: null, target_period: null,
      time_dimension_id: changedDate,
    } },
    time_dimension: undefined,
  }), scope);
  expect(updateKpiMock.mock.calls[0][3]).not.toHaveProperty("expression");
});


it("Business Builder preserves a Wizard-updated exact canonical target (Bug-12594)", async () => {
  vi.clearAllMocks();
  versionsMock.mockResolvedValue([]);
  validateExpressionMock.mockResolvedValue({ ...TI_VALIDATION, has_time_intelligence: false, requires_time_dimension: false });
  updateKpiMock.mockResolvedValue({});
  const original = tiKpi({ expression: 'measure("Revenue")', target_type: "static", target_value: "10",
    business_definition: { builder: "business_kpi", version: 1,
      formula: { type: "single_measure", measure_id: "m1" }, target: { type: "static", value: 10 } } });
  const view = renderWizard(original);
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /Target.*Direction/i }));
  const target = await screen.findByLabelText(/Target value/i);
  await user.clear(target);
  await user.paste("9007199254740993.125");
  await goToReviewStep();
  await user.click(screen.getByRole("button", { name: /Save/i }));
  await waitFor(() => expect(updateKpiMock).toHaveBeenCalledTimes(1));
  const wizardPayload = updateKpiMock.mock.calls[0][3];
  expect(wizardPayload.target_value).toBe("9007199254740993.125");
  view.unmount();
  const persisted = { ...original, ...wizardPayload };
  render(<KpiBusinessBuilderDialog open onClose={vi.fn()} onSaved={vi.fn()}
    projectId="p1" modelId="mod1" measures={MEASURES as never} dimensions={[]}
    editKpi={persisted as never} />);
  expect(await screen.findByLabelText(/Target value/i)).toHaveValue("9007199254740993.125");
  await user.click(screen.getByRole("button", { name: /Save/i }));
  await waitFor(() => expect(updateKpiMock).toHaveBeenCalledTimes(2));
  const saved = updateKpiMock.mock.calls[1][3];
  expect(saved.target_value).toBe("9007199254740993.125");
  expect(saved.business_definition.target).toEqual({ type: "static", value: "9007199254740993.125" });
});


describe("moving-window edits", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    versionsMock.mockResolvedValue([]);
    validateExpressionMock.mockResolvedValue(TI_VALIDATION);
    evaluateAdhocMock.mockResolvedValue({ value: 100 });
    updateKpiMock.mockResolvedValue({});
  });

  it("saves the changed window and reopens it from the saved formula", async () => {
    const user = userEvent.setup();
    const kpi = tiKpi({ kpi_type: "moving_window", time_dimension_id: "d1", trend_period: "year",
      expression: 'moving_avg(measure("Revenue"), "month", literal(6))' });
    const view = renderWizard(kpi);
    const window = screen.getByRole("spinbutton", { name: /window size/i });
    expect(window).toHaveValue(6);
    await user.clear(window);
    await user.type(window, "9");
    await goToReviewStep();
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalled());
    const payload = updateKpiMock.mock.calls[0][3];
    expect(payload.expression).toBe('moving_avg(measure("Revenue"), "month", literal(9))');
    expect(payload.trend_sparkline_periods).toBe(12);
    expect(payload.trend_period).toBe("year");
    view.unmount();
    renderWizard({ ...kpi, ...payload });
    expect(screen.getByRole("spinbutton", { name: /window size/i })).toHaveValue(9);
  });

  it("keeps custom calculations in the formula editor", async () => {
    const user = userEvent.setup();
    const expression = 'moving_avg(measure("Revenue"), "month", literal(3)) * literal(2)';
    renderWizard(tiKpi({ kpi_type: "moving_window", time_dimension_id: "d1", expression }));
    expect(screen.getByRole("spinbutton", { name: /window size/i })).toBeDisabled();
    await goToReviewStep();
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalled());
    expect(updateKpiMock.mock.calls[0][3].expression).toBe(expression);
  });

  // Controls must build on the current formula, not the saved window.
  it.each(["grain", "measure"])("retains a manually authored twelve-period window after a %s edit", async (control) => {
    const user = userEvent.setup();
    const expression = 'moving_avg(measure("Revenue"), "month", literal(6))';
    renderWizard(tiKpi({ kpi_type: "moving_window", time_dimension_id: "d1", expression }), {
      measures: [...MEASURES, { id: "m2", name: "Cost", display_name: "Cost" }] as never,
    });
    fireEvent.change(screen.getByDisplayValue(expression), {
      target: { value: expression.replace("literal(6)", "literal(12)") },
    });
    if (control === "grain") {
      await user.click(screen.getByRole("combobox", { name: "Period grain" }));
      await user.click(screen.getByRole("option", { name: "Quarter" }));
    } else {
      await user.click(screen.getByRole("combobox", { name: "Value measure" }));
      await user.click(screen.getByRole("option", { name: "Cost" }));
    }
    await goToReviewStep();
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalled());
    expect(updateKpiMock.mock.calls[0][3].expression).toBe(control === "grain"
      ? 'moving_avg(measure("Revenue"), "quarter", literal(12))'
      : 'moving_avg(measure("Cost"), "month", literal(12))');
  });
});


describe("KPI snapshot schedule", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    versionsMock.mockResolvedValue([]);
    validateExpressionMock.mockResolvedValue(TI_VALIDATION);
    updateKpiMock.mockResolvedValue({});
  });

  it.each([
    [null, "Every day at midnight", "0 0 * * *"],
    ["0 0 * * *", "No snapshots", null],
  ])("saves a draft KPI's schedule change from %s to %s", async (saved, option, expected) => {
    // Bug-14011 (owner decision 70): every KPI, draft included, offers the
    // schedule, and an edit can turn it off.
    const user = userEvent.setup();
    renderWizard(tiKpi({ time_dimension_id: "d1", snapshot_frequency: saved, snapshot_retention: saved ? 90 : null }));
    await user.click(screen.getByRole("button", { name: /name.*format/i }));
    await user.click(screen.getByRole("combobox", { name: "Capture frequency" }));
    await user.click(screen.getByRole("option", { name: option }));
    await goToReviewStep();
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalled());
    expect(updateKpiMock.mock.calls[0][3]).toMatchObject({ snapshot_frequency: expected });
  });
});

describe("moving-window loading and display settings", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    versionsMock.mockResolvedValue([]);
    validateExpressionMock.mockResolvedValue(TI_VALIDATION);
    updateKpiMock.mockResolvedValue({});
  });

  it("rehydrates late measures while retaining draft edits and saves a six-period window", async () => {
    const user = userEvent.setup();
    const kpi = tiKpi({kpi_type: "moving_window", time_dimension_id: "d1",
      expression: 'moving_avg(measure("Revenue"), "month", literal(3))'});
    const view = renderWizard(kpi, {measures: []});
    const expression = screen.getByDisplayValue(kpi.expression);
    expect(expression).toBeInTheDocument();
    expect(screen.getByRole("spinbutton", {name: /window size/i})).toBeDisabled();
    await user.click(screen.getByRole("button", {name: /name.*format/i}));
    const name = screen.getByRole("textbox", {name: /display name/i});
    await user.clear(name);
    await user.paste("Draft retained");
    view.rerender(<KpiWizard open onClose={vi.fn()} onSaved={vi.fn()} projectId="p1" modelId="mod1"
      measures={MEASURES as never} dimensions={TIME_DIMENSIONS as never} kpis={[]}
      editKpi={kpi as never} canEdit />);
    expect(name).toHaveValue("Draft retained");
    await user.click(screen.getByRole("button", {name: /type.*inputs/i}));
    const window = screen.getByRole("spinbutton", {name: /window size/i});
    expect(window).toBeEnabled();
    await user.clear(window);
    await user.type(window, "6");
    await goToReviewStep();
    await user.click(screen.getByRole("button", {name: "Save"}));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalled());
    expect(updateKpiMock.mock.calls[0][3]).toMatchObject({
      display_name: "Draft retained", expression: 'moving_avg(measure("Revenue"), "month", literal(6))',
    });
  });

  it("preserves the monthly calculation when only the display period changes", async () => {
    const user = userEvent.setup();
    const kpi = tiKpi({kpi_type: "moving_window", time_dimension_id: "d1",
      expression: 'moving_avg(measure("Revenue"), "month", literal(3))'});
    renderWizard(kpi);
    await user.click(screen.getByRole("button", {name: /name.*format/i}));
    await user.click(screen.getByRole("combobox", {name: /trend comparison period/i}));
    await user.click(screen.getByRole("option", {name: "Quarter"}));
    await goToReviewStep();
    expect(validateExpressionMock).toHaveBeenLastCalledWith("p1", "mod1", expect.objectContaining({expression: kpi.expression}));
    await user.click(screen.getByRole("button", {name: "Save"}));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalled());
    expect(updateKpiMock.mock.calls[0][3]).toMatchObject({expression: kpi.expression, trend_period: "quarter"});
  });

  it("shows a custom six-period window and leaves its arithmetic editable in the formula field", async () => {
    const expression = 'moving_avg(safe_div(measure("Revenue"), measure("Revenue")), "month", literal(6))';
    renderWizard(tiKpi({kpi_type: "moving_window", time_dimension_id: "d1", expression}));
    expect(screen.getByRole("spinbutton", {name: /window size/i})).toHaveValue(6);
    expect(screen.getByRole("spinbutton", {name: /window size/i})).toBeDisabled();
    const field = screen.getByDisplayValue(expression);
    const edited = expression.replace("literal(6)", "literal(9)");
    const user = userEvent.setup();
    fireEvent.change(field, {target: {value: edited}});
    await goToReviewStep();
    await user.click(screen.getByRole("button", {name: "Save"}));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalled());
    expect(updateKpiMock.mock.calls[0][3].expression).toBe(edited);
  });
});


it("changes the calculation grain without changing the trend display period", async () => {
  vi.clearAllMocks();
  versionsMock.mockResolvedValue([]);
  validateExpressionMock.mockResolvedValue(TI_VALIDATION);
  updateKpiMock.mockResolvedValue({});
  renderWizard(tiKpi({kpi_type: "moving_window", time_dimension_id: "d1", trend_period: "year",
    expression: 'moving_avg(measure("Revenue"), "month", literal(6))'}));
  const user = userEvent.setup();
  await user.click(screen.getByRole("combobox", {name: "Period grain"}));
  await user.click(screen.getByRole("option", {name: "Quarter"}));
  await goToReviewStep();
  await user.click(screen.getByRole("button", {name: "Save"}));
  await waitFor(() => expect(updateKpiMock).toHaveBeenCalled());
  expect(updateKpiMock.mock.calls[0][3]).toMatchObject({
    expression: 'moving_avg(measure("Revenue"), "quarter", literal(6))', trend_period: "year",
  });
});


describe("growth-rate calculation inputs", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    versionsMock.mockResolvedValue([]);
    validateExpressionMock.mockResolvedValue(TI_VALIDATION);
    updateKpiMock.mockResolvedValue({});
  });

  it.each(["quarter", "year"])("reopens a %s growth KPI and preserves it when trend display changes", async grain => {
    const user = userEvent.setup();
    const expression = `pct_change(measure("Revenue"), "${grain}")`;
    renderWizard(tiKpi({expression, time_dimension_id: "d1", trend_period: "month"}));
    expect(screen.getByRole("combobox", {name: "Period grain"})).toHaveTextContent(grain === "quarter" ? "Quarter" : "Year");
    expect(screen.getByRole("combobox", {name: "Value measure"})).toHaveTextContent("Revenue");
    await user.click(screen.getByRole("button", {name: /name.*format/i}));
    await user.click(screen.getByRole("combobox", {name: /trend comparison period/i}));
    await user.click(screen.getByRole("option", {name: "Week"}));
    await goToReviewStep();
    expect(validateExpressionMock).toHaveBeenLastCalledWith("p1", "mod1", expect.objectContaining({expression}));
    await user.click(screen.getByRole("button", {name: "Save"}));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalled());
    expect(updateKpiMock.mock.calls[0][3]).toMatchObject({expression, trend_period: "week"});
  });

  it.each(["grain", "measure"])("synchronizes a formula edit before the next %s change", async control => {
    const expression = 'pct_change(measure("Revenue"), "quarter")';
    const user = userEvent.setup();
    renderWizard(tiKpi({expression, time_dimension_id: "d1", trend_period: "week"}), {
      measures: [...MEASURES, {id: "m2", name: "Cost", display_name: "Cost"}] as never,
    });
    fireEvent.change(screen.getByDisplayValue(expression), {target: {value: 'pct_change(measure("Cost"), "year")'}});
    expect(screen.getByRole("combobox", {name: "Period grain"})).toHaveTextContent("Year");
    expect(screen.getByRole("combobox", {name: "Value measure"})).toHaveTextContent("Cost");
    await user.click(screen.getByRole("combobox", {name: control === "grain" ? "Period grain" : "Value measure"}));
    await user.click(screen.getByRole("option", {name: control === "grain" ? "Quarter" : "Revenue"}));
    await goToReviewStep();
    await user.click(screen.getByRole("button", {name: "Save"}));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalled());
    expect(updateKpiMock.mock.calls[0][3]).toMatchObject({
      expression: control === "grain" ? 'pct_change(measure("Cost"), "quarter")' : 'pct_change(measure("Revenue"), "year")',
      trend_period: "week",
    });
  });

  it("hydrates late growth metadata before a calculation edit", async () => {
    const kpi = tiKpi({expression: 'pct_change(measure("Revenue"), "quarter")', time_dimension_id: "d1"});
    const view = renderWizard(kpi, {measures: []});
    expect(screen.getByRole("combobox", {name: "Period grain"})).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByRole("combobox", {name: "Period grain"})).toHaveTextContent("Quarter");
    view.rerender(<KpiWizard open onClose={vi.fn()} onSaved={vi.fn()} projectId="p1" modelId="mod1"
      measures={MEASURES as never} dimensions={TIME_DIMENSIONS as never} kpis={[]}
      editKpi={kpi as never} canEdit />);
    await userEvent.click(screen.getByRole("combobox", {name: "Period grain"}));
    await userEvent.click(screen.getByRole("option", {name: "Year"}));
    await goToReviewStep();
    await userEvent.click(screen.getByRole("button", {name: "Save"}));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalled());
    expect(updateKpiMock.mock.calls[0][3].expression).toBe('pct_change(measure("Revenue"), "year")');
  });
});


describe("prior-period target reopen/save", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    versionsMock.mockResolvedValue([]);
    validateExpressionMock.mockResolvedValue(TI_VALIDATION);
    updateKpiMock.mockResolvedValue({});
  });

  it.each([
    [null, null],
    ['prior_period(pct_change(measure("Revenue"), "year"), "year")', 'prior_period(pct_change(measure("Revenue"), "year"), "year")'],
    ['prior_period(measure("Revenue"), "month")', 'prior_period(measure("Revenue"), "month")'],
  ])("preserves saved target meaning: %s", async (savedTarget, expectedTarget) => {
    renderWizard(tiKpi({ expression: 'pct_change(measure("Revenue"), "quarter")',
      time_dimension_id: "d1", target_type: "prior_period", target_period: "quarter",
      target_expression: savedTarget }));
    await goToReviewStep();
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalledWith("p1", "mod1", "k1",
      expect.objectContaining({ expression: 'pct_change(measure("Revenue"), "quarter")',
        target_type: "prior_period", target_expression: expectedTarget, target_period: "quarter" }), "capture"));
  });

  it.each([null, 'prior_period(measure("Revenue"), "quarter")'])("retains target intent after saving, reopening and editing the value: %s", async savedTarget => {
    const kpi = tiKpi({ kpi_type: "simple_measure", expression: 'measure("Revenue")',
      time_dimension_id: "d1", target_type: "prior_period", target_period: "quarter",
      target_expression: savedTarget });
    const measures = [...MEASURES, { id: "m2", name: "Cost", display_name: "Cost", expression: "SUM(cost)" }];
    const view = renderWizard(kpi, { measures: measures as never });
    await goToReviewStep();
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalledTimes(1));
    const saved = updateKpiMock.mock.calls[0][3];
    expect(saved.target_expression).toBe(savedTarget);
    view.unmount();
    renderWizard({ ...kpi, ...saved }, { measures: measures as never });
    fireEvent.change(screen.getByDisplayValue('measure("Revenue")'), { target: { value: 'measure("Cost")' } });
    await goToReviewStep();
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalledTimes(2));
    expect(updateKpiMock.mock.calls[1][3]).toMatchObject({ expression: 'measure("Cost")', target_expression: savedTarget });
    expect(validateExpressionMock).toHaveBeenLastCalledWith("p1", "mod1", expect.objectContaining({
      expression: 'measure("Cost")', target_expression: savedTarget ?? 'prior_period(measure("Cost"), "quarter")',
    }));
  });

  it("previews and saves a period edit against the authored target and restores its exact formula on undo", async () => {
    const target = 'prior_period(measure("Budget"), "month")';
    const changed = 'prior_period(measure("Budget"), "quarter")';
    updateKpiMock.mockResolvedValueOnce({
      canvas_history: {
        before: { target_period: "month", target_expression: target },
        after: { target_period: "quarter", target_expression: changed },
      },
    });
    const scope = { personaId: "analyst", factGroupId: "sales" };
    evaluateAdhocMock.mockReset().mockResolvedValue({ value: 100 });
    const { result } = renderHook(() => useCanvasHistory([], vi.fn(), "p1", "mod1", new QueryClient()),
      { wrapper: ConfirmProvider });
    renderWizard(tiKpi({
      kpi_type: "simple_measure", expression: 'measure("Revenue")', time_dimension_id: "d1",
      target_type: "prior_period", target_period: "month", target_expression: target,
    }), { scope });

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /target & direction/i }));
    await user.click(screen.getByRole("combobox", { name: "Period grain" }));
    await user.click(screen.getByRole("option", { name: "Quarter" }));
    await goToReviewStep();
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(result.current.canUndo).toBe(true));
    await act(async () => { await result.current.undo(); });
    await act(async () => { await result.current.redo(); });

    expect(evaluateAdhocMock).toHaveBeenCalledWith("p1", "mod1", expect.objectContaining({
      edit: { kpi_id: "k1", changes: expect.objectContaining({ target_period: "quarter" }) },
    }), scope);
    expect(evaluateAdhocMock.mock.calls[0][2].edit.changes).not.toHaveProperty("target_expression");
    expect(updateKpiMock.mock.calls.map((call) => [call[3].target_period, call[3].target_expression]))
      .toEqual([["quarter", undefined], ["month", target], ["quarter", changed]]);
  });
});

describe("saving a KPI the server finds unchanged", () => {
  const stored = tiKpi({
    expression: 'measure("Revenue")', target_type: "static", target_value: "10", certification_status: "draft",
    business_definition: { builder: "business_kpi", version: 1,
      formula: { type: "single_measure", measure_id: "m1" }, target: { type: "static", value: 10 } },
  });

  async function save(editor: string) {
    const user = userEvent.setup();
    const view = editor === "advanced editor"
      ? renderWizard(stored)
      : render(<KpiBusinessBuilderDialog open onClose={vi.fn()} onSaved={vi.fn()} projectId="p1" modelId="mod1"
        measures={MEASURES as never} dimensions={[]} editKpi={stored as never} />);
    if (editor === "advanced editor") await goToReviewStep();
    const calls = updateKpiMock.mock.calls.length;
    await user.click(screen.getByRole("button", { name: /^Save$/i }));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalledTimes(calls + 1));
    await act(async () => { await updateKpiMock.mock.results[calls].value; });
    view.unmount();
  }

  it.each(["advanced editor", "guided builder"])(
    "%s: leaves the model clean and the undo history as it was; a changed save is recorded",
    async (editor) => {
      vi.clearAllMocks();
      versionsMock.mockResolvedValue([]);
      validateExpressionMock.mockResolvedValue({ ...TI_VALIDATION, has_time_intelligence: false, requires_time_dimension: false });
      // The real client, its model-edit accounting and the undo history; only
      // the server's answer is supplied here.
      const actual = await vi.importActual<typeof import("../../api/client")>("../../api/client");
      const original = actual.default.defaults.adapter;
      let changed = true;
      actual.default.defaults.adapter = async (config) => ({
        data: { ...stored, content_changed: changed,
          canvas_history: changed ? { before: { unit_label: null }, after: { unit_label: "EUR" } } : null },
        status: 200, statusText: "OK", headers: {}, config,
      });
      updateKpiMock.mockImplementation((...args: Parameters<typeof actual.kpisApi.update>) => actual.kpisApi.update(...args));
      useModelEditorStore.getState().setModel({
        modelId: "mod1", lastSavedVersion: 1, deployedVersion: 1, lastDeployedAt: null, draftRevision: 4,
      });
      useBuilderStore.getState().clearGlobalMessage();
      const { result } = renderHook(() => useCanvasHistory([], vi.fn(), "p1", "mod1", new QueryClient()),
        { wrapper: ConfirmProvider });
      try {
        // A changed save marks the model edited and records an undo step.
        await save(editor);
        expect(useModelEditorStore.getState()).toMatchObject({ isDirty: true, currentRevision: 1 });
        await waitFor(() => expect(result.current.canUndo).toBe(true));
        await act(async () => { await result.current.undo(); });
        expect(result.current).toMatchObject({ canUndo: false, canRedo: true });
        const afterUndo = useModelEditorStore.getState();

        changed = false;
        await save(editor);
        expect(useModelEditorStore.getState()).toMatchObject({
          isDirty: afterUndo.isDirty, currentRevision: afterUndo.currentRevision,
        });
        expect(result.current).toMatchObject({ canUndo: false, canRedo: true });
        expect(useBuilderStore.getState().globalMessage).toBeNull();
      } finally {
        actual.default.defaults.adapter = original;
        updateKpiMock.mockReset();
        useModelEditorStore.getState().clearModel();
      }
    },
  );
});
