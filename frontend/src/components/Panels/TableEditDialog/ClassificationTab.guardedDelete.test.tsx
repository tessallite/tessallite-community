import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ConfirmProvider } from "../../Confirm";
import type { ModelTable } from "../../../api/types";

const applyClassification = vi.fn();
const createDimension = vi.fn();
const listDimensions = vi.fn();
const { assertCurrent } = vi.hoisted(() => ({ assertCurrent: vi.fn() }));

vi.mock("../../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../../api/hooks")>(),
  useTargetAvailability: () => ({
    scoped: false, ready: true, contextKey: "unscoped",
    allows: () => true, reason: () => "", assertAvailable: () => {},
    assertCurrent,
  }),
}));

const MEASURES = [
  { id: "meas-1", name: "amount", source_table_id: "tbl-1", source_column_id: "col-1", source_column_name: "amount" },
  { id: "meas-2", name: "quantity", source_table_id: "tbl-1", source_column_id: "col-2", source_column_name: "quantity" },
];

vi.mock("../../../api/client", () => ({
  modelTablesApi: { analyze: vi.fn(), applyClassification: (...args: unknown[]) => applyClassification(...args) },
  tableAttributesApi: {
    list: async () => ["amount", "quantity", "Amount"].map((name, index) => (
      {
        kind: "physical", id: `col-${index + 1}`, table_id: "tbl-1", name, display_name: null,
        description: null, is_hidden: false, is_primary_key: false, data_type: "numeric",
        is_user_defined: false, validated: true, validation_error: null,
      }
    )),
    updateColumn: vi.fn(),
  },
  measuresApi: {
    list: async () => MEASURES,
    create: vi.fn(),
    delete: (...args: unknown[]) => applyClassification(...args),
  },
  dimensionsApi: {
    list: () => listDimensions(),
    create: (...args: unknown[]) => createDimension(...args),
    delete: vi.fn(),
  },
}));

import ClassificationTab from "./ClassificationTab";

const TABLE = {
  id: "tbl-1", model_id: "mdl-1", source_id: "src-1", table_type: "fact",
  physical_name: "fct_sales", alias: "sales", display_name: "Sales",
} as unknown as ModelTable;

// The service answers 409 IMPACT_ACKNOWLEDGEMENT_REQUIRED when other objects
// depend on the measure the column no longer is.
const CONFIRM_FIRST = {
  response: {
    status: 409,
    data: {
      detail: {
        code: "IMPACT_ACKNOWLEDGEMENT_REQUIRED",
        impact: {
          analysis_id: "sha256:reviewed",
          target: { name: "amount" },
          summary: {
            total: 5, hard_break: 0, soft_degrade: 5, cascade_deleted: 0,
            by_object_type: { aggregate: 5 },
          },
        },
        additional_impacts: [{
          analysis_id: "sha256:second",
          target: { name: "quantity" },
          summary: {
            total: 3, hard_break: 0, soft_degrade: 3, cascade_deleted: 0,
            by_object_type: { persona: 3 },
          },
        }],
      },
    },
  },
};

function renderClassification(table = TABLE) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <ConfirmProvider>
        <ClassificationTab projectId="proj-1" modelId="mdl-1" sourceId="src-1" table={table} />
      </ConfirmProvider>
    </QueryClientProvider>,
  );
  return qc;
}

async function reclassifyTheMeasureAsADimension(user: ReturnType<typeof userEvent.setup>) {
  renderClassification();
  for (const name of ["amount", "quantity"]) {
    const row = (await screen.findByText(name)).closest("tr")!;
    await waitFor(() => expect(within(row).getByRole("combobox").textContent).toBe("Measure"));
    await user.click(within(row).getByRole("combobox"));
    await user.click(await screen.findByRole("option", { name: "Dimension" }));
  }
  await user.click(screen.getByRole("button", { name: "Save classification" }));
  await screen.findByText("Aggregates: 5");
  await screen.findByText("Personas: 3");
  expect(applyClassification).toHaveBeenCalledTimes(1);
}

beforeEach(() => {
  listDimensions.mockReset().mockResolvedValue([]);
});

