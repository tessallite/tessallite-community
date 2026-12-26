import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { I18nContext } from "../../../i18n";
import en from "../../../i18n";
import { useBuilderStore } from "../../../store/builderStore";

const dimensionsListMock = vi.fn();
const measuresListMock = vi.fn();
const hierarchiesListMock = vi.fn();

vi.mock("../../../api/client", () => ({
  authApi: { me: vi.fn().mockResolvedValue({ id: "viewer-1" }) },
  modelsApi: {
    get: vi.fn().mockResolvedValue({
      id: "model-1",
      slug: "modely",
      deployed_version_id: "v1",
      caller_can_author: false,
    }),
  },
  personasApi: {
    list: vi.fn().mockResolvedValue([
      { id: "p-sales", name: "Sales Viewer", automatic_selection_allowed: false },
      { id: "p-finance", name: "Finance Viewer", automatic_selection_allowed: false },
    ]),
  },
  factGroupsApi: { list: vi.fn().mockResolvedValue([]) },
  dimensionsApi: { list: (...args: unknown[]) => dimensionsListMock(...args) },
  measuresApi: { list: (...args: unknown[]) => measuresListMock(...args) },
  hierarchiesApi: { list: (...args: unknown[]) => hierarchiesListMock(...args) },
}));

import PublishedModelFields from "./PublishedModelFields";

function renderFields() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={en}>
        <MemoryRouter initialEntries={["/projects/proj-1/models/model-1"]}>
          <Routes>
            <Route path="/projects/:projectId/models/:modelId" element={<PublishedModelFields />} />
          </Routes>
        </MemoryRouter>
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
}

describe("PublishedModelFields viewer persona selection", () => {
  beforeEach(() => {
    useBuilderStore.getState().reset();
    dimensionsListMock.mockReset().mockImplementation(async (_p, _m, _s, scope) => {
      if (!scope?.personaId) {
        throw { response: { status: 403, data: { detail: "You have multiple personas assigned — please select one" } } };
      }
      return scope.personaId === "p-sales"
        ? [{ id: "d-region", name: "region", display_name: "Region", description: "Sales region" }]
        : [{ id: "d-center", name: "cost_center", display_name: "Cost Center", description: "Finance center" }];
    });
    measuresListMock.mockReset().mockImplementation(async (_p, _m, _s, scope) => {
      if (!scope?.personaId) {
        throw { response: { status: 403, data: { detail: "You have multiple personas assigned — please select one" } } };
      }
      return scope.personaId === "p-sales"
        ? [{ id: "m-rev", name: "revenue", display_name: "Revenue", description: "Sales revenue" }]
        : [{ id: "m-cost", name: "cost", display_name: "Cost", description: "Operating cost" }];
    });
    hierarchiesListMock.mockReset().mockImplementation(async (_p, _m, scope) => {
      if (!scope?.personaId) {
        throw { response: { status: 403, data: { detail: "You have multiple personas assigned — please select one" } } };
      }
      return [];
    });
  });

  it("lets a viewer with several personas pick one before loading scoped catalogue fields", async () => {
    const user = userEvent.setup();
    renderFields();

    const picker = await screen.findByRole("combobox");
    await waitFor(() => expect(picker).not.toHaveAttribute("aria-disabled", "true"));
    expect(dimensionsListMock).not.toHaveBeenCalled();
    expect(measuresListMock).not.toHaveBeenCalled();
    expect(hierarchiesListMock).not.toHaveBeenCalled();

    await user.click(picker);
    await user.click(await screen.findByRole("option", { name: "Sales Viewer" }));

    expect(await screen.findByText("Region")).toBeInTheDocument();
    expect(await screen.findByText("Revenue")).toBeInTheDocument();
    expect(screen.queryByText("Cost")).toBeNull();

    await user.click(picker);
    await user.click(await screen.findByRole("option", { name: "Finance Viewer" }));

    expect(await screen.findByText("Cost Center")).toBeInTheDocument();
    expect(await screen.findByText("Cost")).toBeInTheDocument();
    expect(screen.queryByText("Revenue")).toBeNull();
  });
});
