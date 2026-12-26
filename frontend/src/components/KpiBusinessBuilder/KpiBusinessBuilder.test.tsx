import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, renderHook, screen, waitFor, within, act, cleanup, fireEvent } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient } from "@tanstack/react-query";
import { useCanvasHistory } from "../Builder/useCanvasHistory";
import { ConfirmProvider } from "../Confirm";
import measureTargetRestCase from "./measureTargetRestCase.json";

// Bug-5510: MUI Dialog/Select transitions use real setTimeout calls that,
// under full-suite CPU contention, cause waitFor assertions to race with
// intermediate DOM states. Fake timers give
// deterministic control: shouldAdvanceTime keeps userEvent and promise
// resolution working, while afterEach flushes remaining timers before React
// cleanup so no setState fires on an unmounted component tree.
beforeEach(() => { vi.useFakeTimers({ shouldAdvanceTime: true }); });
afterEach(() => {
  act(() => { vi.runOnlyPendingTimers(); });
  cleanup();
  vi.useRealTimers();
});


const evaluateAdhocMock = vi.fn();
const absoluteValueDefaultBandsMock = vi.fn();
const createKpiMock = vi.fn();
const updateKpiMock = vi.fn();
const deprecateKpiMock = vi.fn();
const revertKpiMock = vi.fn();
const versionsMock = vi.fn().mockResolvedValue([]);
const discoverMembersMock = vi.fn();

vi.mock("../../api/client", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/client")>(),
  kpisApi: {
    evaluateAdhoc: (...args: unknown[]) => evaluateAdhocMock(...args),
    absoluteValueDefaultBands: (...args: unknown[]) => absoluteValueDefaultBandsMock(...args),
    create: (...args: unknown[]) => createKpiMock(...args),
    update: (...args: unknown[]) => updateKpiMock(...args),
    deprecate: (...args: unknown[]) => deprecateKpiMock(...args),
    revert: (...args: unknown[]) => revertKpiMock(...args),
    versions: (...args: unknown[]) => versionsMock(...args),
  },
  queryRouterApiClient: {
    discoverMembers: (...args: unknown[]) => discoverMembersMock(...args),
  },
}));

import { FormulaPicker } from "./FormulaPicker";
import { KpiTimeWindowPicker } from "./KpiTimeWindowPicker";
import { KpiFilterBar } from "./KpiFilterBar";
import { KpiBusinessBuilderDialog } from "./KpiBusinessBuilderDialog";

const MEASURES = [
  { id: "m1", name: "revenue", display_name: "Revenue", expression: "SUM(revenue)" },
  { id: "m2", name: "cost", display_name: "Cost", expression: "SUM(cost)" },
  { id: "m3", name: "target", display_name: "Target", expression: "SUM(target)" },
];

const DIMENSIONS = [
  {
    id: "d1",
    name: "region",
    display_name: "Region",
    is_time_dim: false,
    data_type: "VARCHAR",
    source_table_alias: "customers",
  },
  {
    id: "d2",
    name: "order_date",
    display_name: "Order Date",
    is_time_dim: true,
    data_type: "DATE",
    source_table_alias: "orders",
  },
  {
    id: "d3",
    name: "category",
    display_name: "Category",
    is_time_dim: false,
    data_type: "VARCHAR",
    source_table_alias: "products",
  },
];

