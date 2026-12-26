// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentTurn } from "./agentApi";
import { clearSession } from "./auth";

const listTurnsMock = vi.hoisted(() => vi.fn());
const createConversationMock = vi.hoisted(() => vi.fn());
const patchConversationMock = vi.hoisted(() => vi.fn());

vi.mock("./agentApi", () => ({
  agentApi: {
    listTurns: listTurnsMock,
    createConversation: createConversationMock,
    patchConversation: patchConversationMock,
  },
}));
vi.mock("./apiBase", async (importOriginal) => ({
  ...await importOriginal<typeof import("./apiBase")>(),
  agentServiceBaseUrl: () => "http://agent-service",
  modelServiceBaseUrl: () => "http://model-service",
}));

import {
  mainAppAdapter,
  resetModelPersonaWriteBarrier,
  setModelPersonaWriteBarrier,
} from "./agentChatAdapter";

describe("agent chat adapter", () => {
  it("reloads partial status with traces hidden and leaves legacy metadata unknown", async () => {
    const result_meta = { completeness: "partial", rows_returned: 1000, limit_source: "system_default" };
    listTurnsMock.mockResolvedValue([
      { id: "partial", result_meta, semantic_query: null, routed_sql: null },
      { id: "legacy", semantic_query: null, routed_sql: null },
      { id: "held", status: "judge_blocked", block_message: "Unable to verify." },
      { id: "awaiting", status: "ok", judge_pending: true },
    ]);
    const turns = await mainAppAdapter.getTurns("project-1", "conversation-1");
    expect(turns[0].result_meta).toEqual(result_meta);
    expect(turns[0].semantic_query).toBeNull();
    expect(turns[0].routed_sql).toBeNull();
    expect(turns[1].result_meta).toBeNull();
    expect(turns[2].block_message).toBe("Unable to verify.");
    expect(turns[3].judge_pending).toBe(true);
  });

  beforeEach(() => {
    resetModelPersonaWriteBarrier();
    createConversationMock.mockReset();
  });

  it("Bug-8364: derives verifying state from persisted judge_pending status", async () => {
    listTurnsMock.mockResolvedValue([
      {
        id: "turn-1",
        conversation_id: "conversation-1",
        turn_index: 1,
        user_message: "Show revenue",
        answer_text: null,
        status: "judge_pending",
        latency_ms: 0,
        judge_pending: undefined,
      } as AgentTurn,
    ]);

    const turns = await mainAppAdapter.getTurns("project-1", "conversation-1");

    expect(turns[0]?.judge_pending).toBe(true);
  });

  it("L13-9196-SPA: waits for a successful ModelPersona PATCH before create", async () => {
    let release!: () => void;
    const patch = new Promise<void>((resolve) => { release = resolve; });
    createConversationMock.mockResolvedValue({ id: "c1", persona_id: "pp1" });
    setModelPersonaWriteBarrier(patch);
    const pending = mainAppAdapter.createConversation("p1", { personaId: "pp1" });
    await Promise.resolve();
    expect(createConversationMock).not.toHaveBeenCalled();
    release();
    await pending;
    expect(createConversationMock).toHaveBeenCalledTimes(1);
  });

  it("lets a new session create and send while the previous persona write is pending", async () => {
    let finishWrite!: () => void;
    const pendingWrite = new Promise<void>((resolve) => { finishWrite = resolve; });
    setModelPersonaWriteBarrier(pendingWrite);
    const oldCreate = mainAppAdapter.createConversation("old-project");
    const refused = expect(oldCreate).rejects.toMatchObject({ name: "AbortError" });
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null));
    try {
      clearSession();
      createConversationMock.mockResolvedValue({ id: "new-conversation" });
      const created = await mainAppAdapter.createConversation("new-project");
      await mainAppAdapter.streamMessageRaw("new-project", created.id, "new question");
      expect(fetchMock.mock.calls[0][0]).toContain("/new-project/agent/conversations/new-conversation/");
      finishWrite();
      await refused;
      expect(createConversationMock.mock.calls).toEqual([["new-project", undefined]]);
    } finally {
      finishWrite();
      fetchMock.mockRestore();
    }
  });

  it("lets the sign-in another tab selected proceed while the previous sign-in's persona write is pending", async () => {
    let cancelOldWrite!: (reason: unknown) => void;
    let finishNewWrite!: () => void;
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null));
    document.cookie = "browser_csrf_token=old-sign-in; path=/";
    try {
      setModelPersonaWriteBarrier(new Promise<void>((_, reject) => { cancelOldWrite = reject; }));
      const oldCreate = mainAppAdapter.createConversation("old-project");
      const oldRefused = expect(oldCreate).rejects.toMatchObject({ name: "AbortError" });
      document.cookie = "browser_csrf_token=new-sign-in; path=/";

      createConversationMock.mockResolvedValue({ id: "new-conversation" });
      const created = await mainAppAdapter.createConversation("new-project");
      await mainAppAdapter.streamMessageRaw("new-project", created.id, "new question");
      expect(fetchMock).toHaveBeenCalledTimes(1);

      // The new sign-in's own persona write still orders its sends; the old
      // write's cancellation neither fails nor releases that barrier.
      setModelPersonaWriteBarrier(new Promise<void>((resolve) => { finishNewWrite = resolve; }));
      const queuedSend = mainAppAdapter.streamMessageRaw("new-project", created.id, "second question");
      cancelOldWrite(new DOMException("Session ended", "AbortError"));
      await oldRefused;
      await Promise.resolve();
      expect(fetchMock).toHaveBeenCalledTimes(1);
      finishNewWrite();
      await queuedSend;
      expect(fetchMock).toHaveBeenCalledTimes(2);
      expect(createConversationMock.mock.calls).toEqual([["new-project", undefined]]);
    } finally {
      cancelOldWrite(new DOMException("Session ended", "AbortError"));
      finishNewWrite?.();
      fetchMock.mockRestore();
      document.cookie = "browser_csrf_token=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/";
    }
  });

  it("L13-9196-SPA: rejects queued create and resets the barrier after PATCH failure", async () => {
    const failure = new Error("PATCH rejected");
    createConversationMock.mockResolvedValue({ id: "should-not-exist", persona_id: "pp1" });
    setModelPersonaWriteBarrier(Promise.reject(failure));
    await expect(mainAppAdapter.createConversation("p1", { personaId: "pp1" }))
      .rejects.toThrow("PATCH rejected");
    expect(createConversationMock).not.toHaveBeenCalled();

    // Settlement clears the barrier, so a later operation can proceed.
    await mainAppAdapter.createConversation("p1", { personaId: "pp1" });
    expect(createConversationMock).toHaveBeenCalledTimes(1);
  });
});

