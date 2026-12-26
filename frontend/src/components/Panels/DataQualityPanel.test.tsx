import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import panels from "../../i18n/en/panels.json";
import { ConfirmProvider } from "../Confirm";
import { useBuilderStore } from "../../store/builderStore";
import { dataQualityApi, dimensionsApi, modelTablesApi } from "../../api/client";
import type { DataQualityRule } from "../../api/types";

const createMock = vi.fn();
const listMock = vi.fn();
let canAuthor: boolean;

vi.mock("../../api/client", () => ({
  authApi: { me: vi.fn(async () => ({ id: "author" })) },
  modelsApi: {
    get: vi.fn(async (_p: string, id: string) => ({ id, deployed_version_id: "v1", caller_can_author: canAuthor })),
  },
  dimensionsApi: { list: vi.fn(async () => [{ id: "dim-123", name: "Order email" }]) },
  measuresApi: { list: vi.fn(async () => [{ id: "measure-123", name: "Order amount" }]) },
  modelTablesApi: {
    listWithAttributes: vi.fn(async (_p: string, id: string) => id === "model-1" ? [{
      table: { alias: "Orders" },
      attributes: [
        { id: "col-123", name: "email", display_name: "Customer email", kind: "physical" },
        { id: "attr-123", name: "Email domain", kind: "user_defined" },
      ],
    }] : []),
  },
  personasApi: { list: vi.fn(async () => []) },
  factGroupsApi: { list: vi.fn(async () => []) },
  fieldCompatibilityApi: { surface: vi.fn(async () => { throw new Error("No scoped fixture requested"); }) },

  dataQualityApi: {
    list: (...args: unknown[]) => listMock(...args),
    create: (...args: unknown[]) => createMock(...args),
    update: vi.fn(),
    delete: vi.fn(),
    clearViolations: vi.fn(),
    listViolations: vi.fn(),
  },
}));

import DataQualityPanel from "./DataQualityPanel";

const failingRule: Partial<DataQualityRule> = {
  id: "rule-1", name: "Required email", model_id: "model-1",
  target_type: "column", target_id: "col-123", rule_type: "not_null",
  severity: "warn", is_enabled: true, last_checked_at: "2026-01-01T12:00:00Z",
  last_violation_count: 2, last_check_error: null,
};

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ConfirmProvider>
        <MemoryRouter initialEntries={["/p/proj-1/m/model-1"]}>
          <Routes>
            <Route path="/p/:projectId/m/:modelId" element={<DataQualityPanel />} />
          </Routes>
        </MemoryRouter>
      </ConfirmProvider>
    </QueryClientProvider>,
  );
}

async function openDialogAndFillMinimalForm(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole("button", { name: "Add Rule" }));
  await user.type(screen.getByLabelText("Rule Name"), "unique_email");
  const picker = screen.getByRole("combobox", { name: "Field" });
  await waitFor(() => expect(picker).not.toHaveAttribute("aria-disabled", "true"));
  await user.click(picker);
  expect(screen.queryByRole("option", { name: "Email domain" })).not.toBeInTheDocument();
  await user.click(await screen.findByRole("option", { name: "Orders · Customer email" }));
}

