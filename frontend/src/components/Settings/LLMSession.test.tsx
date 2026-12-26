import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { queryClient } from "../../api/queryClient";
import { clearSession, dispatchSessionAuthenticated } from "../../api/auth";
import { DEFAULT_AGENT_CONFIG } from "../../api/agentApi";
import ProjectLLMScreen from "./ProjectLLMScreen";
import ModelLLMFunctions from "./ModelLLMFunctions";

const api = vi.hoisted(() => ({ agentGet: vi.fn(), agentSave: vi.fn(), modelGet: vi.fn(), modelSave: vi.fn(), providers: vi.fn() }));
vi.mock("../../api/agentApi", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/agentApi")>(),
  agentApi: { getConfig: api.agentGet, patchConfig: api.agentSave, upsertConfig: api.agentSave },
}));
vi.mock("../../api/client", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/client")>(),
  aiSchedulerApi: { get: api.modelGet, update: api.modelSave },
  llmConfigsApi: { list: api.providers },
}));
vi.mock("./LLMConfigurationsPanel", () => ({ default: () => null }));

beforeEach(() => {
  vi.clearAllMocks();
  queryClient.clear();
  api.agentGet.mockResolvedValue({ ...DEFAULT_AGENT_CONFIG, answer_llm_config_id: "private-provider", judge_llm_config_id: "private-provider" });
  api.modelGet.mockResolvedValue({ llm_config_id: "private-provider", glossary_llm_config_id: "private-provider" });
  api.providers.mockResolvedValue([
    { id: "private-provider", display_name: "Private provider", provider: "openai", model_name: "a" },
    { id: "shared-provider", display_name: "Shared provider", provider: "openai", model_name: "b" },
  ]);
});
afterEach(() => { cleanup(); queryClient.clear(); });

it.each(["project", "model"])("keeps the next user's %s configuration after a delayed save", async (scope) => {
  const user = userEvent.setup();
  let finish!: (value: unknown) => void;
  const save = scope === "project" ? api.agentSave : api.modelSave;
  save.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
  const key = scope === "project" ? ["agent-config", "project"] : ["aiSchedulerConfig", "project", "model"];
  const page = () => <QueryClientProvider client={queryClient}>
    {scope === "project" ? <ProjectLLMScreen projectId="project" /> : <ModelLLMFunctions projectId="project" modelId="model" />}
  </QueryClientProvider>;
  const first = render(page());
  await waitFor(() => expect(screen.getAllByRole("combobox").length).toBeGreaterThan(0));
  const combo = screen.getAllByRole("combobox")[scope === "project" ? 1 : 0];
  await user.click(combo);
  await user.click(screen.getByRole("option", { name: "Shared provider — openai / b" }));
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(save).toHaveBeenCalledOnce());
  const pending = queryClient.getMutationCache().getAll().at(-1)!;
  const oldConfig = queryClient.getQueryData(key);
  act(() => clearSession());
  first.unmount();
  const nextConfig = scope === "project"
    ? { ...DEFAULT_AGENT_CONFIG, answer_llm_config_id: "shared-provider" }
    : { llm_config_id: "shared-provider", glossary_llm_config_id: null };
  api.agentGet.mockResolvedValue({ ...DEFAULT_AGENT_CONFIG, answer_llm_config_id: "shared-provider" });
  api.modelGet.mockResolvedValue({ llm_config_id: "shared-provider", glossary_llm_config_id: null });
  api.providers.mockResolvedValue([{ id: "shared-provider", display_name: "Shared provider", provider: "openai", model_name: "b" }]);
  dispatchSessionAuthenticated();
  render(page());
  await waitFor(() => expect(queryClient.getQueryData(key)).toEqual(nextConfig));
  await act(async () => {
    finish({ ...oldConfig as object, [scope === "project" ? "answer_llm_config_id" : "llm_config_id"]: "shared-provider" });
  });
  await waitFor(() => expect(pending.state.status).toBe("success"));
  expect(queryClient.getQueryData(key)).toEqual(nextConfig);
  expect(screen.queryByText(/Private provider/)).not.toBeInTheDocument();
});
