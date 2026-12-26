import { expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cubeImportApi } from "../../../api/importExportApi";
import CubeImportPanel from "./CubeImportPanel";

vi.mock("../../../api/importExportApi", () => ({
  cubeImportApi: { importCube: vi.fn() },
}));

vi.mock("../../../api/hooks", () => ({
  useConnections: () => ({ data: [] }),
}));

const rejectedImport = {
  models_parsed: 0,
  models_created: 0,
  model_names: [],
  warnings: [{
    code: "cube.sql_cube_skipped",
    severity: "error" as const,
    source: "cube",
    element: "Revenue",
    action: "review",
    params: { cube: "Revenue" },
    detail: "Cube 'Revenue' was skipped because its custom SQL cannot be imported.",
  }],
  bundle: {},
};

async function previewFile() {
  const queryClient = new QueryClient();
  const { container } = render(
    <QueryClientProvider client={queryClient}>
      <CubeImportPanel projectId="project" />
    </QueryClientProvider>,
  );
  const file = new File(["cubes:\n  - name: Revenue\n    sql: SELECT total FROM sales\n"], "revenue.yml", {
    type: "text/yaml",
  });
  await userEvent.upload(container.querySelector<HTMLInputElement>('input[type="file"]')!, file);
  await userEvent.click(screen.getByRole("button", { name: /preview/i }));
}

it("keeps confirmation disabled and explains why every cube was skipped", async () => {
  vi.mocked(cubeImportApi.importCube).mockResolvedValueOnce(rejectedImport);
  await previewFile();

  expect(await screen.findByText("This file contains no Cube models that can be imported.")).toBeVisible();
  expect(screen.getByText(rejectedImport.warnings[0].detail)).toBeVisible();
  expect(screen.getByRole("button", { name: /^import$/i })).toBeDisabled();
});

it("reports a rejected confirmation and keeps the import warnings visible", async () => {
  vi.mocked(cubeImportApi.importCube)
    .mockResolvedValueOnce({ ...rejectedImport, models_parsed: 1, model_names: ["Revenue"], warnings: [] })
    .mockResolvedValueOnce(rejectedImport);
  await previewFile();
  await screen.findByText("Revenue");
  await userEvent.click(screen.getByRole("button", { name: /^import$/i }));

  expect(await screen.findByText("No Cube models were imported.")).toBeVisible();
  expect(screen.getByText(rejectedImport.warnings[0].detail)).toBeVisible();
  expect(screen.queryByText(/Imported 0 models/)).not.toBeInTheDocument();
});