it("uses declared attribute IDs and keeps unsaved roles when the catalogue refreshes", async () => {
  const user = userEvent.setup();
  const qc = renderClassification();
  const role = (name: string) => within(screen.getByText(name, { selector: "td" }).closest("tr")!)
    .getByRole("combobox");
  await waitFor(() => expect(role("amount")).toHaveTextContent("Measure"));
  expect(role("Amount")).toHaveTextContent("None");
  await user.click(role("Amount"));
  await user.click(await screen.findByRole("option", { name: "Dimension" }));

  act(() => qc.setQueryData(["measures", "proj-1", "mdl-1"], [
    { ...MEASURES[0], name: "sales_amount", source_column_name: "legacy_amount_name" },
  ]));
  await waitFor(() => expect(role("quantity")).toHaveTextContent("None"));
  expect(role("amount")).toHaveTextContent("Measure");
  expect(role("Amount")).toHaveTextContent("Dimension");
  expect(screen.getByRole("button", { name: "Save classification" })).toBeEnabled();
});

describe("ClassificationTab: the delete of the field a column no longer is", () => {
  beforeEach(() => {
    assertCurrent.mockReset();
    applyClassification.mockReset();
    createDimension.mockReset().mockResolvedValue({ id: "dim-new" });
  });

  it("shows the impact and repeats the delete with the confirmation", async () => {
    applyClassification.mockRejectedValueOnce(CONFIRM_FIRST).mockResolvedValue({});
    const user = userEvent.setup();
    await reclassifyTheMeasureAsADimension(user);
    await user.click(screen.getByTestId("confirm-action-button"));

    expect(await screen.findByText("Classification saved.")).toBeTruthy();
    expect(applyClassification).toHaveBeenCalledTimes(2);
    expect(applyClassification).toHaveBeenLastCalledWith("proj-1", "mdl-1", "src-1", "tbl-1", [
      {attribute_id: "col-1", attribute_source: "physical_column", role: "dimension", name: "amount", display_name: "Amount"},
      {attribute_id: "col-2", attribute_source: "physical_column", role: "dimension", name: "quantity", display_name: "Quantity"},
    ], { impactAnalysisIds: ["sha256:reviewed", "sha256:second"] });
    expect(createDimension).not.toHaveBeenCalled();
  });

  it("stops the save and says why when the delete is not confirmed", async () => {
    applyClassification.mockRejectedValueOnce(CONFIRM_FIRST);
    const user = userEvent.setup();
    await reclassifyTheMeasureAsADimension(user);
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(await screen.findByText(/a delete it needs was not confirmed/)).toBeTruthy();
    expect(applyClassification).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Classification saved.")).toBeNull();
    expect(createDimension).not.toHaveBeenCalled();
  });

  it("rechecks the captured scope before a confirmed retry", async () => {
    applyClassification.mockRejectedValueOnce(CONFIRM_FIRST);
    const user = userEvent.setup();
    await reclassifyTheMeasureAsADimension(user);
    assertCurrent.mockImplementation(() => {
      throw new Error("Working scope changed; reload");
    });
    await user.click(screen.getByTestId("confirm-action-button"));

    expect(await screen.findByText("Working scope changed; reload")).toBeTruthy();
    expect(applyClassification).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Classification saved.")).toBeNull();
    expect(createDimension).not.toHaveBeenCalled();
  });

  it("previews and submits a valid name when a long alias qualifies a shared column", async () => {
    listDimensions.mockResolvedValue([
      { id: "dim-other", name: "amount", source_table_id: "tbl-other", source_column_name: "amount" },
    ]);
    applyClassification.mockResolvedValue({});
    const user = userEvent.setup();
    renderClassification({ ...TABLE, alias: "s".repeat(255) });

    const row = (await screen.findByText("amount")).closest("tr")!;
    const role = within(row).getByRole("combobox");
    await waitFor(() => expect(role.textContent).toBe("Measure"));
    await user.click(role);
    await user.click(await screen.findByRole("option", { name: "Dimension" }));
    await user.click(screen.getByRole("button", { name: "Save classification" }));

    const dialog = await screen.findByRole("dialog", { name: "Confirm attribute names before saving" });
    const suggested = "s".repeat(253) + "_a";
    expect(within(dialog).getByRole("textbox")).toHaveValue(suggested);
    await user.click(within(dialog).getByRole("button", { name: "Apply renames" }));

    expect(await screen.findByText("Classification saved.")).toBeTruthy();
    expect(applyClassification.mock.calls[0][4]).toEqual([
      expect.objectContaining({ attribute_id: "col-1", role: "dimension", name: suggested }),
    ]);
  });
});
