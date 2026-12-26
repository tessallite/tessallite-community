import { useState } from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { onlineManager, QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { createMemoryRouter, MemoryRouter, Route, RouterProvider, Routes } from "react-router-dom";
import { Box, createTheme, ThemeProvider } from "@mui/material";
import type { PaletteMode } from "@mui/material";
import { getContrastRatio } from "@mui/material/styles";
import { getInstanceByDom } from "echarts/core";
import { dispatchSessionAuthenticated, setSessionExpiry } from "../api/auth";
import { useChartTheme } from "../theme/echartsTheme";
import { darkPalette } from "../theme/tokens";
import AccountMenuButton from "../components/AccountMenuButton";
import { queryClient } from "../api/queryClient";
import { ConfirmProvider } from "../components/Confirm";
import { I18nContext, loadLocale, useT } from "../i18n";
import sharedChatMessages from "../i18n/en/shared-chat.json";
import { ChatProvider as RealChatProvider } from "../../../shared-ui/src/providers/ChatProvider";
import { ChatCanvas as RealChatCanvas } from "../../../shared-ui/src/components/ChatCanvas";
import { ThinkingIndicator } from "../../../shared-ui/src/components/ThinkingIndicator";
import { AssistantTurn as RealAssistantTurn } from "../../../shared-ui/src/components/AssistantTurn";
import { ChartBlock } from "../../../shared-ui/src/components/ChartBlock";
import { useConversationStore as useRealConversationStore } from "../../../shared-ui/src/stores/conversationStore";
import type { AgentChatAdapter } from "../../../shared-ui/src/types/adapter";
import type { ResultColumnRoles, TurnResponse } from "../../../shared-ui/src/types/turn";

let canvasAdapter: AgentChatAdapter | undefined;
const submitFeedbackMock = vi.fn();
const getConfigMock = vi.fn();
const listConversationsMock = vi.fn();
const listTurnsMock = vi.fn();
const createConversationMock = vi.fn();
const patchConversationMock = vi.fn();
const deleteConversationMock = vi.fn();
const selectableModelsMock = vi.fn();
const groups = { current: [] as Array<{ id: string; name: string }> };
const setActiveConversationMock = vi.fn();
const setPendingPersonaIdMock = vi.fn();

vi.mock("../api/agentApi", () => ({
  agentApi: {
    getConfig: (...args: unknown[]) => getConfigMock(...args),
    listConversations: (...args: unknown[]) => listConversationsMock(...args),
    listTurns: (...args: unknown[]) => listTurnsMock(...args),
    createConversation: (...args: unknown[]) => createConversationMock(...args),
    patchConversation: (...args: unknown[]) => patchConversationMock(...args),
    deleteConversation: (...args: unknown[]) => deleteConversationMock(...args),
    submitFeedback: (...args: unknown[]) => submitFeedbackMock(...args),
    getSelectableModels: (...args: unknown[]) => selectableModelsMock(...args),
  },
}));

// Bug-10226 / Bug-10213: Agent personas are model personas owned by the
// model service; the page lists the selected model's personas through
// usePersonas(projectId, modelId, { forAudience: true }).
const modelPersonas: { current: Array<{ id: string; name: string }> } = { current: [] };
const usePersonasMock = vi.fn(
  (_projectId: string, modelId: string, _opts?: unknown) => ({
    data: modelId ? modelPersonas.current : [],
    isLoading: false,
  }),
);

vi.mock("../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../api/hooks")>(),
  useProject: () => ({
    data: { id: "proj-1", display_name: "Test Project", slug: "test" },
    isLoading: false,
  }),
  usePersonas: (projectId: string, modelId: string, opts?: unknown) =>
    usePersonasMock(projectId, modelId, opts),
}));

let routeAdapter: AgentChatAdapter | undefined;
vi.mock("@tessallite/shared-ui", () => ({
  ChatProvider: (props: React.ComponentProps<typeof RealChatProvider>) => routeAdapter ? (
    <RealChatProvider {...props} adapter={routeAdapter} t={t} />
  ) : (
    <div data-testid="chat-provider">{props.children}</div>
  ),
  ChatCanvas: (props: React.ComponentProps<typeof RealChatCanvas>) => canvasAdapter ? (
    <RealChatProvider adapter={canvasAdapter} t={t} projectId="proj-1" config={null}>
      <RealChatCanvas {...props} />
    </RealChatProvider>
  ) : routeAdapter ? (
    <RealChatCanvas {...props} />
  ) : (
    <>
      <div data-testid="chat-canvas" data-disabled={String(Boolean(props.disabled))} data-scope={JSON.stringify(props.workingScope)}>
        ChatCanvas
      </div>
      <button type="button" disabled={props.disabled}>Send message</button>
      {props.feedbackEnabled && props.onFeedback && <RatedTurn submit={props.onFeedback} />}
    </>
  ),
  TraceDrawer: () => null,
  ModelPicker: () => <button type="button" data-testid="model-picker">Model</button>,
  useConversationStore: vi.fn((selector: (s: Record<string, unknown>) => unknown) =>
    selector({
      activeConversationId: null,
      setActiveConversation: setActiveConversationMock,
      pendingPersonaId: null,
      setPendingPersonaId: setPendingPersonaIdMock,
    }),
  ),
}));

import AgentChat from "./AgentChat";
import { authApi, modelsApi, personasApi, factGroupsApi } from "../api/client";
import { useBuilderStore, workingModelKey } from "../store/builderStore";
import { useConversationStore } from "@tessallite/shared-ui";

const t = (key: string, vars?: Record<string, string | number>) => {
  let text =
    (sharedChatMessages as Record<string, string>)[key] ?? key;
  if (vars) {
    for (const [name, value] of Object.entries(vars)) {
      text = text.replace(`{{${name}}}`, String(value));
    }
  }
  return text;
};

function makeTurn(overrides: Partial<TurnResponse> = {}): TurnResponse {
  return {
    id: "turn-1",
    conversation_id: "conv-1",
    turn_index: 1,
    user_message: "Show revenue",
    answer_text: "Revenue was 1200.",
    status: "ok",
    latency_ms: 120,
    thought_summary: null,
    semantic_query: null,
    routed_sql: null,
    route: "source",
    citations: null,
    user_feedback: null,
    judge_verdict: null,
    judge_reasoning: null,
    judge_metrics: null,
    guardrail_actions: null,
    usage_input_tokens: null,
    usage_output_tokens: null,
    rendered_output: null,
    llm_plan: null,
    query_result_rows: null,
    query_result_sample: null,
    calculation_steps: null,
    chart_type: null,
    provider: null,
    judge_pending: false,
    ...overrides,
  };
}

// The turn a send reserved carries that send's key (the fifth stream argument).
function reservedBy(stream: { mock: { calls: unknown[][] } }, turn: TurnResponse, send = 0): TurnResponse {
  return { ...turn, idempotency_key: stream.mock.calls[send]?.[4] as string };
}

const upstreamFailure = {
  reason: "upstream_error", detail: "The service could not process this request. Please try again.",
};

function makeAdapter(
  overrides: Partial<AgentChatAdapter> = {},
): AgentChatAdapter {
  return {
    getConversations: vi.fn().mockResolvedValue([]),
    createConversation: vi.fn().mockResolvedValue({
      id: "conv-1",
      project_id: "proj-1",
      title: null,
      pinned_at: null,
      started_at: "2026-06-21T00:00:00Z",
      last_active_at: "2026-06-21T00:00:00Z",
      deleted_at: null,
      persona_id: null,
      pinned_model_id: null,
    }),
    getConversation: vi.fn().mockResolvedValue({
      id: "conv-1",
      project_id: "proj-1",
      title: "Conversation",
      pinned_at: null,
      started_at: "2026-06-21T00:00:00Z",
      last_active_at: "2026-06-21T00:00:00Z",
      deleted_at: null,
      persona_id: null,
      pinned_model_id: null,
    }),
    updateConversation: vi.fn().mockResolvedValue({
      id: "conv-1",
      project_id: "proj-1",
      title: "Conversation",
      pinned_at: null,
      started_at: "2026-06-21T00:00:00Z",
      last_active_at: "2026-06-21T00:00:00Z",
      deleted_at: null,
      persona_id: null,
      pinned_model_id: null,
    }),
    deleteConversation: vi.fn().mockResolvedValue(undefined),
    getTurns: vi.fn().mockResolvedValue([]),
    streamMessageRaw: vi.fn().mockResolvedValue(new Response(null)),
    getSelectableModels: vi.fn().mockResolvedValue([]),
    ...overrides,
  };
}

function RatedTurn({ submit }: { submit: (id: string, vote: "up" | "down") => void }) {
  const { data } = useQuery<TurnResponse[]>({
    queryKey: ["turns", "proj-1", "conv-1"], enabled: false,
  });
  const turn = data?.[0];
  return turn ? (
    <RealChatProvider adapter={makeAdapter()} t={t} projectId="proj-1" config={null}>
      <RealAssistantTurn turn={turn} feedbackEnabled onFeedback={(vote) => submit(turn.id, vote)} />
    </RealChatProvider>
  ) : null;
}

function LocalizedChat({ adapter, children, allowChartExport }: {
  adapter: AgentChatAdapter;
  allowChartExport?: boolean;
  children: React.ReactNode;
}) {
  return (
    <RealChatProvider allowChartExport={allowChartExport} adapter={adapter} t={useT()} projectId="proj-1" config={null}>
      {children}
    </RealChatProvider>
  );
}

function renderSharedUi(
  children: React.ReactNode,
  adapter: AgentChatAdapter = makeAdapter(),
  allowChartExport = true,
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
) {
  return render(
    <QueryClientProvider client={qc}>
      <LocalizedChat adapter={adapter} allowChartExport={allowChartExport}>{children}</LocalizedChat>
    </QueryClientProvider>,
  );
}

it("keeps the saved vote visible when changing an answer rating fails", async () => {
  const user = userEvent.setup();
  const turn = makeTurn({ user_feedback: { vote: "up", comment: null } });
  renderSharedUi(<RealAssistantTurn turn={turn} feedbackEnabled
    onFeedback={async () => { throw new Error("unavailable"); }} />);
  await user.click(screen.getByRole("button", { name: "Not helpful" }));
  expect(await screen.findByText(sharedChatMessages["feedback.saveFailed"])).toBeTruthy();
  expect(screen.getByRole("button", { name: "Helpful" }).getAttribute("aria-pressed")).toBe("true");
});

function createSseController() {
  const encoder = new TextEncoder();
  let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
  const stream = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c;
    },
  });
  return {
    response: new Response(stream, {
      status: 200,
      headers: { "Content-Type": "text/event-stream" },
    }),
    emit(event: string, data: Record<string, unknown>) {
      controller?.enqueue(
        encoder.encode(
          `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`,
        ),
      );
    },
    close() {
      controller?.close();
    },
  };
}

function renderChat(initialEntry = "/t/tenant-1/p/proj-1/agent") {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const router = createMemoryRouter([
    { path: "/t/:tenantId/p/:projectId/agent", element: <AgentChat /> },
  ], { initialEntries: [initialEntry] });
  return {
    qc,
    router,
    ...render(
      <QueryClientProvider client={qc}>
        <ConfirmProvider>
          <RouterProvider router={router} />
        </ConfirmProvider>
      </QueryClientProvider>,
    ),
  };
}

