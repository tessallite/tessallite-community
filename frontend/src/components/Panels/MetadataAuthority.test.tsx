// Revival plan Lane 9: per-project metadata authority and the "Managed in" note.
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import { modelsApi, projectSettingsApi } from "../../api/client";
import { ManagedInCatalogNote, MetadataAuthorityPanel } from "./MetadataAuthority";

vi.mock("../../api/client", () => ({
  projectSettingsApi: { list: vi.fn(), put: vi.fn() },
  modelsApi: { get: vi.fn() },
}));

const item = (key: string, value: string) => ({
  key, section: "Metadata authority", type: "str", description: "", own_value: value, effective_value: value,
});

function wrap(node: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={en as Record<string, string>}>{node}</I18nContext.Provider>
    </QueryClientProvider>,
  );
}

describe("metadata authority", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (projectSettingsApi.list as ReturnType<typeof vi.fn>).mockResolvedValue([
      item("metadata.authority.description", "collibra"),
      item("metadata.authority.owner", "tessallite"),
      item("metadata.authority.formula", "solidatus"),
      item("metadata.authority.format", "tessallite"),
      item("named_query.max_rows", "100"),
    ]);
    (projectSettingsApi.put as ReturnType<typeof vi.fn>).mockResolvedValue({ status: "ok" });
    (modelsApi.get as ReturnType<typeof vi.fn>).mockResolvedValue({ catalog_import_provenance: [] });
  });

  it("notes a property owned by a catalog and stays silent otherwise", async () => {
    wrap(
      <>
        <ManagedInCatalogNote projectId="p-1" property="description" />
        <ManagedInCatalogNote projectId="p-1" property="formula" />
        <ManagedInCatalogNote projectId="p-1" property="owner" />
      </>,
    );
    expect(await screen.findByText("Managed in Collibra: changes made here are not pushed to Collibra.")).toBeInTheDocument();
    expect(screen.getByTestId("managed-in-formula")).toHaveTextContent("Managed in Solidatus");
    expect(screen.queryByTestId("managed-in-owner")).not.toBeInTheDocument();
  });

  it("shows the owner of each property and saves a change as a project setting", async () => {
    wrap(<MetadataAuthorityPanel projectId="p-1" />);
    const description = await screen.findByRole("combobox", { name: "Description" });
    expect(description).toHaveTextContent("Collibra");
    expect(screen.getByRole("combobox", { name: "Formula" })).toHaveTextContent("Solidatus");
    const user = userEvent.setup();
    await user.click(screen.getByRole("combobox", { name: "Owner" }));
    await user.click(within(screen.getByRole("listbox")).getByText("Collibra"));
    await waitFor(() =>
      expect(projectSettingsApi.put).toHaveBeenCalledWith("p-1", "metadata.authority.owner", "collibra"),
    );
  });

  it("shows each imported description with its source and time, without credentials", async () => {
    (modelsApi.get as ReturnType<typeof vi.fn>).mockResolvedValue({
      catalog_import_provenance: [
        { object_type: "table", object_id: "t1", object_name: "Orders", property: "description", source: "datahub", imported_at: "2026-09-28T10:00:00Z" },
        { object_type: "measure", object_id: "m1", object_name: "orders_amount", property: "description", source: "openmetadata", imported_at: "2026-09-28T11:00:00Z" },
      ],
    });
    wrap(<MetadataAuthorityPanel projectId="p-1" modelId="m-1" />);
    expect(await screen.findByText(/Table Orders · Description · DataHub/)).toBeInTheDocument();
    expect(screen.getByText(/Measure orders_amount · Description · OpenMetadata/)).toBeInTheDocument();
    expect(screen.queryByText(/api token|api url/i)).not.toBeInTheDocument();
    expect(modelsApi.get).toHaveBeenCalledWith("p-1", "m-1");
  });
});
