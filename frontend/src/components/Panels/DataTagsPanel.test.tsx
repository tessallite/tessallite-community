import en, { I18nContext, loadLocale } from "../../i18n";
import { withoutMarks } from "../../i18n/bidi";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ConfirmProvider } from "../Confirm";

const listMock = vi.fn();
const useSourcesMock = vi.fn();
const useAllModelTablesMock = vi.fn();
const createMock = vi.fn();
const updateMock = vi.fn();
const deleteMock = vi.fn();
const tableAttributesListMock = vi.fn();
let callerCanAuthor = true;

vi.mock("../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/hooks")>(),
  useSources: (...args: unknown[]) => useSourcesMock(...args),
  useAllModelTables: (...args: unknown[]) => useAllModelTablesMock(...args),
}));

vi.mock("../../api/client", () => ({
  authApi: { me: vi.fn(async () => ({ id: "author" })) },
  modelsApi: { get: vi.fn(async (_p: string, id: string) => ({ id, deployed_version_id: "v1", caller_can_author: callerCanAuthor })) },
  personasApi: { list: vi.fn(async () => []) },
  factGroupsApi: { list: vi.fn(async () => []) },
  fieldCompatibilityApi: { surface: vi.fn(async () => { throw new Error("No scoped fixture requested"); }) },

  dataTagsApi: {
    list: (...args: unknown[]) => listMock(...args),
    create: (...args: unknown[]) => createMock(...args),
    update: (...args: unknown[]) => updateMock(...args),
    delete: (...args: unknown[]) => deleteMock(...args),
  },
  tableAttributesApi: {
    list: (...args: unknown[]) => tableAttributesListMock(...args),
  },
}));

import DataTagsPanel from "./DataTagsPanel";

const CUSTOMERS_TABLE = {
  id: "t1",
  model_id: "model-1",
  source_id: "s1",
  table_type: "dim",
  physical_name: "customers_raw",
  alias: "customers",
  display_name: "Customers",
  row_count_estimate: null,
  last_stats_at: null,
  created_at: "2026-04-24T00:00:00Z",
  updated_at: "2026-04-24T00:00:00Z",
};

const EMAIL_ATTR = {
  kind: "physical",
  id: "col-email",
  table_id: "t1",
  name: "email",
  data_type: "varchar",
  is_user_defined: false,
  expression: null,
  validated: null,
  validation_error: null,
};

function renderPanel(readOnly = false, messages = en) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <ConfirmProvider>
        <MemoryRouter initialEntries={["/p/proj-1/m/model-1"]}>
          <Routes>
            <Route
              path="/p/:projectId/m/:modelId"
              element={
                <I18nContext.Provider value={messages}>
                  <DataTagsPanel readOnly={readOnly} />
                </I18nContext.Provider>
              }
            />
          </Routes>
        </MemoryRouter>
      </ConfirmProvider>
    </QueryClientProvider>,
  );
}