describe("AgentChat page", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    groups.current = [];
    useBuilderStore.getState().reset();
    selectableModelsMock.mockResolvedValue([]);
    vi.spyOn(authApi, "me").mockResolvedValue({ id: "user-1" } as any);
    vi.spyOn(modelsApi, "get").mockImplementation(async (_project, model) => ({ id: model, deployed_version_id: "version-1" } as any));
    vi.spyOn(personasApi, "list").mockImplementation(async () => modelPersonas.current as any);
    vi.spyOn(factGroupsApi, "list").mockImplementation(async () => groups.current as any);
    vi.mocked(useConversationStore).mockImplementation(
      (selector: (s: Record<string, unknown>) => unknown) =>
        selector({
          activeConversationId: null,
          setActiveConversation: setActiveConversationMock,
          pendingPersonaId: null,
          setPendingPersonaId: setPendingPersonaIdMock,
        }) as never,
    );
    listTurnsMock.mockResolvedValue([]);
    patchConversationMock.mockResolvedValue({});
    deleteConversationMock.mockResolvedValue({});
  });

  it("shows loading spinner while config loads", () => {
    getConfigMock.mockReturnValue(new Promise(() => {}));
    renderChat();
    expect(screen.getByRole("progressbar")).toBeTruthy();
  });

  it.each([null, { enabled: false }])("reports absent or disabled configuration (%j)", async (config) => {
    getConfigMock.mockResolvedValue(config);
    renderChat();
    expect(await screen.findByRole("alert")).toHaveTextContent(/not enabled/);
  });

  it("offers recovery while configuration is paused and resumes on reconnect", async () => {
    const wasOnline = onlineManager.isOnline();
    onlineManager.setOnline(false);
    try {
      getConfigMock.mockResolvedValue({ enabled: true });
      listConversationsMock.mockResolvedValue([]);
      renderChat();
      expect(await screen.findByRole("alert")).not.toHaveTextContent(/not enabled/);
      await userEvent.click(screen.getByRole("button", { name: "Retry" }));
      expect(getConfigMock).not.toHaveBeenCalled();
      act(() => onlineManager.setOnline(true));
      expect(await screen.findByRole("button", { name: "New conversation" })).toBeVisible();
      expect(screen.queryByRole("alert")).toBeNull();
    } finally {
      onlineManager.setOnline(wasOnline);
    }
  });

  it("recovers from a configuration failure without reporting the agent disabled", async () => {
    getConfigMock.mockRejectedValueOnce(new Error("offline")).mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue([]);
    renderChat();
    expect(await screen.findByRole("alert")).not.toHaveTextContent(/not enabled/);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("button", { name: "New conversation" })).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("renders conversation list when agent is enabled", async () => {
    getConfigMock.mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue([
      {
        id: "conv-1",
        project_id: "proj-1",
        title: "First chat",
        pinned_at: null,
        started_at: "2026-05-10T00:00:00Z",
        last_active_at: "2026-05-10T00:00:00Z",
        deleted_at: null,
        persona_id: null,
      },
    ]);
    renderChat();
    await waitFor(() => {
      expect(screen.getByText("First chat")).toBeTruthy();
    });
    screen.getByRole("button", { name: "Delete conversation" }).focus();
    await userEvent.keyboard("{Enter}");
    expect(await screen.findByText("This conversation and its messages will be removed from your conversation list.")).toBeVisible();
  });

  it("does not restore conversation state when a pending creation resolves after sign-out", async () => {
    useRealConversationStore.getState().resetSession();
    vi.mocked(useConversationStore).mockImplementation(useRealConversationStore as any);
    getConfigMock.mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue([]);
    let finish!: (conversation: any) => void;
    const response = new Promise<any>((resolve) => { finish = resolve; });
    createConversationMock.mockReturnValueOnce(response);
    const view = renderChat();
    await userEvent.click(await screen.findByRole("button", { name: "New conversation" }));
    await waitFor(() => expect(createConversationMock).toHaveBeenCalled());
    view.unmount();
    view.qc.clear();
    useRealConversationStore.getState().resetSession();
    await act(async () => {
      finish({ id: "private-conversation", project_id: "proj-1" });
      await response;
    });
    expect(useRealConversationStore.getState().activeConversationId).toBeNull();
    expect(view.qc.getQueryCache().getAll()).toEqual([]);
  });

  it("keeps a conversation deep link cleared through logout and the next sign-in", async () => {
    useRealConversationStore.getState().resetSession();
    vi.mocked(useConversationStore).mockImplementation(useRealConversationStore as any);
    getConfigMock.mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue([]);
    vi.spyOn(authApi, "logout").mockResolvedValue({} as any);
    queryClient.clear();
    // Use the real session client and store so reset renders flush the URL effect.
    const router = createMemoryRouter([
      { path: "/t/:tenantId/p/:projectId/agent", element: <><AgentChat /><AccountMenuButton /></> },
      { path: "/login", element: <div>Public sign-in</div> },
    ], { initialEntries: ["/t/tenant-1/p/proj-1/agent?conversation=private-chat"] });
    const first = render(
      <QueryClientProvider client={queryClient}><ConfirmProvider>
        <RouterProvider router={router} />
      </ConfirmProvider></QueryClientProvider>,
    );
    await waitFor(() => expect(useRealConversationStore.getState().activeConversationId).toBe("private-chat"));
    await userEvent.click(screen.getByRole("button", { name: "Account menu" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Log out" }));
    await screen.findByText("Public sign-in");
    expect(useRealConversationStore.getState().activeConversationId).toBeNull();
    first.unmount();
    router.dispose();
    dispatchSessionAuthenticated();
    const next = renderChat();
    await screen.findByRole("button", { name: "New conversation" });
    expect(useRealConversationStore.getState().activeConversationId).toBeNull();
    expect(queryClient.getQueryCache().getAll()).toEqual([]);
    // Deep links still work for the new session.
    next.unmount();
    renderChat("/t/tenant-1/p/proj-1/agent?conversation=second-user-chat");
    await waitFor(() => expect(useRealConversationStore.getState().activeConversationId).toBe("second-user-chat"));
  });

  it("shows placeholder when no conversation is selected", async () => {
    getConfigMock.mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue([]);
    renderChat();
    await waitFor(() => {
      expect(
        screen.getByText(/select.*conversation|create/i),
      ).toBeTruthy();
    });
  });

  it("offers the model selector in the header beside the persona before any conversation exists", async () => {
    vi.mocked(useConversationStore).mockImplementation(
      (selector: (s: Record<string, unknown>) => unknown) =>
        selector({
          activeConversationId: null,
          setActiveConversation: setActiveConversationMock,
          pendingPersonaId: null,
          setPendingPersonaId: setPendingPersonaIdMock,
          pendingModelId: "model-1",
        }) as never,
    );
    getConfigMock.mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue([]);
    modelPersonas.current = [
      { id: "model-persona-1", name: "Finance analyst" },
      { id: "model-persona-2", name: "Operations" },
    ];
    renderChat();
    const model = await screen.findByTestId("model-picker");
    const persona = await screen.findByRole("combobox", { name: "Model persona" });
    // One header group, model selector first, then the persona selector.
    expect(model.parentElement).toContainElement(persona);
    expect(model.compareDocumentPosition(persona) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.queryByTestId("chat-canvas")).toBeNull();
  });

  it("confirms a saved vote on the active conversation", async () => {
    vi.mocked(useConversationStore).mockImplementation(
      (selector: (s: Record<string, unknown>) => unknown) =>
      selector({
          activeConversationId: "conv-1",
          setActiveConversation: setActiveConversationMock,
          pendingPersonaId: null,
          setPendingPersonaId: setPendingPersonaIdMock,
        }) as never,
    );

    getConfigMock.mockResolvedValue({ enabled: true, feedback_enabled: true });
    listConversationsMock.mockResolvedValue([
      {
        id: "conv-1",
        project_id: "proj-1",
        title: "Active chat",
        pinned_at: null,
        started_at: "2026-05-10T00:00:00Z",
        last_active_at: "2026-05-10T00:00:00Z",
        deleted_at: null,
        persona_id: null,
      },
    ]);

    const { qc } = renderChat();
    await waitFor(() => {
      expect(screen.getByTestId("chat-canvas")).toBeTruthy();
    });
    const turns = ["turns", "proj-1", "conv-1"];
    qc.setQueryData(turns, [makeTurn()]);
    let finishRead!: (rows: TurnResponse[]) => void;
    const oldRows = new Promise<TurnResponse[]>((resolve) => { finishRead = resolve; });
    const read = qc.fetchQuery({ queryKey: turns, queryFn: () => oldRows }).catch(() => undefined);
    let accept!: () => void;
    submitFeedbackMock.mockReturnValueOnce(new Promise<void>((resolve) => { accept = resolve; }));
    const helpful = await screen.findByRole("button", { name: "Helpful" });
    await userEvent.setup().click(helpful);
    expect(qc.getQueryData<TurnResponse[]>(turns)?.[0]?.user_feedback).toBeNull();
    accept();
    await waitFor(() => expect(helpful).toHaveAttribute("aria-pressed", "true"));
    finishRead([makeTurn()]);
    await read;
    expect(helpful).toHaveAttribute("aria-pressed", "true");
    expect(qc.getQueryData<TurnResponse[]>(turns)?.[0]?.user_feedback?.vote).toBe("up");
    // One model selector on screen: the header's.
    expect(screen.getAllByTestId("model-picker")).toHaveLength(1);
  });

  it("creates a new conversation when the add button is clicked", async () => {
    getConfigMock.mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue([]);
    createConversationMock.mockResolvedValue({
      id: "conv-new",
      project_id: "proj-1",
      title: null,
      pinned_at: null,
      started_at: "2026-06-20T00:00:00Z",
      last_active_at: "2026-06-20T00:00:00Z",
      deleted_at: null,
      persona_id: null,
    });

    renderChat();
    await waitFor(() => {
      expect(listConversationsMock).toHaveBeenCalled();
    });

    const addButton = screen.getByRole("button", { name: /new/i });
    await userEvent.click(addButton);

    await waitFor(() => {
      expect(createConversationMock).toHaveBeenCalledWith("proj-1", {
        persona_id: null,
      });
    });
  });

  it("L13-9196-SPA: sends the selected model persona on conversation create", async () => {
    vi.mocked(useConversationStore).mockImplementation(
      (selector: (s: Record<string, unknown>) => unknown) =>
        selector({
          activeConversationId: null,
          setActiveConversation: setActiveConversationMock,
          pendingPersonaId: null,
          setPendingPersonaId: setPendingPersonaIdMock,
          pendingModelId: "model-1",
        }) as never,
    );
    getConfigMock.mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue([]);
    modelPersonas.current = [{ id: "model-persona-1", name: "Finance analyst" }];
    createConversationMock.mockResolvedValue({
      id: "conv-project-persona",
      project_id: "proj-1",
      title: null,
      pinned_at: null,
      started_at: "2026-06-20T00:00:00Z",
      last_active_at: "2026-06-20T00:00:00Z",
      deleted_at: null,
      persona_id: "model-persona-1",
    });

    renderChat();
    const picker = await screen.findByRole("combobox", {
      name: "Model persona",
    });
    await userEvent.click(picker);
    await userEvent.click(await screen.findByRole("option", { name: "Finance analyst" }));

    expect(setPendingPersonaIdMock).toHaveBeenCalledWith("model-persona-1");
    await userEvent.click(screen.getByRole("button", { name: /new/i }));

    await waitFor(() => {
      expect(createConversationMock).toHaveBeenCalledWith("proj-1", {
        persona_id: "model-persona-1",
        pinned_model_id: "model-1",
        model_personas: { "model-1": "model-persona-1" },
      });
    });
  });

  it("L13-R1-F5 keeps persisted model persona authority visible and blocks send while saving", async () => {
    const storeState = {
      activeConversationId: "conv-1",
      setActiveConversation: setActiveConversationMock,
      pendingPersonaId: null,
      setPendingPersonaId: setPendingPersonaIdMock,
    };
    vi.mocked(useConversationStore).mockImplementation(
      (selector: (s: Record<string, unknown>) => unknown) =>
        selector(storeState) as never,
    );
    getConfigMock.mockResolvedValue({ enabled: true });
    const conversation = {
      id: "conv-1",
      project_id: "proj-1",
      title: "Active chat",
      pinned_at: null,
      started_at: "2026-05-10T00:00:00Z",
      last_active_at: "2026-05-10T00:00:00Z",
      persona_id: null,
      pinned_model_id: "model-1",
    };
    listConversationsMock.mockResolvedValue([conversation]);
    modelPersonas.current = [{ id: "model-persona-1", name: "Finance analyst" }];
    let resolvePatch!: (value: typeof conversation) => void;
    patchConversationMock.mockReturnValueOnce(
      new Promise((resolve) => {
        resolvePatch = resolve;
      }),
    );

    renderChat();
    const picker = await screen.findByRole("combobox", {
      name: "Model persona",
    });
    await userEvent.click(picker);
    await userEvent.click(await screen.findByRole("option", { name: "Finance analyst" }));

    await waitFor(() => {
      expect(patchConversationMock).toHaveBeenCalledWith(
        "proj-1",
        "conv-1",
        { persona_id: "model-persona-1" },
      );
      expect(screen.getByRole("combobox", { name: "Model persona" })).not.toHaveTextContent(
        "Finance analyst",
      );
      expect(screen.getByTestId("chat-canvas")).toHaveAttribute(
        "data-disabled",
        "true",
      );
    });

    await act(async () => {
      resolvePatch({ ...conversation, persona_id: "model-persona-1" });
    });
    await waitFor(() => {
      expect(screen.getByRole("combobox", { name: "Model persona" })).toHaveTextContent(
        "Finance analyst",
      );
      expect(screen.getByTestId("chat-canvas")).toHaveAttribute(
        "data-disabled",
        "false",
      );
    });
  });

  it("L13 F5 restores the persisted model persona and reports a failed PATCH", async () => {
    vi.mocked(useConversationStore).mockImplementation(
      (selector: (s: Record<string, unknown>) => unknown) =>
        selector({
          activeConversationId: "conv-1",
          setActiveConversation: setActiveConversationMock,
          pendingPersonaId: null,
          setPendingPersonaId: setPendingPersonaIdMock,
        }) as never,
    );
    getConfigMock.mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue([{
      id: "conv-1", project_id: "proj-1", title: "Active", pinned_at: null,
      started_at: "2026-05-10T00:00:00Z", last_active_at: "2026-05-10T00:00:00Z",
      deleted_at: null, persona_id: null, pinned_model_id: "model-1",
    }]);
    modelPersonas.current = [{ id: "model-persona-1", name: "Finance analyst" }];
    patchConversationMock.mockRejectedValueOnce(new Error("persist failed"));
    renderChat();
    const picker = await screen.findByRole("combobox", { name: "Model persona" });
    await userEvent.click(picker);
    await userEvent.click(await screen.findByRole("option", { name: "Finance analyst" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/previous selection was restored/i));
    expect(setPendingPersonaIdMock).toHaveBeenLastCalledWith(null);
  });

  it("L13-R1-F5 blocks direct New/create/send across a model persona transition", async () => {
    const storeState = {
      activeConversationId: "conv-1",
      setActiveConversation: setActiveConversationMock,
      pendingPersonaId: null,
      setPendingPersonaId: setPendingPersonaIdMock,
    };
    vi.mocked(useConversationStore).mockImplementation(
      (selector: (s: Record<string, unknown>) => unknown) =>
        selector(storeState) as never,
    );
    getConfigMock.mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue([{
      id: "conv-1", project_id: "proj-1", title: "Active", pinned_at: null,
      started_at: "2026-05-10T00:00:00Z", last_active_at: "2026-05-10T00:00:00Z",
      deleted_at: null, persona_id: null, pinned_model_id: "model-1",
    }]);
    modelPersonas.current = [{ id: "model-persona-1", name: "Finance analyst" }];
    let resolvePatch!: (value: unknown) => void;
    patchConversationMock.mockReturnValueOnce(new Promise((resolve) => {
      resolvePatch = resolve;
    }));

    renderChat();
    const picker = await screen.findByRole("combobox", { name: "Model persona" });
    await userEvent.click(picker);
    await userEvent.click(await screen.findByRole("option", { name: "Finance analyst" }));
    await waitFor(() => {
      expect(patchConversationMock).toHaveBeenCalledWith(
        "proj-1", "conv-1", { persona_id: "model-persona-1" },
      );
      expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
      expect(screen.getByTestId("chat-canvas")).toHaveAttribute("data-disabled", "true");
    });

    const newButton = screen.getByRole("button", { name: /new/i });
    expect(newButton).toBeDisabled();
    expect(createConversationMock).not.toHaveBeenCalled();

    await act(async () => {
      resolvePatch({
        id: "conv-1", project_id: "proj-1", title: "Active", pinned_at: null,
        started_at: "2026-05-10T00:00:00Z", last_active_at: "2026-05-10T00:00:00Z",
        deleted_at: null, persona_id: "model-persona-1", pinned_model_id: "model-1",
      });
    });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Send message" })).not.toBeDisabled();
      expect(screen.getByRole("button", { name: /new/i })).not.toBeDisabled();
    });
  });

  it("opens a linked conversation once and lets the user switch", async () => {
    useRealConversationStore.getState().resetSession();
    vi.mocked(useConversationStore).mockImplementation(useRealConversationStore as any);
    getConfigMock.mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue([
      {
        id: "another", title: "Another chat", started_at: "2026-06-20", last_active_at: "2026-06-20",
      }, {
        id: "conv-deep-link",
        project_id: "proj-1",
        title: "Deep linked chat",
        pinned_at: null,
        started_at: "2026-06-21T00:00:00Z",
        last_active_at: "2026-06-21T00:00:00Z",
        deleted_at: null,
        persona_id: null,
      },
    ]);

    renderChat("/t/tenant-1/p/proj-1/agent?conversation=conv-deep-link");

    await screen.findByText("Deep linked chat");
    expect(useRealConversationStore.getState().activeConversationId).toBe("conv-deep-link");
    await userEvent.click(screen.getByText("Another chat"));
    expect(useRealConversationStore.getState().activeConversationId).toBe("another");
    act(() => useRealConversationStore.getState().resetSession());
  });

  it.each(["answer", "stop", "other link"])("resolves the bookmarked send on a conversation link (%s)", async (scenario) => {
    const bookmark = "tessallite.chat.pending";
    const linkedId = scenario === "other link" ? "conv-2" : "conv-1";
    useRealConversationStore.getState().resetSession();
    vi.mocked(useConversationStore).mockImplementation(useRealConversationStore as any);
    sessionStorage.setItem(bookmark, JSON.stringify({
      projectId: "proj-1", conversationId: "conv-1", sendKey: "original-key",
    }));
    let release!: () => void;
    const history = new Promise<TurnResponse[]>((resolve) => { release = () => resolve([]); });
    const getTurns = vi.fn().mockResolvedValue([]).mockReturnValueOnce(history);
    const stopTurn = vi.fn().mockResolvedValue({ turn_id: "turn-1", status: "cancelled" });
    routeAdapter = makeAdapter({ getTurns, stopTurn });
    getConfigMock.mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue([{ id: linkedId, title: "Linked conversation" }]);
    if (scenario === "answer") vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderChat("/t/tenant-1/p/proj-1/agent?conversation=" + linkedId);
      await waitFor(() => expect(useRealConversationStore.getState().activeConversationId).toBe(linkedId));
      expect(getTurns).toHaveBeenCalledWith("proj-1", "conv-1");
      expect(routeAdapter.getConversation).not.toHaveBeenCalled();
      await act(async () => { release(); await history; });
      if (scenario === "other link") {
        await screen.findByLabelText("Message input");
        expect(useRealConversationStore.getState().activeConversationId).toBe("conv-2");
        expect(screen.queryByRole("button", { name: "Stop generating" })).toBeNull();
      } else {
        expect(await screen.findByText(sharedChatMessages["chat.sendUnconfirmed"])).toBeVisible();
        expect(routeAdapter.getConversation).toHaveBeenCalledWith("proj-1", "conv-1");
        const stop = screen.getByRole("button", { name: "Stop generating" });
        expect(stop).toBeEnabled();
        if (scenario === "stop") {
          await userEvent.click(stop);
          expect(stopTurn).toHaveBeenCalledWith("proj-1", "conv-1", { idempotency_key: "original-key" });
          expect(await screen.findByText(sharedChatMessages["turn.stopped"])).toBeVisible();
        } else {
          getTurns.mockResolvedValue([makeTurn({ idempotency_key: "original-key" })]);
          await act(() => vi.advanceTimersByTimeAsync(2000));
          expect(await screen.findByText("Revenue was 1200.")).toBeVisible();
        }
      }
      expect(screen.queryByText(sharedChatMessages["chat.sendUnconfirmed"])).toBeNull();
      expect(routeAdapter.streamMessageRaw).not.toHaveBeenCalled();
      expect(sessionStorage.getItem(bookmark)).toBeNull();
    } finally {
      routeAdapter = undefined;
      sessionStorage.removeItem(bookmark);
      vi.useRealTimers();
    }
  });

  it.each(["streaming", "held review", "released review", "observed send key", "stop", "different selection"])(
    "retains authorized history through a failed refresh unless superseded (%s)",
    async (scenario) => {
      const bookmark = "tessallite.chat.pending";
      const store = useRealConversationStore;
      store.getState().resetSession();
      vi.mocked(useConversationStore).mockImplementation(store as any);
      const released = scenario === "released review";
      const held = scenario === "held review";
      const pending = makeTurn({
        status: held ? "judge_pending" : released ? "ok" : "streaming",
        answer_text: released ? "Revenue was 1200." : null,
        judge_pending: released,
        idempotency_key: "original-key",
      });
      sessionStorage.setItem(bookmark, JSON.stringify({
        projectId: "proj-1", conversationId: "conv-1",
        ...(scenario === "observed send key" ? { sendKey: "original-key" } : { turnId: pending.id }),
      }));
      const completed = makeTurn({
        idempotency_key: pending.idempotency_key,
        judge_verdict: "warn", judge_metrics: { Accuracy: 0.9 },
      });
      const getTurns = vi.fn().mockResolvedValueOnce([pending])
        .mockRejectedValueOnce(new Error("History temporarily unavailable"))
        .mockResolvedValue([completed]);
      const stopTurn = vi.fn().mockResolvedValue({ turn_id: pending.id, status: "cancelled" });
      routeAdapter = makeAdapter({ getTurns, stopTurn });
      const authorize = routeAdapter.getConversation;
      let release!: () => void;
      const gate = new Promise<void>((resolve) => { release = resolve; });
      routeAdapter.getConversation = vi.fn(async (...args: Parameters<typeof authorize>) => {
        await gate;
        return authorize(...args);
      });
      getConfigMock.mockResolvedValue({ enabled: true });
      listConversationsMock.mockResolvedValue([{ id: "conv-1", title: "Original conversation" }]);
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const { qc } = renderChat("/t/tenant-1/p/proj-1/agent?conversation=conv-1");
        const key = ["turns", "proj-1", "conv-1"];
        await waitFor(() => expect(routeAdapter!.getConversation).toHaveBeenCalled());
        if (scenario === "different selection") {
          getTurns.mockReset().mockResolvedValue([]);
          act(() => store.getState().setActiveConversation("conv-2"));
          await act(async () => { release(); });
          await waitFor(() => expect(qc.getQueryData(["turns", "proj-1", "conv-2"])).toEqual([]));
          expect(qc.getQueryData(key)).toBeUndefined();
          expect(screen.queryByText("Show revenue")).toBeNull();
          expect(screen.queryByRole("button", { name: "Stop generating" })).toBeNull();
          return;
        }
        await act(async () => { release(); });
        await waitFor(() => expect(qc.getQueryState(key)?.status).toBe("error"));
        expect(await screen.findByText("Show revenue")).toBeVisible();
        expect(screen.queryByText(t("chat.sendUnconfirmed"))).toBeNull();
        if (held || released) {
          expect(screen.getByText(t("judge.evaluating"))).toBeVisible();
          if (released) expect(screen.getByText("Revenue was 1200.")).toBeVisible();
        } else {
          expect(screen.getByRole("button", { name: "Stop generating" })).toBeEnabled();
        }
        if (scenario === "stop") {
          fireEvent.click(screen.getByRole("button", { name: "Stop generating" }));
          expect(stopTurn).toHaveBeenCalledWith("proj-1", "conv-1", { turn_id: "turn-1" });
        } else {
          await act(() => vi.advanceTimersByTimeAsync(2000));
          expect(await screen.findByText("Revenue was 1200.")).toBeVisible();
          if (released) {
            fireEvent.click(await screen.findByRole("button", { name: t("judge.concerned") }));
            expect(await screen.findByText("Accuracy: 0.9")).toBeVisible();
          }
        }
        expect(routeAdapter.streamMessageRaw).not.toHaveBeenCalled();
      } finally {
        routeAdapter = undefined;
        sessionStorage.removeItem(bookmark);
        vi.useRealTimers();
      }
    },
  );

  it.each(["select", "create", "delete"])("reloads the address left by %s on a linked chat", async (action) => {
    const bookmark = "tessallite.chat.pending";
    const store = useRealConversationStore;
    store.getState().resetSession();
    vi.mocked(useConversationStore).mockImplementation(store as any);
    const first = { id: "conv-1", title: "Original conversation" };
    const second = { id: "conv-2", title: "Second conversation" };
    getConfigMock.mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue(action === "select" ? [first, second] : [first]);
    createConversationMock.mockResolvedValue(second);
    const stream = vi.fn().mockResolvedValue(createSseController().response);
    const stopTurn = vi.fn().mockResolvedValue({ turn_id: "turn-2", status: "cancelled" });
    const getTurns = vi.fn().mockResolvedValue([]);
    routeAdapter = makeAdapter({
      streamMessageRaw: stream, stopTurn, getTurns, getConversation: vi.fn().mockResolvedValue(second),
    });
    const path = "/t/tenant-1/p/proj-1/agent?keep=yes";
    try {
      const page = renderChat(path + "&conversation=conv-1");
      await screen.findByLabelText("Message input");
      const revision = store.getState().selectionRevision;
      if (action === "delete") {
        listConversationsMock.mockResolvedValue([]);
        await userEvent.click(await screen.findByRole("button", { name: "Delete conversation" }));
        await userEvent.click(await screen.findByRole("button", { name: "Delete" }));
      } else if (action === "create") {
        listConversationsMock.mockResolvedValue([first, second]);
        await userEvent.click(await screen.findByRole("button", { name: "New conversation" }));
      } else {
        await userEvent.click(await screen.findByText(second.title));
      }
      const address = () => page.router.state.location.pathname + page.router.state.location.search;
      await waitFor(() => expect(address()).toBe(action === "delete" ? path : path + "&conversation=conv-2"));
      expect(store.getState().selectionRevision).toBe(revision + 1);
      if (action !== "delete") {
        await waitFor(() => expect(screen.getByLabelText("Message input")).toBeEnabled());
        await userEvent.type(screen.getByLabelText("Message input"), "Show revenue{enter}");
        await waitFor(() => expect(stream).toHaveBeenCalledOnce());
        window.dispatchEvent(new Event("pagehide"));
        expect(JSON.parse(sessionStorage.getItem(bookmark)!)).toMatchObject({
          conversationId: second.id, sendKey: stream.mock.calls[0][4],
        });
      }
      const entry = address();
      page.unmount();
      store.getState().resetSession();
      getTurns.mockClear();
      renderChat(entry);
      if (action === "delete") {
        await screen.findByRole("button", { name: "New conversation" });
        expect(store.getState().activeConversationId).toBeNull();
        expect(getTurns).not.toHaveBeenCalled();
        return;
      }
      expect(await screen.findByText(sharedChatMessages["chat.sendUnconfirmed"])).toBeVisible();
      expect(store.getState().activeConversationId).toBe(second.id);
      expect(routeAdapter.getConversation).toHaveBeenCalledWith("proj-1", second.id);
      const stop = screen.getByRole("button", { name: "Stop generating" });
      expect(stop).toBeEnabled();
      if (action === "create") {
        await userEvent.click(stop);
        expect(stopTurn).toHaveBeenCalledWith("proj-1", second.id, { idempotency_key: stream.mock.calls[0][4] });
        expect(await screen.findByText(sharedChatMessages["turn.stopped"])).toBeVisible();
      } else {
        getTurns.mockResolvedValue([reservedBy(stream, makeTurn({ conversation_id: second.id }))]);
        expect(await screen.findByText("Revenue was 1200.", {}, { timeout: 5000 })).toBeVisible();
      }
      expect(stream).toHaveBeenCalledOnce();
    } finally {
      routeAdapter = undefined;
      sessionStorage.removeItem(bookmark);
    }
  });

  it("filters conversations by search term", async () => {
    getConfigMock.mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue([
      {
        id: "conv-1",
        project_id: "proj-1",
        title: "Revenue analysis",
        pinned_at: null,
        started_at: "2026-05-10T00:00:00Z",
        last_active_at: "2026-05-10T00:00:00Z",
        deleted_at: null,
        persona_id: null,
      },
      {
        id: "conv-2",
        project_id: "proj-1",
        title: "Cost breakdown",
        pinned_at: null,
        started_at: "2026-05-09T00:00:00Z",
        last_active_at: "2026-05-09T00:00:00Z",
        deleted_at: null,
        persona_id: null,
      },
    ]);

    renderChat();
    await waitFor(() => {
      expect(screen.getByText("Revenue analysis")).toBeTruthy();
      expect(screen.getByText("Cost breakdown")).toBeTruthy();
    });

    const searchInput = screen.getByPlaceholderText(/search/i);
    await userEvent.type(searchInput, "Revenue");

    expect(screen.getByText("Revenue analysis")).toBeTruthy();
    expect(screen.queryByText("Cost breakdown")).toBeNull();
  });

  it("displays project name in header", async () => {
    getConfigMock.mockResolvedValue({ enabled: true });
    listConversationsMock.mockResolvedValue([]);
    renderChat();
    await waitFor(() => {
      expect(screen.getByText(/Test Project/)).toBeTruthy();
    });
  });
});

