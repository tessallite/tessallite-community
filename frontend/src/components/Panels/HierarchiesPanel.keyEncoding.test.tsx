import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import HierarchiesPanel, { isPeriodDateDimension } from "./HierarchiesPanel";
import type { Dimension } from "../../api/types";

// Bug-10719: a month/year level declares its key encoding, and an explicit
// time hierarchy declares the date its periods come from.

const listed = vi.hoisted(() => ({
  extra: null as Record<string, unknown> | null,
  levels: [] as Record<string, unknown>[],
  dimensionsState: "ready" as "ready" | "pending" | "error" | "empty" | "stale",
}));

const api = vi.hoisted(() => ({
  health: vi.fn(),
  get: vi.fn(),
  update: vi.fn(),
  createLevel: vi.fn(),
  updateLevel: vi.fn(),
  calendarTypes: vi.fn(),
}));

vi.mock("../../auth/useCanAuthorModel", () => ({ useCanAuthorModel: () => true }));

const CALENDAR = {
  id: "hierarchy-1",
  name: "Calendar",
  type: "explicit",
  dimension_kind: "time",
  description: null,
  calendar_type: "standard",
  fiscal_year_start_month: null,
  level_names: [],
};

vi.mock("../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/hooks")>(),
  useHierarchies: () => ({ data: listed.extra ? [CALENDAR, listed.extra] : [CALENDAR], isLoading: false }),
  useHierarchy: (_p: string, _m: string, id: string) => ({
    data: id ? { ...CALENDAR, levels: listed.levels, date_config: null } : null,
    isLoading: false,
  }),
  useSources: () => ({ data: [{ id: "source-a" }, { id: "source-b" }], isLoading: false }),
  useAllModelTables: () => ({
    data: [
      { id: "t1", source_id: "source-a", alias: "cal", display_name: "Cal", physical_name: "cal", table_type: "dimension" },
      { id: "t2", source_id: "source-b", alias: "other", display_name: "Other", physical_name: "other", table_type: "dimension" },
    ],
    isLoading: false,
  }),
  useMeasures: () => ({ data: [], isLoading: false }),
  useTableAttributes: (_p: string, _m: string, tableId: string) => ({
    data: tableId === "t2" ? [{ id: "a2", name: "other_key", is_user_defined: false }] : tableId ? [
      { id: "a1", name: "period_key", is_user_defined: false },
      { id: "c-month", name: "month_number", is_user_defined: false },
      { id: "unpublished", name: "unpublished", is_user_defined: false },
      { id: "u-month", name: "month_formula", is_user_defined: true },
      { id: "filter", name: "filter_detail", is_user_defined: false },
    ] : [],
    isLoading: false,
  }),
  useDimensions: () => ({
    data: listed.dimensionsState === "pending" || listed.dimensionsState === "error" ? undefined : [
      { id: "d1", name: "txn_date", display_name: "Txn date", is_time_dim: true, source_table_id: "t1", source_column_id: "c-date", user_defined_attribute_id: null, data_type: "DATE" },
      { id: "d3", name: "txn_month", display_name: "Txn month", is_time_dim: true, source_column_id: "c-month", user_defined_attribute_id: null, data_type: "INTEGER" },
      { id: "d2", name: "region", display_name: "Region", is_time_dim: false, source_column_id: "c-region", user_defined_attribute_id: null },
      { id: "d4", name: "month_formula", source_column_id: null, user_defined_attribute_id: "u-month" },
    ].filter((d) => listed.dimensionsState === "empty" ? false :
      listed.dimensionsState === "stale" ? d.id === "d1" : true),
    isLoading: listed.dimensionsState === "pending",
    isError: listed.dimensionsState === "error",
  }),
}));

vi.mock("../../api/client", () => ({
  authApi: { me: vi.fn(async () => ({ id: "author" })) },
  modelsApi: { get: vi.fn(async (_p: string, id: string) => ({ id, deployed_version_id: "v1" })) },
  personasApi: { list: vi.fn(async () => []) },
  factGroupsApi: { list: vi.fn(async () => []) },
  fieldCompatibilityApi: { surface: vi.fn(async () => { throw new Error("No scoped fixture requested"); }) },

  calendarApi: { types: api.calendarTypes },
  hierarchiesApi: {
    health: api.health,
    get: api.get,
    update: api.update,
    createLevel: api.createLevel,
    listLevels: vi.fn().mockResolvedValue([]),
    create: vi.fn(),
    delete: vi.fn(),
    updateLevel: api.updateLevel,
    deleteLevel: vi.fn(),
    reorderLevels: vi.fn(),
    generateDate: vi.fn(),
    generateSegment: vi.fn(),
    listUnassignedDates: vi.fn().mockResolvedValue([]),
    createDateIntelligence: vi.fn(),
    preview: vi.fn(),
  },
}));