// ---------------------------------------------------------------------------
// FormulaPicker rendering
// ---------------------------------------------------------------------------
describe("FormulaPicker", () => {

  it("shows naive-average warning for percentage measure with moving_average formula", () => {
    const pctMeasures = [
      ...MEASURES,
      { id: "m_pct", name: "margin_pct", display_name: "Margin %", expression: "x", format: "percent", is_additive: false },
    ];
    render(
      <FormulaPicker
        formula={{ type: "moving_average", measure_id: "m_pct", window_size: 3, grain: "month" }}
        onChange={vi.fn()}
        measures={pctMeasures as never[]}
        dimensions={DIMENSIONS as never[]}
      />,
    );
    expect(screen.getByText(/non-additive value/)).toBeInTheDocument();
  });

  it("shows naive-average warning for single_measure with moving_average time calculation", () => {
    const pctMeasures = [
      ...MEASURES,
      { id: "m_pct", name: "margin_pct", display_name: "Margin %", expression: "x", format: "percent_2dp", is_additive: false },
    ];
    render(
      <FormulaPicker
        formula={{ type: "single_measure", measure_id: "m_pct", time_calculation: { type: "moving_average", grain: "month", periods: 3 } }}
        onChange={vi.fn()}
        measures={pctMeasures as never[]}
        dimensions={DIMENSIONS as never[]}
      />,
    );
    expect(screen.getByText(/non-additive value/)).toBeInTheDocument();
  });

  it("does not show naive-average warning for additive measure", () => {
    render(
      <FormulaPicker
        formula={{ type: "moving_average", measure_id: "m1", window_size: 3, grain: "month" }}
        onChange={vi.fn()}
        measures={MEASURES as never[]}
        dimensions={DIMENSIONS as never[]}
      />,
    );
    expect(screen.queryByText(/non-additive value/)).not.toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Time window serialization
// ---------------------------------------------------------------------------
describe("KpiTimeWindowPicker", () => {

  it("a custom range can hold date expressions, typed as text", async () => {
    const onChange = vi.fn();
    render(
      <KpiTimeWindowPicker
        timeWindow={{
          preset: "custom_range",
          start: "DATE_TRUNC('month', CURRENT_DATE)",
          end: "CURRENT_DATE",
        }}
        onChange={onChange}
        timeDimensions={DIMENSIONS.filter((d) => d.is_time_dim) as never[]}
      />,
    );
    // A stored expression opens in expression mode: text fields, not date pickers.
    const start = screen.getByDisplayValue("DATE_TRUNC('month', CURRENT_DATE)") as HTMLInputElement;
    expect(start.type).toBe("text");
    expect(screen.getByLabelText("Start (date expression)")).toBeTruthy();
    expect((screen.getByLabelText("Use date expressions") as HTMLInputElement).checked).toBe(true);

    // Switching back to plain dates drops the bounds that are not dates.
    await userEvent.click(screen.getByLabelText("Use date expressions"));
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ preset: "custom_range", start: undefined, end: undefined }),
    );
  });
});

// ---------------------------------------------------------------------------
// Time-variant controls serialization
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Filter chips
// ---------------------------------------------------------------------------
describe("KpiFilterBar", () => {
  beforeEach(() => {
    discoverMembersMock.mockReset().mockResolvedValue({ members: [], levels: [] });
  });

  it("adds a filter when dimension is selected from menu", async () => {
    const onChange = vi.fn();
    render(
      <KpiFilterBar
        filters={[]}
        onChange={onChange}
        dimensions={DIMENSIONS as never[]}
        projectId="p1"
        modelId="m1"
      />,
    );
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /Add filter/i }));
    const menu = await screen.findByRole("menu");
    await user.click(within(menu).getByText("Region"));
    expect(onChange).toHaveBeenCalledWith([
      expect.objectContaining({ dimension_id: "d1", operator: "eq" }),
    ]);
  });

  it("removes a filter chip via delete", async () => {
    const onChange = vi.fn();
    render(
      <KpiFilterBar
        filters={[
          { dimension_id: "d1", operator: "eq", values: ["US"], label: "Region" },
        ]}
        onChange={onChange}
        dimensions={DIMENSIONS as never[]}
        projectId="p1"
        modelId="m1"
      />,
    );
    const user = userEvent.setup();
    const chip = screen.getByText(/Region.*US/).closest(".MuiChip-root")!;
    const deleteBtn = within(chip as HTMLElement).getByTestId("CancelIcon");
    await user.click(deleteBtn);
    expect(onChange).toHaveBeenCalledWith([]);
  });

  it.each([
    { kind: "text", dimension: DIMENSIONS[0], first: ["US", "UK"], typed: "Uru", found: { key: "Uruguay", value: "Uruguay" } },
    {
      kind: "integer",
      dimension: { id: "d9", name: "customer_id", display_name: "Region", is_time_dim: false, data_type: "INTEGER" },
      first: ["1", "2"],
      typed: "87",
      found: { key: "87", value: 87 },
    },
  ])("lists $kind filter values through governed member discovery and searches past the first page", async ({
    dimension, first, typed, found,
  }) => {
    const onChange = vi.fn();
    discoverMembersMock.mockImplementation((_model, _dim, _scope, _limit, search?: string) => Promise.resolve(search
      ? { members: [{ name: found.key, ...found }], levels: [dimension.name], truncated: false }
      : {
        members: [
          { name: first[0], key: first[0], value: first[0] },
          { name: "", key: "", value: null },
          { name: first[1], key: first[1], value: first[1] },
        ],
        levels: [dimension.name],
        truncated: true,
      }));
    render(
      <KpiFilterBar
        filters={[
          { dimension_id: dimension.id, operator: "in", values: [first[0]], label: "Region" },
        ]}
        onChange={onChange}
        dimensions={[dimension] as never[]}
        projectId="p1"
        modelId="m1"
      />,
    );
    const user = userEvent.setup();
    await user.click(screen.getByText(new RegExp(`Region.*${first[0]}`)));
    await waitFor(() => expect(discoverMembersMock).toHaveBeenCalledWith("m1", dimension.name, undefined, 50, undefined));
    expect(await screen.findByText("Showing first 50 values")).toBeTruthy();
    await user.click(screen.getByRole("combobox", { name: "Values" }));
    const listbox = await screen.findByRole("listbox");
    expect(within(listbox).getAllByRole("option").map((o) => o.textContent)).toEqual(first);
    await user.click(within(listbox).getByRole("option", { name: first[1] }));
    expect(onChange).toHaveBeenCalledWith([expect.objectContaining({ values: first })]);

    // The first page left members out: typing asks the governed route to
    // search the whole domain, whatever the member type, and a member from
    // that search can be chosen by its key.
    await user.type(screen.getByRole("combobox", { name: "Values" }), typed);
    await waitFor(() => expect(discoverMembersMock).toHaveBeenLastCalledWith("m1", dimension.name, undefined, 50, typed));
    await user.click(await screen.findByRole("option", { name: found.key }));
    expect(onChange).toHaveBeenLastCalledWith([expect.objectContaining({ values: [first[0], found.key] })]);
  });

  it("shows a failed member lookup instead of an empty list", async () => {
    discoverMembersMock.mockRejectedValue({});
    render(
      <KpiFilterBar
        filters={[
          { dimension_id: "d1", operator: "in", values: ["US"], label: "Region" },
        ]}
        onChange={vi.fn()}
        dimensions={DIMENSIONS as never[]}
        projectId="p1"
        modelId="m1"
      />,
    );
    await userEvent.click(screen.getByText(/Region.*US/));
    expect(await screen.findByText(
      "The values of this dimension could not be loaded. You can still type a value.",
    )).toBeTruthy();
  });

  it("date dimension defaults to between operator", async () => {
    const onChange = vi.fn();
    render(
      <KpiFilterBar
        filters={[]}
        onChange={onChange}
        dimensions={DIMENSIONS as never[]}
        projectId="p1"
        modelId="m1"
      />,
    );
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /Add filter/i }));
    const menu = await screen.findByRole("menu");
    await user.click(within(menu).getByText("Order Date"));
    expect(onChange).toHaveBeenCalledWith([
      expect.objectContaining({ dimension_id: "d2", operator: "between" }),
    ]);
  });
  it("forwards current scope to member discovery and blocks excluded filter actions", async () => {
    const onChange = vi.fn();
    discoverMembersMock.mockReset().mockResolvedValue({members: [{name: "US", key: "US", value: "US"}], levels: []});
    const scope = {personaId: "persona", factGroupId: "sales", principalKey: "reader", deployedVersionId: "v1",
      modelFactGroups: {foreign: "cost"}};
    const props = {filters: [{dimension_id: "d1", operator: "in" as const, values: ["US"]}],
      onChange, dimensions: DIMENSIONS as never[], projectId: "p1", modelId: "m1", scope};
    const {rerender} = render(<KpiFilterBar {...props} />);
    await userEvent.click(screen.getByText(/Region.*US/));
    await waitFor(() => expect(discoverMembersMock).toHaveBeenCalledWith("m1", "region", scope, 50, undefined));
    discoverMembersMock.mockClear();
    rerender(<KpiFilterBar {...props} scope={{...scope, factGroupId: "cost"}} disabledReasons={{d1: "Outside group"}} />);
    await userEvent.click(screen.getByText(/Region.*US/));
    expect(discoverMembersMock).not.toHaveBeenCalled();
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByText(/Region.*US/).closest(".MuiChip-root")).toHaveAttribute("aria-disabled", "true");
  });

});