describe("Shared chat thinking animation", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("cycles the supplied text GIFs every three seconds and stops on unmount", () => {
    vi.useFakeTimers();
    const { unmount } = renderSharedUi(<ThinkingIndicator />);
    const status = screen.getByRole("status", { name: "Agent is thinking" });
    const [icon, text] = Array.from(status.querySelectorAll("img"));
    expect(icon?.src).toContain("tessallite_thinking_continuous.gif");
    expect(text?.src).toContain("agent_thinking.gif");
    expect(screen.queryByText("Thinking...")).toBeNull();

    act(() => vi.advanceTimersByTime(2999));
    expect(text?.src).toContain("agent_thinking.gif");
    act(() => vi.advanceTimersByTime(1));
    expect(text?.src).toContain("getting_data.gif");
    act(() => vi.advanceTimersByTime(3000));
    expect(text?.src).toContain("tessalliting.gif");
    act(() => vi.advanceTimersByTime(3000));
    expect(text?.src).toContain("agent_thinking.gif");
    expect(icon?.src).toContain("tessallite_thinking_continuous.gif");

    const activeTimers = vi.getTimerCount();
    unmount();
    expect(vi.getTimerCount()).toBeLessThan(activeTimers);
  });

  it("keeps the stalled-stream notice beside the animation", () => {
    renderSharedUi(<ThinkingIndicator compact stalled />);
    const notice = t("chat.stillWorking");
    const status = screen.getByRole("status", { name: notice });
    expect(within(status).getByText(notice)).toBeVisible();
    expect(status.querySelectorAll("img")).toHaveLength(2);
  });

  it("uses a static logo and translated text when reduced motion is requested", () => {
    vi.stubGlobal("matchMedia", vi.fn((query: string) => ({
      matches: query === "(prefers-reduced-motion: reduce)",
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })));
    vi.useFakeTimers();
    renderSharedUi(<ThinkingIndicator compact />);
    const status = screen.getByRole("status", { name: "Agent is thinking" });
    expect(within(status).getByText("Thinking...")).toBeVisible();
    const [icon] = Array.from(status.querySelectorAll("img"));
    expect(icon?.src).toMatch(/tessallite(%20| )icon\.png/);
    expect(status.querySelector('img[src$=".gif"]')).toBeNull();
    act(() => vi.advanceTimersByTime(9000));
    expect(within(status).getByText("Thinking...")).toBeVisible();
  });
});

