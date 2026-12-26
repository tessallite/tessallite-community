import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { queryClient } from "../../api/queryClient";
import LLMConfigurationsPanel from "./LLMConfigurationsPanel";

const create = vi.hoisted(() => vi.fn());
vi.mock("../../api/client", () => ({ llmConfigsApi: { create } }));
vi.mock("../../api/hooks", () => ({ useLLMConfigs: () => ({ data: [] }) }));
vi.mock("../Confirm", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../api/systemDefaults", () => ({ defaultModelNameFor: () => "" }));

afterEach(cleanup);

it("shares the provider budget only after selection and discards the typed key", async () => {
  const user = userEvent.setup();
  render(<QueryClientProvider client={queryClient}>
    <LLMConfigurationsPanel projectId="project" />
  </QueryClientProvider>);
  await user.click(screen.getByRole("button", { name: "Add Config" }));
  await user.type(screen.getByLabelText("Display Name"), "Shared");
  await user.type(screen.getByLabelText("Model Name"), "model");
  const save = screen.getByRole("button", { name: "Save" });
  expect(save).toBeDisabled();
  await user.type(screen.getByLabelText("API Key"), "discard");
  await user.click(screen.getByRole("checkbox", { name: /operator key/i }));
  await user.click(save);
  await waitFor(() => expect(create).toHaveBeenCalledWith("project", expect.objectContaining({
    api_key: "", config: { use_operator: true }, max_tokens: null,
  })));
});