describe("DataTagsPanel — column picker (F-008-08)", () => {
  beforeEach(() => {
    callerCanAuthor = true;
    listMock.mockReset().mockResolvedValue([]);
    useSourcesMock.mockReset();
    useAllModelTablesMock.mockReset();
    createMock.mockReset();
    updateMock.mockReset();
    deleteMock.mockReset();
    tableAttributesListMock.mockReset();

    useSourcesMock.mockReturnValue({ data: [{ id: "s1" }], isLoading: false });
    useAllModelTablesMock.mockReturnValue({
      data: [CUSTOMERS_TABLE],
      isLoading: false,
    });
    tableAttributesListMock.mockResolvedValue([EMAIL_ATTR]);
    createMock.mockResolvedValue({});
    updateMock.mockResolvedValue({});
  });

  it.each([
    { sizes: [2, 1], expected: "وسمان (2)، الأعمدة: 3 أعمدة" },
    { sizes: [1, 1, 0], expected: "3 وسوم، الأعمدة: عمودان (2)" },
  ])("counts tags and assigned columns independently for $sizes", async ({ sizes, expected }) => {
    listMock.mockResolvedValue(sizes.map((size, id) => ({
      id: String(id),
      tag_name: `Tag ${id}`,
      columns: Array.from({ length: size }, (_, i) => ({ column_id: `${id}-${i}` })),
    })));
    renderPanel(false, await loadLocale("ar"));
    expect(withoutMarks((await screen.findByRole("alert")).textContent ?? "")).toContain(expected);
  });

  it("can retry a failed tag list and show the recovered empty state", async () => {
    listMock.mockRejectedValueOnce(new Error("Could not reach the server"));
    renderPanel();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/data tags could not be loaded/i);
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(/no data tags/i)).toBeVisible();
  });
  it("keeps the tag list and its requests unavailable to viewers", async () => {
    callerCanAuthor = false;
    renderPanel(true);

    expect(await screen.findByRole("alert")).toHaveTextContent(/modeller access is required/i);
    expect(screen.queryByRole("button", { name: /add tag/i })).toBeNull();
    expect(listMock).not.toHaveBeenCalled();
  });

  it("lets a read-only modeller expand a tag to inspect its columns", async () => {
    listMock.mockResolvedValue([{
      id: "tag-1",
      tag_name: "PII",
      columns: [{ column_id: "col-email", table_name: "customers", column_name: "email" }],
    }]);
    renderPanel(true);

    await userEvent.click(await screen.findByRole("button", { name: "PII" }));
    expect(screen.getByText("customers.email")).toBeVisible();
    expect(screen.queryByRole("button", { name: /add tag|edit|delete/i })).toBeNull();
  });

  it("creates a tag with the ticked columns in column_ids", async () => {
    const user = userEvent.setup();

    renderPanel();

    await user.click(await screen.findByRole("button", { name: /add tag/i }));
    await user.type(screen.getByLabelText(/tag name/i), "PII");

    // Pick the table, then tick the email column.
    await user.click(screen.getByLabelText(/^table$/i));
    await user.click(await screen.findByRole("option", { name: /customers/i }));
    await user.click(await screen.findByRole("checkbox", { name: /email/i }));

    const dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: /^create$/i }));

    await waitFor(() => expect(createMock).toHaveBeenCalledTimes(1));
    expect(createMock).toHaveBeenCalledWith(
      "proj-1",
      "model-1",
      expect.objectContaining({
        tag_name: "PII",
        column_ids: ["col-email"],
      }),
    );
  });

  it.each([true, false])("clearing all assigned columns writes only after confirmation=%s", async (accepted) => {
    const user = userEvent.setup();
    listMock.mockResolvedValue([
      {
        id: "tag-1",
        model_id: "model-1",
        tag_name: "PII",
        description: null,
        created_at: "2026-04-24T00:00:00Z",
        columns: [
          {
            column_id: "col-email",
            table_name: "customers",
            column_name: "email",
          },
        ],
      },
    ]);

    renderPanel();

    await user.click(await screen.findByRole("button", { name: /edit/i }));
    const dialog = await screen.findByRole("dialog");
    // The assigned column shows as a removable chip.
    const chip = within(dialog).getByText("customers.email");
    expect(chip).toBeInTheDocument();
    await user.click(
      within(chip.closest(".MuiChip-root") as HTMLElement).getByTestId(
        "CancelIcon",
      ),
    );

    await user.click(within(dialog).getByRole("button", { name: /update/i }));
    expect(await screen.findByText("Remove all columns from this tag?")).toBeInTheDocument();
    expect(updateMock).not.toHaveBeenCalled();
    if (!accepted) {
      await user.click(screen.getByRole("button", { name: "Cancel" }));
      expect(updateMock).not.toHaveBeenCalled();
      return;
    }
    await user.click(screen.getByTestId("confirm-action-button"));
    await waitFor(() => expect(updateMock).toHaveBeenCalledTimes(1));
    expect(updateMock).toHaveBeenCalledWith("proj-1", "model-1", "tag-1", {
      tag_name: "PII",
      description: null,
      column_ids: [],
    });
  });

  it("retries a protected column removal only after showing who may gain access", async () => {
    const user = userEvent.setup();
    listMock.mockResolvedValue([{
      id: "tag-1",
      tag_name: "PII",
      columns: [
        { column_id: "col-email", table_name: "customers", column_name: "email" },
        { column_id: "col-name", table_name: "customers", column_name: "name" },
      ],
    }]);
    updateMock.mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 409, data: { detail: {
        error_code: "DATA_TAG_CLS_RESTRICTION_DEPENDENTS",
        dependent_personas: ["Finance"],
      } } },
    });
    renderPanel();

    await user.click(await screen.findByRole("button", { name: /edit/i }));
    const dialog = await screen.findByRole("dialog");
    const chip = within(dialog).getByText("customers.email");
    await user.click(within(chip.closest(".MuiChip-root") as HTMLElement).getByTestId("CancelIcon"));
    await user.click(within(dialog).getByRole("button", { name: /update/i }));

    expect(await screen.findByText(/may give these personas access: Finance/i)).toBeVisible();
    expect(updateMock).toHaveBeenCalledTimes(1);
    await user.click(screen.getByTestId("confirm-action-button"));
    await waitFor(() => expect(updateMock).toHaveBeenLastCalledWith(
      "proj-1", "model-1", "tag-1",
      expect.objectContaining({ column_ids: ["col-name"] }),
      true,
    ));
  });

});