describe("Agent current-turn context", () => {
  it("waits for the actual pin write, forwards current groups and keeps groups off conversation persistence", async () => {
    resetModelPersonaWriteBarrier();
    let release!: (value: any) => void;
    patchConversationMock.mockReturnValueOnce(new Promise(resolve => { release = resolve; }));
    const write = mainAppAdapter.updateConversation("p", "c", { pinned_model_id: "m", model_personas: { m: "persona" } });
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(new Response(null));
    const scope = { factGroupId: "home-group", modelFactGroups: { foreign: "foreign-group" },
      expectedModelId: "m", expectedModelPersonas: { m: "persona", foreign: "foreign-persona" } };
    const send = mainAppAdapter.streamMessageRaw("p", "c", "question", undefined, "send-key", scope);
    await Promise.resolve();
    expect(fetchMock).not.toHaveBeenCalled();
    release({ id: "c", pinned_model_id: "m", model_personas: { m: "persona" } });
    await write;
    await send;
    expect(patchConversationMock).toHaveBeenLastCalledWith("p", "c", {
      pinned_model_id: "m", model_personas: { m: "persona" },
    });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/conversations/c/messages/stream");
    expect(JSON.parse(init!.body as string)).toEqual({ text: "question",
      fact_group_id: "home-group", model_fact_groups: { foreign: "foreign-group" },
      expected_model_id: "m", expected_model_personas: { m: "persona", foreign: "foreign-persona" } });
    expect(init!.headers).toMatchObject({ "Idempotency-Key": "send-key" });
    fetchMock.mockRestore();
  });

  it("withholds an aborted or failed queued send and preserves absent-scope request shape", async () => {
    resetModelPersonaWriteBarrier();
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null));
    let release!: () => void;
    setModelPersonaWriteBarrier(new Promise<void>(resolve => { release = resolve; }));
    const abort = new AbortController();
    const pending = mainAppAdapter.streamMessageRaw("p", "c", "old question", abort.signal, "key", { factGroupId: "g" });
    abort.abort(); release();
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
    expect(fetchMock).not.toHaveBeenCalled();
    setModelPersonaWriteBarrier(Promise.reject(new Error("write refused")));
    await expect(mainAppAdapter.streamMessageRaw("p", "c", "question")).rejects.toThrow("write refused");
    expect(fetchMock).not.toHaveBeenCalled();
    await mainAppAdapter.streamMessageRaw("p", "c", "automatic");
    expect(JSON.parse(fetchMock.mock.calls[0][1]!.body as string)).toEqual({ text: "automatic" });
    fetchMock.mockRestore();
  });
});

describe("agent stream sign-in", () => {
  it("signals session expiry when the stream is refused with a 401", async () => {
    resetModelPersonaWriteBarrier();
    const expired = vi.fn();
    window.addEventListener("tessallite:session-expired", expired);
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(new Response(null, { status: 401 }));
    try {
      await mainAppAdapter.streamMessageRaw("p", "c", "question");
      expect(expired).toHaveBeenCalledOnce();
    } finally {
      fetchMock.mockRestore();
      window.removeEventListener("tessallite:session-expired", expired);
    }
  });

  it("ends the stream once another tab selects a different sign-in", async () => {
    resetModelPersonaWriteBarrier();
    Object.defineProperty(document, "cookie", { configurable: true, writable: true, value: "browser_csrf_token=original" });
    const encoder = new TextEncoder();
    let source!: ReadableStreamDefaultController<Uint8Array>;
    const body = new ReadableStream<Uint8Array>({ start(controller) { source = controller; } });
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(new Response(body));
    try {
      const reader = (await mainAppAdapter.streamMessageRaw("p", "c", "question")).body!.getReader();
      source.enqueue(encoder.encode("current account\n"));
      expect((await reader.read()).value).toEqual(encoder.encode("current account\n"));

      document.cookie = "browser_csrf_token=replacement";
      source.enqueue(encoder.encode("previous account\n"));
      await expect(reader.read()).rejects.toMatchObject({ name: "AbortError" });

      let respond!: (response: Response) => void;
      fetchMock.mockReturnValueOnce(new Promise((resolve) => { respond = resolve; }));
      const pending = mainAppAdapter.streamMessageRaw("p", "c", "question");
      await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
      document.cookie = "browser_csrf_token=original";
      respond(new Response("previous account\n"));
      await expect(pending).rejects.toMatchObject({ name: "AbortError" });
    } finally {
      fetchMock.mockRestore();
      Reflect.deleteProperty(document, "cookie");
    }
  });
});