// ---------------------------------------------------------------------------
// Parameterized filters
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Relative date filters
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Dialog-level integration
// ---------------------------------------------------------------------------
describe("KpiBusinessBuilderDialog", () => {
  beforeEach(() => {
    evaluateAdhocMock.mockReset().mockRejectedValue(new Error("not wired"));
    createKpiMock.mockReset().mockResolvedValue({ id: "new" });
    updateKpiMock.mockReset().mockResolvedValue({ id: "k1" });
    discoverMembersMock.mockReset().mockResolvedValue({ members: [], levels: [] });
  });

  it.each([
    { status: 1, status_label: "Above plan", evaluation_failed: true,
      evaluation_failure_reason: "Target query failed", visible: ["Above plan", "Target query failed"] },
    { status: null, status_label: "Target query failed", evaluation_failed: true,
      evaluation_failure_reason: "Target query failed", visible: ["Target query failed"] },
    { status: null, status_label: "No Data", visible: ["No data available"] },
    { status: null, status_label: "Restricted by row security", row_security_restricted: true,
      visible: ["Restricted by row security", "Restricted"] },
  ])("shows the server status and reason for $status_label", async ({ visible, ...result }) => {
    const { patched, measures } = measureTargetRestCase;
    evaluateAdhocMock.mockResolvedValueOnce({
      value: result.status === null ? null : 90, target: null, ...result,
    });
    render(<KpiBusinessBuilderDialog open onClose={vi.fn()} onSaved={vi.fn()}
      projectId="p1" modelId="m1" measures={measures as never[]} dimensions={[]}
      editKpi={{ id: "k1", name: "Revenue", ...patched } as never} />);
    await userEvent.click(screen.getByRole("button", { name: /preview/i }));
    for (const label of visible) {
      expect(await screen.findByText(label)).toBeVisible();
    }
  });

  it.each(["Deprecate", "Revert"])("lets a modeller use %s on the saved guided KPI", async (action) => {
    const editKpi = {
      ...measureTargetRestCase.patched,
      id: "guided-kpi",
      name: "Revenue",
      certification_status: "draft",
    } as never;
    versionsMock.mockResolvedValueOnce([{
      id: "v1", version_number: 1, changed_at: "2026-01-01T00:00:00Z", change_summary: "Initial definition",
    }]);
    deprecateKpiMock.mockResolvedValue({});
    revertKpiMock.mockResolvedValue({});
    const onSaved = vi.fn();
    const props = { open: true, onClose: vi.fn(), onSaved, projectId: "p1", modelId: "m1",
      measures: measureTargetRestCase.measures as never[], dimensions: DIMENSIONS as never[], editKpi };
    const { rerender } = render(<KpiBusinessBuilderDialog {...props} canEdit={false} />);
    expect(await screen.findByText("Initial definition")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: action })).toBeNull();
    rerender(<KpiBusinessBuilderDialog {...props} canEdit />);
    await userEvent.click(screen.getByRole("button", { name: action }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    if (action === "Deprecate") {
      expect(deprecateKpiMock).toHaveBeenCalledWith("p1", "m1", "guided-kpi", { replacement_id: null });
    } else {
      expect(revertKpiMock).toHaveBeenCalledWith("p1", "m1", "guided-kpi", 1);
    }
    expect(updateKpiMock).not.toHaveBeenCalled();
  });

  it.each([
    { hasScalarId: false, authored: null },
    { hasScalarId: true, authored: null },
    { hasScalarId: true, authored: "literal(125)" },
  ])("keeps the guided measure on save, undo and redo ($hasScalarId, $authored)", async ({ hasScalarId, authored }) => {
    const { patched, saved, measures } = measureTargetRestCase;
    const editKpi = { id: "k1", name: "Revenue", ...patched,
      target_measure_id: hasScalarId ? saved.target_measure_id : null,
      target_expression: authored ?? patched.target_expression };
    const replay = {
      ...saved,
      target_expression: authored,
      business_definition: {
        ...saved.business_definition,
        target: { ...saved.business_definition.target, ...(authored ? { expression: authored } : {}) },
      },
    };
    updateKpiMock.mockResolvedValueOnce({
      id: editKpi.id,
      canvas_history: {
        before: { ...replay, name: "Revenue" },
        after: { ...replay, name: "Net revenue" },
      },
    });
    const { result } = renderHook(() => useCanvasHistory([], vi.fn(), "p1", "m1", new QueryClient()),
      { wrapper: ConfirmProvider });
    render(<KpiBusinessBuilderDialog open onClose={vi.fn()} onSaved={vi.fn()}
      projectId="p1" modelId="m1" measures={measures as never[]} dimensions={[]}
      editKpi={editKpi as never} />);
    fireEvent.change(screen.getByRole("textbox", { name: /kpi name/i }), { target: { value: "Net revenue" } });
    if (authored) {
      evaluateAdhocMock.mockResolvedValueOnce({
        value: 90, formatted_target: "125", status: -1, status_label: "Off Target",
      });
      await userEvent.click(screen.getByRole("button", { name: /preview/i }));
      expect((await screen.findByText("125")).parentElement).toHaveTextContent(/target: 125/i);
      expect(screen.getByText("Off Target")).toBeInTheDocument();
    }
    await userEvent.click(screen.getByRole("button", { name: /Save/i }));
    await waitFor(() => expect(result.current.canUndo).toBe(true));
    const payload = updateKpiMock.mock.calls[0][3];
    expect(payload).toMatchObject({ ...saved, name: "Net revenue" });
    expect(payload.business_definition.target).toEqual(saved.business_definition.target);
    expect(payload.target_expression).toBeUndefined();
    if (authored) {
      expect(evaluateAdhocMock).toHaveBeenCalledWith("p1", "m1", expect.objectContaining({
        edit: { kpi_id: "k1", changes: {
          business_definition: payload.business_definition,
          target_type: payload.target_type, target_measure_id: payload.target_measure_id,
        } },
      }));
    }

    await act(async () => { await result.current.undo(); });
    await act(async () => { await result.current.redo(); });
    expect(updateKpiMock).toHaveBeenCalledTimes(3);
    for (const [index, name] of [[1, "Revenue"], [2, "Net revenue"]] as const) {
      const replay = updateKpiMock.mock.calls[index][3];
      expect(replay).toMatchObject({ name, target_type: "measure", target_measure_id: saved.target_measure_id,
        target_expression: authored });
      expect(replay.business_definition.target).toMatchObject(saved.business_definition.target);
    }
  });

  it("retains the saved prior-period target when guided details are edited", async () => {
    const target = { type: "prior_period", period: "quarter" };
    render(<KpiBusinessBuilderDialog open onClose={vi.fn()} onSaved={vi.fn()}
      projectId="p1" modelId="m1" measures={MEASURES as never[]} dimensions={[]}
      editKpi={{ id: "k1", name: "Revenue", target_type: "prior_period", target_period: "quarter",
        business_definition: { builder: "business_kpi", version: 1,
          formula: { type: "single_measure", measure_id: "m1" }, target },
      } as never} />);
    fireEvent.change(screen.getByRole("textbox", { name: /kpi name/i }), { target: { value: "Net revenue" } });
    await userEvent.click(screen.getByRole("button", { name: /Save/i }));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalledTimes(1));
    expect(updateKpiMock.mock.calls[0][3]).toMatchObject({
      name: "Net revenue", business_definition: { target },
    });
  });

  it.each([
    [null, "Every Monday", "0 0 * * 1"],
    ["0 0 * * 1", "No snapshots", null],
  ])("saves a snapshot schedule changed from %s to %s", async (saved, option, expected) => {
    render(<KpiBusinessBuilderDialog open onClose={vi.fn()} onSaved={vi.fn()}
      projectId="p1" modelId="m1" measures={MEASURES as never[]} dimensions={[]}
      editKpi={{ id: "k1", name: "Revenue", snapshot_frequency: saved, snapshot_retention: saved ? 30 : null,
        business_definition: { builder: "business_kpi", version: 1,
          formula: { type: "single_measure", measure_id: "m1" } },
      } as never} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Advanced options" }));
    await user.click(screen.getByRole("combobox", { name: "Capture frequency" }));
    await user.click(await screen.findByRole("option", { name: option }));
    await user.click(screen.getByRole("button", { name: /Save/i }));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalledTimes(1));
    expect(updateKpiMock.mock.calls[0][3]).toMatchObject({ snapshot_frequency: expected });
  });

  it("keeps the display name separate, offers listed formats, clears emptied fields and keeps empty ones", async () => {
    render(<KpiBusinessBuilderDialog open onClose={vi.fn()} onSaved={vi.fn()}
      projectId="p1" modelId="m1" measures={MEASURES as never[]} dimensions={[]}
      editKpi={{ id: "k1", name: "revenue_kpi", display_name: "Revenue", description: "Old text",
        display_folder: "", presentation_type: null,
        unit_label: "EUR", format_token: "currency", snapshot_frequency: "0 0 * * *", snapshot_retention: 30,
        business_definition: { builder: "business_kpi", version: 1,
          formula: { type: "single_measure", measure_id: "m1" } },
      } as never} />);
    const user = userEvent.setup();
    expect(screen.getByRole("textbox", { name: /kpi name/i })).toHaveValue("revenue_kpi");
    expect(screen.getByRole("textbox", { name: "Display name" })).toHaveValue("Revenue");
    await user.click(screen.getByRole("button", { name: "Advanced options" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Description" }), { target: { value: "" } });
    fireEvent.change(screen.getByRole("textbox", { name: "Unit label" }), { target: { value: "" } });
    await user.click(screen.getByRole("combobox", { name: "Format" }));
    expect(screen.getByRole("option", { name: "Currency ($1,234.56)" })).toBeTruthy();
    expect(screen.queryByRole("option", { name: "Custom format" })).toBeNull();
    await user.click(screen.getByRole("option", { name: "None" }));
    await user.click(screen.getByRole("button", { name: /Save/i }));
    await waitFor(() => expect(updateKpiMock).toHaveBeenCalledTimes(1));
    // The body as the server receives it: JSON leaves out undefined fields.
    const payload = JSON.parse(JSON.stringify(updateKpiMock.mock.calls[0][3]));
    expect(payload).toMatchObject({
      name: "revenue_kpi", display_name: "Revenue",
      description: null, unit_label: null, format_token: null,
      snapshot_frequency: "0 0 * * *", snapshot_retention: 30,
    });
    // Fields that were already empty ('' or null) are left out, so the stored
    // value is kept and the server sees no change.
    expect(payload).not.toHaveProperty("display_folder");
    expect(payload).not.toHaveProperty("presentation_type");
  });

  it("restores a measure target on undo and reapplies the expression on redo", async () => {
    const measureTarget = {
      target_type: "measure",
      target_measure_id: "m3",
      target_expression: null,
      target_value: null,
      target_period: "month",
    };
    const expressionTarget = {
      target_type: "expression",
      target_measure_id: null,
      target_expression: "literal(120)",
      target_value: null,
      target_period: null,
    };
    updateKpiMock.mockResolvedValueOnce({
      id: "k1", canvas_history: { before: measureTarget, after: expressionTarget },
    });
    const queryClient = new QueryClient();
    const { result } = renderHook(() => useCanvasHistory([], vi.fn(), "p1", "m1", queryClient),
      { wrapper: ConfirmProvider });
    render(<KpiBusinessBuilderDialog open onClose={vi.fn()} onSaved={vi.fn()}
      projectId="p1" modelId="m1" measures={MEASURES as never[]} dimensions={[]}
      editKpi={{ id: "k1", name: "Revenue", ...measureTarget, business_definition: {
        builder: "business_kpi", version: 1, formula: { type: "single_measure", measure_id: "m1" },
        target: { type: "measure", measure_id: "m3" },
      } } as never} />);
    const user = userEvent.setup();
    await user.click(screen.getByLabelText("Target type"));
    await user.click(await screen.findByRole("option", { name: "Custom expression" }));
    fireEvent.change(screen.getByLabelText("Target expression"), { target: { value: "literal(120)" } });
    await user.click(screen.getByRole("button", { name: /Save/i }));
    await waitFor(() => expect(result.current.canUndo).toBe(true));
    expect(updateKpiMock).toHaveBeenNthCalledWith(1, "p1", "m1", "k1",
      expect.objectContaining({ target_type: "expression", target_expression: "literal(120)" }), "capture");

    await act(async () => { await result.current.undo(); });
    await act(async () => { await result.current.redo(); });

    expect(updateKpiMock).toHaveBeenCalledTimes(3);
    expect(updateKpiMock).toHaveBeenNthCalledWith(2, "p1", "m1", "k1", expect.objectContaining(measureTarget), "replay");
    expect(updateKpiMock).toHaveBeenNthCalledWith(3, "p1", "m1", "k1", expect.objectContaining(expressionTarget), "replay");
  });

  it("creates a single-measure KPI with a designated date dimension", async () => {
    render(
      <KpiBusinessBuilderDialog
        open
        onClose={vi.fn()}
        onSaved={vi.fn()}
        projectId="p1"
        modelId="m1"
        measures={MEASURES as never[]}
        dimensions={[
          ...DIMENSIONS,
          { ...DIMENSIONS[1], id: "d4", name: "loaded_at", display_name: "Loaded At",
            is_time_dim: false, data_type: "TIMESTAMP" },
        ] as never[]}
      />,
    );
    const user = userEvent.setup();
    const dialog = screen.getByRole("dialog");

    await user.click(within(dialog).getByLabelText(/KPI name/i));
    await user.paste("Test Revenue KPI");

    await user.click(within(dialog).getByRole("combobox", { name: "Time dimension" }));
    const orderDate = await screen.findByRole("option", { name: "Order Date" });
    expect(screen.queryByRole("option", { name: "Loaded At" })).toBeNull();
    await user.click(orderDate);
    await user.click(within(dialog).getByLabelText("Time window"));
    await user.click(await screen.findByRole("option", { name: "This year" }));

    const createBtn = within(dialog).getByRole("button", { name: /Create KPI/i });
    await user.click(createBtn);

    await waitFor(() => expect(createKpiMock).toHaveBeenCalledTimes(1));
    const payload = createKpiMock.mock.calls[0][2];
    expect(payload.name).toBe("Test Revenue KPI");
    expect(payload.business_definition.formula.type).toBe("single_measure");
    expect(payload.business_definition.time_window).toMatchObject({ dimension_id: "d2", preset: "this_year" });
    // A new KPI has no snapshot schedule unless one is chosen.
    expect(payload.snapshot_frequency).toBeNull();
  });

  it.each(["10", "9007199254740993.125"])("target %s and direction are saved without rounding (Bug-12486)", async (target) => {
    render(
      <KpiBusinessBuilderDialog
        open
        onClose={vi.fn()}
        onSaved={vi.fn()}
        projectId="p1"
        modelId="m1"
        measures={MEASURES as never[]}
        dimensions={DIMENSIONS as never[]}
      />,
    );
    const user = userEvent.setup();
    const dialog = screen.getByRole("dialog");

    // The saved value is under test, not keystroke handling: each typed
    // character re-renders the whole dialog, which on a busy machine ran the
    // 21-character target past the test timeout. Paste enters it in one event.
    await user.click(within(dialog).getByLabelText(/KPI name/i));
    await user.paste("Targeted KPI");

    await user.click(within(dialog).getByLabelText("Direction"));
    await user.click(await screen.findByRole("option", { name: "Lower is better" }));

    await user.click(within(dialog).getByLabelText("Target type"));
    await user.click(await screen.findByRole("option", { name: "Static value" }));
    await user.click(within(dialog).getByLabelText("Target value"));
    await user.paste(target);

    await user.click(within(dialog).getByRole("button", { name: /Create KPI/i }));

    await waitFor(() => expect(createKpiMock).toHaveBeenCalledTimes(1));
    const payload = createKpiMock.mock.calls[0][2];
    expect(payload.direction).toBe("lower_is_better");
    expect(payload.target_type).toBe("static");
    expect(payload.target_value).toBe(target);
    expect(payload.business_definition.direction).toBe("lower_is_better");
    expect(payload.business_definition.target).toEqual({ type: "static", value: target });
  });

  it("escape hatch button opens advanced warning", async () => {
    const onOpenAdvanced = vi.fn();
    render(
      <KpiBusinessBuilderDialog
        open
        onClose={vi.fn()}
        onSaved={vi.fn()}
        projectId="p1"
        modelId="m1"
        measures={MEASURES as never[]}
        dimensions={DIMENSIONS as never[]}
        onOpenAdvanced={onOpenAdvanced}
      />,
    );
    const user = userEvent.setup();
    const dialog = screen.getByRole("dialog");

    const advancedBtn = within(dialog).getByRole("button", { name: /Open advanced editor/i });
    await user.click(advancedBtn);

    const warning = await within(dialog).findByText(/may detach this KPI/);
    expect(warning).toBeTruthy();

    const continueBtn = within(dialog).getByRole("button", { name: /Continue/i });
    await user.click(continueBtn);

    expect(onOpenAdvanced).toHaveBeenCalledWith(null);
  });

  it("save is disabled when name is empty", () => {
    render(
      <KpiBusinessBuilderDialog
        open
        onClose={vi.fn()}
        onSaved={vi.fn()}
        projectId="p1"
        modelId="m1"
        measures={[]}
        dimensions={[]}
      />,
    );
    const dialog = screen.getByRole("dialog");
    const createBtn = within(dialog).getByRole("button", { name: /Create KPI/i });
    expect(createBtn).toBeDisabled();
  });
});


it("displays the service's exact value bands and keeps defaults implicit on save", async () => {
  updateKpiMock.mockReset().mockResolvedValue({ id: "k1" });
  absoluteValueDefaultBandsMock.mockImplementation(async (_project, _model, { direction, target }) => {
    if (direction === "lower_is_better" && target === "9007199254740993.125") {
      return [
        { label: "On Track", color: "#388E3C", min: null, max: "8106479329266893.8125" },
        { label: "Near Target", color: "#F57C00", min: "8106479329266893.8125", max: "9008099974666467.2243125" },
        { label: "Off Target", color: "#D32F2F", min: "9008099974666467.2243125", max: null },
      ];
    }
    return [];
  });
  render(<KpiBusinessBuilderDialog open onClose={vi.fn()} onSaved={vi.fn()} projectId="p1" modelId="m1"
    measures={MEASURES as never} dimensions={DIMENSIONS as never} editKpi={{ id: "k1", name: "Exact",
      target_type: "static", target_value: "10", direction: "higher_is_better", presentation_type: "gauge",
      presentation_meta: { evaluation_type: "absolute_value", bands: [], colorblind: true },
      business_definition: { formula: { type: "single_measure", measure_id: "m1" }, target: { type: "static", value: 10 } },
    } as never} />);
  fireEvent.change(screen.getByLabelText("Target value"), { target: { value: "9007199254740993.125" } });
  const user = userEvent.setup();
  await user.click(screen.getByLabelText("Direction"));
  await user.click(await screen.findByRole("option", { name: "Lower is better" }));
  // Display-value and selector-limited text queries read only form fields and
  // buttons. A label or role query resolves every element of this dialog, and
  // repeating it while waiting took most of this test's time on a busy machine.
  const boundaries = await screen.findAllByDisplayValue(/^(8106479329266893\.8125|9008099974666467\.2243125)$/);
  expect(boundaries.map((input) => [(input as HTMLInputElement).value, (input as HTMLInputElement).labels?.[0]?.textContent]))
    .toEqual([
      ["8106479329266893.8125", "Max"], ["8106479329266893.8125", "Min"],
      ["9008099974666467.2243125", "Max"], ["9008099974666467.2243125", "Min"],
    ]);
  await user.click(screen.getByText("Save", { selector: "button" }));
  await waitFor(() => expect(updateKpiMock).toHaveBeenCalledTimes(1));
  const saved = updateKpiMock.mock.calls[0][3];
  expect(saved.target_value).toBe("9007199254740993.125");
  expect(saved.presentation_meta).toEqual({ evaluation_type: "absolute_value", bands: [], colorblind: true });
});
