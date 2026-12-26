import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const isTenantAdminMock = vi.fn().mockReturnValue(true);
vi.mock("../../auth/currentUser", () => ({ isTenantAdmin: () => isTenantAdminMock() }));

const useAISchedulerConfigMock = vi.fn();
const useLLMConfigsMock = vi.fn();
const updateMock = vi.fn();
const triggerRunMock = vi.fn();

vi.mock("../../api/hooks", () => ({
  useAISchedulerConfig: (...a: unknown[]) => useAISchedulerConfigMock(...a),
  useLLMConfigs: (...a: unknown[]) => useLLMConfigsMock(...a),
}));

vi.mock("../../api/client", () => ({
  aiSchedulerApi: { update: (...a: unknown[]) => updateMock(...a) },
  aiOptimizerApi: { triggerRun: (...a: unknown[]) => triggerRunMock(...a) },
  optimizerApiClient: { runModelSweep: vi.fn() },
}));

vi.mock("../../i18n", () => ({
  useT: () => (key: string) => key,
}));

import SmartBuilderSection from "./SmartBuilderSection";

function makeConfig(overrides: Record<string, unknown> = {}) {
  return {
    id: "cfg-1",
    model_id: "m-1",
    ai_enabled: true,
    cron_expression: "0 5 * * *",
    lookback_hours: 168,
    max_creates_per_run: 3,
    min_confidence: 0.5,
    dry_run: false,
    enable_ai_aggregation: true,
    llm_config_id: null,
    glossary_llm_config_id: null,
    created_at: "2026-06-13T00:00:00Z",
    updated_at: "2026-06-13T00:00:00Z",
    ...overrides,
  };
}

function renderSection() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <SmartBuilderSection projectId="p-1" modelId="m-1" tenantId="acme" />,
    {
      wrapper: ({ children }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>,
    },
  );
}

describe("SmartBuilderSection — review gate", () => {
  beforeEach(() => {
    isTenantAdminMock.mockReturnValue(true);
    useAISchedulerConfigMock.mockReset();
    useLLMConfigsMock.mockReset();
    updateMock.mockReset();
    useLLMConfigsMock.mockReturnValue({ data: [] });
    updateMock.mockImplementation((_p, _m, body) =>
      Promise.resolve(makeConfig(body as Record<string, unknown>)),
    );
  });

  it("renders the review-gate toggle, reflecting enable_ai_aggregation", () => {
    useAISchedulerConfigMock.mockReturnValue({
      data: makeConfig({ enable_ai_aggregation: false }),
      isLoading: false,
    });
    renderSection();
    const toggle = screen.getByTestId("ai-require-review-toggle").querySelector("input");
    // enable_ai_aggregation=false → require-review is ON.
    expect((toggle as HTMLInputElement).checked).toBe(true);
  });

  it("sends enable_ai_aggregation=false when review is required, with no hardcoded min_confidence", async () => {
    useAISchedulerConfigMock.mockReturnValue({
      data: makeConfig({ enable_ai_aggregation: true, min_confidence: 0.7 }),
      isLoading: false,
    });
    renderSection();
    const user = userEvent.setup();

    const toggle = screen.getByTestId("ai-require-review-toggle").querySelector("input")!;
    await user.click(toggle);
    await user.click(screen.getByTestId("ai-save-settings"));

    await waitFor(() => expect(updateMock).toHaveBeenCalled());
    const body = updateMock.mock.calls[0][2] as Record<string, unknown>;
    expect(body.enable_ai_aggregation).toBe(false);
    expect(body).toEqual({ enable_ai_aggregation: false });
  });

  it("lets a modeller opt in without writing schedule or provider settings", async () => {
    isTenantAdminMock.mockReturnValue(false);
    useLLMConfigsMock.mockReturnValue({ data: undefined });
    useAISchedulerConfigMock.mockReturnValue({
      data: makeConfig({ enable_ai_aggregation: false }),
      isLoading: false,
    });
    renderSection();
    expect(screen.getByRole("checkbox", { name: "smartBuilder.aiEnabledLabel" })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "smartBuilder.aiModelLabel" })).toHaveAttribute(
      "aria-disabled", "true",
    );
    const user = userEvent.setup();
    await user.click(screen.getByTestId("ai-require-review-toggle").querySelector("input")!);
    await user.click(screen.getByTestId("ai-save-settings"));

    await waitFor(() => expect(updateMock).toHaveBeenCalledWith("p-1", "m-1", {
      enable_ai_aggregation: true,
    }));
  });

  it("preserves automatic builds and the provider override when the provider list is unavailable", async () => {
    useLLMConfigsMock.mockReturnValue({ data: undefined });
    useAISchedulerConfigMock.mockReturnValue({
      data: makeConfig({ enable_ai_aggregation: true, llm_config_id: "provider-1" }),
      isLoading: false,
    });
    renderSection();
    const user = userEvent.setup();
    expect(screen.getByRole("checkbox", { name: "smartBuilder.requireReviewLabel" })).not.toBeChecked();
    await user.click(screen.getByTestId("ai-dry-run-toggle").querySelector("input")!);
    await user.click(screen.getByTestId("ai-save-settings"));

    await waitFor(() => expect(updateMock).toHaveBeenCalled());
    const body = updateMock.mock.calls[0][2] as Record<string, unknown>;
    expect(body).toEqual({ dry_run: true });
    expect(body).not.toHaveProperty("llm_config_id");
  });

  it("saves the selected model's approval mode after switching to a cached configuration", async () => {
    useAISchedulerConfigMock.mockReturnValue({
      data: makeConfig({ enable_ai_aggregation: true }),
      isLoading: false,
    });
    const { rerender } = renderSection();
    const user = userEvent.setup();

    useAISchedulerConfigMock.mockReturnValue({
      data: makeConfig({ id: "cfg-2", model_id: "m-2", enable_ai_aggregation: false }),
      isLoading: false,
    });
    rerender(<SmartBuilderSection projectId="p-1" modelId="m-2" tenantId="acme" />);

    expect(screen.getByRole("checkbox", { name: "smartBuilder.requireReviewLabel" })).toBeChecked();
    await user.click(screen.getByTestId("ai-require-review-toggle").querySelector("input")!);
    await user.click(screen.getByTestId("ai-save-settings"));
    await waitFor(() => expect(updateMock).toHaveBeenCalledWith(
      "p-1", "m-2", { enable_ai_aggregation: true },
    ));
  });
});