describe("AgentChat shared chat interaction states", () => {
  beforeEach(() => {
    useRealConversationStore.setState({
      activeConversationId: "conv-1",
      isStreaming: false,
      pendingModelId: null,
      pendingPersonaId: null,
    });
  });

  it.each([true, false])("prefills a scoped example without sending it (compact=%s)", async (compact) => {
    if (compact) useRealConversationStore.getState().startNewConversation();
    const adapter = makeAdapter({
      getSelectableModels: async (_project, scope) => scope?.example_model_id === "sales" && scope.persona_id === "manager"
        ? [{ id: "sales", name: "Sales", example_questions: ["Show units by store"] }] : [],
    });
    renderSharedUi(<RealChatCanvas compact={compact} workingScope={{
      expectedModelId: "sales", expectedModelPersonas: { sales: "manager" },
    }} />, adapter);
    await userEvent.click(await screen.findByText("Show units by store"));
    expect(screen.getByLabelText("Message input")).toHaveValue("Show units by store");
    expect(screen.getByLabelText("Message input")).toHaveFocus();
    act(() => useRealConversationStore.getState().setActiveConversation("conv-2"));
    expect(screen.getByLabelText("Message input")).toHaveValue("");
    expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
    expect(adapter.streamMessageRaw).not.toHaveBeenCalled();
  });

  it("clears only untouched suggestions when the standalone model changes", async () => {
    const store = useRealConversationStore.getState();
    store.startNewConversation();
    store.setPendingModelId("sales");
    renderSharedUi(<RealChatCanvas />, makeAdapter({
      getSelectableModels: async () => [
        { id: "sales", name: "Sales", example_questions: ["Show sales"] },
        { id: "costs", name: "Costs", example_questions: ["Show costs"] },
      ],
    }));
    await userEvent.click(await screen.findByText("Show sales"));
    act(() => store.setPendingModelId("costs"));
    expect(screen.getByLabelText("Message input")).toHaveValue("");
    await userEvent.click(await screen.findByText("Show costs"));
    await userEvent.type(screen.getByLabelText("Message input"), " by month");
    act(() => store.setPendingModelId("sales"));
    expect(screen.getByLabelText("Message input")).toHaveValue("Show costs by month");
  });

  it("uses the saved conversation's foreign persona for standalone examples", async () => {
    const adapter = makeAdapter({
      getConversation: vi.fn().mockResolvedValue({
        id: "conv-1", pinned_model_id: "sales", model_personas: { costs: "regional" },
      }),
      getSelectableModels: async (_project, scope) => {
        if (scope?.example_model_id !== "sales") return [];
        const regional = JSON.parse(scope.model_personas ?? "{}").costs === "regional";
        return [{ id: "sales", name: "Sales", example_questions: [regional ? "Regional sales" : "All sales"] }];
      },
    });
    renderSharedUi(<RealChatCanvas />, adapter);
    expect(await screen.findByText("Regional sales")).toBeVisible();
    expect(screen.queryByText("All sales")).toBeNull();
  });

  it("refreshes examples when operand choices, home group or principal change", async () => {
    let allowed = true;
    const adapter = makeAdapter({
      getSelectableModels: async (_project, scope) => {
        if (!scope || !allowed) return [];
        const label = scope.fact_group_id ?? JSON.parse(scope.model_fact_groups ?? "{}").costs
          ?? JSON.parse(scope.model_personas ?? "{}").costs ?? "All sales";
        return [{ id: "sales", name: "Sales", example_questions: [label] }];
      },
    });
    function ScopedCanvas() {
      const [step, setStep] = useState(0);
      return <>
        <button onClick={() => setStep(step + 1)}>Change selection</button>
        <RealChatCanvas workingContextKey={step < 4 ? "first-user" : "second-user"} workingScope={{
          expectedModelId: "sales",
          expectedModelPersonas: step ? { costs: "Regional costs" } : {},
          modelFactGroups: step >= 2 ? { costs: "Budget costs" } : {},
          factGroupId: step >= 3 ? "Domestic sales" : null,
        }} />
      </>;
    }
    renderSharedUi(<ScopedCanvas />, adapter);
    let previous = "All sales";
    expect(await screen.findByText(previous)).toBeVisible();
    await userEvent.click(screen.getByText(previous));
    for (const next of ["Regional costs", "Budget costs", "Domestic sales"]) {
      await userEvent.click(screen.getByRole("button", { name: "Change selection" }));
      expect(await screen.findByText(next)).toBeVisible();
      expect(screen.queryByText(previous)).toBeNull();
      if (next === "Regional costs") {
        expect(screen.getByLabelText("Message input")).toHaveValue("");
        await userEvent.click(screen.getByText(next));
        await userEvent.type(screen.getByLabelText("Message input"), " by year");
      } else {
        expect(screen.getByLabelText("Message input")).toHaveValue("Regional costs by year");
      }
      previous = next;
    }
    allowed = false;
    await userEvent.click(screen.getByRole("button", { name: "Change selection" }));
    expect(screen.queryByText(previous)).toBeNull();
  });

  it("streams thoughts incrementally with compact formatted text", async () => {
    const sse = createSseController();
    const adapter = makeAdapter({
      getTurns: vi.fn().mockResolvedValue([]),
      streamMessageRaw: vi.fn().mockResolvedValue(sse.response),
    });

    renderSharedUi(<RealChatCanvas />, adapter);

    const input = await screen.findByLabelText("Message input");
    await userEvent.type(input, "Show revenue trend");
    await userEvent.click(screen.getByRole("button", { name: "Send message" }));

    await waitFor(() => {
      expect(adapter.streamMessageRaw).toHaveBeenCalledTimes(1);
    });

    const thinkingStatus = screen.getByRole("status", { name: "Agent is thinking" });
    expect(thinkingStatus.querySelectorAll("img")).toHaveLength(2);

    act(() => {
      sse.emit("thought.delta", { text: "**Look" });
    });
    await waitFor(() => {
      expect(screen.getByText("Thought stream is available")).toBeTruthy();
    });
    await userEvent.click(
      screen.getByRole("button", { name: "Expand thought stream" }),
    );
    await waitFor(() => {
      expect(screen.getByTestId("streaming-thought")).toHaveTextContent(
        "Look",
      );
    });
    expect(screen.queryByText(/\*\*/)).toBeNull();

    act(() => {
      sse.emit("thought.delta", { text: " up\\nmonthly data" });
    });
    await waitFor(() => {
      expect(screen.getByTestId("streaming-thought")).toHaveTextContent(
        /Look up\s+monthly data/,
      );
    });
    expect(screen.queryByText(/\\n/)).toBeNull();

    act(() => {
      sse.emit("narration.delta", { text: "Revenue is ready." });
    });
    await waitFor(() => {
      expect(screen.queryByRole("status", { name: "Agent is thinking" })).toBeNull();
      expect(screen.getByText("Revenue is ready.")).toBeVisible();
    });

    act(() => {
      sse.emit("turn.completed", { turn_id: "turn-1" });
      sse.close();
    });
  });

  it("threads a per-send Idempotency-Key to streamMessageRaw (Bug-6521)", async () => {
    const sse = createSseController();
    const stream = vi.fn().mockResolvedValue(sse.response);
    const adapter = makeAdapter({
      getTurns: vi.fn().mockResolvedValue([]),
      streamMessageRaw: stream,
    });

    renderSharedUi(<RealChatCanvas />, adapter);

    const input = await screen.findByLabelText("Message input");
    await userEvent.type(input, "Show revenue trend");
    await userEvent.click(screen.getByRole("button", { name: "Send message" }));

    await waitFor(() => {
      expect(stream).toHaveBeenCalledTimes(1);
    });
    // 5th positional arg is the idempotency key.
    const key = stream.mock.calls[0][4];
    expect(typeof key).toBe("string");
    expect((key as string).length).toBeGreaterThan(0);

    act(() => {
      sse.emit("turn.completed", { turn_id: "turn-1" });
      sse.close();
    });
  });

  it("keeps a dismissed host retry available until sending is allowed", async () => {
    const notify = vi.fn();
    const resolve = vi.fn();
    const stream = vi.fn().mockResolvedValueOnce(new Response(null, { status: 500 }))
      .mockResolvedValueOnce(createSseController().response);
    function Host() {
      const [locked, setLocked] = useState(false);
      return <>
        <button onClick={() => setLocked(!locked)}>Toggle lock</button>
        <RealChatCanvas disabled={locked} onNotify={notify} onResolveNotification={resolve} />
      </>;
    }
    renderSharedUi(<Host />, makeAdapter({ streamMessageRaw: stream }));
    await userEvent.type(await screen.findByLabelText("Message input"), "Show costs{Enter}");
    await waitFor(() => expect(notify).toHaveBeenCalledOnce());
    const toggle = screen.getByRole("button", { name: "Toggle lock" });
    await userEvent.click(toggle);
    resolve.mockClear();
    act(() => notify.mock.calls[0][2].onAction());
    expect(resolve).not.toHaveBeenCalled();
    expect(stream).toHaveBeenCalledOnce();
    expect(notify).toHaveBeenCalledTimes(2);
    await userEvent.click(toggle);
    act(() => notify.mock.calls[1][2].onAction());
    await waitFor(() => expect(stream).toHaveBeenCalledTimes(2));
    expect(stream.mock.calls[1][2]).toBe("Show costs");
    expect(resolve).toHaveBeenCalledOnce();
  });

  it.each([
    [403, "stream.error.denied"],
    [404, "stream.error.missing"],
    [409, "stream.error.busy"],
  ] as const)("explains a %i refusal and leaves the question editable without retry", async (status, key) => {
    const adapter = makeAdapter({
      streamMessageRaw: vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ detail: "internal diagnostic" }), { status }),
      ),
    });
    renderSharedUi(<RealChatCanvas />, adapter);
    const input = screen.getByLabelText("Message input");
    const text = "x".repeat(7999) + "𐐀";
    fireEvent.change(input, { target: { value: text + "x" } });
    expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
    fireEvent.change(input, { target: { value: text } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(await screen.findByText(sharedChatMessages[key])).toBeVisible();
    expect(screen.getByLabelText("Message input")).toHaveValue(text);
    expect(screen.getByLabelText("Message input")).toHaveFocus();
    expect(screen.queryByRole("button", { name: "Retry sending message" })).toBeNull();
    expect(screen.queryByText("internal diagnostic")).toBeNull();
  });

  it.each([
    ["agent_disabled", "stream.error.disabled", "turn.error"],
    ["conversation_not_found", "stream.error.missing", "turn.error"],
    ["context_changed", "stream.error.context", "turn.error"],
    ["agent_disabled", "stream.error.disabled", "turn.completed"],
    ["context_changed", "stream.error.context", "turn.completed"],
  ] as const)("preserves the question on worker refusal %s via %s (%s)", async (reason, key, event) => {
    const sse = createSseController();
    const saved = makeTurn({ status: "error", user_message: "Show revenue" });
    const persisted = reason !== "conversation_not_found";
    const getTurns = vi.fn().mockResolvedValueOnce([]).mockResolvedValue([saved]);
    renderSharedUi(<RealChatCanvas />, makeAdapter({
      getTurns, streamMessageRaw: vi.fn().mockResolvedValue(sse.response),
    }));
    await userEvent.type(screen.getByLabelText("Message input"), "Show revenue{enter}");
    await waitFor(() => expect(getTurns).toHaveBeenCalledOnce());
    act(() => {
      sse.emit(event, event === "turn.completed"
        ? { status: "error", turn_id: saved.id, guardrail_actions: [{ action: "turn_refused", reason }] }
        : { reason, ...(persisted ? { turn_id: saved.id } : {}), detail: "private" });
      sse.close();
    });
    expect(await screen.findByText(sharedChatMessages[key])).toBeVisible();
    expect(screen.getByLabelText("Message input")).toHaveValue("Show revenue");
    expect(screen.queryByRole("button", { name: "Retry sending message" })).toBeNull();
    expect(screen.queryByText("private")).toBeNull();
    await waitFor(() => expect(getTurns).toHaveBeenCalledTimes(persisted ? 2 : 1));
  });

  it.each([
    ["the first read after a dropped stream", false],
    ["a later read of its pending turn", true],
  ])("ends a send as a refusal when %s finds the service refused it", async (_path, pendingFirst) => {
    const sse = createSseController();
    const stream = vi.fn().mockResolvedValue(sse.response);
    const running = makeTurn({ id: "turn-refused", status: "streaming", answer_text: null });
    const refused = {
      ...running, status: "error", answer_text: "This question was not answered.",
      guardrail_actions: [{ action: "turn_refused", reason: "context_changed" }],
    };
    const getTurns = vi.fn().mockResolvedValueOnce([]);
    if (pendingFirst) getTurns.mockImplementationOnce(async () => [reservedBy(stream, running)]);
    getTurns.mockImplementation(async () => [reservedBy(stream, refused)]);
    renderSharedUi(<RealChatCanvas />, makeAdapter({ getTurns, streamMessageRaw: stream }));
    await userEvent.type(screen.getByLabelText("Message input"), "Show revenue{enter}");
    await waitFor(() => expect(stream).toHaveBeenCalledOnce());
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      act(() => sse.close());
      if (pendingFirst) await act(() => vi.advanceTimersByTimeAsync(2_000));
      expect(await screen.findByText(sharedChatMessages["stream.error.context"])).toBeVisible();
    } finally {
      vi.useRealTimers();
    }
    expect(screen.getByLabelText("Message input")).toHaveValue("Show revenue");
    expect(screen.queryByRole("button", { name: "Retry sending message" })).toBeNull();
    expect(screen.getByText(refused.answer_text)).toBeVisible();
    expect(stream).toHaveBeenCalledOnce();
  });

  it("shows an ordinary persisted pipeline error as the turn, not as a refusal", async () => {
    const sse = createSseController();
    const stream = vi.fn().mockResolvedValue(sse.response);
    const failed = makeTurn({ status: "error", answer_text: "An internal error occurred.", guardrail_actions: null });
    const getTurns = vi.fn().mockResolvedValueOnce([])
      .mockImplementation(async () => [reservedBy(stream, failed)]);
    renderSharedUi(<RealChatCanvas />, makeAdapter({ getTurns, streamMessageRaw: stream }));
    await userEvent.type(screen.getByLabelText("Message input"), "Show revenue{enter}");
    await waitFor(() => expect(stream).toHaveBeenCalledOnce());
    act(() => sse.close());
    expect(await screen.findByText("An internal error occurred.")).toBeVisible();
    expect(screen.queryByText(sharedChatMessages["stream.error.context"])).toBeNull();
    expect(screen.getByLabelText("Message input")).toHaveValue("");
  });

  it("distinguishes a proxy context refusal from a busy conversation", async () => {
    const sse = createSseController();
    renderSharedUi(<RealChatCanvas />, makeAdapter({ streamMessageRaw: vi.fn().mockResolvedValue(sse.response) }));
    await userEvent.type(screen.getByLabelText("Message input"), "Show revenue{enter}");
    act(() => {
      sse.emit("turn.error", { reason: "refused", status: 409, context_changed: true });
      sse.close();
    });
    expect(await screen.findByText(sharedChatMessages["stream.error.context"])).toBeVisible();
    expect(screen.getByLabelText("Message input")).toHaveValue("Show revenue");
    expect(screen.queryByRole("button", { name: "Retry sending message" })).toBeNull();
  });

  it("stops a send before its reservation in one request and says when a stop is unconfirmed", async () => {
    const sse = createSseController();
    const saved = makeTurn({ status: "cancelled", answer_text: null });
    const stopTurn = vi.fn().mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValue({ turn_id: saved.id, status: saved.status });
    const adapter = makeAdapter({
      getTurns: vi.fn().mockResolvedValueOnce([]).mockResolvedValue([saved]),
      streamMessageRaw: vi.fn().mockResolvedValue(sse.response),
      stopTurn,
    });
    renderSharedUi(<RealChatCanvas />, adapter);
    await userEvent.type(screen.getByLabelText("Message input"), saved.user_message + "{enter}");
    const key = vi.mocked(adapter.streamMessageRaw).mock.calls[0][4];
    vi.useFakeTimers();
    try {
      fireEvent.click(screen.getByRole("button", { name: "Stop generating" }));
      await act(async () => {});
      expect(screen.getByText(sharedChatMessages["turn.stopUnconfirmed"])).toBeVisible();
      expect(screen.getByText(sharedChatMessages["turn.stopping"])).toBeVisible();
      expect(screen.getByText(saved.user_message)).toBeVisible();
      await act(async () => { await vi.advanceTimersByTimeAsync(2_010); });
      expect(stopTurn.mock.calls).toEqual(Array(2).fill(
        ["proj-1", "conv-1", { idempotency_key: key, user_message: saved.user_message }]));
      expect(adapter.streamMessageRaw).toHaveBeenCalledTimes(1);
      expect(screen.getByText(sharedChatMessages["turn.stopped"])).toBeVisible();
      expect(screen.queryByText(sharedChatMessages["turn.stopUnconfirmed"])).toBeNull();
      expect(screen.getAllByText(saved.user_message)).toHaveLength(1);
      expect(screen.getByLabelText("Message input")).toBeEnabled();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    ["ok", "Revenue was 1200."],
    ["judge_pending", sharedChatMessages["judge.evaluating"]],
  ])("shows the saved turn when it reached %s before Stop arrived", async (status, shown) => {
    const sse = createSseController();
    const stream = vi.fn().mockResolvedValue(sse.response);
    const saved = makeTurn({ status, judge_pending: status === "judge_pending" });
    const getTurns = vi.fn().mockResolvedValueOnce([]).mockResolvedValue([saved]);
    const stopTurn = vi.fn().mockResolvedValue({ turn_id: saved.id, status });
    renderSharedUi(<RealChatCanvas />, makeAdapter({ getTurns, streamMessageRaw: stream, stopTurn }));
    await userEvent.type(screen.getByLabelText("Message input"), saved.user_message + "{enter}");
    await userEvent.click(screen.getByRole("button", { name: "Stop generating" }));
    expect(await screen.findByText(shown)).toBeVisible();
    expect(screen.queryByText(sharedChatMessages["turn.stopped"])).toBeNull();
    expect(screen.queryByText(sharedChatMessages["turn.stopping"])).toBeNull();
    expect(stopTurn).toHaveBeenCalledOnce();
    expect(stream).toHaveBeenCalledOnce();
  });

  it("ends an outstanding Stop when the original send is refused before reservation", async () => {
    const sse = createSseController();
    const adapter = makeAdapter({
      streamMessageRaw: vi.fn().mockResolvedValue(sse.response),
      // The Stop request is still on its way when the refusal arrives.
      stopTurn: vi.fn().mockReturnValue(new Promise(() => {})),
    });
    renderSharedUi(<RealChatCanvas />, adapter);
    await userEvent.type(screen.getByLabelText("Message input"), "Show revenue{enter}");
    await userEvent.click(screen.getByRole("button", { name: "Stop generating" }));
    act(() => {
      sse.emit("turn.error", { reason: "refused", status: 403 });
      sse.close();
    });
    expect(await screen.findByText(sharedChatMessages["stream.error.denied"])).toBeVisible();
    expect(screen.getByLabelText("Message input")).toHaveValue("Show revenue");
    expect(screen.queryByText(sharedChatMessages["turn.stopping"])).toBeNull();
    expect(adapter.streamMessageRaw).toHaveBeenCalledTimes(1);
  });

  it("ignores the old subscriber when switching conversations during a send", async () => {
    const sse = createSseController();
    const adapter = makeAdapter({ streamMessageRaw: vi.fn().mockResolvedValue(sse.response) });
    renderSharedUi(<RealChatCanvas />, adapter);
    await userEvent.type(screen.getByLabelText("Message input"), "First question{enter}");
    act(() => sse.emit("narration.delta", { text: "First answer" }));
    await screen.findByText("First answer");
    act(() => useRealConversationStore.getState().setActiveConversation("conv-2"));
    expect(screen.queryByText("First answer")).toBeNull();
    expect(screen.queryByText("First question")).toBeNull();
    expect(screen.getByLabelText("Message input")).toBeEnabled();
  });

  it("withdraws the retry of a failed question when another conversation opens", async () => {
    // Bug-19255: a retry belongs to the conversation of the failed question.
    const sse = createSseController();
    sse.emit("turn.error", upstreamFailure);
    sse.close();
    const stream = vi.fn().mockResolvedValue(sse.response);
    renderSharedUi(<RealChatCanvas />, makeAdapter({ streamMessageRaw: stream }));
    await userEvent.type(screen.getByLabelText("Message input"), "First question{enter}");
    await screen.findByRole("button", { name: "Retry sending message" });
    act(() => useRealConversationStore.getState().setActiveConversation("conv-2"));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Retry sending message" })).toBeNull());
    expect(screen.getByLabelText("Message input")).toHaveValue("");
    expect(stream).toHaveBeenCalledOnce();
  });

  it.each(["started", "unconfirmed"])("keeps the current Stop and reload identity after an obsolete poll (%s)", async (state) => {
    const first = createSseController();
    const second = createSseController();
    const stream = vi.fn().mockResolvedValueOnce(first.response).mockResolvedValueOnce(second.response);
    const stopTurn = vi.fn().mockResolvedValue({ turn_id: "turn-2", status: "cancelled" });
    let release!: (rows: TurnResponse[]) => void;
    const late = new Promise<TurnResponse[]>((resolve) => { release = resolve; });
    const getTurns = vi.fn().mockResolvedValue([]);
    const bookmark = "tessallite.chat.pending";
    renderSharedUi(<RealChatCanvas />, makeAdapter({ getTurns, stopTurn, streamMessageRaw: stream }));
    await userEvent.type(screen.getByLabelText("Message input"), "First question{enter}");
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      first.close();
      const notice = sharedChatMessages["chat.sendUnconfirmed"];
      await screen.findByText(notice);
      getTurns.mockReturnValueOnce(late);
      await act(() => vi.advanceTimersByTimeAsync(2000));
      expect(getTurns.mock.results.at(-1)?.value).toBe(late);
      act(() => useRealConversationStore.getState().setActiveConversation("conv-2"));
      await userEvent.type(screen.getByLabelText("Message input"), "Second question{enter}");
      await waitFor(() => expect(stream).toHaveBeenCalledTimes(2));
      const key = stream.mock.calls[1][4];
      if (state === "started") {
        second.emit("turn.started", { turn_id: "turn-2" });
        second.emit("narration.delta", { text: "Second answer" });
        await screen.findByText("Second answer");
      } else {
        second.close();
        await screen.findByText(notice);
      }
      await act(async () => { release([reservedBy(stream, makeTurn())]); await late; });
      if (state === "unconfirmed") expect(screen.getByText(notice)).toBeVisible();
      window.dispatchEvent(new Event("pagehide"));
      expect(JSON.parse(sessionStorage.getItem(bookmark)!)).toEqual({
        projectId: "proj-1", conversationId: "conv-2",
        ...(state === "started" ? { turnId: "turn-2" } : { sendKey: key }),
      });
      fireEvent.click(screen.getByRole("button", { name: "Stop generating" }));
      expect(stopTurn).toHaveBeenCalledWith("proj-1", "conv-2", state === "started"
        ? { turn_id: "turn-2" } : { idempotency_key: key, user_message: "Second question" });
      expect(await screen.findByText(sharedChatMessages["turn.stopped"])).toBeVisible();
      expect(screen.getByText("Second question")).toBeVisible();
    } finally {
      sessionStorage.removeItem(bookmark);
      vi.useRealTimers();
    }
  });

  it("keeps narration on Stop across the saved turn refresh", async () => {
    const sse = createSseController();
    const turn = makeTurn({ status: "cancelled", answer_text: null });
    const adapter = makeAdapter({
      streamMessageRaw: vi.fn().mockResolvedValue(sse.response),
      getTurns: vi.fn().mockResolvedValueOnce([]).mockResolvedValue([turn]),
      stopTurn: vi.fn().mockResolvedValue({ turn_id: turn.id, status: turn.status }),
    });
    renderSharedUi(<RealChatCanvas />, adapter);
    await userEvent.type(screen.getByLabelText("Message input"), turn.user_message + "{enter}");
    act(() => {
      sse.emit("turn.started", { turn_id: turn.id });
      sse.emit("narration.delta", { text: "Partial revenue" });
    });
    await screen.findByText("Partial revenue");
    await userEvent.click(screen.getByRole("button", { name: "Stop generating" }));
    expect(adapter.stopTurn).toHaveBeenCalledWith("proj-1", "conv-1", { turn_id: turn.id });
    await waitFor(() => expect(adapter.getTurns).toHaveBeenCalledTimes(2));
    expect(screen.getByText("Partial revenue")).toBeVisible();
    expect(screen.getByText(sharedChatMessages["turn.stopped"])).toBeVisible();
    expect(screen.getAllByText(turn.user_message)).toHaveLength(1);
    expect(screen.getByLabelText("Message input")).toHaveFocus();
  });

  it("recovers a pending conversation after reload and follows review through the last verdict", async () => {
    const pending = makeTurn({ judge_pending: true });
    const reviewed = { ...pending, judge_pending: false, judge_verdict: "warn", judge_metrics: { Accuracy: 0.9 } };
    const getTurns = vi.fn().mockResolvedValue([pending]);
    const adapter = makeAdapter({ getTurns });
    const first = renderSharedUi(<RealChatCanvas />, adapter);
    await screen.findByText(sharedChatMessages["judge.evaluating"]);
    window.dispatchEvent(new Event("pagehide"));
    first.unmount();
    useRealConversationStore.getState().resetSession();
    renderSharedUi(<RealChatCanvas />, adapter);
    await screen.findByText(sharedChatMessages["judge.evaluating"]);
    getTurns.mockResolvedValue([reviewed]);
    const toggle = await screen.findByRole("button", { name: sharedChatMessages["judge.concerned"] }, { timeout: 4000 });
    toggle.focus();
    await userEvent.keyboard("{Enter}");
    expect(await screen.findByText("Accuracy: 0.9")).toBeVisible();
    expect(adapter.streamMessageRaw).not.toHaveBeenCalled();
  });

  it.each(["stop", "delayed answer"])("follows an unconfirmed send after reload (%s)", async (scenario) => {
    const sse = createSseController();
    const stream = vi.fn().mockResolvedValue(sse.response);
    const answered = makeTurn({ id: "turn-reloaded", answer_text: "Revenue was 1200." });
    const getTurns = vi.fn().mockResolvedValue([]);
    const stopTurn = vi.fn().mockResolvedValue({ turn_id: answered.id, status: "cancelled" });
    const adapter = makeAdapter({ getTurns, streamMessageRaw: stream, stopTurn });
    const first = renderSharedUi(<RealChatCanvas />, adapter);
    await userEvent.type(screen.getByLabelText("Message input"), "Show revenue{enter}");
    await waitFor(() => expect(stream).toHaveBeenCalledOnce());
    window.dispatchEvent(new Event("pagehide"));
    first.unmount();
    useRealConversationStore.getState().resetSession();
    const bookmark = "tessallite.chat.pending";
    const key = stream.mock.calls[0][4];
    const pending = { projectId: "proj-1", conversationId: "conv-1", sendKey: key };
    expect(JSON.parse(sessionStorage.getItem(bookmark)!)).toEqual(pending);
    if (scenario === "delayed answer") vi.useFakeTimers({ shouldAdvanceTime: true });
    renderSharedUi(<RealChatCanvas />, adapter);
    const notice = await screen.findByText(sharedChatMessages["chat.sendUnconfirmed"]);
    expect(notice.closest('[role="status"]')).toBeVisible();
    const stop = screen.getByRole("button", { name: "Stop generating" });
    window.dispatchEvent(new Event("pagehide"));
    expect(JSON.parse(sessionStorage.getItem(bookmark)!)).toEqual(pending);
    expect(useRealConversationStore.getState().activeConversationId).toBe("conv-1");
    expect(stream).toHaveBeenCalledOnce();
    if (scenario === "stop") {
      await userEvent.click(stop);
      expect(stopTurn).toHaveBeenCalledWith("proj-1", "conv-1", { idempotency_key: key });
      expect(await screen.findByText(sharedChatMessages["turn.stopped"])).toBeVisible();
    } else {
      try {
        getTurns.mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce([])
          .mockImplementation(async () => [reservedBy(stream, answered)]);
        for (const delay of [2000, 2000, 4000]) {
          await act(() => vi.advanceTimersByTimeAsync(delay));
        }
        expect(await screen.findByText("Revenue was 1200.")).toBeVisible();
      } finally {
        vi.useRealTimers();
      }
    }
    expect(screen.queryByText(sharedChatMessages["chat.sendUnconfirmed"])).toBeNull();
    expect(sessionStorage.getItem(bookmark)).toBeNull();
    expect(stream).toHaveBeenCalledOnce();
  });

  it("does not restore a reloaded conversation that was deleted meanwhile", async () => {
    const pending = makeTurn({ judge_pending: true });
    const getConversation = vi.fn().mockResolvedValue({
      id: "conv-1", project_id: "proj-1", title: "Conversation", pinned_at: null,
      started_at: "2026-06-21T00:00:00Z", last_active_at: "2026-06-21T00:00:00Z",
      deleted_at: "2026-06-22T00:00:00Z", persona_id: null, pinned_model_id: null,
    });
    const adapter = makeAdapter({ getTurns: vi.fn().mockResolvedValue([pending]), getConversation });
    const first = renderSharedUi(<RealChatCanvas />, adapter);
    await screen.findByText(sharedChatMessages["judge.evaluating"]);
    window.dispatchEvent(new Event("pagehide"));
    first.unmount();
    useRealConversationStore.getState().resetSession();
    renderSharedUi(<RealChatCanvas />, adapter);
    await waitFor(() => expect(getConversation).toHaveBeenCalledWith("proj-1", "conv-1"));
    await waitFor(() => expect(sessionStorage.getItem("tessallite.chat.pending")).toBeNull());
    expect(useRealConversationStore.getState().activeConversationId).toBeNull();
  });

  it.each(["fallback_error", "upstream_error", "delayed fallback", "delayed upstream"])(
    "recovers the saved answer after a proxy failure (%s)", async (scenario) => {
      const sse = createSseController();
      const stream = vi.fn().mockResolvedValue(sse.response);
      const getTurns = vi.fn().mockResolvedValue([]);
      renderSharedUi(<RealChatCanvas />, makeAdapter({ getTurns, streamMessageRaw: stream }));
      await userEvent.type(await screen.findByLabelText("Message input"), "Show revenue{enter}");
      await waitFor(() => expect(stream).toHaveBeenCalledOnce());
      const delayed = scenario.startsWith("delayed");
      if (delayed) vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        if (delayed) getTurns.mockRejectedValueOnce(new Error("History unavailable"));
        if (scenario === "delayed fallback") getTurns.mockResolvedValueOnce([]);
        getTurns.mockResolvedValue([reservedBy(stream, makeTurn())]);
        sse.emit("turn.error", scenario.includes("upstream") ? upstreamFailure : {
          reason: "fallback_error", detail: "Could not retrieve a response from the service.",
        });
        sse.close();
        if (delayed) {
          expect(await screen.findByText(sharedChatMessages["chat.sendUnconfirmed"])).toBeVisible();
          expect(screen.getByRole("button", { name: "Stop generating" })).toBeEnabled();
          await act(() => vi.advanceTimersByTimeAsync(2000));
          if (scenario === "delayed fallback") {
            expect(screen.getByText(sharedChatMessages["chat.sendUnconfirmed"])).toBeVisible();
            expect(screen.queryByRole("button", { name: "Retry sending message" })).toBeNull();
            await act(() => vi.advanceTimersByTimeAsync(2000));
          }
        }
        expect(await screen.findByText("Revenue was 1200.")).toBeVisible();
        expect(screen.queryByRole("button", { name: "Retry sending message" })).toBeNull();
        expect(stream).toHaveBeenCalledOnce();
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it.each(["HTTP", "proxy", "HTTP outage", "proxy outage"])("keeps failed sends editable and submits retry only once (%s)", async (transport) => {
    const sse = createSseController();
    sse.emit("turn.error", upstreamFailure);
    sse.close();
    const getTurns = vi.fn().mockResolvedValue([]);
    const adapter = makeAdapter({
      getTurns,
      streamMessageRaw: vi
        .fn()
        .mockResolvedValueOnce(
          transport.startsWith("proxy") ? sse.response : new Response(JSON.stringify({ error: "Network down" }), {
            status: 503,
            headers: { "Content-Type": "application/json" },
          }),
        )
        .mockResolvedValueOnce(new Response(null, { status: 200 })),
    });

    renderSharedUi(<RealChatCanvas />, adapter);

    const input = await screen.findByLabelText("Message input");
    await userEvent.type(input, "Correct this question");
    const outage = transport.endsWith("outage");
    if (outage) getTurns.mockRejectedValueOnce(new Error("History unavailable"));
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    if (outage) {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        expect(await screen.findByText(sharedChatMessages["chat.sendUnconfirmed"])).toBeVisible();
        await act(() => vi.advanceTimersByTimeAsync(2000));
        expect(screen.queryByText(sharedChatMessages["chat.sendUnconfirmed"])).toBeNull();
      } finally {
        vi.useRealTimers();
      }
    }

    await waitFor(() => {
      expect(screen.getByLabelText("Message input")).toHaveValue(
        "Correct this question",
      );
    });

    expect(adapter.streamMessageRaw).toHaveBeenCalledOnce();
    await userEvent.click(
      screen.getByRole("button", { name: "Retry sending message" }),
    );

    await waitFor(() => {
      expect(adapter.streamMessageRaw).toHaveBeenCalledTimes(2);
    });
    // The service answered with an error before any turn showed the send's
    // key: Retry repeats the same send, which the service runs at most once.
    const calls = vi.mocked(adapter.streamMessageRaw).mock.calls;
    expect(calls[1][4]).toBe(calls[0][4]);
  });

  it("shows the safe diagnosis and persisted turn from an idempotent error replay (Bug-12424)", async () => {
    const detail = "The model service is temporarily unavailable. Please try again shortly.";
    const persisted = makeTurn({
      id: "replayed-error", status: "error",
      user_message: "Define revenue", answer_text: detail,
    });
    const sse = createSseController();
    const getTurns = vi.fn().mockResolvedValueOnce([]).mockResolvedValue([persisted]);
    const adapter = makeAdapter({ getTurns, streamMessageRaw: vi.fn().mockResolvedValue(sse.response) });
    renderSharedUi(<RealChatCanvas />, adapter);
    await userEvent.type(await screen.findByLabelText("Message input"), "Define revenue");
    await userEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(adapter.streamMessageRaw).toHaveBeenCalledTimes(1));
    act(() => {
      sse.emit("turn.error", { turn_id: persisted.id, detail });
      sse.close();
    });
    await waitFor(() => {
      expect(getTurns.mock.calls.length).toBeGreaterThanOrEqual(2);
      expect(screen.getAllByText(detail).length).toBeGreaterThanOrEqual(1);
    });
    expect(screen.queryByText(t("chat.requestError"))).toBeNull();
    expect(screen.getByLabelText("Message input")).toHaveValue("Define revenue");
    expect(adapter.streamMessageRaw).toHaveBeenCalledTimes(1);
  });

  it.each([undefined, "", 42])("falls back for an error replay without safe detail: %s", async (detail) => {
    const sse = createSseController();
    const adapter = makeAdapter({
      getTurns: vi.fn().mockResolvedValue([]),
      streamMessageRaw: vi.fn().mockResolvedValue(sse.response),
    });
    renderSharedUi(<RealChatCanvas />, adapter);
    await userEvent.type(await screen.findByLabelText("Message input"), "Define revenue");
    await userEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(adapter.streamMessageRaw).toHaveBeenCalledTimes(1));
    act(() => {
      sse.emit("turn.error", { detail });
      sse.close();
    });
    expect(await screen.findByText(t("chat.requestError"))).toBeVisible();
  });

  it.each([
    { when: "before", persisted: "down" },
    { when: "during", persisted: "up" },
    { when: "during", persisted: "down" },
  ])("shows persisted $persisted when feedback is saved $when recovery", async ({ when, persisted }) => {
    const qc = new QueryClient();
    const sse = createSseController();
    const earlier = makeTurn();
    let recover!: (turns: TurnResponse[]) => void;
    const recovery = new Promise<TurnResponse[]>((resolve) => { recover = resolve; });
    const answer = makeTurn({ id: "new", user_message: "Next question", answer_text: "Recovered" });
    const stream = vi.fn().mockResolvedValue(sse.response);
    const getTurns = vi.fn().mockResolvedValueOnce([earlier]).mockReturnValueOnce(recovery)
      .mockImplementation(async () => [
        { ...earlier, user_feedback: { vote: persisted, comment: null } }, reservedBy(stream, answer),
      ]);
    renderSharedUi(<RealChatCanvas feedbackEnabled onFeedback={() => {
      qc.setQueryData(["turns", "proj-1", "conv-1"], [
        { ...earlier, user_feedback: { vote: "up", comment: null } },
      ]);
    }} />, makeAdapter({ getTurns, streamMessageRaw: stream }), true, qc);
    await userEvent.type(await screen.findByLabelText("Message input"), "Next question");
    await userEvent.click(screen.getByRole("button", { name: "Send message" }));
    const vote = () => userEvent.click(screen.getByRole("button", { name: "Helpful" }));
    if (when === "before") await vote();
    act(() => {
      sse.emit("narration.delta", { text: "Working" });
      sse.close();
    });
    await waitFor(() => expect(getTurns).toHaveBeenCalledTimes(2));
    if (when === "during") await vote();
    recover([when === "before"
      ? { ...earlier, user_feedback: { vote: "down", comment: null } }
      : earlier, reservedBy(stream, answer)]);
    expect(await screen.findByText("Recovered")).toBeVisible();
    await waitFor(() => {
      expect(screen.getAllByRole("button", { name: "Helpful" })[0])
        .toHaveAttribute("aria-pressed", String(persisted === "up"));
      expect(screen.getAllByRole("button", { name: "Not helpful" })[0])
        .toHaveAttribute("aria-pressed", String(persisted === "down"));
    });
  });

  it("reconciles a persisted turn on stream onError instead of showing error + retry (Bug-8336)", async () => {
    // Stream closes WITHOUT a terminal event -> messagesStream raises onError,
    // but the server DID persist the turn. getTurns returns empty on the
    // initial load, then the persisted turn once ChatCanvas refetches from
    // onError. The user must see the answer, NOT an error/retry that would
    // re-ask the already-answered question.
    const persistedTurn = makeTurn({
      id: "turn-persisted",
      user_message: "What is revenue?",
      answer_text: "Revenue was 1200.",
    });
    const sse = createSseController();
    const stream = vi.fn().mockResolvedValue(sse.response);
    const getTurns = vi
      .fn()
      .mockResolvedValueOnce([]) // initial load
      .mockImplementationOnce(async () => [reservedBy(stream, persistedTurn)]) // onError reconcile read
      .mockRejectedValue(new Error("network down")); // any later read fails
    const adapter = makeAdapter({
      getTurns,
      streamMessageRaw: stream,
    });

    renderSharedUi(<RealChatCanvas />, adapter);

    const input = await screen.findByLabelText("Message input");
    await userEvent.type(input, "What is revenue?");
    await userEvent.click(screen.getByRole("button", { name: "Send message" }));

    await waitFor(() => {
      expect(stream).toHaveBeenCalledTimes(1);
    });

    // Deliver content then close with NO terminal event -> onError path. No
    // turn.started arrives, so the send finds its turn by its send key.
    act(() => {
      sse.emit("narration.delta", { text: "Revenue was" });
      sse.close();
    });

    // The persisted answer from the reconcile read is shown, even though
    // every later read fails.
    await waitFor(() => {
      expect(screen.getByText("Revenue was 1200.")).toBeTruthy();
    });
    expect(screen.queryByRole("status", { name: "Agent is thinking" })).toBeNull();
    expect(
      screen.queryByText(sharedChatMessages["chat.connectionError"]),
    ).toBeNull();

    // No error toast and no retry button are offered. Bug-8370 — the toast
    // now resolves through the typed StreamErrorCode -> friendly i18n
    // message map (never the messagesStream.ts raw engine text), so assert
    // against the current friendly copy rather than a stale literal.
    expect(
      screen.queryByText(sharedChatMessages["stream.error.unexpectedEnd"]),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Retry sending message" }),
    ).toBeNull();

    // A follow-up refetch was made (reconcile), and no duplicate send occurred.
    expect(getTurns.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(stream).toHaveBeenCalledTimes(1);
  });

  it("follows a dropped send whose turn is not visible yet until it appears, without a retry", async () => {
    const sse = createSseController();
    const stream = vi
      .fn()
      .mockResolvedValueOnce(sse.response)
      .mockResolvedValue(new Response(null, { status: 200 }));
    const running = makeTurn({ id: "turn-late", user_message: "What is revenue?", status: "streaming", answer_text: null });
    const answered = { ...running, status: "ok", answer_text: "Revenue was 1200." };
    const getTurns = vi
      .fn()
      .mockResolvedValueOnce([]) // initial load
      .mockResolvedValueOnce([]) // read after the drop: not reserved yet
      .mockImplementationOnce(async () => [reservedBy(stream, running)])
      .mockImplementationOnce(async () => []) // a read that misses the known turn
      .mockImplementation(async () => [reservedBy(stream, answered)]);
    const adapter = makeAdapter({ getTurns, streamMessageRaw: stream });

    renderSharedUi(<RealChatCanvas />, adapter);
    await userEvent.type(await screen.findByLabelText("Message input"), "What is revenue?");
    await userEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(stream).toHaveBeenCalledTimes(1));

    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      act(() => {
        sse.close(); // dropped before turn.started
      });
      expect(await screen.findByText(sharedChatMessages["chat.sendUnconfirmed"])).toBeVisible();
      expect(screen.queryByRole("button", { name: "Retry sending message" })).toBeNull();
      expect(screen.getByRole("status", { name: "Agent is thinking" })).toBeTruthy();
      await act(() => vi.advanceTimersByTimeAsync(2_000));
      await waitFor(() => expect(getTurns).toHaveBeenCalledTimes(3));
      expect(screen.queryByText(sharedChatMessages["chat.sendUnconfirmed"])).toBeNull();
      await act(() => vi.advanceTimersByTimeAsync(2_000));
      await waitFor(() => expect(getTurns).toHaveBeenCalledTimes(4));
      expect(screen.getByRole("status", { name: "Agent is thinking" })).toBeTruthy();
      await act(() => vi.advanceTimersByTimeAsync(4_000));
      expect(await screen.findByText("Revenue was 1200.")).toBeVisible();
    } finally {
      vi.useRealTimers();
    }
    expect(screen.queryByRole("button", { name: "Retry sending message" })).toBeNull();
    expect(screen.getAllByText("What is revenue?")).toHaveLength(1);
    expect(stream).toHaveBeenCalledTimes(1);

    // A deliberate next send is a new logical send with its own key.
    await userEvent.type(screen.getByLabelText("Message input"), "What is revenue?{enter}");
    await waitFor(() => expect(stream).toHaveBeenCalledTimes(2));
    expect(stream.mock.calls[1][4]).not.toBe(stream.mock.calls[0][4]);
  });

  it("keeps initial history during setup but discards a late released answer after a context switch", async () => {
    let load!: (rows: TurnResponse[]) => void;
    const getTurns = vi.fn(() => new Promise<TurnResponse[]>((resolve) => { load = resolve; }));
    const sse = createSseController();
    const stream = vi.fn().mockResolvedValue(sse.response);
    function Host() {
      const [group, choose] = useState("");
      return <>
        <button onClick={() => choose(group ? "budget" : "sales")}>Choose group</button>
        <RealChatCanvas workingContextKey={group} disabled={!group} />
      </>;
    }
    renderSharedUi(<Host />, makeAdapter({ getTurns, streamMessageRaw: stream }));
    const choose = screen.getByRole("button", { name: "Choose group" });
    fireEvent.click(choose);
    const earlier = makeTurn({ id: "earlier", user_message: "Earlier question", answer_text: "Earlier answer" });
    await act(async () => { load([earlier]); });
    expect(await screen.findByText("Earlier answer")).toBeVisible();
    await userEvent.type(screen.getByLabelText("Message input"), "Show revenue{enter}");
    await waitFor(() => expect(stream).toHaveBeenCalled());
    act(() => {
      sse.emit("turn.completed", { turn_id: "turn-1", status: "ok", judge_pending: true });
      sse.close();
    });
    await waitFor(() => expect(getTurns).toHaveBeenCalledTimes(2));
    fireEvent.click(choose);
    vi.useFakeTimers();
    try {
      await act(async () => {
        load([earlier, makeTurn({ judge_pending: true })]);
        await vi.advanceTimersByTimeAsync(1);
      });
    } finally {
      vi.useRealTimers();
    }
    expect(screen.queryByText("Revenue was 1200.")).toBeNull();
    expect(screen.queryByText(t("judge.evaluating"))).toBeNull();
  });

  it.each(["live", "replay", "reload", "another send"])(
    "follows a released review after the first completion history read fails (%s)",
    async (scenario) => {
      const pending = makeTurn({ judge_pending: true });
      const reviewed = { ...pending, judge_pending: false, judge_verdict: "warn", judge_metrics: { Accuracy: 0.9 } };
      const sse = createSseController();
      const next = createSseController();
      const stream = vi.fn().mockResolvedValueOnce(sse.response).mockResolvedValue(next.response);
      const getTurns = vi.fn().mockResolvedValueOnce([])
        .mockRejectedValueOnce(new Error("History temporarily unavailable"))
        .mockResolvedValueOnce([]) // snapshot before the reservation
        .mockResolvedValue([pending]);
      const adapter = makeAdapter({ getTurns, streamMessageRaw: stream });
      const first = renderSharedUi(<RealChatCanvas />, adapter);
      const input = await screen.findByLabelText("Message input");
      await userEvent.type(input, pending.user_message + "{enter}");
      await waitFor(() => expect(stream).toHaveBeenCalledTimes(1));
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        act(() => {
          if (scenario !== "replay") sse.emit("turn.started", { turn_id: pending.id });
          sse.emit("turn.completed", {
            turn_id: pending.id, status: "ok", judge_pending: true, answer_text: pending.answer_text,
          });
          sse.close();
        });
        await screen.findByText(t("chat.connectionError"));
        expect(screen.queryByRole("button", { name: "Stop generating" })).toBeNull();
        if (scenario === "reload") {
          window.dispatchEvent(new Event("pagehide"));
          expect(JSON.parse(sessionStorage.getItem("tessallite.chat.pending")!)).toEqual({
            projectId: "proj-1", conversationId: "conv-1", turnId: pending.id,
          });
          first.unmount();
          useRealConversationStore.getState().resetSession();
          renderSharedUi(<RealChatCanvas />, adapter);
        } else if (scenario === "another send") {
          fireEvent.change(input, { target: { value: "Show cost" } });
          fireEvent.keyDown(input, { key: "Enter" });
          await waitFor(() => expect(stream).toHaveBeenCalledTimes(2));
        }
        await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
        expect(await screen.findByText(t("judge.evaluating"))).toBeVisible();
        expect(screen.getByText(pending.user_message)).toBeVisible();
        expect(screen.getByText(pending.answer_text!)).toBeVisible();
        expect(screen.queryByText(t("chat.connectionError"))).toBeNull();
        getTurns.mockResolvedValue([reviewed]);
        await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
        fireEvent.click(await screen.findByRole("button", { name: t("judge.concerned") }));
        expect(await screen.findByText("Accuracy: 0.9")).toBeVisible();
        expect(stream).toHaveBeenCalledTimes(scenario === "another send" ? 2 : 1);
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("reports a completed answer that could not be loaded instead of showing nothing", async () => {
    // The stream completes, but reading the saved turn fails: the chat says
    // so rather than ending the send with neither the answer nor an error.
    const sse = createSseController();
    const getTurns = vi
      .fn()
      .mockResolvedValueOnce([]) // initial load
      .mockRejectedValue(new Error("network down"));
    const stream = vi.fn().mockResolvedValue(sse.response);
    const adapter = makeAdapter({ getTurns, streamMessageRaw: stream });

    renderSharedUi(<RealChatCanvas />, adapter);

    const input = await screen.findByLabelText("Message input");
    await userEvent.type(input, "What is revenue?");
    await userEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => {
      expect(stream).toHaveBeenCalledTimes(1);
    });

    act(() => {
      sse.emit("turn.completed", { turn_id: "turn-done", status: "ok" });
      sse.close();
    });

    expect(
      await screen.findByText(sharedChatMessages["chat.connectionError"]),
    ).toBeTruthy();
    expect(stream).toHaveBeenCalledTimes(1);
  });

  it("waits for a dropped send's running turn and offers Retry when the service cut it off", async () => {
    const running = makeTurn({
      id: "turn-placeholder",
      user_message: "What is revenue?",
      answer_text: null,
      status: "streaming",
    });
    const cutOff = { ...running, status: "interrupted", answer_text: "This answer was interrupted before it finished. Please ask again." };
    const sse = createSseController();
    const getTurns = vi
      .fn()
      .mockResolvedValueOnce([]) // initial load
      .mockImplementationOnce(async () => [reservedBy(stream, running)]) // read after the drop
      .mockImplementation(async () => [reservedBy(stream, cutOff)]); // read while waiting
    const stream = vi
      .fn()
      .mockResolvedValueOnce(sse.response)
      .mockResolvedValue(new Response(null, { status: 200 }));
    const adapter = makeAdapter({ getTurns, streamMessageRaw: stream });

    renderSharedUi(<RealChatCanvas />, adapter);

    const input = await screen.findByLabelText("Message input");
    await userEvent.type(input, "What is revenue?");
    await userEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => {
      expect(stream).toHaveBeenCalledTimes(1);
    });

    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      act(() => {
        sse.close(); // dropped: no terminal event
      });
      await waitFor(() => expect(getTurns).toHaveBeenCalledTimes(2));
      await act(async () => {});
      expect(
        screen.queryByRole("button", { name: "Retry sending message" }),
      ).toBeNull();
      await act(() => vi.advanceTimersByTimeAsync(2_000));
      const retryBtn = await screen.findByRole(
        "button", { name: "Retry sending message" }, { timeout: 3_000 },
      );
      expect(screen.getByLabelText("Message input")).toHaveValue(
        "What is revenue?",
      );
      await userEvent.click(retryBtn);
      await waitFor(() => {
        expect(stream).toHaveBeenCalledTimes(2);
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(["polling", "replay"])("keeps a stopped answer and partial narration after %s", async (path) => {
    const running = makeTurn({ id: "turn-placeholder", user_message: "What is revenue?",
      answer_text: null, status: "streaming" });
    const sse = createSseController();
    const stream = vi.fn().mockResolvedValue(sse.response);
    const getTurns = vi.fn().mockResolvedValueOnce([]);
    if (path === "polling") getTurns.mockImplementationOnce(async () => [reservedBy(stream, running)]);
    getTurns.mockImplementation(async () => [reservedBy(stream, {
      ...running, status: "cancelled", user_message: path === "polling" ? "" : running.user_message,
    })]);
    renderSharedUi(<RealChatCanvas />, makeAdapter({ getTurns, streamMessageRaw: stream }));
    await userEvent.type(screen.getByLabelText("Message input"), running.user_message + "{enter}");
    act(() => {
      sse.emit("turn.started", { turn_id: running.id });
      sse.emit("narration.delta", { text: "Partial revenue" });
    });
    await screen.findByText("Partial revenue");
    act(() => {
      if (path === "replay") sse.emit("turn.completed", { turn_id: running.id, status: "cancelled" });
      sse.close();
    });
    expect(await screen.findByText(sharedChatMessages["turn.stopped"], undefined, { timeout: 4000 })).toBeVisible();
    expect(screen.getByText(running.user_message)).toBeVisible();
    expect(screen.getByText("Partial revenue")).toBeVisible();
    expect(screen.getByLabelText("Message input")).toHaveValue("");
    expect(screen.queryByRole("button", { name: "Retry sending message" })).toBeNull();
    expect(screen.queryByText(sharedChatMessages["chat.connectionError"])).toBeNull();
    expect(screen.queryByText(sharedChatMessages["stream.error.networkError"])).toBeNull();
    expect(stream).toHaveBeenCalledOnce();
  });

  it("waits for a replayed answer held for review and then shows it", async () => {
    // Bug-13568. A retried send replays its stored turn as `turn.completed` with status
    // `judge_pending`. That is not the answer yet: the chat keeps waiting and
    // shows the answer once its review has released it.
    const held = "This answer is being held for review. Please try again shortly.";
    const released = makeTurn({
      id: "turn-held",
      user_message: "What is revenue?",
      answer_text: "Revenue was 1200.",
      status: "ok",
    });
    const pending = { ...released, status: "judge_pending", answer_text: held };
    const sse = createSseController();
    const getTurns = vi
      .fn()
      .mockResolvedValueOnce([]) // initial load
      .mockResolvedValueOnce([pending]) // first read while waiting
      .mockResolvedValueOnce([released]) // next read finds the final turn
      .mockRejectedValue(new Error("network down")); // any later read fails
    const stream = vi.fn().mockResolvedValue(sse.response);
    const adapter = makeAdapter({ getTurns, streamMessageRaw: stream });

    renderSharedUi(<RealChatCanvas />, adapter);

    const input = await screen.findByLabelText("Message input");
    await userEvent.type(input, "What is revenue?");
    await userEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => {
      expect(stream).toHaveBeenCalledTimes(1);
    });

    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      act(() => {
        sse.emit("turn.completed", {
          turn_id: released.id,
          status: "judge_pending",
          answer_text: held,
        });
        sse.close();
      });
      await act(() => vi.advanceTimersByTimeAsync(2_000));
      await waitFor(() => expect(getTurns).toHaveBeenCalledTimes(2), { timeout: 3_000 });
      // Still waiting: the held row is not shown as the answer.
      expect(screen.queryByText(held)).toBeNull();
      expect(screen.getByRole("status", { name: "Agent is thinking" })).toBeTruthy();
      await act(() => vi.advanceTimersByTimeAsync(2_000));
      await waitFor(() => {
        expect(screen.getByText("Revenue was 1200.")).toBeTruthy();
      }, { timeout: 3_000 });
    } finally {
      vi.useRealTimers();
    }
    expect(
      screen.queryByRole("button", { name: "Retry sending message" }),
    ).toBeNull();
    expect(
      screen.queryByText(sharedChatMessages["chat.connectionError"]),
    ).toBeNull();
    expect(stream).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["loaded", false],
    ["not yet loaded", true],
  ])("follows its own send, not another send of the same question, when history is %s", async (_state, historyFailed) => {
    const other = makeTurn({
      id: "turn-other", user_message: "What is revenue?", answer_text: "Revenue was 1000 last time.",
      status: "ok", idempotency_key: "another-send",
    });
    const mine = makeTurn({ id: "turn-mine", user_message: "What is revenue?", answer_text: "Revenue was 1200." });
    const sse = createSseController();
    const stream = vi
      .fn()
      .mockResolvedValueOnce(sse.response)
      .mockResolvedValue(new Response(null, { status: 200 }));
    const getTurns = vi.fn();
    if (historyFailed) getTurns.mockRejectedValueOnce(new Error("turns load failed"));
    else getTurns.mockResolvedValueOnce([]);
    getTurns
      .mockResolvedValueOnce([other]) // the other send's turn appears first
      .mockImplementation(async () => [other, reservedBy(stream, mine)]);
    const adapter = makeAdapter({ getTurns, streamMessageRaw: stream });

    renderSharedUi(<RealChatCanvas />, adapter);
    await userEvent.type(await screen.findByLabelText("Message input"), "What is revenue?");
    await userEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(stream).toHaveBeenCalledTimes(1));

    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      act(() => {
        sse.close(); // dies before turn.started
      });
      expect(await screen.findByText(sharedChatMessages["chat.sendUnconfirmed"])).toBeVisible();
      expect(screen.queryByText("Revenue was 1000 last time.")).toBeNull();
      await act(() => vi.advanceTimersByTimeAsync(2_000));
      expect(await screen.findByText("Revenue was 1200.")).toBeVisible();
    } finally {
      vi.useRealTimers();
    }
    expect(screen.queryByRole("button", { name: "Retry sending message" })).toBeNull();
    expect(stream).toHaveBeenCalledTimes(1);
  });

  it("reconciles a persisted clarify turn on onError (Bug-8336)", async () => {
    // `clarify` is a fully-releasable terminal outcome. If the stream drops
    // after a clarify turn persists, the user must see the clarifying question,
    // NOT an error + duplicate-risk retry.
    const clarifyTurn = makeTurn({
      id: "turn-clarify",
      user_message: "Show me sales",
      answer_text: "Which region did you mean?",
      status: "clarify",
    });
    const sse = createSseController();
    const stream = vi.fn().mockResolvedValue(sse.response);
    const getTurns = vi
      .fn()
      .mockResolvedValueOnce([]) // initial load (loaded-empty)
      .mockImplementation(async () => [reservedBy(stream, clarifyTurn)]); // onError reconcile refetch
    const adapter = makeAdapter({ getTurns, streamMessageRaw: stream });

    renderSharedUi(<RealChatCanvas />, adapter);

    const input = await screen.findByLabelText("Message input");
    await userEvent.type(input, "Show me sales");
    await userEvent.click(screen.getByRole("button", { name: "Send message" }));

    await waitFor(() => {
      expect(stream).toHaveBeenCalledTimes(1);
    });

    act(() => {
      sse.close(); // no terminal event, but the clarify turn was persisted
    });

    // The clarifying question is reconciled onto the screen; no error/retry.
    await waitFor(() => {
      expect(screen.getByText("Which region did you mean?")).toBeTruthy();
    });
    expect(
      screen.queryByRole("button", { name: "Retry sending message" }),
    ).toBeNull();
    expect(stream).toHaveBeenCalledTimes(1);
  });

  it("does not expose blocked answer text or judge reasoning and retains safe table and trace actions", async () => {
    const onOpenTrace = vi.fn();
    const onRephrase = vi.fn();
    const onResend = vi.fn();

    renderSharedUi(
      <RealAssistantTurn
        turn={makeTurn({
          status: "judge_blocked",
          answer_text: "Unsafe blocked answer should stay hidden",
          block_message: "The reviewer could not verify this response.",
          judge_verdict: "unknown",
          judge_reasoning: "The answer was missing source evidence.",
          thought_summary: "**Checked model**\\n- compared totals",
          semantic_query: { measures: ["Revenue"] },
        })}
        resultRows={[{ sales_amount: 1200 }]}
        visibility={{
          showThoughtProcess: true,
          showSemanticQuery: true,
          showPhysicalQuery: false,
        }}
        onOpenTrace={onOpenTrace}
        onRephrase={onRephrase}
        onResend={onResend}
      />,
    );

    expect(
      screen.queryByText(/Unsafe blocked answer should stay hidden/i),
    ).toBeNull();
    expect(
      screen.queryByText("The answer was missing source evidence."),
    ).toBeNull();
    expect(
      screen.getByText("The reviewer could not verify this response."),
    ).toBeVisible();
    expect(screen.getByText("Review unavailable")).toBeVisible();
    expect(screen.queryByText("Review blocked this answer")).toBeNull();
    expect(screen.getByText("Sales Amount")).toBeTruthy();
    expect(screen.getByRole("cell", { name: "1200" })).toBeVisible();

    await userEvent.click(
      screen.getByRole("button", { name: "Request a correction" }),
    );
    expect(onResend).toHaveBeenCalledWith(
      "Please correct the previous answer and answer again without using the blocked wording.",
    );

    await userEvent.click(screen.getByRole("button", { name: "View trace" }));
    expect(onOpenTrace).toHaveBeenCalledTimes(1);
  });

  it("shows refused answer text without treating it as hidden blocked content", () => {
    renderSharedUi(
      <RealAssistantTurn
        turn={makeTurn({
          status: "refused",
          answer_text: "I cannot help with that request.",
        })}
      />,
    );

    expect(screen.getByText("This request was refused")).toBeTruthy();
    expect(screen.getByText("I cannot help with that request.")).toBeTruthy();
    expect(
      screen.queryByText(/blocked response content is hidden/i),
    ).toBeNull();
  });

  // Bug-5960: the blocked/refused detail disclosure was a mouse-only
  // clickable Box with no accessible button semantics — keyboard-only and
  // screen-reader users could not discover or operate it.
  it("exposes the blocked/refused detail disclosure as an accessible, keyboard-operable button", async () => {
    renderSharedUi(
      <RealAssistantTurn
        turn={makeTurn({
          status: "refused",
          answer_text: "I cannot help with that request.",
        })}
      />,
    );

    const disclosure = screen.getByRole("button", {
      name: "This request was refused",
    });
    expect(disclosure).toHaveAttribute("aria-expanded", "true");
    const controlsId = disclosure.getAttribute("aria-controls");
    expect(controlsId).toBeTruthy();
    expect(document.getElementById(controlsId!)).toBeTruthy();

    disclosure.focus();
    expect(disclosure).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(disclosure).toHaveAttribute("aria-expanded", "false");

    await userEvent.keyboard(" ");
    expect(disclosure).toHaveAttribute("aria-expanded", "true");
  });

  it("uses a safe refusal detail when the service omits the answer", () => {
    renderSharedUi(<RealAssistantTurn turn={makeTurn({ status: "refused", answer_text: null })} />);
    expect(screen.getByText(sharedChatMessages["turn.refusedSafeDetail"])).toBeTruthy();
  });

  it("shows answer image descriptions without rendering images", () => {
    renderSharedUi(
      <RealAssistantTurn turn={makeTurn({
        answer_text: "![Sales graphic](https://example.invalid/chart.png)\n\n[Reference](https://example.invalid/docs)",
      })} />,
    );

    expect(screen.getByText("Sales graphic")).toBeVisible();
    expect(screen.queryByRole("img", { name: "Sales graphic" })).toBeNull();
    expect(screen.getByRole("link", { name: "Reference" })).toHaveAttribute(
      "href", "https://example.invalid/docs",
    );
  });

  it("shows the complete returned narration when a long answer contains decimals", () => {
    const answer = [
      "Net revenue for the selected period was 1234567.891 across the regions included in the report.",
      "EMEA contributed the largest share with a margin ratio of 0.89 on the rows returned for that region.",
      "North America recorded a 0.74 margin ratio on the returned rows for the same reporting period.",
      "The overall margin changed by 0.004 compared with the reference period used for this comparison.",
      "The comparison uses the same filters in both periods.",
    ].join(" ");

    renderSharedUi(<RealAssistantTurn turn={makeTurn({ answer_text: answer })} />);

    expect(screen.getByText(answer)).toBeVisible();
  });

  it("renders backend shaped output ahead of sample-row chart inference", () => {
    const turn = makeTurn({
      rendered_output:
        '<div class="matrix-pivot-table">Backend stacked matrix output</div>' +
        '<img alt="Remote graphic" src="https://example.invalid/chart.png">',
      query_result_sample: [
        {
          country_code: "AE",
          payment_method: "BANK_TRANSFER",
          Revenue: "4395988.49",
        },
      ],
    });

    renderSharedUi(
      <RealAssistantTurn
        turn={turn}
        resultRows={turn.query_result_sample ?? undefined}
      />,
    );

    const renderedFrame = screen.getByTitle("Rendered answer output");
    expect(renderedFrame).toBeTruthy();
    expect(renderedFrame.getAttribute("srcdoc")).toContain(
      "Backend stacked matrix output",
    );
    const output = new DOMParser().parseFromString(renderedFrame.getAttribute("srcdoc")!, "text/html");
    expect(within(output.body).queryByRole("img", { name: "Remote graphic" })).toBeNull();
    // jsdom does not load srcdoc. Apply the frame styles in its own document
    // and measure text against the surface visible over a dark host.
    const frame = (renderedFrame as HTMLIFrameElement).contentDocument!;
    frame.head.replaceChildren(...Array.from(output.head.querySelectorAll("style")));
    const style = frame.defaultView!.getComputedStyle(frame.body);
    const surface = style.backgroundColor === "rgba(0, 0, 0, 0)" ? "#121212" : style.backgroundColor;
    expect(getContrastRatio(style.color, surface)).toBeGreaterThanOrEqual(4.5);
    // Chart styling is supplied inline so it works in the Excel task pane.
    expect(renderedFrame.getAttribute("srcdoc")).not.toContain(
      'href="/charts.min.css"',
    );
    expect(screen.getByText("0.1s")).toBeTruthy();
    expect(screen.queryByText("{{seconds}}s")).toBeNull();
    expect(screen.getByRole("button", { name: "Show data (1 row)" })).toBeTruthy();
    expect(screen.queryByText("AE - BANK_TRANSFER")).toBeNull();
  });

  it("labels the displayed Arabic table separately from the full result", async () => {
    const rows = [{ amount: 1 }, { amount: 2 }, { amount: 3 }];
    const turn = makeTurn({ query_result_rows: 8, query_result_sample: rows });
    render(
      <I18nContext.Provider value={await loadLocale("ar")}>
        <LocalizedChat adapter={makeAdapter()}>
          <RealAssistantTurn turn={turn} resultRows={rows} />
        </LocalizedChat>
      </I18nContext.Provider>,
    );
    expect(screen.getByText("8 صفوف")).toBeVisible();
    expect(screen.getByRole("button", { name: "عرض البيانات (3 صفوف)" })).toBeVisible();
  });

  it("uses governed display values in the result table beside an HTML answer", async () => {
    const raw = { ratio: 0.0042, amount: 1234.565 };
    const turn = makeTurn({
      answer_text: "The ratio is 0.0042 and the amount is 1,234.57 €.",
      rendered_output: "<div>HTML output</div>",
      query_result_sample: [raw],
      result_meta: {
        version: 1, result_id: "result", completeness: "complete", overflow: false,
        reasons: [], rows_returned: 1, effective_row_limit: 100, limit_source: "system_default",
        user_requested_limit: null, total_rows: 1, total_rows_lower_bound: 1,
        table: {
          table_rows: [raw],
          table_display_rows: [{ ratio: "0.0042", amount: "1,234.57 €" }],
        },
      },
    });
    renderSharedUi(<RealAssistantTurn turn={turn} resultRows={[raw]} />);

    await userEvent.click(screen.getByRole("button", { name: "Show data (1 row)" }));

    expect(screen.getByTitle("Rendered answer output")).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "0.0042" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "1,234.57 €" })).toBeInTheDocument();
  });

  it.each([false, true])("formats the original sample in inline charts and tables (compact=%s)", async (compact) => {
    const sample = [
      { region: "North", ratio: 0.452 },
      { region: "South", ratio: 0.548 },
    ];
    const turn = makeTurn({
      query_result_sample: sample,
      result_meta: {
        version: 1, result_id: "result", completeness: "complete", overflow: false,
        reasons: [], rows_returned: 2, effective_row_limit: 100, limit_source: "system_default",
        user_requested_limit: null, total_rows: 2, total_rows_lower_bound: 2,
        column_roles: { region: "dimension", ratio: "measure" },
        decimal_columns: ["ratio"],
        sample_display_rows: [{ ratio: "45.20%" }, { ratio: "54.80%" }],
        result_columns: ["region", "ratio"],
      },
    });
    let replaceRows!: (rows: typeof sample) => void;
    function Result() {
      const [rows, setRows] = useState(() => sample.map(({ ratio, region }) => ({ ratio, region })));
      replaceRows = setRows;
      return <RealAssistantTurn turn={turn} resultRows={rows} compact={compact} />;
    }
    const width = vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(640);
    const height = vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(360);
    try {
      renderSharedUi(<Result />);
      await userEvent.click(screen.getByRole("button", { name: "Show data (2 rows)" }));
      expect(screen.getByRole("cell", { name: "45.20%" })).toBeVisible();
      // The rows list ratio first; the answer declares region first.
      expect(screen.getAllByRole("columnheader").map((header) => header.textContent)).toEqual(["Region", "Ratio"]);

      const element = await screen.findByRole("img");
      const chart = await waitFor(() => {
        const instance = getInstanceByDom(element);
        expect(instance).toBeDefined();
        return instance!;
      });
      chart.setOption({ animation: false });
      chart.dispatchAction({ type: "showTip", seriesIndex: 0, name: "North" });
      expect(element).toHaveTextContent("45.20%");
      const [series] = chart.getOption().series as { data: { value: [number, string] }[] }[];
      expect(series.data[0].value[0]).toBe(0.452);

      act(() => chart.dispatchAction({ type: "legendToggleSelect", name: "North" }));
      expect(chart.getOption().title).toMatchObject([{ text: "Partial result" }]);
      act(() => chart.dispatchAction({ type: "legendToggleSelect", name: "North" }));
      expect(chart.getOption().title).toMatchObject([{ text: "" }]);

      act(() => replaceRows([...sample].reverse()));
      expect(screen.queryByRole("cell", { name: "45.20%" })).toBeNull();
      chart.setOption({ animation: false });
      chart.dispatchAction({ type: "showTip", seriesIndex: 0, name: "North" });
      expect(element).toHaveTextContent("0.452");
      expect(element).not.toHaveTextContent("%");
    } finally {
      width.mockRestore();
      height.mockRestore();
    }
  });

  it("shows the number format warning alongside a result with AI narration withheld", () => {
    const turn = makeTurn({
      answer_text: "AI narration was skipped for this result.",
      result_meta: {
        version: 1, result_id: "result", completeness: "complete", overflow: false,
        reasons: [], rows_returned: 1, effective_row_limit: 100, limit_source: "system_default",
        user_requested_limit: null, total_rows: 1, total_rows_lower_bound: 1,
        number_formats_unavailable: true,
      },
    });

    renderSharedUi(<RealAssistantTurn turn={turn} />);

    expect(screen.getByText(turn.answer_text!)).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent(/model number formats were unavailable/i);
  });

  it("renders backend visual artifacts with shaped ECharts data and a separate table", async () => {
    const artifact = {
      kind: "tessallite.visual.v1",
      renderer: "echarts",
      chart_type: "bar",
      columns: ["country", "Revenue"],
      rows: [{ country: "France", Revenue: 1250 }],
      include_table: true,
      palette: "default",
      size: "md",
    };
    const turn = makeTurn({
      rendered_output: JSON.stringify(artifact),
      query_result_sample: [
        {
          country_code: "AE",
          payment_method: "BANK_TRANSFER",
          Revenue: "4395988.49",
        },
      ],
    });

    renderSharedUi(
      <RealAssistantTurn
        turn={turn}
        resultRows={turn.query_result_sample ?? undefined}
      />,
    );

    expect(screen.getByRole("button", { name: "Visual" })).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Show data (1 row)" }),
    ).toBeTruthy();

    await userEvent.click(
      screen.getByRole("button", { name: "Show data (1 row)" }),
    );

    expect(screen.getByRole("cell", { name: "France" })).toBeTruthy();
    expect(screen.getByRole("cell", { name: "1250" })).toBeTruthy();
    expect(screen.queryByText("BANK_TRANSFER")).toBeNull();
    expect(screen.queryByTitle("Rendered answer output")).toBeNull();
  });

  it("plots the returned values for distinct automatic and grouped chart members", async () => {
    const rows = [{ region: null, amount: 11 }, { region: "", amount: 12 }];
    const turn = makeTurn({
      result_meta: {
        version: 1, result_id: "result", completeness: "complete", overflow: false, reasons: [],
        rows_returned: 2, effective_row_limit: 100, limit_source: "system_default",
        user_requested_limit: null, total_rows: 2, total_rows_lower_bound: 2,
        column_roles: { region: "dimension", amount: "measure" },
        chart_color_palette: "colorblind_safe",
      },
    });
    const { unmount } = renderSharedUi(<RealAssistantTurn turn={turn} resultRows={rows} />, makeAdapter(), false);
    const autoChart = getInstanceByDom(await screen.findByRole("img"))!;
    expect(autoChart.getOption().color).toContain("#0072B2");
    expect(autoChart.getOption().toolbox ?? []).toHaveLength(0);
    expect(autoChart.getOption().series).toMatchObject([{ type: "pie", data: [
      { name: "NULL", value: 11 }, { name: '""', value: 12 },
    ] }]);

    unmount();
    const pieTurn = {
      ...turn,
      rendered_output: JSON.stringify({
        kind: "tessallite.visual.v1",
        renderer: "echarts",
        chart_type: "pie",
        palette: "high_contrast",
        columns: ["region", "amount"],
        rows,
      }),
    };
    const pieView = renderSharedUi(<RealAssistantTurn turn={pieTurn} resultRows={rows} />, makeAdapter(), false);
    const explicitPie = getInstanceByDom(await screen.findByRole("img"))!;
    expect(explicitPie.getOption().color).toContain("#0047AB");
    expect(explicitPie.getOption().toolbox ?? []).toHaveLength(0);
    expect(explicitPie.getOption().series).toMatchObject([{ type: "pie", data: [
      { name: "NULL", value: 11 }, { name: '""', value: 12 },
    ] }]);
    pieView.unmount();

    const groupedTurn = {
      ...turn,
      rendered_output: JSON.stringify({
        kind: "tessallite.visual.v1",
        renderer: "echarts",
        chart_type: "multi_line",
        columns: ["period", "region", "amount"],
        rows: rows.map(row => ({ period: "January", ...row })),
      }),
    };
    renderSharedUi(<RealAssistantTurn turn={groupedTurn} resultRows={rows} />);
    const groupedChart = getInstanceByDom(await screen.findByRole("img"))!;
    const { backgroundColor, legend, xAxis } = groupedChart.getOption() as {
      backgroundColor: string;
      legend: [{ textStyle: { color: string } }];
      xAxis: [{ axisLabel: { color: string } }];
    };
    for (const color of [legend[0].textStyle.color, xAxis[0].axisLabel.color]) {
      expect(getContrastRatio(color, backgroundColor)).toBeGreaterThanOrEqual(4.5);
    }
    expect(groupedChart.getOption().series).toMatchObject([
      { name: "NULL", data: [11] }, { name: '""', data: [12] },
    ]);
  });

  it("redraws charts already shown when the workspace switches between light and dark", async () => {
    const rows = ["2026-01-01T00:00:00", "2026-02-01T00:00:00"].map((period, index) => ({ period, amount: [8, 5][index] }));
    const autoTurn = makeTurn({
      result_meta: {
        version: 1, result_id: "result", completeness: "complete", overflow: false, reasons: [],
        rows_returned: 2, effective_row_limit: 100, limit_source: "system_default",
        user_requested_limit: null, total_rows: 2, total_rows_lower_bound: 2,
        column_roles: { period: "dimension", amount: "measure" },
        column_types: { period: "timestamp" },
      },
    });
    const artifactTurn = makeTurn({
      rendered_output: JSON.stringify({
        kind: "tessallite.visual.v1", renderer: "echarts", chart_type: "bar",
        columns: ["period", "amount"], rows, include_table: false,
      }),
    });
    let setMode!: (mode: PaletteMode) => void;
    function WorkspaceTurn({ turn }: { turn: TurnResponse }) {
      const chartTheme = useChartTheme();
      return <RealAssistantTurn turn={turn} resultRows={rows} echartsTheme={chartTheme.chatTheme} />;
    }
    function Workspace({ turn }: { turn: TurnResponse }) {
      const [mode, set] = useState<PaletteMode>("light");
      setMode = set;
      return <ThemeProvider theme={createTheme({ palette: { mode } })}><WorkspaceTurn turn={turn} /></ThemeProvider>;
    }

    for (const turn of [autoTurn, artifactTurn]) {
      const view = renderSharedUi(<Workspace turn={turn} />);
      const container = await screen.findByRole("img");
      const lightChart = getInstanceByDom(container)!;
      // The label stays readable on the opaque canvas that the exported image shares.
      const expectReadable = (chart: typeof lightChart) => {
        const { backgroundColor, xAxis } = chart.getOption() as {
          backgroundColor: string; xAxis: [{ axisLabel: { color: string } }];
        };
        expect(getContrastRatio(xAxis[0].axisLabel.color, backgroundColor)).toBeGreaterThanOrEqual(4.5);
      };
      expectReadable(lightChart);
      const lightCanvas = lightChart.getOption().backgroundColor;
      const answer = lightChart.getOption().series;

      act(() => setMode("dark"));
      const darkChart = getInstanceByDom(screen.getByRole("img"))!;
      expect(lightChart.isDisposed()).toBe(true);
      expectReadable(darkChart);
      expect(darkChart.getOption().backgroundColor).toBe(darkPalette.paper);
      expect(darkChart.getOption().series).toEqual(answer);

      act(() => setMode("light"));
      expect(darkChart.isDisposed()).toBe(true);
      expect(getInstanceByDom(screen.getByRole("img"))!.getOption().backgroundColor).toBe(lightCanvas);
      view.unmount();
    }
  });

  it("shows the returned rows in the maximized visual when the chart cannot keep them apart", async () => {
    // The enlarged dialog has no data table beside it, so it shows its own (Bug-17175).
    const rows = [
      { period: "January", region: "North", amount: 100 },
      { period: "January", region: "North", amount: 250 },
    ];
    const turn = makeTurn({
      rendered_output: JSON.stringify({
        kind: "tessallite.visual.v1", renderer: "echarts", chart_type: "multi_line",
        columns: ["period", "region", "amount"], rows, include_table: true,
        table_display_rows: [{ amount: "$100.00" }, { amount: "$250.00" }],
      }),
    });
    renderSharedUi(<RealAssistantTurn turn={turn} resultRows={rows} />);

    await userEvent.click(screen.getByRole("button", { name: "Maximize chart" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).queryByRole("img")).toBeNull();
    expect(within(dialog).getByText(sharedChatMessages["chart.ambiguousProjection"])).toBeTruthy();
    expect(within(dialog).getByRole("cell", { name: "$100.00" })).toBeTruthy();
    expect(within(dialog).getByRole("cell", { name: "$250.00" })).toBeTruthy();
  });

  it.each([
    { type: "bytea", members: ["0x00000001", "0x00000002"], kind: "pie" },
    { type: "timestamp", members: ["2026-01-01T00:00:00", "2026-02-01T00:00:00"], kind: "line" },
    { type: "numeric", members: [1, 2], kind: "pie" },
  ])("plots governed $type dimensions as a $kind chart", async ({ type, members, kind }) => {
    const rows = members.map((region, index) => ({ region, amount: [8, 5][index] }));
    const turn = makeTurn({
      result_meta: {
        version: 1, result_id: "result", completeness: "complete", overflow: false, reasons: [],
        rows_returned: 2, effective_row_limit: 100, limit_source: "system_default",
        user_requested_limit: null, total_rows: 2, total_rows_lower_bound: 2,
        column_roles: { region: "dimension", amount: "measure" },
        column_types: { region: type },
      },
    });
    renderSharedUi(<RealAssistantTurn turn={turn} resultRows={rows} />);
    const chart = getInstanceByDom(await screen.findByRole("img"))!;
    const data = kind === "line" ? [8, 5] : rows.map(({ region, amount }) => ({ name: String(region), value: amount }));
    if (kind === "line") expect(chart.getOption().xAxis[0].data).toEqual(members);
    expect(chart.getOption().series).toMatchObject([{ type: kind, data }]);
  });

  it("includes coverage notices in exported partial charts", async () => {
    const rows = Array.from({ length: 81 }, (_, index) => ({
      region: `Member ${index + 1}`, amount: index + 1,
      cost: 2, profit: 3, tax: 4, bonus: 5,
    }));
    const renderChart = (chartRows: Record<string, unknown>[], roles: ResultColumnRoles, answerPartial = false) => {
      const result = renderSharedUi(
        <ChartBlock rows={chartRows} numericMetadata={{ column_roles: roles }} answerPartial={answerPartial} renderer="svg" />,
      );
      const chart = getInstanceByDom(screen.getByRole("img"))!;
      chart.resize({ width: 280, height: 240 });
      const exportImage = () => decodeURIComponent(chart.getConnectedDataURL({ type: "svg", excludeComponents: ["toolbox"] }));
      return { chart, exportImage, unmount: result.unmount };
    };
    const limited = renderChart(rows, {
      region: "dimension", amount: "measure", cost: "measure",
      profit: "measure", tax: "measure", bonus: "measure",
    });
    const partial = limited.exportImage();
    expect(partial).toContain("Showing first 80 of 81 rows");
    expect(partial).toContain("Some measures omitted");
    limited.unmount();

    const chartRows = rows.slice(0, 9).map(({ region, amount, cost }) => ({ region, amount, cost }));
    const roles: ResultColumnRoles = { region: "dimension", amount: "measure", cost: "measure" };
    const complete = renderChart(chartRows, roles);
    expect(complete.exportImage()).not.toMatch(/Showing first|Some measures omitted|Partial result/);

    complete.chart.dispatchAction({ type: "legendToggleSelect", name: "cost" });
    expect(complete.exportImage()).toContain("Partial result");
    complete.chart.dispatchAction({ type: "dataZoom", start: 20, end: 80 });
    complete.chart.dispatchAction({ type: "legendToggleSelect", name: "cost" });
    expect(complete.exportImage()).toContain("Partial result");
    complete.chart.dispatchAction({ type: "dataZoom", start: 0, end: 100 });
    expect(complete.exportImage()).not.toContain("Partial result");
    complete.unmount();

    const shortPayload = renderChart(chartRows, roles, true);
    expect(shortPayload.exportImage()).toContain("Partial result");
    shortPayload.unmount();

    const previewTurn = makeTurn({
      result_meta: {
        version: 1, result_id: "result", completeness: "complete", overflow: false, reasons: [],
        rows_returned: 30, effective_row_limit: 100, limit_source: "system_default",
        user_requested_limit: null, total_rows: 30, total_rows_lower_bound: 30,
        column_roles: roles,
      },
    });
    renderSharedUi(<RealAssistantTurn turn={previewTurn} resultRows={chartRows} />);
    const preview = getInstanceByDom(await screen.findByRole("img"))!;
    expect(preview.getOption().title).toMatchObject([{ text: "Partial result" }]);
  });

  it("carries the saved answer's unknown completeness into automatic chart exports", async () => {
    const rows = [{ region: "North", amount: 4 }, { region: "South", amount: 8 }];
    const turn = makeTurn({
      result_meta: {
        version: 1, result_id: null, completeness: "unknown", overflow: null, reasons: [],
        rows_returned: 2, effective_row_limit: null, limit_source: "unknown",
        user_requested_limit: null, total_rows: null, total_rows_lower_bound: null,
        column_roles: { region: "dimension", amount: "measure" },
      },
    });
    renderSharedUi(<RealAssistantTurn turn={turn} resultRows={rows} />);
    const chart = getInstanceByDom(await screen.findByRole("img"))!;
    chart.resize({ width: 280, height: 240 });
    const context = document.createElement("canvas").getContext("2d")!;
    const drawText = vi.spyOn(context, "fillText");
    try {
      chart.renderToCanvas({ pixelRatio: 2 });
      expect(drawText.mock.calls.map(([text]) => text)).toContain("Result completeness is unknown");
    } finally {
      drawText.mockRestore();
    }
  });

  it.each([
    { completeness: "complete" as const, returned: 14, initialNotice: false },
    { completeness: "complete" as const, returned: 20, initialNotice: true },
    { completeness: "partial" as const, returned: 14, initialNotice: true },
    { completeness: "unknown" as const, returned: 14, initialNotice: false },
  ])("exports artifact chart coverage for a $completeness answer with $returned returned rows", async ({
    completeness, returned, initialNotice,
  }) => {
    const rows = Array.from({ length: 14 }, (_, index) => ({
      region: `Member ${index + 1}`, amount: (index + 1) / 100, cost: 2,
    }));
    const artifact = {
      kind: "tessallite.visual.v1", renderer: "echarts", chart_type: "bar",
      columns: ["region", "amount", "cost"], rows,
      table_display_rows: rows.map((_, index) => ({ amount: `${index + 1}.00%` })),
    };
    const turn = makeTurn({
      rendered_output: JSON.stringify(artifact),
      result_meta: {
        version: 1, result_id: "result", completeness, overflow: completeness === "partial", reasons: [],
        rows_returned: returned, effective_row_limit: returned, limit_source: "system_default",
        user_requested_limit: null, total_rows: null, total_rows_lower_bound: returned,
      },
    });
    renderSharedUi(<RealAssistantTurn turn={turn} resultRows={rows} />);
    const chartElement = await screen.findByRole("img");
    const chart = getInstanceByDom(chartElement)!;
    chart.resize({ width: 480, height: 320 });
    chart.setOption({ animation: false });
    chart.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex: 0 });
    expect(chartElement).toHaveTextContent("1.00%");
    const expectNotices = (partial: boolean) => {
      const image = decodeURIComponent(
        chart.getConnectedDataURL({ type: "svg", excludeComponents: ["toolbox"] }),
      );
      expect(image.includes("Partial result")).toBe(partial);
      expect(image.includes("Result completeness is unknown")).toBe(completeness === "unknown");
    };

    expectNotices(initialNotice);
    chart.dispatchAction({ type: "legendToggleSelect", name: "Cost" });
    expectNotices(true);
    chart.dispatchAction({ type: "dataZoom", start: 20, end: 80 });
    chart.dispatchAction({ type: "legendToggleSelect", name: "Cost" });
    expectNotices(true);
    chart.dispatchAction({ type: "dataZoom", start: 0, end: 100 });
    expectNotices(initialNotice);
  });

  it.each([
    { completeness: "complete" as const, returned: 2, notice: "" },
    { completeness: "complete" as const, returned: 3, notice: "Partial result\n" },
    { completeness: "partial" as const, returned: 2, notice: "Partial result\n" },
    { completeness: "unknown" as const, returned: 2, notice: "Result completeness is unknown\n" },
    { completeness: "unknown" as const, returned: 3, notice: "Partial result\nResult completeness is unknown\n" },
  ])("copies table coverage for a $completeness answer with $returned returned rows", async ({
    completeness, returned, notice,
  }) => {
    const user = userEvent.setup();
    const rows = [{ region: "North", amount: "-12.5" }, { region: "=1+2", amount: "8.25" }];
    const artifact = {
      kind: "tessallite.visual.v1", renderer: "echarts", chart_type: null,
      columns: ["region"], rows: [{ region: "North" }], table_rows: rows,
      table_display_rows: [{ amount: "-$12.50" }, { amount: "$8.25" }],
    };
    const turn = makeTurn({
      rendered_output: JSON.stringify(artifact),
      result_meta: {
        version: 1, result_id: "result", completeness, overflow: completeness === "partial", reasons: [],
        rows_returned: returned, effective_row_limit: returned, limit_source: "system_default",
        user_requested_limit: null, total_rows: null, total_rows_lower_bound: returned,
        column_types: { region: "text", amount: "NUMERIC" },
      },
    });
    renderSharedUi(<RealAssistantTurn turn={turn} resultRows={rows} />);
    await user.click(screen.getByRole("button", { name: "Show data (2 rows)" }));
    expect(screen.getByRole("cell", { name: "-$12.50" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Copy table as TSV" }));
    expect(await navigator.clipboard.readText()).toBe(notice + "region\tamount\nNorth\t-12.5\n'=1+2\t8.25");
  });

  it("shows the dimension and returned values on a one-row value banner", () => {
    const values = {
      amount: "$1,234.50",
      share: "12.5%",
      merchant_code: "04521",
      rate: 0.00004,
    };
    const artifact = {
      kind: "tessallite.visual.v1",
      renderer: "echarts",
      chart_type: "kpi",
      columns: ["order_year", "city", ...Object.keys(values)],
      rows: [{ order_year: 2024, city: "London", ...values }],
      include_table: false,
      binding: { labels: "order_year,city" },
    };

    renderSharedUi(
      <RealAssistantTurn turn={makeTurn({ rendered_output: JSON.stringify(artifact) })} />,
    );

    expect(screen.getByText("Order Year: 2024 · City: London")).toBeVisible();
    expect(screen.queryByText("2024")).not.toBeInTheDocument();
    expect(screen.getByText("Amount")).toBeVisible();
    for (const value of Object.values(values)) {
      expect(screen.getByText(String(value))).toBeVisible();
    }
  });

  it("preserves text and small numbers in citation chips", () => {
    const values = {
      Merchant: "04521",
      Count: "9007199254740993",
      Scale: "1.0E+5",
      Rate: 0.0042,
    };
    renderSharedUi(
      <RealAssistantTurn
        turn={makeTurn({
          citations: Object.entries(values).map(([name, value]) => ({
            kind: "measure",
            id: name,
            name,
            display_name: name,
            value,
            definition: null,
            route_type: null,
            filter_grain: null,
          })),
        })}
      />,
    );

    for (const [name, value] of Object.entries(values)) {
      const shown = screen.getByText(String(value));
      expect(shown).toBeVisible();
      expect(shown.parentElement).toHaveTextContent(`${name}: ${value}`);
    }
  });

  describe("citation provenance dialog (Bug-8181)", () => {
    function twoCitationTurn() {
      return makeTurn({
        route: "aggregate",
        result_meta: {
          cache_status: "cache_hit", route_reason: "Matched the requested grain.",
          version: 1, result_id: "one", completeness: "complete", overflow: false,
          reasons: [], rows_returned: 1, effective_row_limit: 100, limit_source: "system_default",
          user_requested_limit: null, total_rows: 1, total_rows_lower_bound: 1,
        },
        citations: [
          {
            kind: "measure",
            id: "revenue",
            name: "revenue",
            display_name: "Revenue",
            value: 4200000,
            cache_status: "cache_hit",
            narrowed_by_row_security: true,
            persona_defaults_applied: true,
            freshness: {
              is_live: false, is_stale: true, last_refreshed_at: "2026-01-02T12:00:00Z",
              source_invalidated_at: "2026-01-03T12:00:00Z", latest_refresh_failed: true,
            },
            definition: "Total gross revenue recognised in the period.",
            route_type: "aggregate",
            filter_grain: "Filtered by country = US · Grouped by business_month",
          },
          {
            kind: "dimension",
            id: "country",
            name: "country",
            display_name: "Country",
            cache_status: "cache_hit",
            value: null,
            definition: null,
            route_type: "aggregate",
            filter_grain: null,
          },
        ],
      });
    }

    it("opens a citation's OWN provenance dialog on click, not the generic trace drawer", async () => {
      const onOpenTrace = vi.fn();
      renderSharedUi(
        <RealAssistantTurn turn={twoCitationTurn()} onOpenTrace={onOpenTrace} />,
      );

      expect(screen.getByText("RESULT CACHE (ORIGINAL ROUTE: AGGREGATE)")).toHaveAttribute(
        "title", "Served from the result cache. Original routing reason: Matched the requested grain.",
      );
      await userEvent.click(screen.getByText("4200000"));

      // The provenance dialog opened with THIS citation's data...
      const dialog = within(screen.getByRole("dialog"));
      expect(dialog.getByText("How this number was calculated")).toBeTruthy();
      expect(
        dialog.getByText("Total gross revenue recognised in the period."),
      ).toBeTruthy();
      expect(
        dialog.getByText("Filtered by country = US · Grouped by business_month"),
      ).toBeTruthy();
      expect(dialog.getByText("Route: Result cache (original route: Aggregate)")).toBeTruthy();
      expect(dialog.getByText("Narrowed by row security")).toBeVisible();
      expect(dialog.getByText("Persona default filters applied.")).toBeVisible();
      expect(dialog.getByText("Served from the result cache. Original routing reason: Matched the requested grain.")).toBeVisible();
      expect(dialog.getByText("Stored data may be out of date.")).toBeVisible();
      expect(dialog.getByText(/2026-01-02T12:00:00Z/)).toBeVisible();
      expect(dialog.getByText(/2026-01-03T12:00:00Z/)).toBeVisible();
      expect(dialog.getByText("The latest refresh failed.")).toBeVisible();
      expect(dialog.getByText("4200000")).toBeVisible();
      // ...and clicking a chip never fires the generic trace drawer directly
      // (that is now an opt-in secondary action from inside the dialog).
      expect(onOpenTrace).not.toHaveBeenCalled();
    });

    it("shows the OTHER citation's data when a different chip is clicked", async () => {
      renderSharedUi(<RealAssistantTurn turn={twoCitationTurn()} />);

      await userEvent.click(screen.getByText("Country"));

      const dialog = within(screen.getByRole("dialog"));
      expect(dialog.getByText("Dimension: Country")).toBeTruthy();
      expect(
        dialog.getByText("No definition recorded for this field."),
      ).toBeTruthy();
      expect(
        dialog.getByText("No additional filters or grouping recorded for this question. Access rules still apply."),
      ).toBeTruthy();
    });

    it("discloses cached parts of a combined answer without calling it a cache hit", async () => {
      const reason = "side-by-side governed grand totals";
      const disclosed = `${reason} Some parts were served from the result cache.`;
      renderSharedUi(<RealAssistantTurn turn={makeTurn({
        route: "composite",
        result_meta: {
          cached_parts: true, route_reason: reason,
          version: 1, result_id: "one", completeness: "complete", overflow: false,
          reasons: [], rows_returned: 1, effective_row_limit: 100, limit_source: "system_default",
          user_requested_limit: null, total_rows: 1, total_rows_lower_bound: 1,
        },
        citations: [{
          kind: "measure", id: "revenue", name: "revenue", display_name: "Revenue", value: 7,
          cached_parts: true, freshness: { is_live: false, is_stale: false },
          definition: null, route_type: "composite", filter_grain: null,
        }],
      })} />);

      expect(screen.getByText("COMBINED QUERIES (SOME PARTS FROM THE RESULT CACHE)")).toHaveAttribute("title", disclosed);
      await userEvent.click(screen.getByText("7"));
      const dialog = within(screen.getByRole("dialog"));
      expect(dialog.getByText("Route: Combined queries (some parts from the result cache)")).toBeTruthy();
      expect(dialog.getByText(disclosed)).toBeVisible();
      expect(dialog.queryByText(/Result cache \(original route/)).toBeNull();
      expect(dialog.queryByText("Live data")).toBeNull();
    });

    it("'View trace' closes the dialog and invokes the host's onOpenTrace", async () => {
      const onOpenTrace = vi.fn();
      renderSharedUi(
        <RealAssistantTurn turn={twoCitationTurn()} onOpenTrace={onOpenTrace} />,
      );

      await userEvent.click(screen.getByText("4200000"));
      expect(screen.getByRole("dialog")).toBeTruthy();

      await userEvent.click(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: "View trace",
        }),
      );

      expect(onOpenTrace).toHaveBeenCalledTimes(1);
      await waitFor(() => {
        expect(screen.queryByRole("dialog")).toBeNull();
      });
    });

    it("omits the 'View trace' action when the host does not wire onOpenTrace", async () => {
      renderSharedUi(<RealAssistantTurn turn={twoCitationTurn()} />);

      await userEvent.click(screen.getByText("4200000"));

      const dialog = within(screen.getByRole("dialog"));
      expect(dialog.getByText("How this number was calculated")).toBeTruthy();
      expect(dialog.queryByRole("button", { name: "View trace" })).toBeNull();
    });

    it("closes on the dialog's own close button", async () => {
      renderSharedUi(<RealAssistantTurn turn={twoCitationTurn()} />);

      await userEvent.click(screen.getByText("4200000"));
      await userEvent.click(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: "Close",
        }),
      );

      await waitFor(() => {
        expect(screen.queryByRole("dialog")).toBeNull();
      });
    });
  });

  it("disables blocked recovery actions while a send is in flight", () => {
    renderSharedUi(
      <RealAssistantTurn
        turn={makeTurn({
          status: "judge_blocked",
          answer_text: "Hidden answer",
          judge_reasoning: "Needs correction.",
        })}
        onRephrase={vi.fn()}
        onResend={vi.fn()}
        actionsDisabled
      />,
    );

    expect(screen.getByRole("button", { name: "Rephrase" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Request a correction" }),
    ).toBeDisabled();
  });

  it("renders answer, thought, table fallback, and blocked states at desktop and narrow widths", () => {
    const turn = makeTurn({
      thought_summary: "## Plan\\n**Review trend**",
      query_result_sample: [
        { month: "2026-01", sales_amount: 100 },
        { month: "2026-02", sales_amount: 125 },
      ],
      result_meta: {
        version: 1, result_id: "result", completeness: "complete", overflow: false,
        reasons: [], rows_returned: 2, effective_row_limit: 100, limit_source: "system_default",
        user_requested_limit: null, total_rows: 2, total_rows_lower_bound: 2,
        column_roles: { month: "dimension" },
        table: { table_rows: [{ month: "2026-01" }, { month: "2026-02" }] },
      },
    });

    const { rerender } = renderSharedUi(
      <Box data-testid="desktop-layout" sx={{ width: 1180 }}>
        <RealAssistantTurn
          turn={turn}
          resultRows={turn.query_result_sample ?? undefined}
          visibility={{
            showThoughtProcess: true,
            showSemanticQuery: false,
            showPhysicalQuery: false,
          }}
        />
        <RealAssistantTurn
          turn={makeTurn({
            id: "turn-2",
            status: "judge_blocked",
            answer_text: "Hidden blocked content",
            judge_reasoning: "Needs review.",
          })}
          resultRows={[{ sales_amount: 999 }]}
        />
      </Box>,
    );

    expect(screen.getByText("Revenue was 1200.")).toBeTruthy();
    expect(screen.getByText(/Automatic chart unavailable/)).toBeVisible();
    expect(screen.getByRole("cell", { name: "2026-01" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Visual" })).toBeNull();
    expect(screen.getByText(/Review trend/)).toBeTruthy();
    expect(screen.queryByText(/Hidden blocked content/)).toBeNull();
    expect(screen.getByTestId("desktop-layout")).toBeTruthy();

    rerender(
      <QueryClientProvider
        client={
          new QueryClient({
            defaultOptions: { queries: { retry: false } },
          })
        }
      >
        <RealChatProvider
          adapter={makeAdapter()}
          t={t}
          projectId="proj-1"
          config={null}
        >
          <Box data-testid="narrow-layout" sx={{ width: 375 }}>
            <RealAssistantTurn
              turn={turn}
              resultRows={turn.query_result_sample ?? undefined}
              visibility={{
                showThoughtProcess: true,
                showSemanticQuery: false,
                showPhysicalQuery: false,
              }}
            />
          </Box>
        </RealChatProvider>
      </QueryClientProvider>,
    );

    expect(screen.getByText(/Review trend/)).toBeTruthy();
    expect(screen.getByTestId("narrow-layout")).toBeTruthy();
  });
});

describe("Agent paired working selections", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useBuilderStore.getState().reset();
    modelPersonas.current = [{id: "persisted-home", name: "Home persona"}, {id: "foreign-persona", name: "Foreign persona"}];
    groups.current = [{id: "sales-group", name: "Sales"}, {id: "budget-group", name: "Budget"}];
    getConfigMock.mockResolvedValue({enabled: true});
    listConversationsMock.mockResolvedValue(["Scoped chat", "Another chat"].map((title, index) => ({
      id: `conv-${index + 1}`, project_id: "proj-1", title, pinned_model_id: "model-1",
      persona_id: "persisted-home", model_personas: {"model-1": "persisted-home"},
      started_at: "2026-10-08", last_active_at: "2026-10-08",
    })));
    selectableModelsMock.mockResolvedValue([{id: "model-1", name: "Home"}, {id: "other-model", name: "Foreign"}]);
    vi.mocked(useConversationStore).mockImplementation(selector => selector({
      activeConversationId: "conv-1", setActiveConversation: setActiveConversationMock,
      pendingPersonaId: null, setPendingPersonaId: setPendingPersonaIdMock,
    }) as never);
    vi.spyOn(authApi, "me").mockResolvedValue({id: "user-1"} as any);
    vi.spyOn(modelsApi, "get").mockImplementation(async (_p, id) => ({id, deployed_version_id: "v1"} as any));
    vi.spyOn(personasApi, "list").mockImplementation(async () => modelPersonas.current as any);
    vi.spyOn(factGroupsApi, "list").mockImplementation(async () => groups.current as any);
  });

  it("keeps unrelated Builder groups out of examples and turns even when discovery expands mid-answer", async () => {
    const builder = useBuilderStore.getState();
    builder.setWorkingPrincipal(JSON.stringify([localStorage.getItem("tenant_id") ?? "", "user-1"]));
    builder.setWorkingSelection("proj-1", "other-model", { factGroupId: "budget-group" });
    selectableModelsMock.mockResolvedValue([{ id: "model-1", name: "Home" }]);
    const sse = createSseController();
    const stream = vi.fn().mockResolvedValue(sse.response);
    canvasAdapter = makeAdapter({
      streamMessageRaw: stream,
      getSelectableModels: async (_project, scope) =>
        scope?.example_model_id === "model-1" && scope.persona_id === "persisted-home" && !scope.model_fact_groups
          ? [{ id: "model-1", name: "Home", example_questions: ["Show units"] }] : [],
    });
    vi.mocked(useConversationStore).mockImplementation(useRealConversationStore as any);
    useRealConversationStore.setState({ activeConversationId: "conv-1", isStreaming: false });
    const view = renderChat();
    try {
      await userEvent.click(await screen.findByText("Show units"));
      const expiry = localStorage.getItem("session_expires_at");
      try {
        act(() => { setSessionExpiry(3600); });
        await act(async () => {
          await view.qc.invalidateQueries({ queryKey: ["agent-config", "proj-1"] });
        });
        expect(screen.getByLabelText("Message input")).toHaveValue("Show units");
      } finally {
        if (expiry === null) localStorage.removeItem("session_expires_at");
        else localStorage.setItem("session_expires_at", expiry);
      }
      await userEvent.click(screen.getByRole("button", { name: "Send message" }));
      await waitFor(() => expect(stream).toHaveBeenCalledOnce());
      expect(stream.mock.calls[0][5].expectedModelId).toBe("model-1");
      expect(stream.mock.calls[0][5].modelFactGroups).toBeUndefined();
      act(() => view.qc.setQueryData(["selectable-models", "proj-1"], [
        { id: "model-1", name: "Home" }, { id: "other-model", name: "Foreign" },
      ]));
      await screen.findByRole("button", { name: /Other model contexts/ });
      act(() => sse.emit("narration.delta", { text: "Units by store" }));
      expect(await screen.findByText("Units by store")).toBeVisible();
      expect(stream.mock.calls[0][3].aborted).toBe(false);
      expect(useBuilderStore.getState().workingSelections[workingModelKey("proj-1", "other-model")].factGroupId)
        .toBe("budget-group");
    } finally {
      view.unmount();
      canvasAdapter = undefined;
      useRealConversationStore.getState().resetSession();
    }
  });

  it.each([
    { away: "another conversation", action: "retain" },
    { away: "another conversation", action: "clear" },
    { away: "Model Builder", action: "retain" },
    { away: "Model Builder", action: "clear" },
    { away: "Model Builder", action: "reset session" },
    { away: "Model Builder", action: "change principal" },
  ])("returns from $away during partial discovery ($action)", async ({ away, action }) => {
    const clear = action !== "retain";
    const groups = { "other-model": "budget-group" };
    const stream = vi.fn().mockResolvedValue(createSseController().response);
    canvasAdapter = makeAdapter({
      streamMessageRaw: stream,
      getSelectableModels: async (_project, scope) => [{
        id: "model-1", name: "Home",
        example_questions: [scope?.model_fact_groups === JSON.stringify(groups) ? "Show budget" : "Show units"],
      }],
    });
    vi.mocked(useConversationStore).mockImplementation(useRealConversationStore as any);
    useRealConversationStore.setState({ activeConversationId: "conv-1", isStreaming: false });
    let view = renderChat();
    try {
      await userEvent.click(await screen.findByRole("button", { name: /Other model contexts/ }));
      await userEvent.click(await screen.findByRole("combobox", { name: "Fact group for Foreign" }));
      await userEvent.click(await screen.findByRole("option", { name: "Budget" }));
      await screen.findByText("Show budget");
      act(() => view.qc.setQueryData(["selectable-models", "proj-1"], [{ id: "model-1", name: "Home" }]));
      const clearButton = { name: "Clear fact group for other-model" };
      expect(await screen.findByRole("button", clearButton)).toBeEnabled();
      expect(screen.getByText(/Model other-model is unavailable/)).toBeVisible();
      const builder = useBuilderStore.getState();
      if (away === "another conversation") {
        await userEvent.click(screen.getByText("Another chat"));
        await screen.findByText("Show units");
        expect(screen.queryByRole("button", clearButton)).toBeNull();
      } else {
        view.unmount();
        selectableModelsMock.mockResolvedValue([{ id: "model-1", name: "Home" }]);
        builder.reset({ preserveWorkingSelections: true });
      }
      if (action === "clear") {
        act(() => builder.setWorkingSelection("proj-1", "other-model", { factGroupId: null }));
      } else if (action === "reset session" || action === "change principal") {
        if (action === "reset session") builder.reset();
        else builder.setWorkingPrincipal("another-user");
        expect(useBuilderStore.getState().workingSelections).toEqual({});
        // Even a new Builder choice for the same user needs fresh chat admission.
        builder.setWorkingPrincipal(builder.workingPrincipal!);
        builder.setWorkingSelection("proj-1", "other-model", { factGroupId: "budget-group" });
      }
      if (away === "another conversation") {
        await userEvent.click(screen.getByText("Scoped chat"));
      } else {
        view = renderChat();
        await screen.findByText("Scoped chat");
      }
      expect(useRealConversationStore.getState().activeConversationId).toBe("conv-1");
      await screen.findByText(clear ? "Show units" : "Show budget");
      if (clear) {
        expect(screen.queryByText(/Model other-model is unavailable/)).toBeNull();
        expect(screen.queryByRole("button", clearButton)).toBeNull();
      } else {
        expect(await screen.findByText(/Model other-model is unavailable/)).toBeVisible();
        expect(screen.getByRole("button", clearButton)).toBeEnabled();
      }
      await userEvent.click(screen.getByText(clear ? "Show units" : "Show budget"));
      await userEvent.click(screen.getByRole("button", { name: "Send message" }));
      await waitFor(() => expect(stream).toHaveBeenCalledOnce());
      expect(stream.mock.calls[0][1]).toBe("conv-1");
      expect(stream.mock.calls[0][5].modelFactGroups).toEqual(clear ? undefined : groups);
    } finally {
      view.unmount();
      canvasAdapter = undefined;
      useRealConversationStore.getState().resetSession();
    }
  });

  it("clears unavailable group and persona selections independently", async () => {
    const home = { "model-1": "persisted-home" };
    listConversationsMock.mockResolvedValue([{
      id: "conv-1", project_id: "proj-1", title: "Scoped chat", pinned_model_id: "model-1",
      persona_id: "persisted-home", model_personas: { ...home, "other-model": "foreign-persona" },
      started_at: "2026-10-08", last_active_at: "2026-10-08",
    }]);
    patchConversationMock.mockResolvedValueOnce({ model_personas: home });
    const { qc } = renderChat();
    await waitFor(() => expect(screen.getByTestId("chat-canvas")).toHaveAttribute("data-disabled", "false"));
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "other-model", { factGroupId: "budget-group" }));
    act(() => qc.setQueryData(["selectable-models", "proj-1"], [{ id: "model-1", name: "Home" }]));
    const clear = await screen.findByRole("button", { name: "Clear fact group for other-model" });
    const scope = () => JSON.parse(screen.getByTestId("chat-canvas").getAttribute("data-scope")!);
    expect(scope().modelFactGroups).toEqual({ "other-model": "budget-group" });
    await userEvent.click(clear);
    expect(scope().modelFactGroups).toBeUndefined();
    expect(scope().expectedModelPersonas["other-model"]).toBe("foreign-persona");
    await userEvent.click(screen.getByRole("button", { name: "Clear persona for other-model" }));
    await waitFor(() => expect(scope().expectedModelPersonas).toEqual(home));
    expect(patchConversationMock).toHaveBeenCalledWith("proj-1", "conv-1", { model_personas: home });
    expect(useBuilderStore.getState().workingSelections[workingModelKey("proj-1", "other-model")].factGroupId).toBeNull();
  });

  it("retains retry when an answer fails during a configuration outage", async () => {
    const sse = createSseController();
    const stream = vi.fn().mockResolvedValueOnce(sse.response)
      .mockResolvedValueOnce(createSseController().response);
    canvasAdapter = makeAdapter({ streamMessageRaw: stream });
    useRealConversationStore.setState({ activeConversationId: "conv-1", isStreaming: false });
    const view = renderChat();
    try {
      const input = await screen.findByLabelText("Message input");
      await waitFor(() => expect(input).toBeEnabled());
      await userEvent.type(input, "Show units{Enter}");
      await waitFor(() => expect(stream).toHaveBeenCalledOnce());
      getConfigMock.mockRejectedValueOnce(new Error("offline"));
      await act(async () => {
        await view.qc.invalidateQueries({ queryKey: ["agent-config", "proj-1"] });
      });
      const reload = await screen.findByRole("button", { name: "Retry" });
      expect(stream.mock.calls[0][3].aborted).toBe(false);
      act(() => {
        sse.emit("turn.error", upstreamFailure);
        sse.close();
      });
      const retry = await screen.findByRole("button", { name: "Retry sending message" });
      expect(retry).toBeDisabled();
      act(() => retry.click());
      expect(stream).toHaveBeenCalledOnce();
      expect(screen.getByLabelText("Message input")).toHaveValue("Show units");
      await userEvent.click(reload);
      await waitFor(() => expect(retry).toBeEnabled());
      await userEvent.click(retry);
      await waitFor(() => expect(stream).toHaveBeenCalledTimes(2));
      expect(stream.mock.calls[1][2]).toBe("Show units");
    } finally {
      view.unmount();
      canvasAdapter = undefined;
      useRealConversationStore.getState().resetSession();
    }
  });

  it("keeps answering across session renewal, failed reloads and partial catalogues", async () => {
    const sse = createSseController();
    const stream = vi.fn().mockResolvedValue(sse.response);
    canvasAdapter = makeAdapter({ streamMessageRaw: stream });
    useRealConversationStore.setState({ activeConversationId: "conv-1", isStreaming: false });
    const previous = localStorage.getItem("session_expires_at");
    const view = renderChat();
    try {
      const input = await screen.findByLabelText("Message input");
      await waitFor(() => expect(input).toBeEnabled());
      await userEvent.click(screen.getByRole("button", { name: /Other model contexts/ }));
      await userEvent.click(await screen.findByRole("combobox", { name: "Fact group for Foreign" }));
      await userEvent.click(await screen.findByRole("option", { name: "Budget" }));
      await userEvent.type(input, "Show units");
      await userEvent.click(screen.getByRole("button", { name: "Send message" }));
      await waitFor(() => expect(stream).toHaveBeenCalledOnce());
      expect(stream.mock.calls[0][5]).toMatchObject({
        modelFactGroups: { "other-model": "budget-group" },
        expectedModelPersonas: { "model-1": "persisted-home" },
      });
      setSessionExpiry(3600);
      selectableModelsMock.mockRejectedValueOnce(new Error("offline"));
      const reload = () => act(async () => {
        await view.qc.invalidateQueries({ queryKey: ["selectable-models", "proj-1"], exact: true });
      });
      await reload();
      await screen.findAllByText(/Working-scope choices could not be loaded/);
      selectableModelsMock.mockResolvedValueOnce([{ id: "model-1", name: "Home" }]);
      await reload();
      await waitFor(() => expect(screen.queryByRole("button", { name: /Other model contexts/ })).toBeNull());
      act(() => sse.emit("narration.delta", { text: "Units by store" }));
      expect(await screen.findByText("Units by store")).toBeVisible();
      expect(stream.mock.calls[0][3].aborted).toBe(false);
      await reload();
      const restored = await screen.findByRole("combobox", { name: "Fact group for Foreign" });
      await waitFor(() => expect(restored).toHaveTextContent("Budget"));
      expect(stream.mock.calls[0][3].aborted).toBe(false);
      await userEvent.click(restored);
      await userEvent.click(await screen.findByRole("option", { name: "Sales" }));
      await waitFor(() => expect(stream.mock.calls[0][3].aborted).toBe(true));
    } finally {
      view.unmount();
      canvasAdapter = undefined;
      useRealConversationStore.getState().resetSession();
      if (previous === null) localStorage.removeItem("session_expires_at");
      else localStorage.setItem("session_expires_at", previous);
    }
  });

  it("keeps other model selectors collapsed and preserves their selected scope", async () => {
    renderChat();
    await waitFor(() => expect(screen.getByTestId("chat-canvas")).toHaveAttribute("data-disabled", "false"));
    expect(screen.queryByRole("combobox", {name: "Fact group for Foreign"})).not.toBeInTheDocument();
    expect(vi.mocked(factGroupsApi.list).mock.calls.some(([, model]) => model === "other-model")).toBe(false);
    await userEvent.click(screen.getByRole("button", {name: /Other model contexts/}));
    const foreignGroup = await screen.findByRole("combobox", {name: "Fact group for Foreign"});
    const contextToggle = screen.getByRole("button", {name: /Other model contexts/});
    const controlledId = contextToggle.getAttribute("aria-controls");
    expect(document.querySelectorAll("#" + controlledId)).toHaveLength(1);
    await userEvent.click(foreignGroup);
    await userEvent.click(await screen.findByRole("option", {name: "Budget"}));
    await waitFor(() => expect(JSON.parse(screen.getByTestId("chat-canvas").getAttribute("data-scope")!).modelFactGroups)
      .toEqual({"other-model": "budget-group"}));
    const before = screen.getByTestId("chat-canvas").getAttribute("data-scope");
    await userEvent.click(screen.getByRole("button", {name: /Other model contexts/}));
    await waitFor(() => expect(screen.queryByRole("combobox", {name: "Fact group for Foreign"})).not.toBeInTheDocument());
    expect(screen.getByTestId("chat-canvas")).toHaveAttribute("data-scope", before);
    expect(screen.getByTestId("chat-canvas")).toHaveAttribute("data-disabled", "false");
    expect(patchConversationMock).not.toHaveBeenCalled();
  });

  it("uses persisted personas and independent home/foreign groups on the actual composer contract, without a group PATCH", async () => {
    renderChat();
    await waitFor(() => expect(screen.getByTestId("chat-canvas")).toHaveAttribute("data-disabled", "false"));
    await userEvent.click(screen.getByRole("combobox", {name: "Fact group"}));
    await userEvent.click(await screen.findByRole("option", {name: "Sales"}));
    await userEvent.click(screen.getByRole("button", {name: /Other model contexts/}));
    await userEvent.click(screen.getByRole("combobox", {name: "Fact group for Foreign"}));
    await userEvent.click(await screen.findByRole("option", {name: "Budget"}));
    await waitFor(() => {
      expect(JSON.parse(screen.getByTestId("chat-canvas").getAttribute("data-scope")!)).toEqual({
        factGroupId: "sales-group", modelFactGroups: {"other-model": "budget-group"},
        expectedModelId: "model-1", expectedModelPersonas: {"model-1": "persisted-home"},
      });
      expect(screen.getByTestId("chat-canvas")).toHaveAttribute("data-disabled", "false");
    });
    expect(patchConversationMock).not.toHaveBeenCalled();
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {personaId: "builder-not-agent"}));
    expect(screen.getByRole("combobox", {name: "Model persona"})).toHaveTextContent("Home persona");
    expect(JSON.parse(screen.getByTestId("chat-canvas").getAttribute("data-scope")!).expectedModelPersonas)
      .toEqual({"model-1": "persisted-home"});
  });

  it("blocks send for a missing selected group and does not substitute automatic after metadata failure", async () => {
    const {qc} = renderChat();
    await waitFor(() => expect(screen.getByTestId("chat-canvas")).toHaveAttribute("data-disabled", "false"));
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "deleted-group"}));
    await waitFor(() => expect(screen.getByRole("button", {name: "Send message"})).toBeDisabled());
    expect(JSON.parse(screen.getByTestId("chat-canvas").getAttribute("data-scope")!).factGroupId).toBe("deleted-group");
    vi.mocked(factGroupsApi.list).mockRejectedValue(new Error("metadata unavailable"));
    await act(async () => { await qc.invalidateQueries({queryKey: ["factGroups", "proj-1", "model-1"]}); });
    expect(screen.getByRole("button", {name: "Send message"})).toBeDisabled();
    expect(JSON.parse(screen.getByTestId("chat-canvas").getAttribute("data-scope")!).factGroupId).toBe("deleted-group");
    expect(patchConversationMock).not.toHaveBeenCalled();
  });
});

