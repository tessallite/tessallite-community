import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";

import { yamlExportApi } from "../../../api/importExportApi";
import YamlImportPanel from "./YamlImportPanel";

vi.mock("../../../api/importExportApi", () => ({
  yamlExportApi: { importProject: vi.fn() },
}));

vi.mock("../../../api/hooks", () => ({
  useConnections: () => ({ data: [{ id: "reporting", display_name: "Reporting" }] }),
}));

it("binds to the chosen connection and shows the loss declared by the file", async () => {
  const loss = "Row filtering rules were not exported.";
  vi.mocked(yamlExportApi.importProject).mockResolvedValueOnce({
    models_parsed: 1,
    models_created: 1,
    model_names: ["sales"],
    warnings: [{
      code: "yaml_import.declared_loss",
      severity: "warning",
      source: "yaml_import",
      element: "sales",
      action: "review",
      params: { model: "sales", loss },
      detail: loss,
    }],
  });
  const queryClient = new QueryClient();
  const { container } = render(
    <QueryClientProvider client={queryClient}>
      <YamlImportPanel projectId="project" />
    </QueryClientProvider>,
  );
  const file = new File(["archive"], "sales.zip", { type: "application/zip" });
  await userEvent.upload(container.querySelector<HTMLInputElement>('input[type="file"]')!, file);
  await userEvent.click(screen.getByRole("combobox"));
  await userEvent.click(screen.getByRole("option", { name: "Reporting" }));
  await userEvent.click(screen.getByRole("button", { name: /^import$/i }));

  const warning = await screen.findByText(`Model 'sales': ${loss}`);
  expect(warning.closest('[role="alert"]')).toHaveAttribute("data-severity", "warning");
  expect(yamlExportApi.importProject).toHaveBeenCalledWith("project", file, "reporting");
});
