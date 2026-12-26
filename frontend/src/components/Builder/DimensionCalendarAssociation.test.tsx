import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const { list, checkCoverage } = vi.hoisted(() => ({ list: vi.fn(), checkCoverage: vi.fn() }));
vi.mock("../../api/client", () => ({ calendarApi: { list, coverage: checkCoverage } }));
vi.mock("../../auth/explorerPrivileges", () => ({ canPerform: () => true }));
import DimensionCalendarAssociation from "./DimensionCalendarAssociation";

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}>
    <DimensionCalendarAssociation projectId="project" modelId="model" sourceId="source" visible
      factTableId="fact-id" factDateColumnId="date-id"
      joinedCalendarKeys={[{ calendarId: "calendar-id", columnName: "date_key" }]}
      onCalendarSelect={() => {}} />
  </QueryClientProvider>);
}

describe("calendar catalogue availability", () => {
  beforeEach(() => { list.mockReset(); });
  it("shows a failed load as unavailable, rather than an empty calendar list", async () => {
    list.mockRejectedValue(new Error("unavailable"));
    mount();
    expect((await screen.findByRole("alert")).textContent).toContain("Could not load calendar tables. Try again.");
    expect(screen.queryByText(/No calendar tables on this source/)).toBeNull();
  });
  it("identifies a retail calendar by its reporting pattern when adding a join", async () => {
    list.mockResolvedValue([{ id: "retail", table_name: "sales_dates", calendar_type: "retail_445", retail_week_pattern: "5-4-4" }]);
    mount();
    await userEvent.click(await screen.findByRole("combobox", { name: "Add calendar join" }));
    expect(screen.getByRole("option", { name: "sales_dates (Retail 5-4-4)" })).toBeVisible();
  });
  it("shows the normal empty guidance for a successful empty catalogue", async () => {
    list.mockResolvedValue([]);
    mount();
    expect(await screen.findByText(/No calendar tables on this source/)).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});


it.each([
  { covered: null, warning: "The source timed out.", alert: /Could not check calendar coverage.*The source timed out/ },
  { covered: false, warning: "Some fact keys have no matching calendar date.", alert: /Some fact keys have no matching calendar date/ },
])("shows the coverage warning for the selected model column when covered is $covered", async ({ covered, warning, alert }) => {
  list.mockResolvedValue([{ id: "calendar-id", table_name: "dates", date_column: "date_key" }]);
  checkCoverage.mockResolvedValue({ covered, warning });
  mount();
  await userEvent.click(await screen.findByRole("button", { name: "Check calendar coverage" }));
  expect(await screen.findByText(alert)).toBeVisible();
  expect(checkCoverage).toHaveBeenCalledWith("project", "model", "source", "calendar-id", "fact-id", "date-id");
  expect(screen.queryByText(/covers all fact dates/)).not.toBeInTheDocument();
});
