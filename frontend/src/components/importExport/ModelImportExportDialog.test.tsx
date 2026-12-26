import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import ModelImportExportDialog from "./ModelImportExportDialog";

// The format panels own their own requests; this suite covers which formats
// the dialog offers, so each panel is a placeholder.
vi.mock("./panels/ModelImportPanel", () => ({ default: () => null }));
vi.mock("./panels/YamlImportPanel", () => ({ default: () => null }));
vi.mock("./panels/DbtImportPanel", () => ({ default: () => null }));
vi.mock("./panels/CubeImportPanel", () => ({ default: () => null }));
vi.mock("./panels/AtScaleImportPanel", () => ({ default: () => null }));
vi.mock("./panels/CatalogImportPanel", () => ({ default: () => null }));
vi.mock("./panels/ModelExportPanel", () => ({ default: () => null }));
vi.mock("./panels/YamlExportPanel", () => ({ default: () => null }));
vi.mock("./panels/LookMLExportPanel", () => ({ default: () => null }));

async function offeredFormats(tab: "Import" | "Export"): Promise<string[]> {
  render(<ModelImportExportDialog open onClose={() => {}} projectId="p1" projectSlug="sales" />);
  if (tab === "Export") await userEvent.click(screen.getByRole("tab", { name: "Export" }));
  await userEvent.click(screen.getByRole("combobox"));
  const options = within(screen.getByRole("listbox")).getAllByRole("option");
  return options.map((o) => o.textContent ?? "");
}

afterEach(() => {
  localStorage.removeItem("user_role");
});

// Bug-14737: the YAML, dbt, Cube, AtScale and catalog endpoints admit only a
// tenant or system admin, so a modeller is not offered them.
describe("ModelImportExportDialog format choice", () => {
  it("offers a modeller only the formats a modeller may use", async () => {
    localStorage.setItem("user_role", "modeler");
    expect(await offeredFormats("Import")).toEqual(["Tessallite Model (.json)"]);
  });

  it("offers a modeller model and LookML export only", async () => {
    localStorage.setItem("user_role", "modeler");
    expect(await offeredFormats("Export")).toEqual(["Tessallite Model (.json)", "LookML (.zip)"]);
  });

  it("offers a tenant admin every format", async () => {
    localStorage.setItem("user_role", "tenant_admin");
    expect(await offeredFormats("Import")).toHaveLength(6);
  });
});
