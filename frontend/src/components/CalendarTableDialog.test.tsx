import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { useBuilderStore } from "../store/builderStore";
const listMock = vi.fn();
const autoCreateMock = vi.fn();
const scriptMock = vi.fn();
const bindMock = vi.fn();
const deleteMock = vi.fn();
const typesMock = vi.fn();
const recordCreateMock = vi.fn();
const recordDeleteMock = vi.fn();

vi.mock("./Builder/emitDrawerHistory", () => ({
  recordCreate: (...args: unknown[]) => recordCreateMock(...args),
  recordDelete: (...args: unknown[]) => recordDeleteMock(...args),
}));

vi.mock("../api/client", () => ({
  authApi: { me: vi.fn(async () => ({ id: "author" })) },
  modelsApi: { get: vi.fn(async () => ({ id: "m1", deployed_version_id: "v1" })) },
  personasApi: { list: vi.fn(async () => []) },
  factGroupsApi: { list: vi.fn(async () => [{ id: "g1" }]) },
  fieldCompatibilityApi: { surface: vi.fn(async () => ({ model_id: "m1", deployed_version_id: "v1", fact_group_id: "g1", targets: [] })) },
  calendarApi: {
    list: (...args: unknown[]) => listMock(...args),
    autoCreate: (...args: unknown[]) => autoCreateMock(...args),
    script: (...args: unknown[]) => scriptMock(...args),
    bind: (...args: unknown[]) => bindMock(...args),
    deleteForUndo: (...args: unknown[]) => deleteMock(...args),
    types: (...args: unknown[]) => typesMock(...args),
  },
}));

import CalendarTableDialog from "./CalendarTableDialog";

function renderDialog(qc: QueryClient) {
  return render(
    <QueryClientProvider client={qc}>
      <CalendarTableDialog
        open
        onClose={() => {}}
        projectId="p1"
        modelId="m1"
        sourceId="s1"
        dialect="postgres"
      />
    </QueryClientProvider>,
  );
}

async function readyCalendarTypePicker() {
  const picker = await screen.findByRole("combobox", { name: /Calendar type/ });
  await waitFor(() => expect(picker).toHaveTextContent("Standard (Gregorian)"));
  return picker;
}

const calendarTypes = [
  {
    calendar_type: "standard", available: true,
    columns: { date_column: "source_date_key", year_column: "source_year" },
  },
  {
    calendar_type: "fiscal", available: true,
    columns: { date_column: "date_key", month_column: "fiscal_period_no", year_caption_column: "year_label" },
  },
  { calendar_type: "hijri", available: false, unavailable_reason: "The lunar calendar package is missing." },
  { calendar_type: "thai_buddhist", available: false, unavailable_reason: "This source cannot build a Thai calendar." },
].map((option) => ({
  default_start_date: "2021-02-03",
  default_end_date: "2028-12-30",
  ...option,
}));

