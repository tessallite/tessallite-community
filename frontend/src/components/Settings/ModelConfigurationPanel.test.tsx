/**
 * The settings form shows what the service stores: a cleared override leaves
 * an empty field, and a group is selected by its stable id, not its label.
 * Covers Bug-14344.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const store = vi.hoisted(() => ({ own: null as unknown }));

vi.mock("../../api/client", () => ({
  modelSettingsApi: {
    list: async () => ({
      model_id: "m1",
      items: [
        {
          key: "locale.currency", section: "Renamed group", type: "str", description: "",
          own_value: store.own, effective_value: store.own ?? "USD",
          label: "Currency", ui_group: "Renamed group", ui_group_id: "regional", ui_control: "text",
        },
        {
          key: "aggregates.enabled", section: "Regional settings", type: "str", description: "",
          own_value: null, effective_value: "x",
          label: "Not regional", ui_group: "Regional settings", ui_group_id: "aggregates", ui_control: "text",
        },
      ],
    }),
    put: async (_p: string, _m: string | undefined, _key: string, value: unknown) => {
      store.own = value;
      return {};
    },
  },
}));

import ModelConfigurationPanel from "./ModelConfigurationPanel";

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ModelConfigurationPanel projectId="p1" modelId="m1" group="regional" />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  store.own = "EUR";
});

describe("ModelConfigurationPanel", () => {
  it("selects the group by its id whatever its label says", async () => {
    renderPanel();
    expect(await screen.findByText("Currency")).toBeInTheDocument();
    expect(screen.queryByText("Not regional")).toBeNull();
  });

  it("shows an empty field once an override is cleared", async () => {
    renderPanel();
    expect(await screen.findByDisplayValue("EUR")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Clear" }));
    await waitFor(() => expect(screen.queryByDisplayValue("EUR")).toBeNull());
    expect(screen.getByRole("textbox")).toHaveValue("");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });
});