vi.mock("../Builder/emitDrawerHistory", () => ({
  recordCreate: vi.fn(),
  recordUpdate: vi.fn(),
  recordDelete: vi.fn(),
}));

vi.mock("../Confirm", () => ({ useConfirm: () => vi.fn().mockResolvedValue(true) }));

function renderPanel() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <MemoryRouter initialEntries={["/projects/project-1/models/model-1"]}>
      <QueryClientProvider client={queryClient}>
        <I18nContext.Provider value={en}>
          <Routes>
            <Route path="/projects/:projectId/models/:modelId" element={<HierarchiesPanel />} />
          </Routes>
        </I18nContext.Provider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

async function choose(combobox: HTMLElement, option: string) {
  await userEvent.click(combobox);
  await userEvent.click(await screen.findByRole("option", { name: option }));
}

describe("HierarchiesPanel declared period keys (Bug-10719)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    listed.levels = [];
    listed.dimensionsState = "ready";
    api.health.mockResolvedValue([]);
    api.calendarTypes.mockReset().mockResolvedValue([
      { calendar_type: "standard", available: true, supports_expressions: true },
    ]);
    api.update.mockResolvedValue({});
    api.createLevel.mockResolvedValue({});
    api.updateLevel.mockResolvedValue({});
  });

  it("offers only supported expression calendars for the selected source table", async () => {
    api.calendarTypes.mockImplementation(async (_project, _model, source) => [
      { calendar_type: "standard", available: true, supports_expressions: true },
      { calendar_type: "thai_buddhist", available: source === "source-b", supports_expressions: true },
      { calendar_type: "hijri", available: true, supports_expressions: false },
    ]);
    const user = userEvent.setup();
    renderPanel();
    await user.click(await screen.findByRole("button", { name: "New" }));
    await user.click(await screen.findByText("From Date Column"));
    const table = screen.getByRole("combobox", { name: "Source Table" });
    await choose(table, "cal (cal)");
    const calendar = screen.getByRole("combobox", { name: "Calendar Type" });
    await user.click(calendar);
    expect(await screen.findByRole("option", { name: "Standard (Gregorian)" })).toBeVisible();
    expect(screen.queryByRole("option", { name: "Thai Buddhist" })).toBeNull();
    expect(screen.queryByRole("option", { name: /Hijri/ })).toBeNull();
    await user.keyboard("{Escape}");

    await choose(table, "other (other)");
    await user.click(calendar);
    expect(await screen.findByRole("option", { name: "Thai Buddhist" })).toBeVisible();
  });

  it.each([
    ["pending", "c-month", "month_number", "physical_column"],
    ["error", "u-month", "month_formula", "user_defined_attribute"],
    ["empty", "c-month", "month_number", "physical_column"],
    ["stale", "u-month", "month_formula", "user_defined_attribute"],
  ] as const)("preserves an unedited comparison when dimension options are %s", async (state, id, name, source) => {
    // TP01 / G1-R1-F01 / Bug-11373: missing options are not a modeller's clear.
    const attribute = (attributeId: string, attributeName: string, attributeSource = "physical_column") => ({
      id: attributeId, name: attributeName, source: attributeSource,
      table_id: "t1", table_name: "cal", data_type: "integer", is_hidden: true,
    });
    listed.levels = [{
      id: "l1", hierarchy_id: CALENDAR.id, name: "Month", ordinal: 0,
      key_attribute: attribute("a1", "period_key"), time_unit: "month", allowed_time_calcs: [],
      attributes: [
        { role: "comparison", attribute: attribute(id, name, source) },
        { role: "filter", attribute: attribute("filter", "filter_detail") },
      ],
    }];
    listed.dimensionsState = state;
    renderPanel();
    await userEvent.click(await screen.findByText("Calendar"));
    await userEvent.click(await screen.findByRole("button", { name: "Edit level" }));
    const dialog = await screen.findByRole("dialog");
    const shown = within(dialog).getByRole("combobox", { name: "Comparison value (optional)" }).textContent;
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateLevel).toHaveBeenCalledTimes(1));
    expect(api.updateLevel.mock.calls[0][4].attributes).toEqual([
      { attribute_id: "filter", attribute_source: "physical_column", role: "filter" },
      { attribute_id: id, attribute_source: source, role: "comparison" },
    ]);
    expect(shown).toContain(name);
  });

  it.each(["clear", "table change"])("withdraws an unavailable saved comparison only on explicit %s", async (action) => {
    const attribute = (id: string, name: string, source = "physical_column") => ({
      id, name, source, table_id: "t1", table_name: "cal", data_type: "integer",
    });
    listed.levels = [{
      id: "l1", hierarchy_id: CALENDAR.id, name: "Month", ordinal: 0,
      key_attribute: attribute("a1", "period_key"), time_unit: "month", allowed_time_calcs: [],
      attributes: [
        { role: "comparison", attribute: attribute("u-month", "month_formula", "user_defined_attribute") },
        { role: "filter", attribute: attribute("filter", "filter_detail") },
      ],
    }];
    listed.dimensionsState = "error";
    renderPanel();
    await userEvent.click(await screen.findByText("Calendar"));
    await userEvent.click(await screen.findByRole("button", { name: "Edit level" }));
    const dialog = await screen.findByRole("dialog");
    const comparison = within(dialog).getByRole("combobox", { name: "Comparison value (optional)" });
    if (action === "clear") {
      await userEvent.click(comparison);
      expect(screen.queryByRole("option", { name: "month_number" })).toBeNull();
      expect(screen.getByRole("option", { name: /month_formula/ })).toHaveAttribute("aria-disabled", "true");
      await userEvent.click(screen.getByRole("option", { name: "-- none --" }));
    } else {
      const [table, key] = within(dialog).getAllByRole("combobox");
      await choose(table, "other (other)");
      await choose(key, "other_key");
      expect(comparison).not.toHaveTextContent("month_formula");
    }
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateLevel).toHaveBeenCalledTimes(1));
    expect(api.updateLevel.mock.calls[0][4].attributes).toEqual([
      { attribute_id: "filter", attribute_source: "physical_column", role: "filter" },
    ]);
    if (action === "table change") {
      expect(api.updateLevel.mock.calls[0][4].key_attribute_id).toBe("a2");
    }
  });

  it("creates a comparison value from published fields only and clears a conflicting caption", async () => {
    renderPanel();
    await userEvent.click(await screen.findByText("Calendar"));
    await userEvent.click(await screen.findByRole("button", { name: "Add level" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.type(within(dialog).getByLabelText(/^Level Name/), "Month");
    const [table, key, display] = within(dialog).getAllByRole("combobox");
    await choose(table, "cal (cal)");
    await choose(key, "period_key");
    await choose(display, "month_number");
    const comparison = within(dialog).getByRole("combobox", { name: "Comparison value (optional)" });
    await userEvent.click(comparison);
    expect(screen.queryByRole("option", { name: "unpublished" })).toBeNull();
    expect(screen.getByRole("option", { name: /month_formula/ })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("option", { name: "month_number" }));
    await userEvent.click(within(dialog).getByRole("button", { name: "Add" }));
    await waitFor(() => expect(api.createLevel).toHaveBeenCalledTimes(1));
    expect(api.createLevel.mock.calls[0][3].attributes).toEqual([
      { attribute_id: "c-month", attribute_source: "physical_column", role: "comparison" },
    ]);
  });

  it("loads, saves and clears comparison values while retaining unedited filter attributes", async () => {
    const attribute = (id: string, name: string, source = "physical_column") => ({
      id, name, source, table_id: "t1", table_name: "cal", data_type: "integer",
    });
    listed.levels = [{
      id: "l1", hierarchy_id: CALENDAR.id, name: "Month", ordinal: 0,
      key_attribute: attribute("a1", "period_key"), time_unit: "month", allowed_time_calcs: [],
      attributes: [
        { role: "comparison", attribute: attribute("c-month", "month_number") },
        { role: "filter", attribute: attribute("filter", "filter_detail") },
      ],
    }];
    renderPanel();
    await userEvent.click(await screen.findByText("Calendar"));
    await userEvent.click(await screen.findByRole("button", { name: "Edit level" }));
    let dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("combobox", { name: "Comparison value (optional)" })).toHaveTextContent("month_number");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateLevel).toHaveBeenCalledTimes(1));
    expect(api.updateLevel.mock.calls[0][4].attributes).toEqual([
      { attribute_id: "filter", attribute_source: "physical_column", role: "filter" },
      { attribute_id: "c-month", attribute_source: "physical_column", role: "comparison" },
    ]);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await userEvent.click(screen.getByRole("button", { name: "Edit level" }));
    dialog = await screen.findByRole("dialog");
    await choose(within(dialog).getByRole("combobox", { name: "Comparison value (optional)" }), "-- none --");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateLevel).toHaveBeenCalledTimes(2));
    expect(api.updateLevel.mock.calls[1][4].attributes).toEqual([
      { attribute_id: "filter", attribute_source: "physical_column", role: "filter" },
    ]);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await userEvent.click(screen.getByRole("button", { name: "Edit level" }));
    dialog = await screen.findByRole("dialog");
    // The reverse collision also deliberately clears the saved comparison.
    await choose(within(dialog).getAllByRole("combobox")[2], "month_number");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateLevel).toHaveBeenCalledTimes(3));
    expect(api.updateLevel.mock.calls[2][4].attributes).toEqual([
      { attribute_id: "filter", attribute_source: "physical_column", role: "filter" },
      { attribute_id: "c-month", attribute_source: "physical_column", role: "display" },
    ]);
  });

  it("offers encodings for the level's unit only and sends the declared one", async () => {
    renderPanel();
    await userEvent.click(await screen.findByText("Calendar"));
    await userEvent.click(await screen.findByRole("button", { name: "Add level" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.type(within(dialog).getByLabelText(/^Level Name/), "Month");

    const [table, key, , , unit] = within(dialog).getAllByRole("combobox");
    await choose(table, "cal (cal)");
    await choose(key, "period_key");
    expect(within(dialog).queryByRole("combobox", { name: "Key format" })).toBeNull();

    await choose(unit, "Month");
    await userEvent.click(within(dialog).getByRole("combobox", { name: "Key format" }));
    expect(screen.getByRole("option", { name: "Year and month as a number (202609)" })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "Year as a number (2026)" })).toBeNull();
    expect(screen.queryByRole("option", { name: /YYYYQ|quarter/i })).toBeNull();
    await userEvent.click(screen.getByRole("option", { name: "Year-month text, padded (2026-09)" }));

    // A different unit withdraws the declaration rather than keep a stale one.
    await choose(unit, "Year");
    const format = within(dialog).getByRole("combobox", { name: "Key format" });
    expect(format).not.toHaveTextContent(/2026/);
    await choose(format, "Year as a number (2026)");

    await userEvent.click(within(dialog).getByRole("button", { name: "Add" }));
    await waitFor(() => expect(api.createLevel).toHaveBeenCalledTimes(1));
    expect(api.createLevel.mock.calls[0][3]).toMatchObject({
      time_unit: "year",
      key_encoding: "year_integer",
    });
  });

  it("lets an explicit time hierarchy declare its period date from the model's time dimensions", async () => {
    api.get.mockResolvedValue({ ...CALENDAR, levels: [], date_config: null });
    renderPanel();
    await screen.findByText("Calendar");
    await userEvent.click(screen.getByTestId("hierarchy-edit-hierarchy-1"));
    const dialog = await screen.findByRole("dialog");

    await userEvent.click(within(dialog).getByRole("combobox", { name: "Period date" }));
    expect(screen.queryByRole("option", { name: "Region" })).toBeNull();
    await userEvent.click(screen.getByRole("option", { name: "Txn date" }));

    const save = within(dialog).getByRole("button", { name: "Save" });
    await waitFor(() => expect(save).toBeEnabled());
    await userEvent.click(save);
    await waitFor(() => expect(api.update).toHaveBeenCalledTimes(1));
    expect(api.update.mock.calls[0][3]).toMatchObject({
      date_config: { source_attribute_id: "c-date", source_attribute_source: "physical_column" },
    });
  });

  it("lets the modeller choose a time hierarchy as the model's default time hierarchy", async () => {
    api.get.mockResolvedValue({ ...CALENDAR, levels: [], date_config: null });
    api.calendarTypes.mockResolvedValue([]);
    renderPanel();
    await screen.findByText("Calendar");
    await userEvent.click(screen.getByTestId("hierarchy-edit-hierarchy-1"));
    const dialog = await screen.findByRole("dialog");

    const calendar = within(dialog).getByRole("combobox", { name: "Calendar Type" });
    expect(calendar).toHaveTextContent("Standard (Gregorian)");
    await userEvent.click(calendar);
    expect(screen.getByRole("option", { name: "Standard (Gregorian)" })).toHaveAttribute("aria-disabled", "true");
    await userEvent.keyboard("{Escape}");

    const box = within(dialog).getByRole("checkbox", { name: "Default time hierarchy of the model" });
    expect(box).not.toBeChecked();
    await userEvent.click(box);
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.update).toHaveBeenCalledTimes(1));
    expect(api.update.mock.calls[0]).toEqual([
      "project-1", "model-1", CALENDAR.id,
      expect.objectContaining({ is_default_time: true, calendar_type: CALENDAR.calendar_type }),
    ]);
  });

  it("shows the saved choice and offers it for time hierarchies only", async () => {
    listed.extra = { ...CALENDAR, id: "hierarchy-2", name: "Geography", dimension_kind: "geo", calendar_type: null };
    const chosen = { ...CALENDAR, is_default_time: true };
    api.get.mockResolvedValue({ ...chosen, levels: [], date_config: null });
    try {
      renderPanel();
      await screen.findByText("Calendar");
      await userEvent.click(screen.getByTestId("hierarchy-edit-hierarchy-2"));
      let dialog = await screen.findByRole("dialog");
      expect(within(dialog).queryByRole("checkbox", { name: "Default time hierarchy of the model" })).toBeNull();
      await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(api.update).toHaveBeenCalledTimes(1));
      expect(api.update.mock.calls[0][3]).toMatchObject({ is_default_time: false });
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    } finally {
      listed.extra = null;
    }
  });

  it("keeps an existing period date when the modeller does not touch the picker", async () => {
    api.get.mockResolvedValue({
      ...CALENDAR,
      levels: [],
      date_config: { source_attribute_id: "c-date", source_attribute_source: "physical_column" },
    });
    renderPanel();
    await screen.findByText("Calendar");
    await userEvent.click(screen.getByTestId("hierarchy-edit-hierarchy-1"));
    const dialog = await screen.findByRole("dialog");
    await waitFor(() =>
      expect(within(dialog).getByRole("combobox", { name: "Period date" })).toHaveTextContent("Txn date"),
    );

    const name = within(dialog).getByLabelText(/^Name/);
    await userEvent.clear(name);
    await userEvent.type(name, "Dates");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.update).toHaveBeenCalledTimes(1));
    expect(api.update.mock.calls[0][3]).not.toHaveProperty("date_config");
    expect(api.update.mock.calls[0][3]).toMatchObject({ name: "Dates" });
  });

  it("ignores a period date that arrives for a hierarchy that is no longer being edited", async () => {
    // Bug-10860: the first dialog's reply arrives after a second hierarchy's
    // dialog is open; the second dialog must not show the first one's date.
    listed.extra = { ...CALENDAR, id: "hierarchy-2", name: "Fiscal" };
    let resolveFirst: (value: unknown) => void = () => {};
    api.get.mockImplementation((_p: string, _m: string, id: string) =>
      id === "hierarchy-1"
        ? new Promise((resolve) => { resolveFirst = resolve; })
        : Promise.resolve({ ...CALENDAR, id: "hierarchy-2", name: "Fiscal", levels: [], date_config: null }),
    );
    try {
      renderPanel();
      await screen.findByText("Calendar");
      await userEvent.click(screen.getByTestId("hierarchy-edit-hierarchy-1"));
      let dialog = await screen.findByRole("dialog");
      await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

      await userEvent.click(screen.getByTestId("hierarchy-edit-hierarchy-2"));
      dialog = await screen.findByRole("dialog");
      resolveFirst({
        ...CALENDAR,
        levels: [],
        date_config: { source_attribute_id: "c-date", source_attribute_source: "physical_column" },
      });
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(within(dialog).getByRole("combobox", { name: "Period date" })).not.toHaveTextContent("Txn date");
    } finally {
      listed.extra = null;
    }
  });

  it("offers only calendar dates as the period date", () => {
    const dim = (data_type: string | null) => ({ data_type } as Dimension);
    expect(isPeriodDateDimension(dim("DATE"))).toBe(true);
    expect(isPeriodDateDimension(dim("timestamp without time zone"))).toBe(true);
    expect(isPeriodDateDimension(dim("INTEGER"))).toBe(false);
    expect(isPeriodDateDimension(dim("time"))).toBe(false);
    expect(isPeriodDateDimension(dim(null))).toBe(false);
  });
});