describe("CalendarTableDialog", () => {
  beforeEach(() => {
    useBuilderStore.getState().reset();
    recordCreateMock.mockReset();
    recordDeleteMock.mockReset();
    listMock.mockReset().mockResolvedValue([]);
    autoCreateMock.mockReset().mockResolvedValue({ auto_created_aliases: ["x_calendar"] });
    bindMock.mockReset().mockResolvedValue({ auto_created_aliases: [] });
    scriptMock.mockReset().mockResolvedValue({ ddl: "SELECT 1" });
    deleteMock.mockReset().mockResolvedValue({ recovery_token: "removed-calendar" });
    typesMock.mockReset().mockResolvedValue(calendarTypes);
  });

  it.each(["Generate new", "Bind existing"])(
    "requires a fresh explicit confirmation for a bound-table rebuild through %s",
    async (tab) => {
      // Bug-11765: the server decides ownership; cancellation must never retry
      // a destructive operation, even when the table list has not loaded.
      const operation = tab === "Generate new" ? autoCreateMock : bindMock;
      operation.mockRejectedValue({ response: { data: { detail: {
        code: "CALENDAR_REBUILD_CONFIRMATION_REQUIRED",
        table_name: "reporting.modeller_dates",
        message: "Explicit confirmation required",
      } } } });
      const user = userEvent.setup();
      const qc = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      renderDialog(qc);
      await user.click(screen.getByRole("tab", { name: tab }));
      await user.type(screen.getByLabelText(/Calendar name in this model/), "report_dates");
      if (tab === "Bind existing") await user.type(screen.getByLabelText("Date column"), "business_day");
      const action = tab === "Generate new" ? "Generate" : "Bind";
      await user.click(screen.getByRole("button", { name: action }));
      const first = await screen.findByText("Rebuild modeller-supplied table?");
      const confirmation = first.closest('[role="dialog"]')!;
      expect(within(confirmation as HTMLElement).getByText(/reporting.modeller_dates/)).toHaveTextContent(/Extra columns, rows/);
      expect(operation).toHaveBeenCalledTimes(1);
      const original = operation.mock.calls[0][3];
      expect(original.confirm_rebuild).toBeUndefined();
      await user.click(within(confirmation as HTMLElement).getByRole("button", { name: "Cancel" }));
      expect(operation).toHaveBeenCalledTimes(1);

      await user.click(await screen.findByRole("button", { name: action }));
      await screen.findByText("Rebuild modeller-supplied table?");
      expect(operation).toHaveBeenCalledTimes(2);
      expect(operation.mock.calls[1][3].confirm_rebuild).toBeUndefined();
      operation.mockResolvedValueOnce({ id: "cal", table_name: "reporting.modeller_dates", warnings: [] });
      await user.click(screen.getByRole("button", { name: "Confirm rebuild" }));
      await waitFor(() => expect(operation).toHaveBeenCalledTimes(3));
      expect(operation.mock.calls[2]).toEqual(["p1", "m1", "s1", { ...original, confirm_rebuild: true }]);
      await waitFor(() => expect(screen.getByRole("tab", { name: "Current" })).toHaveAttribute("aria-selected", "true"));
    },
  );

  it("blocks a mounted calendar create after changing to served scope without substituting calendar entry IDs for table IDs", async () => {
    const user = userEvent.setup();
    renderDialog(new QueryClient({ defaultOptions: { queries: { retry: false } } }));
    await user.click(screen.getByRole("tab", { name: "Generate new" }));
    await user.type(screen.getByLabelText(/Calendar name in this model/), "report_dates");
    expect(screen.getByRole("button", { name: "Generate" })).not.toBeDisabled();
    act(() => useBuilderStore.getState().setWorkingSelection("p1", "m1", { factGroupId: "g1" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Generate" })).toBeDisabled());
    expect(autoCreateMock).not.toHaveBeenCalled();
    expect(bindMock).not.toHaveBeenCalled();
    expect(deleteMock).not.toHaveBeenCalled();
  });

  it.each([
    { pattern: "5-4-4", selectPattern: true },
    { pattern: "4-5-4", selectPattern: false },
  ])("carries the script's $pattern retail pattern into binding, history and generation", async ({ pattern, selectPattern }) => {
    typesMock.mockResolvedValue([
      ...calendarTypes,
      { calendar_type: "retail_445", available: true,
        default_start_date: "2021-02-03", default_end_date: "2028-12-30",
        retail_week_patterns: ["4-5-4", "4-4-5", "5-4-4"] },
    ]);
    bindMock.mockResolvedValue({
      id: "retail-calendar", table_name: "calendar", calendar_type: "retail_445",
      retail_week_pattern: pattern, date_column: "date_key",
    });
    const user = userEvent.setup();
    renderDialog(new QueryClient({ defaultOptions: { queries: { retry: false } } }));
    await user.click(screen.getByRole("tab", { name: "Get script" }));
    await user.click(screen.getByRole("combobox", { name: "Calendar type" }));
    await user.click(await screen.findByRole("option", { name: "Retail calendar" }));
    const retailPattern = await screen.findByRole("combobox", { name: "Weeks per retail quarter" });
    if (selectPattern) {
      await user.click(retailPattern);
      await user.click(screen.getByRole("option", { name: pattern }));
    }
    await user.click(screen.getByRole("button", { name: "Show DDL" }));
    await waitFor(() => expect(scriptMock.mock.calls[0][3].retail_week_pattern).toBe(pattern));

    await user.click(screen.getByRole("tab", { name: "Bind existing" }));
    await user.type(screen.getByLabelText(/Calendar name in this model/), "retail_dates");
    await user.type(screen.getByLabelText("Date column"), "date_key");
    await user.click(screen.getByRole("button", { name: "Bind" }));
    await waitFor(() => expect(bindMock).toHaveBeenCalledWith("p1", "m1", "s1", expect.objectContaining({
      calendar_type: "retail_445", retail_week_pattern: pattern, date_column: "date_key",
    })));
    await waitFor(() => expect(recordCreateMock).toHaveBeenCalledWith(null, "calendar", "retail-calendar",
      expect.objectContaining({ retail_week_pattern: pattern })));

    await user.click(screen.getByRole("tab", { name: "Generate new" }));
    await user.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(autoCreateMock.mock.calls[0][3].retail_week_pattern).toBe(pattern));
  });

  it("extends the selected generated calendar without recording a model creation", async () => {
    listMock.mockResolvedValue([{
      id: "cal", table_name: "reporting.retail_dates", dialect: "postgresql",
      calendar_type: "retail_445", autocreated: true,
    }]);
    const user = userEvent.setup();
    renderDialog(new QueryClient({ defaultOptions: { queries: { retry: false } } }));
    await user.click(await screen.findByRole("button", { name: "Extend dates" }));
    expect(screen.getByText(/Add missing dates to reporting.retail_dates/)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Extend dates" }));
    await waitFor(() => expect(autoCreateMock).toHaveBeenCalledWith("p1", "m1", "s1", expect.objectContaining({
      table_name: "reporting.retail_dates", calendar_type: "retail_445", extend_existing: true,
    })));
    await waitFor(() => expect(screen.getByRole("tab", { name: "Current" })).toHaveAttribute("aria-selected", "true"));
    expect(recordCreateMock).not.toHaveBeenCalled();
  });

  it("retains the generated year caption in the history replay payload", async () => {
    // Bug-12460: replay must carry the generated definition without inferred captions.
    autoCreateMock.mockResolvedValue({
      id: "calendar-1", table_name: "report_dates", dialect: "postgresql",
      calendar_type: "fiscal", fiscal_year_start_month: 7, date_column: "date_key", year_column: "year_no",
      year_caption_column: "year_label", history_provenance: { token: "history-1" },
      auto_created_aliases: [],
    });
    const user = userEvent.setup();
    renderDialog(new QueryClient());
    await user.click(screen.getByRole("tab", { name: "Generate new" }));
    await user.type(screen.getByLabelText(/Calendar name in this model/), "report_dates");
    await user.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(recordCreateMock).toHaveBeenCalledWith(null, "calendar", "calendar-1",
      expect.objectContaining({
        year_caption_column: "year_label", fiscal_year_start_month: 7, __history_provenance: "history-1",
      })));
  });

  // Regression guard: calendar registration updates a model table; existing
  // calendar edits can also affect the displayed join metadata. The canvas reads
  // edges from the ["joins", projectId, modelId] query, so that cache MUST be
  // invalidated after auto-create — otherwise the new join's edge stays hidden
  // until the model is closed and reopened.
  it("invalidates the joins query after auto-creating a calendar", async () => {
    const user = userEvent.setup();
    const qc = new QueryClient();
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");

    renderDialog(qc);

    await user.click(screen.getByRole("tab", { name: "Generate new" }));
    await user.type(screen.getByLabelText(/Calendar name in this model/), "report_dates");
    await user.click(screen.getByRole("button", { name: "Generate" }));

    await waitFor(() => expect(autoCreateMock).toHaveBeenCalled());
    await waitFor(() =>
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: ["joins", "p1", "m1"],
      }),
    );
  });

  // Bug-5920: calendar type availability (e.g. Hijri requiring the
  // optional hijri-converter package) must come from the backend
  // /calendars/types endpoint, not a hardcoded frontend flag.
  it("disables a calendar type option reported unavailable by the backend", async () => {
    const user = userEvent.setup();
    const qc = new QueryClient();

    renderDialog(qc);

    await user.click(screen.getByRole("tab", { name: "Generate new" }));
    await user.type(screen.getByLabelText(/Calendar name in this model/), "report_dates");

    // Bug-6014: the calendar-type Select is now wired to its InputLabel via
    // labelId/aria-labelledby, so it is addressable by its accessible name.
    // MUI folds the selected value into the name, hence the /Calendar type/ regex.
    await user.click(await readyCalendarTypePicker());
    const hijriOption = await screen.findByRole("option", { name: /Hijri/ });
    expect(hijriOption).toHaveAttribute("aria-disabled", "true");
    expect(hijriOption).toHaveTextContent("The lunar calendar package is missing.");
    expect(screen.getByRole("option", { name: /Thai Buddhist/ })).toHaveTextContent(
      "This source cannot build a Thai calendar.",
    );
    expect(screen.queryByRole("option", { name: /Retail/ })).toBeNull();

    const standardOption = screen.getByRole("option", { name: /Standard/ });
    expect(standardOption).not.toHaveAttribute("aria-disabled", "true");
  });

  it("enables a calendar type option once the backend reports it available", async () => {
    typesMock.mockResolvedValue(calendarTypes.map((option) => option.calendar_type === "hijri"
      ? { ...option, available: true, unavailable_reason: null }
      : option));
    const user = userEvent.setup();
    const qc = new QueryClient();

    renderDialog(qc);

    await user.click(screen.getByRole("tab", { name: "Generate new" }));
    await user.type(screen.getByLabelText(/Calendar name in this model/), "report_dates");

    // Bug-6014: the calendar-type Select is now addressable by its accessible
    // name (InputLabel wired via labelId/aria-labelledby). It is the only
    // combobox rendered while calendarType === "standard" (the fiscal-month
    // selector only appears for calendarType === "fiscal").
    await user.click(await readyCalendarTypePicker());
    const hijriOption = await screen.findByRole("option", { name: /Hijri/ });
    expect(hijriOption).not.toHaveAttribute("aria-disabled", "true");
    await user.click(hijriOption);
    const generate = screen.getByRole("button", { name: "Generate" });
    expect(generate).toBeEnabled();

    typesMock.mockResolvedValue(calendarTypes);
    await qc.invalidateQueries();
    await waitFor(() => expect(generate).toBeDisabled());
    expect(screen.getByRole("combobox", { name: /Calendar type/ })).toHaveTextContent("Hijri");
  });

  // Bug-6014 regression guard: the calendar-type Select must expose an
  // accessible name via aria-labelledby so screen readers announce the field
  // and getByLabelText / getByRole(name) can find it. Before the fix the
  // rendered combobox had no aria-labelledby and both queries failed.
  it("wires the calendar-type Select label for accessibility", async () => {
    const user = userEvent.setup();
    const qc = new QueryClient();

    renderDialog(qc);

    await user.click(screen.getByRole("tab", { name: "Generate new" }));
    await user.type(screen.getByLabelText(/Calendar name in this model/), "report_dates");

    const combo = await readyCalendarTypePicker();
    expect(combo).toHaveAttribute("aria-labelledby");
    const labelledBy = combo.getAttribute("aria-labelledby") ?? "";
    expect(labelledBy).toContain("calendar-type-label");
  });

  it("binds an existing fiscal calendar and records its actual mappings for history", async () => {
    bindMock.mockResolvedValueOnce({
      id: "fiscal-calendar", table_name: "inventory_analytics.dim_date", calendar_type: "fiscal",
      fiscal_year_start_month: 4, date_column: "full_date", year_column: "year", month_column: "accounting_period",
    });
    const user = userEvent.setup();
    const qc = new QueryClient();

    renderDialog(qc);

    await user.click(screen.getByRole("tab", { name: "Bind existing" }));
    expect(await screen.findByPlaceholderText("source_date_key")).toBeVisible();
    await user.click(screen.getByRole("combobox", { name: /Calendar type/ }));
    await user.click(screen.getByRole("option", { name: "Fiscal" }));
    await user.type(screen.getByLabelText(/Calendar name in this model/), "report_dates");
    await user.clear(screen.getByLabelText("Physical table name"));
    await user.type(screen.getByLabelText("Physical table name"), "inventory_analytics.dim_date");
    await user.type(screen.getByLabelText("Date column"), "full_date");
    await user.type(screen.getByLabelText("Year column"), "year");
    await user.type(screen.getByLabelText("Fiscal period column"), "accounting_period");
    await user.click(screen.getByRole("button", { name: "Bind" }));

    await waitFor(() => expect(bindMock).toHaveBeenCalled());
    const payload = bindMock.mock.calls[0][3];
    expect(payload).toMatchObject({
      table_name: "inventory_analytics.dim_date",
      date_column: "full_date",
      year_column: "year",
      month_column: "accounting_period",
      calendar_type: "fiscal",
      fiscal_year_start_month: 4,
      alias: "report_dates",
    });
    await waitFor(() => expect(recordCreateMock).toHaveBeenCalledWith(
      null, "calendar", "fiscal-calendar", expect.objectContaining({ fiscal_year_start_month: 4 }),
    ));
    expect(payload).not.toHaveProperty("quarter_column");
    expect(payload).not.toHaveProperty("week_column");
    expect(autoCreateMock).not.toHaveBeenCalled();
  });


  it("sends the server's default date range when requesting a script", async () => {
    const user = userEvent.setup();
    renderDialog(new QueryClient());
    await user.click(screen.getByRole("tab", { name: "Get script" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Show DDL" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Show DDL" }));
    await waitFor(() => expect(scriptMock).toHaveBeenCalledWith("p1", "m1", "s1", expect.objectContaining({
      start_date: "2021-02-03", end_date: "2028-12-30", calendar_type: "standard",
    })));
  });

  it("requires confirmation and records a recovery token only after unregister succeeds", async () => {
    listMock.mockResolvedValue([{
      id: "fiscal-calendar", table_name: "reporting.dates", dialect: "postgresql", calendar_type: "fiscal",
      fiscal_year_start_month: 7, date_column: "day_key", year_column: "fy",
    }]);
    deleteMock.mockRejectedValueOnce({ response: { data: { detail: "Remove the Calendar hierarchy first." } } });
    const user = userEvent.setup();
    renderDialog(new QueryClient());
    const unregister = () => screen.findByRole("button", { name: "Unregister reporting.dates" });
    expect(await screen.findByText("Fiscal")).toBeVisible();
    await user.click(await unregister());
    let confirmation = within(await screen.findByRole("dialog", { name: "Unregister calendar?" }));
    await user.click(confirmation.getByRole("button", { name: "Cancel" }));
    expect(deleteMock).not.toHaveBeenCalled();

    await user.click(await unregister());
    confirmation = within(await screen.findByRole("dialog", { name: "Unregister calendar?" }));
    await user.click(confirmation.getByRole("button", { name: "Delete" }));
    expect(await screen.findByText("Remove the Calendar hierarchy first.")).toBeVisible();
    expect(recordDeleteMock).not.toHaveBeenCalled();
    await user.click(confirmation.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(recordDeleteMock).toHaveBeenCalledWith(
      null, "calendar", "fiscal-calendar", { __source_id: "s1", __recovery_token: "removed-calendar" },
    ));
  });

it("asks for a new table name when the source refuses the drop and generates under it", async () => {
  // Bug-13236 (owner 2026-11-07): an account that cannot drop the existing
  // table is offered <table>_<4 hex>; the existing table is left unchanged.
  autoCreateMock.mockRejectedValueOnce({ response: { data: { detail: {
    code: "CALENDAR_DROP_NOT_PERMITTED",
    table_name: "reporting.dates",
    suggested_table_name: "reporting.dates_3f9a",
    message: "The source account may not drop 'reporting.dates'.",
  } } } });
  const user = userEvent.setup();
  renderDialog(new QueryClient({ defaultOptions: { mutations: { retry: false } } }));
  await user.click(screen.getByRole("tab", { name: "Generate new" }));
  await user.clear(screen.getByLabelText("Physical table name"));
  await user.type(screen.getByLabelText("Physical table name"), "reporting.dates");
  await user.type(screen.getByLabelText(/Calendar name in this model/), "report_dates");
  await user.click(screen.getByRole("button", { name: "Generate" }));
  const title = await screen.findByText("Generate under a new table name?");
  const prompt = title.closest('[role="dialog"]') as HTMLElement;
  expect(within(prompt).getByText(/reporting\.dates/)).toHaveTextContent(/left unchanged/);
  const name = within(prompt).getByTestId("calendar-new-table-name") as HTMLInputElement;
  expect(name.value).toBe("reporting.dates_3f9a");
  await user.clear(name);
  await user.type(name, "reporting.dates_v2");
  autoCreateMock.mockResolvedValueOnce({ id: "cal", table_name: "reporting.dates_v2", warnings: [] });
  await user.click(within(prompt).getByRole("button", { name: "Generate" }));
  await waitFor(() => expect(autoCreateMock).toHaveBeenCalledTimes(2));
  expect(autoCreateMock.mock.calls[1][3]).toMatchObject({
    table_name: "reporting.dates_v2", alias: "report_dates", confirm_rebuild: false,
  });


});

it("requires an explicit named generation choice and sends the modeller's names", async () => {
  const user = userEvent.setup();
  renderDialog(new QueryClient({ defaultOptions: { queries: { retry: false } } }));
  expect(autoCreateMock).not.toHaveBeenCalled();
  expect(bindMock).not.toHaveBeenCalled();
  await user.click(screen.getByRole("tab", { name: "Generate new" }));
  expect(screen.getByRole("button", { name: "Generate" })).toBeDisabled();
  await user.clear(screen.getByLabelText("Physical table name"));
  await user.type(screen.getByLabelText("Physical table name"), "reporting.new_dates");
  await user.type(screen.getByLabelText(/Calendar name in this model/), "named_dates");
  await user.type(screen.getByLabelText("Display name (optional)"), "Business dates");
  expect(autoCreateMock).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Generate" }));
  await waitFor(() => expect(autoCreateMock).toHaveBeenCalled());
  expect(autoCreateMock.mock.calls[0][3]).toMatchObject({
    table_name: "reporting.new_dates", alias: "named_dates", display_name: "Business dates",
  });
  expect(bindMock).not.toHaveBeenCalled();
});

});
