import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';

const mockStorage: Record<string, string> = {};

beforeEach(() => {
  Object.keys(mockStorage).forEach(k => delete mockStorage[k]);
  mockStorage['tessallite_jwt'] = 'test-jwt';
  vi.restoreAllMocks();
});

function stubOfficeRuntime() {
  (globalThis as Record<string, unknown>).OfficeRuntime = {
    storage: {
      getItem: async (key: string) => mockStorage[key] ?? null,
      setItem: async (key: string, value: string) => { mockStorage[key] = value; },
      removeItem: async (key: string) => { delete mockStorage[key]; },
    },
  };
}

beforeEach(() => {
  stubOfficeRuntime();
});

import {
  apiClient,
  configureApiClient,
  ApiError,
  formatApiError,
  streamRequest,
} from '../api/client';
import { setActiveLocale } from '../i18n/runtime';
import { StreamError } from '@tessallite/shared-ui';
import { withSessionLock } from '../utils/storage';

// Shared storage is cleaned up behind the session lock after a refusal.
const storageSettled = () => withSessionLock(async () => {});

describe('apiClient', () => {
  beforeEach(() => {
    configureApiClient('https://test.example.com', undefined, 'test-jwt');
  });

  it('sends GET with Authorization header', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: true }), { status: 200 }),
    );
    await apiClient.get('/test');
    expect(fetchMock).toHaveBeenCalledWith(
      'https://test.example.com/test',
      expect.objectContaining({
        method: 'GET',
        headers: expect.objectContaining({ Authorization: 'Bearer test-jwt' }),
      }),
    );
  });

  it('sends POST with JSON body', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify({ id: 1 }), { status: 200 }),
    );
    await apiClient.post('/test', { name: 'hello' });
    expect(fetchMock).toHaveBeenCalledWith(
      'https://test.example.com/test',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ name: 'hello' }),
      }),
    );
  });

  it('throws ApiError on 401 and removes JWT', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: 'Session expired' }), { status: 401 }),
    );
    await expect(apiClient.get('/test')).rejects.toThrow('Session expired');
    await storageSettled();
    expect(mockStorage['tessallite_jwt']).toBeUndefined();
  });

  it('sends the token this pane signed in with, not one another workbook\'s pane stored', async () => {
    // Office storage is shared by every open workbook; workbook B's pane
    // signed in to another server after this pane did.
    mockStorage['tessallite_jwt'] = 'other-workbook-jwt';
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: true }), { status: 200 }),
    );
    await apiClient.get('/test');
    expect(fetchMock).toHaveBeenCalledWith(
      'https://test.example.com/test',
      expect.objectContaining({ headers: expect.objectContaining({ Authorization: 'Bearer test-jwt' }) }),
    );
  });

  it('a 401 leaves another workbook\'s stored sign-in in place', async () => {
    mockStorage['tessallite_jwt'] = 'other-workbook-jwt';
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: 'Session expired' }), { status: 401 }),
    );
    await expect(apiClient.get('/test')).rejects.toThrow('Session expired');
    await storageSettled();
    expect(mockStorage['tessallite_jwt']).toBe('other-workbook-jwt');
  });

  it.each([
    ['request', () => apiClient.get('/test')],
    ['stream', () => streamRequest('/stream', { text: 'hello' })],
  ] as const)('a late 401 for a replaced session leaves the new session alone (%s)', async (_, send) => {
    let respond!: (response: Response) => void;
    const onUnauthorized = vi.fn();
    configureApiClient('https://test.example.com', onUnauthorized, 'test-jwt');
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockImplementationOnce(() => new Promise<Response>(resolve => { respond = resolve; }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    const pending = send();
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    configureApiClient('https://test.example.com', onUnauthorized, 'new-jwt');
    mockStorage['tessallite_jwt'] = 'new-jwt';
    respond(new Response(JSON.stringify({ detail: 'Session expired' }), { status: 401 }));
    await expect(pending).rejects.toThrow('Session expired');

    await storageSettled();
    expect(onUnauthorized).not.toHaveBeenCalled();
    expect(mockStorage['tessallite_jwt']).toBe('new-jwt');
    await apiClient.get('/test');
    expect(fetchMock).toHaveBeenLastCalledWith('https://test.example.com/test',
      expect.objectContaining({ headers: expect.objectContaining({ Authorization: 'Bearer new-jwt' }) }));
  });

  it('throws ApiError on 403 with detail', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: 'Permission denied' }), { status: 403 }),
    );
    await expect(apiClient.get('/test')).rejects.toThrow('Permission denied');
  });

  it('withholds server detail in the exception message', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: 'Invalid input' }), { status: 422 }),
    );
    await expect(apiClient.get('/test')).rejects.toThrow('Invalid query');
  });

  it('throws ApiError on 500 without retry for POST', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: 'Internal server error' }), { status: 500 }),
    );
    await expect(apiClient.post('/test')).rejects.toThrow('A server error');
  });

  it('retries GET on 500 up to 3 times', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(new Response('Error', { status: 500 }))
      .mockResolvedValueOnce(new Response('Error', { status: 500 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    const result = await apiClient.get('/test');
    expect(result).toEqual({ ok: true });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it('does not retry a previous account’s GET under a new sign-in', async () => {
    vi.useFakeTimers();
    try {
      const sent = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(null, { status: 500 }));
      const aborted = expect(apiClient.get('/test')).rejects.toMatchObject({ name: 'AbortError' });
      await vi.advanceTimersByTimeAsync(0);
      configureApiClient('https://test.example.com', undefined, 'replacement');
      await vi.advanceTimersByTimeAsync(1000);
      await aborted;
      expect(sent).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not retry mutations on 500', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(new Response('Error', { status: 500 }));
    await expect(apiClient.put('/test', {})).rejects.toThrow();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe('formatApiError', () => {
  it('formats 401 as session expired', () => {
    expect(formatApiError(new ApiError(401, {}))).toContain('Session expired');
  });

  it('formats 403 as permission denied', () => {
    expect(formatApiError(new ApiError(403, {}))).toContain('Permission denied');
  });

  it('formats 404 as not found', () => {
    expect(formatApiError(new ApiError(404, {}))).toContain('not found');
  });

  it.each([
    [400, 'Invalid request'], [408, 'timed out'], [413, 'too large'], [422, 'Invalid query'],
    [502, 'source'], [503, 'temporarily unavailable'], [504, 'timed out'], [418, 'Request failed'],
  ])('explains HTTP %i without exposing validation records', (status, message) => {
    const error = new ApiError(status, { detail: [{ msg: 'internal.column' }] });
    expect(error.message).toContain(message);
    expect(formatApiError(error)).not.toContain('internal.column');
  });

  it('says how many members a refused filter selects and what the limit is', () => {
    const error = new ApiError(422, { detail: {
      error_type: 'filter_member_limit', message: 'internal.column', selected: 1001, limit: 1000,
    } });
    expect(error.message).toContain(`selects ${(1001).toLocaleString()} members. The limit is ${(1000).toLocaleString()}.`);
    expect(error.message).toContain('remove the filter');
    expect(error.message).not.toContain('internal.column');
  });

  it('formats 429 as rate limit', () => {
    expect(formatApiError(new ApiError(429, {}))).toContain('Too many requests');
  });

  it('formats 500 as server error', () => {
    expect(formatApiError(new ApiError(500, {}))).toContain('server error');
  });

  it('selects translated reasons from structured errors without echoing the body', () => {
    const error = new ApiError(422, { detail: { error_type: 'row_security_misconfigured', message: 'secret' } });
    expect(error.message).toContain('Row security');
    expect(error.message).not.toContain('secret');
    try {
      setActiveLocale('fr');
      expect(formatApiError(error)).toContain('sécurité des lignes');
      expect(new ApiError(500, { detail: { error_type: 'timeout' } }).message).toContain('Délai');
    } finally {
      setActiveLocale('en');
    }
  });
});

// -----------------------------------------------------------------------
// Bug-9755: request timeout ceiling (shared-primitive hardening for Bug-9749,
// the same unbounded `fetch` exposure in the task-pane client, not just the
// custom-functions runtime).
// -----------------------------------------------------------------------
describe('apiClient request timeout ceiling (Bug-9755)', () => {
  beforeEach(() => {
    configureApiClient('https://test.example.com');
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('rejects with a readable error when fetch never responds', async () => {
    const signals: (AbortSignal | undefined)[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation((_url, init) => {
      signals.push((init as RequestInit | undefined)?.signal ?? undefined);
      return new Promise<Response>(() => { /* never settles */ });
    });

    vi.useFakeTimers();
    const pending = apiClient.get('/test');
    const assertion = expect(pending).rejects.toThrow('Request timed out');
    await vi.advanceTimersByTimeAsync(31_000);
    await assertion;
    expect(signals[0]?.aborted).toBe(true);
  });

  it('rejects with a readable error when the response headers arrive but the body never does', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      status: 200,
      text: () => new Promise(() => { /* body never arrives */ }),
    } as Response);

    vi.useFakeTimers();
    const pending = apiClient.get('/test');
    const assertion = expect(pending).rejects.toThrow('Request timed out');
    await vi.advanceTimersByTimeAsync(31_000);
    await assertion;
  });
});

describe('streamRequest header deadline (Bug-9805)', () => {
  beforeEach(() => {
    configureApiClient('https://test.example.com');
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('rejects a never-resolving fetch with a typed timeout and aborts transport', async () => {
    let transportSignal: RequestInit['signal'];
    vi.spyOn(globalThis, 'fetch').mockImplementation((_url, init) => {
      transportSignal = (init as RequestInit | undefined)?.signal;
      return new Promise<Response>(() => { /* never settles */ });
    });

    vi.useFakeTimers();
    const pending = streamRequest('/stream', { text: 'hello' });
    const assertion = expect(pending).rejects.toBeInstanceOf(StreamError);
    await vi.advanceTimersByTimeAsync(30_001);
    await assertion;

    await expect(pending).rejects.toMatchObject({ code: 'timeout' });
    expect(transportSignal?.aborted).toBe(true);
  });

  it('links caller cancellation without converting it into a timeout or retryable error', async () => {
    let transportSignal: RequestInit['signal'];
    let fetchStarted!: () => void;
    const fetchStartedPromise = new Promise<void>(resolve => {
      fetchStarted = resolve;
    });
    vi.spyOn(globalThis, 'fetch').mockImplementation((_url, init) => {
      transportSignal = (init as RequestInit | undefined)?.signal;
      fetchStarted();
      return new Promise<Response>(() => { /* transport observes signal externally */ });
    });

    const caller = new AbortController();
    const pending = streamRequest('/stream', { text: 'hello' }, caller.signal);
    await fetchStartedPromise;
    caller.abort();

    await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
    expect(transportSignal).not.toBe(caller.signal);
    expect(transportSignal?.aborted).toBe(true);
  });

  it('returns a successful response and does not abort it after the deadline is cleared', async () => {
    let transportSignal: RequestInit['signal'];
    const response = new Response('data: ok\n\n', { status: 200 });
    vi.spyOn(globalThis, 'fetch').mockImplementation((_url, init) => {
      transportSignal = (init as RequestInit | undefined)?.signal;
      return Promise.resolve(response);
    });

    vi.useFakeTimers();
    await expect(streamRequest('/stream', { text: 'hello' })).resolves.toBe(response);
    await vi.advanceTimersByTimeAsync(30_001);

    expect(transportSignal?.aborted).toBe(false);
  });

  it('Bug-9805 keeps caller cancellation linked after headers resolve for the response body', async () => {
    const caller = new AbortController();
    let transportSignal: RequestInit['signal'];
    vi.spyOn(globalThis, 'fetch').mockImplementation((_url, init) => {
      transportSignal = (init as RequestInit | undefined)?.signal;
      return Promise.resolve(
        new Response(
          new ReadableStream<Uint8Array>({
            pull() {
              // Leave body consumption pending until the caller aborts.
            },
          }),
          { status: 200 },
        ),
      );
    });

    const response = await streamRequest('/stream', { text: 'hello' }, caller.signal);
    expect(response.ok).toBe(true);
    expect(transportSignal?.aborted).toBe(false);

    caller.abort();

    expect(transportSignal).not.toBe(caller.signal);
    expect(transportSignal?.aborted).toBe(true);
  });
});