describe("Data quality authoring and results", () => {
  beforeEach(() => {
    useBuilderStore.getState().reset();
    useBuilderStore.getState().setReadOnly(false);
    canAuthor = true;
    createMock.mockReset();
    listMock.mockReset().mockResolvedValue([]);
    vi.mocked(modelTablesApi.listWithAttributes).mockClear();
    vi.mocked(dataQualityApi.update).mockReset();
    vi.mocked(dataQualityApi.delete).mockReset();
    vi.mocked(dataQualityApi.clearViolations).mockReset();
    vi.mocked(dataQualityApi.listViolations).mockReset();
  });

  it("switches between row and total examples without replacing authored SQL", async () => {
    renderPanel();
    const user = userEvent.setup();
    await openDialogAndFillMinimalForm(user);
    await user.click(screen.getByLabelText("Rule Type"));
    await user.click(await screen.findByRole("option", { name: "Custom SQL" }));
    const sql = screen.getByRole("textbox", { name: /SQL Expression/ });
    expect(sql).toHaveAttribute("placeholder", panels["dataQuality.formPlaceholderCustomSql"]);
    await user.type(sql, "SELECT 0");
    for (const type of ["Measure", "Dimension"]) {
      await user.click(screen.getByRole("combobox", { name: "Target Type" }));
      await user.click(await screen.findByRole("option", { name: type }));
      expect(sql).toHaveAttribute("placeholder", type === "Measure"
        ? panels["dataQuality.formPlaceholderMeasureSql"] : panels["dataQuality.formPlaceholderCustomSql"]);
      expect(sql).toHaveValue("SELECT 0");
    }
  });

  it.each([
    { min: "0", max: "10.25", expected: { min: 0, max: 10.25 } },
    { min: "9007199254740993", max: "", expected: { min: "9007199254740993" } },
    { min: "", max: "0.1234567890123456789", expected: { max: "0.1234567890123456789" } },
  ])("sends range bounds without rounding or replacing omissions with zero ($min to $max)", async ({ min, max, expected }) => {
    createMock.mockResolvedValue({ id: "checked-rule", last_violation_count: 1 });
    renderPanel();
    const user = userEvent.setup();
    await openDialogAndFillMinimalForm(user);
    await user.click(screen.getByLabelText("Rule Type"));
    await user.click(await screen.findByRole("option", { name: "Range" }));
    if (min) await user.type(screen.getByLabelText("Minimum"), min);
    if (max) await user.type(screen.getByLabelText("Maximum"), max);
    await user.click(screen.getByText("Create Rule"));
    await waitFor(() => expect(createMock).toHaveBeenCalled());
    expect(createMock.mock.calls[0][2].rule_config).toEqual(expected);
  });

  it("uses a model field's name in the list and submits the selected field identity", async () => {
    listMock.mockResolvedValue([failingRule]);
    createMock.mockResolvedValue({});
    renderPanel();
    const user = userEvent.setup();
    const rule = await screen.findByRole("row", { name: /Required email/ });
    expect(await within(rule).findByText("Orders · Customer email")).toBeInTheDocument();
    expect(modelTablesApi.listWithAttributes).toHaveBeenCalledWith("proj-1", "model-1");
    await openDialogAndFillMinimalForm(user);
    await user.click(screen.getByRole("combobox", { name: "Target Type" }));
    await user.click(await screen.findByRole("option", { name: "Measure" }));
    expect(screen.getByRole("button", { name: "Create Rule" })).toBeDisabled();
    await user.click(screen.getByRole("combobox", { name: "Field" }));
    expect(screen.queryByRole("option", { name: "Orders · Customer email" })).not.toBeInTheDocument();
    await user.click(await screen.findByRole("option", { name: "Order amount" }));
    await user.click(screen.getByRole("button", { name: "Create Rule" }));
    await waitFor(() => expect(createMock).toHaveBeenCalledWith("proj-1", "model-1", expect.objectContaining({
      target_id: "measure-123", target_type: "measure",
    })));
  });

  it.each([
    { outcome: "failed", error: true, expected: "Could not load model fields." },
    { outcome: "empty", error: false, expected: "Field unavailable" },
  ])("keeps the rule visible when its field catalogue is $outcome", async ({ error, expected }) => {
    listMock.mockResolvedValue([{ ...failingRule, target_type: "dimension", target_id: "dim-123" }]);
    let settleCatalogue!: () => void;
    vi.mocked(dimensionsApi.list).mockImplementationOnce(() => new Promise((resolve, reject) => {
      settleCatalogue = error ? () => reject({ message: "Network Error" }) : () => resolve([]);
    }));
    renderPanel();
    const rule = await screen.findByRole("row", { name: /Required email/ });
    expect(within(rule).getByText("Loading model fields…")).toBeInTheDocument();

    settleCatalogue();
    expect(await within(rule).findByText(expected)).toBeInTheDocument();
    if (error) expect(within(rule).queryByText("Field unavailable")).not.toBeInTheDocument();
  });

  it("renders the server's create refusal", async () => {
    const SERVER_MESSAGE = "A rule named \"unique_email\" already exists for this target.";
    createMock.mockRejectedValue({
      response: { status: 422, data: { detail: SERVER_MESSAGE } },
    });
    renderPanel();
    const user = userEvent.setup();
    await waitFor(() => expect(listMock).toHaveBeenCalled());

    await openDialogAndFillMinimalForm(user);
    await user.click(screen.getByText("Create Rule"));

    await waitFor(() => expect(createMock).toHaveBeenCalled());
    expect(await screen.findByText(SERVER_MESSAGE)).toBeTruthy();
    expect(screen.queryByText("Failed to create rule. Please check your input.")).toBeNull();
  });

  it("falls back to the fixed sentence when the failure carries no server detail", async () => {
    createMock.mockRejectedValue({ message: "Network Error" });
    renderPanel();
    const user = userEvent.setup();
    await waitFor(() => expect(listMock).toHaveBeenCalled());

    await openDialogAndFillMinimalForm(user);
    await user.click(screen.getByText("Create Rule"));

    await waitFor(() => expect(createMock).toHaveBeenCalled());
    expect(
      await screen.findByText("Failed to create rule. Please check your input."),
    ).toBeTruthy();
  });

  it("distinguishes failed, unchecked, withheld and passing results", async () => {
    listMock.mockResolvedValue([
      { ...failingRule, name: "Unavailable source", last_violation_count: null, last_check_error: "The query service could not be reached." },
      { ...failingRule, id: "unchecked", name: "Edited rule", last_checked_at: null, last_violation_count: null },
      { ...failingRule, id: "withheld", name: "Restricted result", last_violation_count: null },
      { ...failingRule, id: "passing", name: "No missing email", last_violation_count: 0 },
    ]);
    renderPanel();
    const unavailable = await screen.findByRole("row", { name: /Unavailable source/ });
    expect(within(unavailable).getByText("Could not run")).toBeInTheDocument();
    expect(within(unavailable).getByText("The query service could not be reached.")).toBeInTheDocument();
    expect(within(screen.getByRole("row", { name: /Edited rule/ })).getByText("Not checked")).toBeInTheDocument();
    expect(within(screen.getByRole("row", { name: /Restricted result/ })).getByText("Result unavailable")).toBeInTheDocument();
    expect(within(screen.getByRole("row", { name: /No missing email/ })).getByText("0")).toBeInTheDocument();
  });

  it("keeps history read-only for viewers without loading the physical catalogue", async () => {
    canAuthor = false;
    listMock.mockResolvedValue([failingRule]);
    renderPanel();
    const rule = await screen.findByRole("row", { name: /Required email/ });
    expect(await within(rule).findByText("Field unavailable")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "View violation history" })).toBeInTheDocument();
    for (const name of ["Add Rule", "Disable rule", "Clear violation history", "Delete rule"]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
    expect(modelTablesApi.listWithAttributes).not.toHaveBeenCalled();
  });

  it("shows a failed list load", async () => {
    listMock.mockRejectedValue({ message: "Network Error" });
    renderPanel();
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load data quality rules.");
    expect(screen.queryByText("No data quality rules defined.")).not.toBeInTheDocument();
  });

  it("shows a history failure and allows the modeller to reopen and load the history", async () => {
    listMock.mockResolvedValue([failingRule]);
    vi.mocked(dataQualityApi.listViolations)
      .mockRejectedValueOnce({ message: "Network Error" })
      .mockResolvedValueOnce([{
        id: "history-1", rule_id: "rule-1", detected_at: "2026-01-01T12:00:00Z",
        violation_count: 2, aggregate_id: null, sample_values: { values: ["sample-value"] },
      }]);
    renderPanel();
    const user = userEvent.setup();
    const history = await screen.findByRole("button", { name: "View violation history" });
    await user.click(history);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load violation history.");
    expect(screen.queryByText("No violation history is available for this rule.")).not.toBeInTheDocument();
    await user.click(history);
    await user.click(history);
    expect(await screen.findByText("sample-value")).toBeInTheDocument();
  });

  it.each([
    { name: "Disable rule", enabled: true, method: "update" },
    { name: "Enable rule", enabled: false, method: "update" },
    { name: "Clear violation history", enabled: true, method: "clearViolations" },
    { name: "Delete rule", enabled: true, method: "delete" },
  ] as const)("shows a refusal when the modeller selects $name", async ({ name, enabled, method }) => {
    listMock.mockResolvedValue([{ ...failingRule, is_enabled: enabled }]);
    const refusal = { response: { status: 403, data: { detail: "Model authoring access was revoked." } } };
    vi.mocked(dataQualityApi[method]).mockRejectedValue(refusal);
    renderPanel();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name }));
    if (method === "delete") {
      const dialog = await screen.findByRole("dialog");
      await user.click(within(dialog).getByRole("button", { name: "Delete" }));
    }
    expect(await screen.findByRole("alert")).toHaveTextContent("Model authoring access was revoked.");
    expect(screen.getByText("Required email")).toBeInTheDocument();
  });
});
