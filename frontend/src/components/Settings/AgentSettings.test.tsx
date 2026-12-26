import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { agentApi, DEFAULT_AGENT_CONFIG } from "../../api/agentApi";
import { llmConfigsApi } from "../../api/client";
import { ConfirmProvider } from "../Confirm";
import JudgeTab from "./JudgeTab";
import LLMConfigurationsPanel from "./LLMConfigurationsPanel";
import ProjectAgentTabs from "./ProjectAgentTabs";

vi.mock("./WebhookPanel", () => ({ default: () => null }));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function show(panel: ReactNode, client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  render(
    <QueryClientProvider client={client}>
      <ConfirmProvider>{panel}</ConfirmProvider>
    </QueryClientProvider>,
  );
  return userEvent.setup();
}

it("shows daily holds and current history, then confirms each purge scope", async () => {
  vi.spyOn(agentApi, "getConfig").mockResolvedValue(null);
  vi.spyOn(agentApi, "getCost").mockResolvedValue({
    window_days: 1, total_input_tokens: 90, total_output_tokens: 10, estimated_usd: 7,
    per_day: [], today_budget_tokens: 350, today_budget_usd: 0.125,
  });
  vi.spyOn(agentApi, "getConversationStats").mockResolvedValue({ total: 3, oldest_at: null });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const date = "2025-01-01T00:00:00Z";
  const conversation = {
    project_id: "p", title: null, started_at: date, last_active_at: date, deleted_at: null,
    persona_id: null, pinned_model_id: null, caller_kind: "user", caller_ref: "user-1",
  };
  const history = ["old", "recent", "pinned"].map((id) => ({
    ...conversation, id, pinned_at: id === "pinned" ? date : null,
  }));
  const list = vi.spyOn(agentApi, "listConversations").mockImplementation(async () => [...history]);
  const readList = (projectId: string) => client.fetchQuery({
    queryKey: ["conversations", projectId], queryFn: () => agentApi.listConversations(projectId),
  }).then((rows) => rows.map((row) => row.id));
  expect(await readList("p")).toEqual(["old", "recent", "pinned"]);
  await readList("other");
  const purge = vi.spyOn(agentApi, "purgeConversations").mockImplementation(async (_, days) => {
    history.shift();
    return { older_than_days: days, deleted_conversations: 1 };
  });
  const user = show(<ProjectAgentTabs projectId="p" tab="advanced" />, client);
  const days = await screen.findByRole("spinbutton", { name: "Older than (days)" });
  expect(await screen.findByText("3 conversations")).toBeVisible();
  expect(await screen.findByText(/350 tokens.*\$0\.125/)).toBeVisible();
  const byAge = screen.getByRole("button", { name: "Purge" });
  await user.click(byAge);
  expect(await screen.findByText(/more than 90 days/)).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(purge).not.toHaveBeenCalled();
  expect(await readList("p")).toEqual(["old", "recent", "pinned"]);
  expect(list).toHaveBeenCalledTimes(2);

  fireEvent.change(days, { target: { value: "1" } });
  await user.click(byAge);
  expect(await screen.findByText(/more than 1 day in this project/)).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(purge).not.toHaveBeenCalled();

  fireEvent.change(days, { target: { value: "90" } });
  await user.click(byAge);
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Purge" }));
  expect(await screen.findByText("1 conversation deleted.")).toBeVisible();
  expect(purge).toHaveBeenCalledWith("p", 90);
  expect(await readList("p")).toEqual(["recent", "pinned"]);
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  const all = screen.getByRole("button", { name: "Delete all unpinned history" });
  expect(all).toBeDisabled();
  fireEvent.change(screen.getByLabelText(/Type "DELETE ALL"/), { target: { value: "DELETE ALL" } });
  await user.click(all);
  expect(purge).toHaveBeenCalledTimes(1);
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Purge" }));
  await waitFor(() => expect(purge).toHaveBeenLastCalledWith("p", 0));
  await waitFor(() => expect(all).toBeDisabled());
  expect(await readList("p")).toEqual(["pinned"]);
  expect(await readList("other")).toEqual(["old", "recent", "pinned"]);
});

// Bug-18485. Saving sends the whole configuration, so defaults shown after a
// failed read would overwrite the stored one.
it("offers no configuration to save until the stored one has loaded", async () => {
  const stored = { ...DEFAULT_AGENT_CONFIG, enabled: true, tone_overrides: "Formal and brief" };
  const read = vi.spyOn(agentApi, "getConfig").mockRejectedValueOnce(new Error("offline")).mockResolvedValue(stored);
  const save = vi.spyOn(agentApi, "upsertConfig").mockImplementation(async (_, body) =>
    ({ ...body, webhook_secret_rotated: false }) as Awaited<ReturnType<typeof agentApi.upsertConfig>>);
  const user = show(<ProjectAgentTabs projectId="p" tab="identity" />);
  expect(await screen.findByText(/could not be loaded/)).toBeVisible();
  expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Retry" }));
  const button = await screen.findByRole("button", { name: "Save" });
  expect(read).toHaveBeenCalledTimes(2);
  await user.click(button);
  await waitFor(() => expect(save).toHaveBeenCalledWith("p", expect.objectContaining({
    enabled: true, tone_overrides: "Formal and brief",
  })));
});

