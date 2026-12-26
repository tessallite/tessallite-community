import { expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import en, { I18nContext, loadLocale } from "../../../i18n";
import { catalogImportApi } from "../../../api/importExportApi";
import CatalogImportPanel from "./CatalogImportPanel";

vi.mock("../../../api/importExportApi", () => ({
  catalogImportApi: { importCatalog: vi.fn() },
}));

async function runImport(
  response: {
    models_created: number;
    tables_imported: number;
    measures_imported: number;
    dimensions_imported: number;
  },
  messages: Record<string, string> = en,
) {
  vi.mocked(catalogImportApi.importCatalog).mockResolvedValueOnce({
    ...response,
    model_names: ["Sales"],
    warnings: [],
  });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const user = userEvent.setup();
  const view = render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={messages}>
        <CatalogImportPanel projectId="project-1" />
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
  await user.type(
    screen.getByLabelText(messages["importDialog.catalogApiUrl"] ?? en["importDialog.catalogApiUrl"]),
    "https://catalog.example.com",
  );
  await user.type(
    screen.getByLabelText(messages["importDialog.catalogApiToken"] ?? en["importDialog.catalogApiToken"]),
    "secret-token",
  );
  await user.click(
    screen.getByRole("button", { name: messages["importDialog.importButton"] ?? en["importDialog.importButton"] }),
  );
  return view;
}

it("pluralizes each catalogue import count independently for all-singular and mixed outcomes", async () => {
  const first = await runImport({
    models_created: 1,
    tables_imported: 1,
    measures_imported: 1,
    dimensions_imported: 1,
  });
  expect(
    await screen.findByText("Imported 1 model with 1 table, 1 measure, and 1 dimension."),
  ).toBeInTheDocument();
  first.unmount();

  const second = await runImport({
    models_created: 2,
    tables_imported: 1,
    measures_imported: 0,
    dimensions_imported: 3,
  });
  expect(
    await screen.findByText("Imported 2 models with 1 table, 0 measures, and 3 dimensions."),
  ).toBeInTheDocument();
  second.unmount();
});

it("preserves localized catalogue import summary with independent counts in a preview locale", async () => {
  const deMessages = await loadLocale("de");
  const view = await runImport(
    {
      models_created: 1,
      tables_imported: 2,
      measures_imported: 1,
      dimensions_imported: 3,
    },
    deMessages,
  );
  const summary = await screen.findByText(
    "1 Modell mit 2 Tabellen, 1 Measure und 3 Dimensionen importiert.",
  );
  expect(summary).toBeInTheDocument();
  expect(summary.textContent).not.toContain("{{");
  view.unmount();
});

it("shows the catalog response error so the administrator can correct the import", async () => {
  const user = userEvent.setup();
  const detail = "DataHub returned an invalid catalog response";
  vi.mocked(catalogImportApi.importCatalog).mockRejectedValueOnce({
    message: "Request failed with status code 502",
    response: { data: { detail } },
  });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <CatalogImportPanel projectId="project" />
    </QueryClientProvider>,
  );
  await user.type(screen.getByLabelText("Catalog API URL"), "https://catalog.example");
  await user.type(screen.getByLabelText("API token"), "token");
  const name = screen.getByLabelText("Model name (optional)");
  await user.click(name);
  await user.paste("x".repeat(256));
  expect(name).toHaveValue("x".repeat(255));
  await user.click(screen.getByRole("button", { name: "Import" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(detail);
  expect(screen.getByRole("button", { name: "Import" })).toBeEnabled();
});
