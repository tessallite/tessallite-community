import { afterEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useConversationStore, type AgentChatAdapter } from "@tessallite/shared-ui";
import ExcelChatShell from "../components/AskTessallite/ExcelChatShell";
import { ToastProvider, ToastViewport } from "../components/Toast/ToastProvider";

const bookmark = "tessallite.chat.pending";
afterEach(() => {
  cleanup();
  useConversationStore.getState().resetSession();
  sessionStorage.removeItem(bookmark);
});

it.each(["matching", "different persona", "different model", "deleted", "sign out", "selection", "workbook change", "stop by key"])(
  "restores pending history only in the authorized workbook context (%s)",
  async (scenario) => {
    const unconfirmed = scenario === "workbook change" || scenario === "stop by key";
    sessionStorage.setItem(bookmark, JSON.stringify({
      projectId: "project", conversationId: "saved", ...(unconfirmed ? { sendKey: "unconfirmed" } : { turnId: "pending" }),
    }));
    let release!: () => void;
    const delayed = new Promise<void>((resolve) => { release = resolve; });
    const adapter: AgentChatAdapter = {
      getConversations: vi.fn().mockResolvedValue([]),
      getTurns: vi.fn().mockImplementationOnce(async () => {
        await delayed;
        if (unconfirmed) return [];
        return [{ id: "pending", status: "streaming" }];
      }).mockResolvedValue([]),
      getConversation: vi.fn().mockResolvedValue({
        id: "saved", pinned_model_id: scenario === "different model" ? "other" : "model",
        model_personas: { model: scenario === "different persona" ? "other" : "analyst" },
        deleted_at: scenario === "deleted" ? "2026-12-01T00:00:00Z" : null,
      }),
      createConversation: vi.fn(), updateConversation: vi.fn(), deleteConversation: vi.fn(),
      stopTurn: vi.fn().mockResolvedValue({ turn_id: "stopped", status: "cancelled" }),
      streamMessageRaw: vi.fn(), getSelectableModels: vi.fn().mockResolvedValue([]),
    };
    const client = new QueryClient();
    const shell = (workingContextKey: string) => (
      <QueryClientProvider client={client}>
        <ToastProvider>
          <ExcelChatShell adapter={adapter} t={(key) => key} config={null} projectId="project"
            workingContextKey={workingContextKey} agentConfigured activeModelId="model" activePersonaId="analyst" />
          <ToastViewport />
        </ToastProvider>
      </QueryClientProvider>
    );
    const view = render(shell("first"));
    expect(useConversationStore.getState().pendingPersonaId).toBe("analyst");
    expect(sessionStorage.getItem(bookmark)).not.toBeNull();
    act(() => {
      if (scenario === "sign out") useConversationStore.getState().resetSession();
      if (scenario === "selection") useConversationStore.getState().setActiveConversation("chosen");
    });
    await act(async () => { release(); await delayed; });
    if (unconfirmed) {
      expect(await screen.findByText("chat.sendUnconfirmed")).toBeTruthy();
      expect(screen.getByRole("button", { name: "composer.stopAria" })).toBeTruthy();
      if (scenario === "stop by key") {
        fireEvent.click(screen.getByRole("button", { name: "composer.stopAria" }));
        expect(adapter.stopTurn).toHaveBeenCalledWith("project", "saved", { idempotency_key: "unconfirmed" });
        expect(await screen.findByText("turn.stopped")).toBeTruthy();
        expect(adapter.streamMessageRaw).not.toHaveBeenCalled();
      } else {
        view.rerender(shell("second"));
      }
      expect(screen.queryByText("chat.sendUnconfirmed")).toBeNull();
      expect(screen.queryByRole("button", { name: "composer.stopAria" })).toBeNull();
      expect(sessionStorage.getItem(bookmark)).toBeNull();
      return;
    }
    expect(useConversationStore.getState().activeConversationId).toBe(
      scenario === "matching" ? "saved" : scenario === "selection" ? "chosen" : null,
    );
    if (scenario.startsWith("different")) expect(await screen.findByText("chat.scopeMismatch")).toBeTruthy();
    expect(sessionStorage.getItem(bookmark)).toBeNull();
  },
);