it("preserves multiline typing and normalizes bullets only on save", async () => {
  const rubric = { id: "r", name: "Quality", sections: [{ title: "Checks", bullets: [] }] };
  vi.spyOn(agentApi, "listRubrics").mockResolvedValue([rubric]);
  const save = vi.spyOn(agentApi, "updateRubric").mockResolvedValue(rubric);
  const user = show(<JudgeTab projectId="p" />);
  await user.click(await screen.findByRole("button", { name: "Quality" }));
  const bullets = await screen.findByLabelText(/Bullets/);
  await user.type(bullets, "Check totals {Enter}{Enter} Verify units{Enter}");
  expect(bullets).toHaveValue("Check totals \n\n Verify units\n");
  await user.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(save).toHaveBeenCalledWith("p", "r", {
    name: "Quality", sections: [{ title: "Checks", bullets: ["Check totals", "Verify units"] }],
  }));
});

it("asks before deleting a rubric and keeps it selected after refusal", async () => {
  vi.spyOn(agentApi, "listRubrics").mockResolvedValue([{ id: "r", name: "Quality", sections: [] }]);
  const remove = vi.spyOn(agentApi, "deleteRubric").mockRejectedValue({
    response: { data: { detail: "Rubric in use" } },
  });
  const user = show(<JudgeTab projectId="p" />);
  await user.click(await screen.findByRole("button", { name: "Quality" }));
  await user.click(await screen.findByRole("button", { name: "Delete rubric" }));
  const dialog = within(await screen.findByRole("dialog"));
  expect(dialog.getByText(/Quality/)).toBeVisible();
  expect(remove).not.toHaveBeenCalled();
  await user.click(dialog.getByRole("button", { name: "Delete rubric" }));
  expect(await screen.findByText("Rubric in use")).toBeVisible();
  expect(screen.getByDisplayValue("Quality")).toBeInTheDocument();
});

it.each(["retain", "clear", "replace", "switch provider"])("tests and saves the edited endpoint (%s)", async (action) => {
  const saved = {
    id: "c", project_id: "p", provider: action === "switch provider" ? "deepseek" : "openai", display_name: "Primary",
    model_name: "initial", has_api_key: true, base_url: "https://example.org",
    max_tokens: 300, temperature: 0.2, timeout_seconds: 10, config: {},
    created_at: "", updated_at: "",
  };
  vi.spyOn(llmConfigsApi, "list").mockResolvedValue([saved]);
  const probe = vi.spyOn(llmConfigsApi, "testAdhoc").mockResolvedValue({
    success: true, message: "Probe succeeded", latency_ms: null,
  });
  const update = vi.spyOn(llmConfigsApi, "update").mockResolvedValue(saved);
  const user = show(<LLMConfigurationsPanel projectId="p" />);
  await user.click(await screen.findByRole("button", { name: "Edit" }));
  const test = screen.getByRole("button", { name: "Test Connection" });
  expect(test).toBeEnabled();
  const save = screen.getByRole("button", { name: "Save" });
  const key = screen.getByLabelText("API Key");
  if (action === "clear" || action === "replace") {
    const address = screen.getByLabelText("Base URL");
    await user.clear(address);
    if (action === "replace") await user.type(address, "https://api.openai.com/v1");
  } else if (action === "switch provider") {
    fireEvent.change(key, { target: { value: "previous-provider" } });
    await user.click(screen.getByRole("combobox", { name: /Provider/ }));
    await user.click(await screen.findByRole("option", { name: "OpenAI" }));
  }
  if (action !== "retain") {
    expect(key).toHaveValue("");
    expect(test).toBeDisabled();
    expect(save).toBeDisabled();
    fireEvent.change(key, { target: { value: "replacement" } });
  }
  const model = screen.getByLabelText("Model Name");
  fireEvent.change(model, { target: { value: "edited" } });
  await user.click(test);
  expect(await screen.findByText("Probe succeeded")).toBeVisible();
  const base_url = action === "retain" ? saved.base_url :
    action === "replace" ? "https://api.openai.com/v1" : undefined;
  expect(probe).toHaveBeenCalledWith("p", expect.objectContaining({
    provider: "openai", model_name: "edited", base_url,
    api_key: action === "retain" ? "" : "replacement",
  }));
  expect(probe.mock.calls[0][1].stored_config_id).toBe(action === "retain" ? "c" : undefined);
  expect(update).not.toHaveBeenCalled();
  fireEvent.change(model, { target: { value: "revised" } });
  expect(screen.queryByText("Probe succeeded")).toBeNull();
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(update).toHaveBeenCalledWith("p", "c", expect.objectContaining({
    provider: "openai", model_name: "revised", base_url: base_url ?? null,
  }));
  expect(update.mock.calls[0][2].api_key).toBe(action === "retain" ? undefined : "replacement");
});
