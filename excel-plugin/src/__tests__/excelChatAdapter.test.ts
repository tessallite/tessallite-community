/**
 * Contract tests for createExcelAdapter — verifies that the Excel adapter
 * sends the correct field names and HTTP methods to the backend, and that
 * the abort signal reaches the transport layer.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import type { MockInstance } from 'vitest';

// Exercise the real adapter and HTTP client without loading unrelated chat UI.
vi.mock('@tessallite/shared-ui', () => import('../../../shared-ui/src/types/streaming'));

const mockStorage: Record<string, string> = {};

beforeEach(() => {
  Object.keys(mockStorage).forEach(k => delete mockStorage[k]);
  mockStorage['tessallite_jwt'] = 'test-jwt';
  vi.restoreAllMocks();
  (globalThis as Record<string, unknown>).OfficeRuntime = {
    storage: {
      getItem: async (key: string) => mockStorage[key] ?? null,
      setItem: async (key: string, value: string) => { mockStorage[key] = value; },
      removeItem: async (key: string) => { delete mockStorage[key]; },
    },
  };
});

import { configureApiClient } from '../api/client';
import { createExcelAdapter } from '../api/agentChatAdapter';
import { buildAnnotationFromCitations, buildChartRowsFromRecords } from '../utils/excelCharts';
import { getDiagnosticsReport, clearDiagnostics } from '../utils/diagnostics';

beforeEach(() => {
  configureApiClient('https://test.example.com', undefined, 'test-jwt');
  clearDiagnostics();
});

type FetchMock = MockInstance<typeof fetch>;

function mockPost(responseBody: unknown, status = 200): FetchMock {
  return vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
    new Response(JSON.stringify(responseBody), { status }),
  );
}

function lastBody(fetchMock: FetchMock): Record<string, unknown> {
  const [, init] = fetchMock.mock.calls[0];
  return JSON.parse(init?.body as string);
}

function lastMethod(fetchMock: FetchMock): string {
  const [, init] = fetchMock.mock.calls[0];
  return init?.method as string;
}

const CONV_FIXTURE = {
  id: 'conv-1',
  project_id: 'p1',
  title: null,
  pinned_at: null,
  created_at: '2026-01-01T00:00:00Z',
  last_active_at: '2026-01-01T00:00:00Z',
  deleted_at: null,
  persona_id: null,
  pinned_model_id: null,
};

describe('createExcelAdapter', () => {
  it('requests example questions for the selected model and persona', async () => {
    const transport = mockPost([]);
    await createExcelAdapter(() => 'm1').getSelectableModels('p1', {
      example_model_id: 'm1', persona_id: 'manager', fact_group_id: 'sales',
      model_personas: '{"m2":"viewer"}', model_fact_groups: '{"m2":"budget"}',
    });
    const url = new URL(String(transport.mock.calls[0][0]));
    expect(url.searchParams.get('example_model_id')).toBe('m1');
    expect(url.searchParams.get('persona_id')).toBe('manager');
    expect(url.searchParams.get('fact_group_id')).toBe('sales');
    expect(url.searchParams.get('model_personas')).toBe('{"m2":"viewer"}');
    expect(url.searchParams.get('model_fact_groups')).toBe('{"m2":"budget"}');
  });

  it('reloads partial status and query shape with traces hidden and leaves legacy metadata unknown', async () => {
    const result_meta = { completeness: 'partial', rows_returned: 1000, limit_source: 'system_default' };
    mockPost([
      { id: 'partial', result_meta, semantic_query: null, routed_sql: null, shape_id: 'ranked_top_n', status: 'judge_pending' },
      { id: 'legacy', semantic_query: null, routed_sql: null },
    ]);
    const turns = await createExcelAdapter(() => 'm1').getTurns('p1', 'conv-1');
    expect(turns[0].result_meta).toEqual(result_meta);
    expect(turns[0].semantic_query).toBeNull();
    expect(turns[0].routed_sql).toBeNull();
    expect(turns[1].result_meta).toBeNull();
    // The agent's shape_id reaches the pane's diagnostics section unchanged.
    expect(turns[0].shape_id).toBe('ranked_top_n');
    expect(turns[1].shape_id).toBeNull();
    // Bug-13164: persisted status is also the authority after a pane reload.
    expect(turns[0].judge_pending).toBe(true);
  });

  it('Bug-9737: preserves Agent string measures until citation-aware row building', async () => {
    const adapter = createExcelAdapter(() => 'm1');
    mockPost([{
      id: 'turn-9737', user_message: 'base amount by account code', answer_text: null,
      citations: [
        { kind: 'measure', id: 'm1', name: 'base_amount', display_name: 'Base amount', value: null },
        { kind: 'dimension', id: 'd1', name: 'account_code', display_name: 'Account code', value: null },
      ],
      query_result_sample: [{ base_amount: '23332917.80', account_code: '0042' }],
    }]);

    const [turn] = await adapter.getTurns('p1', 'conv-1');
    expect(turn.query_result_sample).toEqual([{ base_amount: '23332917.80', account_code: '0042' }]);
    const annotation = buildAnnotationFromCitations(turn.citations);
    expect(annotation?.measures).toHaveProperty('base_amount');
    expect(annotation?.dimensions).toHaveProperty('account_code');
    expect(buildChartRowsFromRecords(
      ['base_amount', 'account_code'], turn.query_result_sample!, annotation, undefined,
      { decimal_columns: ['base_amount'] },
    )).toEqual([[23332917.8, '0042']]);
  });

  describe('createConversation', () => {
    it('sends activeModelId as pinned_model_id, not model_id', async () => {
      const adapter = createExcelAdapter(() => 'm-support');
      const fetchMock = mockPost({ ...CONV_FIXTURE, pinned_model_id: 'm-support' });

      await adapter.createConversation('p1');

      const body = lastBody(fetchMock);
      expect(body).toHaveProperty('pinned_model_id', 'm-support');
      expect(body).not.toHaveProperty('model_id');
    });

    it('prefers pinnedModelId from options over activeModelId', async () => {
      const adapter = createExcelAdapter(() => 'm-default');
      const fetchMock = mockPost({ ...CONV_FIXTURE, pinned_model_id: 'm-override' });

      await adapter.createConversation('p1', { pinnedModelId: 'm-override' });

      const body = lastBody(fetchMock);
      expect(body).toHaveProperty('pinned_model_id', 'm-override');
    });

    it('sends exactly the model-persona create contract the agent validates (Bug-10170)', async () => {
      // Pinned by agent-service tests/test_model_persona_conversation.py
      // (EXCEL_CREATE_PAYLOAD): the agent validates this exact body with the
      // model-service persona authority. Change both sides together.
      const adapter = createExcelAdapter(() => 'm-sales');
      const fetchMock = mockPost({ ...CONV_FIXTURE, pinned_model_id: 'm-sales' });

      await adapter.createConversation('p1', { personaId: 'persona-emea' });

      expect(lastBody(fetchMock)).toEqual({
        pinned_model_id: 'm-sales',
        persona_id: 'persona-emea',
      });
    });

    it('includes persona_id when provided via options', async () => {
      const adapter = createExcelAdapter(() => null);
      const fetchMock = mockPost({ ...CONV_FIXTURE, persona_id: 'persona-emea' });

      await adapter.createConversation('p1', { personaId: 'persona-emea' });

      const body = lastBody(fetchMock);
      expect(body).toHaveProperty('persona_id', 'persona-emea');
    });

    it('maps pinned_model_id from backend response', async () => {
      const adapter = createExcelAdapter(() => 'm-sales');
      mockPost({ ...CONV_FIXTURE, pinned_model_id: 'm-sales' });

      const result = await adapter.createConversation('p1');

      expect(result.pinned_model_id).toBe('m-sales');
    });
  });

  describe('updateConversation', () => {
    it('uses PATCH method, not POST', async () => {
      const adapter = createExcelAdapter(() => null);
      const fetchMock = mockPost({ ...CONV_FIXTURE, title: 'Q4 revenue' });

      await adapter.updateConversation('p1', 'conv-1', { title: 'Q4 revenue' });

      expect(lastMethod(fetchMock)).toBe('PATCH');
    });
  });

  describe('streamMessageRaw', () => {
    it('sends current home/per-model groups and expected persisted personas through the real HTTP client', async () => {
      const fetchMock = mockPost({});
      await createExcelAdapter(() => 'm1').streamMessageRaw('p1', 'conv-1', 'question', undefined, 'idempotent', {
        factGroupId: 'g1', modelFactGroups: {'m2':'g2'},
        expectedModelId: 'm1', expectedModelPersonas: {'m1':'persona1', 'm2':'persona2'},
      });
      expect(lastBody(fetchMock)).toEqual({text:'question', fact_group_id:'g1',
        model_fact_groups:{m2:'g2'}, expected_model_id:'m1',
        expected_model_personas:{m1:'persona1',m2:'persona2'}});
    });

    it('waits for persona persistence and makes no send when the captured context is cancelled', async () => {
      const adapter = createExcelAdapter(() => 'm1');
      let release!: (response: Response) => void;
      const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementationOnce(() => new Promise(resolve => {release = resolve;}));
      const write = adapter.updateConversation('p1', 'conv-1', {model_personas:{m1:'persona'}});
      await vi.waitFor(() => expect(release).toBeDefined());
      const abort = new AbortController();
      const send = adapter.streamMessageRaw('p1', 'conv-1', 'question', abort.signal, undefined, {factGroupId:'g1'});
      const rejection = expect(send).rejects.toMatchObject({name:'AbortError'});
      abort.abort();
      release(new Response(JSON.stringify(CONV_FIXTURE)));
      await write; await rejection;
      expect(fetchMock.mock.calls.map(([, init]) => init?.method)).toEqual(['PATCH']);
    });

    it('Bug-9815: propagates caller cancellation to the transport signal', async () => {
      const adapter = createExcelAdapter(() => null);
      const controller = new AbortController();
      let transportSignal: AbortSignal | undefined;
      const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementationOnce((_, init) => {
        transportSignal = init?.signal ?? undefined;
        return new Promise<Response>((_, reject) => {
          transportSignal?.addEventListener(
            'abort',
            () => reject(new DOMException('The operation was aborted.', 'AbortError')),
            { once: true },
          );
        });
      });

      const request = adapter.streamMessageRaw('p1', 'conv-1', 'hello', controller.signal);
      await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());

      expect(transportSignal).not.toBe(controller.signal);
      expect(transportSignal?.aborted).toBe(false);
      controller.abort();
      await expect(request).rejects.toMatchObject({ name: 'AbortError' });
      expect(transportSignal?.aborted).toBe(true);
    });

    it('forwards the idempotency key as the Idempotency-Key header (Bug-6596)', async () => {
      const adapter = createExcelAdapter(() => null);
      const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
        new Response('data: {}\n\n', { status: 200 }),
      );

      await adapter.streamMessageRaw('p1', 'conv-1', 'hello', undefined, 'idem-key-123');

      const [, init] = fetchMock.mock.calls[0];
      const headers = init?.headers as Record<string, string>;
      expect(headers['Idempotency-Key']).toBe('idem-key-123');
      // JWT auth injected by streamRequest is preserved alongside the new header.
      expect(headers['Authorization']).toBe('Bearer test-jwt');
    });

    it('omits the Idempotency-Key header when no key is supplied (backward-compatible)', async () => {
      const adapter = createExcelAdapter(() => null);
      const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
        new Response('data: {}\n\n', { status: 200 }),
      );

      await adapter.streamMessageRaw('p1', 'conv-1', 'hello');

      const [, init] = fetchMock.mock.calls[0];
      const headers = init?.headers as Record<string, string>;
      expect(headers['Idempotency-Key']).toBeUndefined();
    });

    it('logs an SSE stream drop (HTTP error) to diagnostics before rethrowing (Bug-7388)', async () => {
      const adapter = createExcelAdapter(() => null);
      vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
        new Response(JSON.stringify({ error: 'rate_limited' }), { status: 429 }),
      );

      await expect(
        adapter.streamMessageRaw('p1', 'conv-1', 'hello'),
      ).rejects.toThrow();

      const report = getDiagnosticsReport();
      expect(report).toContain('SSE stream drop');
      expect(report).toContain('429');
    });

    it('logs an SSE stream drop (network error) to diagnostics before rethrowing (Bug-7388)', async () => {
      const adapter = createExcelAdapter(() => null);
      vi.spyOn(globalThis, 'fetch').mockRejectedValueOnce(
        new TypeError('Failed to fetch'),
      );

      await expect(
        adapter.streamMessageRaw('p1', 'conv-1', 'hello'),
      ).rejects.toThrow();

      const report = getDiagnosticsReport();
      expect(report).toContain('SSE stream drop');
      expect(report).toContain('Failed to fetch');
    });

    it('does not log a user-initiated abort as a stream drop (Bug-7388)', async () => {
      const adapter = createExcelAdapter(() => null);
      const abortErr = new DOMException('The operation was aborted.', 'AbortError');
      vi.spyOn(globalThis, 'fetch').mockRejectedValueOnce(abortErr);

      await expect(
        adapter.streamMessageRaw('p1', 'conv-1', 'hello'),
      ).rejects.toThrow();

      const report = getDiagnosticsReport();
      expect(report).not.toContain('SSE stream drop');
    });
  });
});
