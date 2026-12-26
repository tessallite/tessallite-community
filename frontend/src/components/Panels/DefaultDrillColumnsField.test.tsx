import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import en, { I18nContext } from "../../i18n";
import DefaultDrillColumnsField from "./DefaultDrillColumnsField";

// The model's default drill-through columns: shown from the model, saved in
// the modeller's order through the model update.

const api = vi.hoisted(() => ({ update: vi.fn() }));
const model = vi.hoisted(() => ({ saved: null as string[] | null }));

vi.mock("../../api/client", () => ({ modelsApi: { update: api.update } }));
vi.mock("../../api/hooks", () => ({
  useModel: () => ({ data: { id: "m1", default_drill_dimension_ids: model.saved }, isLoading: false }),
  useDimensions: () => ({
    data: [
      { id: "d-region", name: "region", display_name: "Region" },
      { id: "d-channel", name: "channel", display_name: "Channel" },
      { id: "d-city", name: "city", display_name: "City" },
    ],
    isLoading: false,
  }),
}));

function renderField() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <I18nContext.Provider value={en}>
        <DefaultDrillColumnsField projectId="p1" modelId="m1" />
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
}

describe("DefaultDrillColumnsField", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.update.mockResolvedValue({});
    model.saved = null;
  });

  it("shows the saved default and has nothing to save until it changes", () => {
    model.saved = ["d-city", "d-region"];
    renderField();
    expect(screen.getByText("City")).toBeInTheDocument();
    expect(screen.getByText("Region")).toBeInTheDocument();
    expect(screen.queryByText("Channel")).toBeNull();
    expect(screen.getByRole("button", { name: "Save default" })).toBeDisabled();
  });

  it("saves the chosen dimensions in the order they were chosen", async () => {
    renderField();
    const box = screen.getByRole("combobox", { name: "Default drill-through columns" });
    await userEvent.click(box);
    await userEvent.click(await screen.findByRole("option", { name: "Channel" }));
    await userEvent.click(box);
    await userEvent.click(await screen.findByRole("option", { name: "Region" }));
    await userEvent.click(screen.getByRole("button", { name: "Save default" }));
    await waitFor(() => expect(api.update).toHaveBeenCalledTimes(1));
    expect(api.update).toHaveBeenCalledWith("p1", "m1", {
      default_drill_dimension_ids: ["d-channel", "d-region"],
    });
  });
});