describe("SmartBuilderSection — custom cron preservation (F-011-16c)", () => {
  beforeEach(() => {
    isTenantAdminMock.mockReturnValue(true);
    useAISchedulerConfigMock.mockReset();
    useLLMConfigsMock.mockReset();
    updateMock.mockReset();
    triggerRunMock.mockReset();
    useLLMConfigsMock.mockReturnValue({ data: [] });
    updateMock.mockImplementation((_p, _m, body) =>
      Promise.resolve(makeConfig(body as Record<string, unknown>)),
    );
  });

  it("preserves an API-set custom cron through a UI save instead of coercing to a preset", async () => {
    // A cron that matches no preset (every 3 hours).
    useAISchedulerConfigMock.mockReturnValue({
      data: makeConfig({ cron_expression: "0 */3 * * *", lookback_hours: 36, max_creates_per_run: 25 }),
      isLoading: false,
    });
    renderSection();
    const user = userEvent.setup();

    // Change an unrelated control so save proceeds without touching frequency.
    await user.click(screen.getByTestId("ai-dry-run-toggle").querySelector("input")!);
    await user.click(screen.getByTestId("ai-save-settings"));

    await waitFor(() => expect(updateMock).toHaveBeenCalled());
    const body = updateMock.mock.calls[0][2] as Record<string, unknown>;
    expect(body).toEqual({ dry_run: true });
  });
});

describe("SmartBuilderSection — save before run (F-011-16b)", () => {
  beforeEach(() => {
    isTenantAdminMock.mockReturnValue(true);
    useAISchedulerConfigMock.mockReset();
    useLLMConfigsMock.mockReset();
    updateMock.mockReset();
    triggerRunMock.mockReset();
    useLLMConfigsMock.mockReturnValue({ data: [] });
  });

  it("blocks Run AI with a clear message when there are unsaved changes", async () => {
    useAISchedulerConfigMock.mockReturnValue({
      data: makeConfig({ ai_enabled: true }),
      isLoading: false,
    });
    renderSection();
    const user = userEvent.setup();

    // Make a change without saving, then click Run AI.
    await user.click(screen.getByTestId("ai-dry-run-toggle").querySelector("input")!);
    await user.click(screen.getByTestId("run-ai-optimizer"));

    // The run is not triggered; a save-first message is shown.
    expect(triggerRunMock).not.toHaveBeenCalled();
    expect(screen.getByText("smartBuilder.saveBeforeRun")).toBeInTheDocument();
  });

  it("allows Run AI when there are no unsaved changes", async () => {
    triggerRunMock.mockResolvedValue({});
    useAISchedulerConfigMock.mockReturnValue({
      data: makeConfig({ ai_enabled: true }),
      isLoading: false,
    });
    renderSection();
    const user = userEvent.setup();

    await user.click(screen.getByTestId("run-ai-optimizer"));
    await waitFor(() => expect(triggerRunMock).toHaveBeenCalled());
  });
});