describe("Shared chat current-turn lifecycle", () => {
  beforeEach(() => useRealConversationStore.setState({
    activeConversationId: "conv-1", isStreaming: false, pendingModelId: null, pendingPersonaId: null,
  }));

  it.each(["creation", "stream"])("ends a pending %s when chat unmounts without restoring the signed-out context", async (phase) => {
    useRealConversationStore.getState().resetSession();
    let finishCreation!: (conversation: any) => void;
    let finishStream!: (response: Response) => void;
    const creation = new Promise<any>((resolve) => { finishCreation = resolve; });
    const stream = new Promise<Response>((resolve) => { finishStream = resolve; });
    const adapter = makeAdapter({
      createConversation: phase === "creation" ? vi.fn().mockReturnValue(creation)
        : vi.fn().mockResolvedValue({ id: "private-conversation" }),
      streamMessageRaw: vi.fn().mockReturnValue(stream),
    });
    const view = renderSharedUi(<RealChatCanvas />, adapter);
    await userEvent.type(await screen.findByLabelText("Message input"), "Private question");
    await userEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(phase === "creation" ? adapter.createConversation : adapter.streamMessageRaw).toHaveBeenCalled());
    view.unmount();
    expect(useRealConversationStore.getState().isStreaming).toBe(false);
    useRealConversationStore.getState().resetSession();
    await act(async () => {
      finishCreation({ id: "private-conversation" });
      finishStream(new Response('event: turn.completed\ndata: {"turn_id":"private-turn"}\n\n', {
        headers: { "Content-Type": "text/event-stream" },
      }));
      await creation;
      await stream;
    });
    expect(useRealConversationStore.getState()).toMatchObject({
      activeConversationId: null, isStreaming: false,
    });
    if (phase === "creation") expect(adapter.streamMessageRaw).not.toHaveBeenCalled();
    else expect(vi.mocked(adapter.streamMessageRaw).mock.calls[0][3]?.aborted).toBe(true);
  });

  it("creates with the captured persona authority and sends groups only on the current turn", async () => {
    useRealConversationStore.setState({
      activeConversationId: null, pendingModelId: "model-1", pendingPersonaId: "home-persona",
    });
    const adapter = makeAdapter({
      streamMessageRaw: vi.fn().mockResolvedValue(new Response(
        "event: turn.completed\ndata: {\"turn_id\":\"new\"}\n\n",
        {headers: {"Content-Type": "text/event-stream"}},
      )),
    });
    const scope = {
      factGroupId: "sales-group", modelFactGroups: {"other-model": "budget-group"},
      expectedModelId: "model-1",
      expectedModelPersonas: {"model-1": "home-persona", "other-model": "foreign-persona"},
    };
    let savedTitle = "";
    vi.mocked(adapter.updateConversation).mockImplementation(async (_project, _id, patch) => {
      savedTitle = patch.title ?? "";
      return adapter.getConversation("proj-1", "conv-1");
    });
    function ConversationList() {
      const list = useQuery({
        queryKey: ["conversations", "proj-1"],
        queryFn: async () => savedTitle,
      });
      return <div>{list.data && `Saved title: ${list.data}`}</div>;
    }
    renderSharedUi(<><ConversationList /><RealChatCanvas workingScope={scope} workingContextKey="new-chat-scope" /></>, adapter);
    await userEvent.type(await screen.findByLabelText("Message input"), "Show scoped revenue");
    await userEvent.click(screen.getByRole("button", {name: "Send message"}));
    await waitFor(() => expect(adapter.streamMessageRaw).toHaveBeenCalled());
    expect(adapter.createConversation).toHaveBeenCalledWith("proj-1", {
      pinnedModelId: "model-1", personaId: "home-persona", modelPersonas: scope.expectedModelPersonas,
    });
    expect(vi.mocked(adapter.streamMessageRaw).mock.calls[0][5]).toEqual(scope);
    expect(await screen.findByText("Saved title: Show scoped revenue")).toBeVisible();
  });

  it("captures current scope across automatic retry and discards old stream callbacks after a group switch", async () => {
    const sse = createSseController();
    let resolveOld!: (response: Response) => void;
    const stream = vi.fn().mockRejectedValueOnce(new TypeError("Network error")).mockReturnValueOnce(new Promise<Response>(resolve => { resolveOld = resolve; }));
    const adapter = makeAdapter({streamMessageRaw: stream});
    function Host() {
      const [group, choose] = useState("sales-group");
      return <><button onClick={() => choose("budget-group")}>Choose Budget</button>
        <RealChatCanvas workingScope={{factGroupId: group, expectedModelId: "model-1"}}
          workingContextKey={group} /></>;
    }
    renderSharedUi(<Host />, adapter);
    await userEvent.type(await screen.findByLabelText("Message input"), "Show revenue");
    await userEvent.click(screen.getByRole("button", {name: "Send message"}));
    await waitFor(() => expect(stream).toHaveBeenCalledTimes(2), {timeout: 5000});
    expect(stream.mock.calls[0][4]).toBe(stream.mock.calls[1][4]);
    expect(stream.mock.calls[0][5]).toEqual({factGroupId: "sales-group", expectedModelId: "model-1"});
    expect(stream.mock.calls[1][5]).toEqual(stream.mock.calls[0][5]);
    await userEvent.click(screen.getByRole("button", {name: "Choose Budget"}));
    expect(stream.mock.calls[1][3].aborted).toBe(true);
    act(() => { sse.emit("narration.delta", {text: "OLD SCOPE ANSWER"}); sse.emit("turn.completed", {turn_id: "old"}); sse.close(); resolveOld(sse.response); });
    await waitFor(() => expect(screen.queryByText("OLD SCOPE ANSWER")).toBeNull());
    expect(screen.queryByRole("button", {name: "Retry"})).toBeNull();
    stream.mockResolvedValueOnce(new Response("event: turn.completed\ndata: {\"turn_id\":\"new\"}\n\n", {headers: {"Content-Type": "text/event-stream"}}));
    await userEvent.type(screen.getByLabelText("Message input"), "Show current revenue");
    await userEvent.click(screen.getByRole("button", {name: "Send message"}));
    await waitFor(() => expect(stream).toHaveBeenCalledTimes(3));
    expect(stream.mock.calls[2][5]).toEqual({factGroupId: "budget-group", expectedModelId: "model-1"});
    expect(stream.mock.calls[2][4]).not.toBe(stream.mock.calls[1][4]);
  });
});
