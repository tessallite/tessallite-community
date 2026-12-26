import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';

const mockGetFunctionRuntimeContext = vi.fn();
const mockSetCfHeartbeat = vi.fn();

let storedContext: {
  jwt: string | null;
  profile: { id: string; serverUrl: string } | null;
  modelContext: {
    projectId: string;
    modelId: string;
    modelSlug?: string;
    modelName?: string;
  } | null;
  personaId: string | null;
  dateAnchor?: number;
  generation: string | null;
  factGroupId?: string | null;
  deployedVersionId?: string | null;
};

vi.mock('../utils/storage', () => ({
  getFunctionRuntimeContext: () => mockGetFunctionRuntimeContext(),
  bumpCacheGeneration: () => Promise.resolve(),
  setCfHeartbeat: () => mockSetCfHeartbeat(),
}));

const registered: Record<string, Function> = {};
(globalThis as Record<string, unknown>).CustomFunctions = {
  associate: (name: string, fn: Function) => { registered[name] = fn; },
};

// Import helpers separately for testing.
const { parseFilterArgs, parseListFilterArgs, clearFunctionCaches } = await import('../functions');
const heartbeatCallsAtImport = mockSetCfHeartbeat.mock.calls.length;

// The import above triggers CustomFunctions.associate for all functions.

function setAuth(
  jwt: string,
  serverUrl: string,
  projectId: string,
  modelId: string,
  personaId: string | null = null,
  modelSlug = 'inventory',
  modelName = 'Inventory',
) {
  storedContext = {
    jwt,
    profile: { id: 'profile-1', serverUrl },
    modelContext: { projectId, modelId, modelSlug, modelName },
    personaId,
    generation: null,
  };
}

beforeEach(() => {
  vi.restoreAllMocks();
  mockGetFunctionRuntimeContext.mockReset();
  mockSetCfHeartbeat.mockReset();
  storedContext = {
    jwt: null,
    profile: null,
    modelContext: null,
    personaId: null,
    generation: null,
  };
  mockGetFunctionRuntimeContext.mockImplementation(async () => storedContext);
  mockSetCfHeartbeat.mockResolvedValue(undefined);
  clearFunctionCaches();
});

afterEach(() => {
  vi.useRealTimers();
  delete (globalThis as Record<string, unknown>).OfficeRuntime;
});

describe('CustomFunctions registration', () => {
  it('registers all legacy ID-based functions (TESSALLITE.LISTBYID/KPIVALUE/KPIGOAL/KPISTATUS)', () => {
    expect(registered['LISTBYID']).toBeDefined();
    expect(registered['KPIVALUE']).toBeDefined();
    expect(registered['KPIGOAL']).toBeDefined();
    expect(registered['KPISTATUS']).toBeDefined();
  });

  it('registers all name-based TESSALLITE.* functions', () => {
    expect(registered['VALUE']).toBeDefined();
    expect(registered['KPI']).toBeDefined();
    expect(registered['MEMBERVALUE']).toBeDefined();
    expect(registered['LISTVALUE']).toBeDefined();
    expect(registered['LISTMEMBERVALUE']).toBeDefined();
  });

  it('keeps the supported diagnostic bounded to runtime health and selected model, without credentials or server configuration', async () => {
    (globalThis as Record<string, unknown>).OfficeRuntime = { storage: { getItems: vi.fn() } };
    setAuth('synthetic-secret-token', 'https://private-host.example.test/?key=synthetic-secret-key',
      'private-project-id', 'private-model-id');
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({ status: 200 } as Response);

    const output = await registered['DIAG']();
    expect(output).toBe('STOR=OK | CTX=OK | SLUG=inventory | MNAME=Inventory | URL=OK | FETCH=200');
    for (const hidden of ['synthetic-secret-token', 'synthetic-secret-key', 'private-host', 'private-project-id', 'private-model-id']) {
      expect(output).not.toContain(hidden);
    }
    fetch.mockRejectedValueOnce(new Error('private-host'));
    const failed = await registered['DIAG']();
    expect(failed).toContain('FETCH=FAIL');
    expect(failed).not.toContain('private-host');
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/health'), {
      method: 'GET', credentials: 'omit',
    });
  });

  it('Bug-10184: registration does not write storage before a formula context read', () => {
    expect(heartbeatCallsAtImport).toBe(0);
  });
});

// ---------------------------------------------------------------------------
// TESSALLITE.VALUE argument validation
// ---------------------------------------------------------------------------

it.each([['EU', 'eu'], ['A ', 'A'], ['5.0', '5'], ['2024-01-15T00:00:00', '2024-01-15']])(
  'does not give %s’s result to a coalesced request for %s',
  async (present, missing) => {
    vi.useFakeTimers();
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const execute = vi.spyOn(globalThis, 'fetch').mockImplementation(async (_url, init) => {
      const query = JSON.parse(String(init?.body));
      const data = query.filters[0].values.includes(present) ? [{ code: present, cost: 24 }] : [];
      return { ok: true, json: async () => ({ data, complete: true }) } as Response;
    });

    const absent = registered['MEMBERVALUE']('inventory', 'cost', 'code', missing);
    const own = registered['VALUE']('inventory', 'cost', 'code', present);
    await vi.runAllTimersAsync();

    expect(await absent).toContain('#N/A');
    expect(await own).toBe(24);
    expect(execute).toHaveBeenCalledTimes(2);
  },
);

it('keeps a delivered coordinate but invalidates missing members before exact recovery', async () => {
  vi.useFakeTimers();
  setAuth('jwt', 'https://test.example.com', 'p', 'm', 'A');
  const execute = vi.spyOn(globalThis, 'fetch').mockImplementation(async (_, init) => {
    const { persona_id } = JSON.parse(String(init?.body));
    if (persona_id === 'B') return new Response(JSON.stringify({ data: [{ sales: 900 }] }));
    // The response check sees A. The next storage read will see B.
    mockGetFunctionRuntimeContext.mockImplementationOnce(async () => {
      const current = storedContext;
      storedContext = { ...current, personaId: 'B' };
      return current;
    });
    return new Response(JSON.stringify({ data: [{ region: 'EU', sales: 42 }], complete: true }));
  });

  const eu = registered['VALUE']('inventory', 'sales', 'region', 'EU');
  const us = registered['MEMBERVALUE']('inventory', 'sales', 'region', 'US');
  await vi.runAllTimersAsync();
  expect(await eu).toBe(42);
  expect(String(await us)).toContain('Values are being refreshed');
  expect(execute).toHaveBeenCalledTimes(1);
});

it('keeps empty, NULL and literal members distinct and recovers a zero count for an absent group', async () => {
  vi.useFakeTimers();
  setAuth('jwt', 'https://test.example.com', 'p', 'm');
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (_, init) => {
    const { filters, dimensions } = JSON.parse(String(init?.body));
    const [filter] = filters;
    const data = dimensions ? [{ region: '', count: 1 }, { region: '(blank)', count: 2 }]
      : [{ count: filter.operator === 'is_null' && filter.values === undefined ? 3 : filter.values[0] === 'ZZ' ? 0 : -1 }];
    return new Response(JSON.stringify({ data }));
  });
  const cell = registered['MEMBERVALUE'];
  const cells = [cell('inventory', 'count', 'region', ''), cell('inventory', 'count', 'region', '', true),
    cell('inventory', 'count', 'region', '(blank)'), cell('inventory', 'count', 'region', 'ZZ')];
  await vi.runAllTimersAsync();
  expect(await Promise.all(cells)).toEqual([1, 3, 2, 0]);
});

it('isolates precision loss by returned member and measure even when decimal rounding gives the same number', async () => {
  vi.useFakeTimers();
  setAuth('jwt', 'https://test.example.com', 'p', 'm');
  const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(JSON.stringify({
    data: [
      { region: 'US', amount: 9007199254740994, count: 1 },
      { region: 'EU', amount: 9007199254740994, count: 2 },
      { region: 'GB', amount: 42.125, count: 3 },
    ],
    unsafe_whole_numbers: { 0: ['amount'] },
  })));
  const cell = registered['VALUE'];
  const cells = ['EU', 'GB', 'US'].map(region => cell('inventory', 'amount', 'region', region));
  cells.push(cell('inventory', 'count', 'region', 'US'));
  await vi.runAllTimersAsync();
  const [eu, gb, us, count] = await Promise.all(cells);
  expect([eu, gb, count]).toEqual([9007199254740994, 42.125, 1]);
  expect(String(us)).toContain('cannot represent');
  expect(fetch).toHaveBeenCalledTimes(1);
});

it.each([36526, 35064])('uses workbook date anchor %i for dates and keeps numeric zero numeric', async anchor => {
  vi.useFakeTimers();
  setAuth('jwt', 'https://test.example.com', 'p', 'm', 'persona');
  storedContext.dateAnchor = anchor;
  const fetch = vi.spyOn(globalThis, 'fetch')
    .mockResolvedValueOnce(new Response(JSON.stringify([{ name: 'day', data_type: 'date' }, { name: 'qty', data_type: 'int' }])))
    .mockResolvedValueOnce(new Response('{"data":[{"cost":9007199254740993,"count":1}]}'));
  const cells = ['cost', 'count'].map(m => registered['VALUE']('inventory', m, 'day', anchor, 'qty', 0));
  await vi.runAllTimersAsync();
  expect(String(await cells[0])).toContain('cannot represent');
  expect(await cells[1]).toBe(1);
  expect(String(fetch.mock.calls[0][0])).toContain('/dimensions?deployed_only=true&persona_id=persona');
  expect(JSON.parse(String(fetch.mock.calls[1][1]?.body)).filters).toEqual([
    { dimension: 'day', operator: 'eq', values: ['2000-01-01'] },
    { dimension: 'qty', operator: 'eq', values: [0] },
  ]);
});

it.each([
  { persona: 'B', generation: '2', overlap: false },
  { persona: 'B', generation: '2', overlap: true },
  { persona: 'A', generation: '1', overlap: true },
])('keeps queued dates in their original workbook scope ($persona, overlap $overlap)', async ({
  persona, generation, overlap,
}) => {
  vi.useFakeTimers();
  setAuth('jwt', 'https://test.example.com', 'p', 'm', 'A');
  storedContext = { ...storedContext, generation: '1', dateAnchor: 36526 };
  const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    if (String(input).includes('/dimensions?')) {
      return new Response(JSON.stringify([{ name: 'sale_date', data_type: 'date' }]));
    }
    const body = JSON.parse(String(init?.body));
    return new Response(JSON.stringify({ data: [{ sales: body.persona_id === 'A' ? 42 : 900 }] }));
  });

  const old = registered['VALUE']('inventory', 'sales', 'sale_date', 36526);
  await vi.advanceTimersByTimeAsync(10);
  storedContext = { ...storedContext, personaId: persona, generation, dateAnchor: 35064 };
  if (!overlap) {
    await vi.runAllTimersAsync();
    expect(fetch).not.toHaveBeenCalled();
  }
  const fresh = registered['MEMBERVALUE']('inventory', 'sales', 'sale_date', 35064);
  await vi.runAllTimersAsync();

  expect(String(await old)).toContain('Values are being refreshed');
  expect(await fresh).toBe(persona === 'A' ? 42 : 900);
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(String(fetch.mock.calls[0][0])).toContain('/dimensions?deployed_only=true&persona_id=' + persona);
  expect(JSON.parse(String(fetch.mock.calls[1][1]?.body))).toMatchObject({
    persona_id: persona,
    filters: [{ dimension: 'sale_date', operator: 'eq', values: ['2000-01-01'] }],
  });
});

it('separates identical queued list coordinates across a persona switch', async () => {
  vi.useFakeTimers();
  setAuth('jwt', 'https://test.example.com', 'p', 'm', 'A');
  const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{"data":[{"sales":900}]}'));
  const old = registered['LISTVALUE']('inventory', 'sales', 'region', 'EU');
  await vi.advanceTimersByTimeAsync(10);
  storedContext = { ...storedContext, personaId: 'B' };
  const fresh = registered['LISTMEMBERVALUE']('inventory', 'sales', 'region', 'EU');
  await vi.runAllTimersAsync();
  expect(String(await old)).toContain('Values are being refreshed');
  expect(await fresh).toBe(900);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(JSON.parse(String(fetch.mock.calls[0][1]?.body)).persona_id).toBe('B');
});

it('settles the group without dispatch if the ownership recheck stalls', async () => {
  vi.useFakeTimers();
  setAuth('jwt', 'https://test.example.com', 'p', 'm');
  const fetch = vi.spyOn(globalThis, 'fetch');
  const cells = ['sales', 'cost'].map(measure => registered['VALUE']('inventory', measure));
  await vi.advanceTimersByTimeAsync(10);
  expect(mockGetFunctionRuntimeContext).toHaveBeenCalledTimes(1);
  mockGetFunctionRuntimeContext.mockImplementation(() => new Promise(() => {}));
  await vi.runAllTimersAsync();
  for (const result of await Promise.all(cells)) {
    expect(String(result)).toContain('Excel could not read the Tessallite session context');
  }
  expect(fetch).not.toHaveBeenCalled();
});

it('isolates an invalid Excel leap day from another date in the same batch', async () => {
  vi.useFakeTimers();
  setAuth('jwt', 'https://test.example.com', 'p', 'm');
  storedContext.dateAnchor = 36526;
  vi.spyOn(globalThis, 'fetch').mockImplementation(async input => new Response(JSON.stringify(
    String(input).includes('/dimensions?') ? [{ name: 'day', data_type: 'date' }]
      : { data: [{ day: '1900-03-01', cost: 7 }] },
  )));
  const cells = [60, 61].map(day => registered['MEMBERVALUE']('inventory', 'cost', 'day', day));
  await vi.runAllTimersAsync();
  expect(await cells[0]).toContain('cannot resolve this date');
  expect(await cells[1]).toBe(7);
});

const marginKpis = [
  { id: 'a', name: 'a_margin', display_name: 'Margin' },
  { id: 'b', name: 'margin', display_name: 'Operating Margin' },
];

it.each([false, true])('resolves every KPI property by exact technical name (reversed %s)', async reverse => {
  setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
  const evaluations: string[] = [];
  vi.spyOn(globalThis, 'fetch').mockImplementation(async url => ({
    ok: true,
    json: async () => {
      if (!String(url).includes('/evaluate')) return reverse ? [...marginKpis].reverse() : marginKpis;
      evaluations.push(String(url));
      return String(url).includes('/kpis/b/evaluate')
        ? { value: 20, goal: 30, status: -1, trend: -1 }
        : { value: 40, goal: 35, status: 1, trend: 1 };
    },
  }) as Response);

  const kpi = registered['KPI'];
  expect(await kpi('inventory', 'margin', 'trend')).toBe(-1);
  expect(evaluations).toEqual([expect.stringContaining('/kpis/b/evaluate')]);
  expect(await kpi('inventory', 'margin', 'value')).toBe(20);
  expect(await kpi('inventory', 'margin', 'goal')).toBe(30);
  expect(await kpi('inventory', 'margin', 'status')).toBe(-1);
  expect(await kpi('inventory', 'a_margin', 'trend')).toBe(1);
});

it('matches exact technical KPI names only and rejects captions and case variants before evaluation', async () => {
  setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
  const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(async url => ({
    ok: true,
    json: async () => String(url).includes('/evaluate') ? { value: 20 } : [
      ...marginKpis,
      { id: 'c', name: 'duplicate' },
      { id: 'd', name: 'duplicate' },
    ],
  }) as Response);
  expect(await registered['KPI']('inventory', 'duplicate', 'trend')).toContain('Ambiguous KPI');
  for (const reference of ['MARGIN', 'Operating Margin', 'operating margin']) {
    expect(await registered['KPI']('inventory', reference, 'trend')).toContain('Unknown KPI');
  }
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(await registered['KPI']('inventory', 'margin', 'value')).toBe(20);
  expect(String(fetch.mock.calls[1][0])).toContain('/kpis/b/evaluate');

  for (const [locale, expected] of [['de-DE', 'Mehrdeutiger KPI'], ['fr-FR', 'KPI ambigu']] as const) {
    vi.stubGlobal('Office', { context: { displayLanguage: locale } });
    try {
      const callsBefore = fetch.mock.calls.length;
      expect(await registered['KPI']('inventory', 'duplicate', 'trend')).toContain(expected);
      expect(fetch).toHaveBeenCalledTimes(callsBefore);
    } finally {
      vi.unstubAllGlobals();
    }
  }
});

it.each([-1, 0, 1, null])('serves the governed trend %s in a KPI formula', async trend => {
  setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
  vi.spyOn(globalThis, 'fetch').mockImplementation(async url => ({
    ok: true,
    json: async () => String(url).includes('/kpis?')
      ? [{ id: 'kpi-margin', name: 'Margin' }]
      : { value: 42, goal: 20, status: 1, trend },
  }) as Response);

  const actual = await registered['KPI']('inventory', 'Margin', 'trend');
  if (trend === null) expect(actual).toContain('#N/A');
  else expect(actual).toBe(trend);
});

it('reports a failed KPI in every worksheet formula and reevaluates on refresh', async () => {
  setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
  let fail = false;
  let trend: number | null = 1;
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (url) => ({
    ok: true,
    json: async () => String(url).includes('/evaluate')
      ? { value: 25, goal: 100, status: -1, trend, trend_label: trend === null ? 'Insufficient Data' : null, evaluation_failed: fail }
      : [{ id: 'k1', name: 'Margin' }],
  }) as Response);

  expect(await registered['KPI']('inventory', 'Margin', 'value')).toBe(25);
  expect(await registered['KPI']('inventory', 'Margin', 'trend')).toBe(1);
  trend = 0;
  clearFunctionCaches();
  expect(await registered['KPI']('inventory', 'Margin', 'trend')).toBe(0);
  trend = null;
  clearFunctionCaches();
  expect(await registered['KPI']('inventory', 'Margin', 'trend')).toContain('#N/A');
  fail = true;
  clearFunctionCaches();
  const results = await Promise.all([
    registered['KPI']('inventory', 'Margin', 'value'),
    registered['KPI']('inventory', 'Margin', 'trend'),
    registered['KPIVALUE']('k1'),
    registered['KPIGOAL']('k1'),
    registered['KPISTATUS']('k1'),
  ]);
  expect(results).toEqual(results.map(() => expect.stringContaining('KPI evaluation failed')));

  fail = false;
  expect(await registered['KPIVALUE']('k1')).toBe(25);

  clearFunctionCaches();
  vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
    ok: true,
    json: async () => ({ value: null, goal: null, status: null, trend: null, withheld: true, evaluation_failed: false }),
  } as Response);
  vi.stubGlobal('Office', { context: { displayLanguage: 'fr-FR' } });
  try {
    expect(String(await registered['KPIVALUE']('k1'))).toContain('périmètre publié actuel');
  } finally {
    vi.unstubAllGlobals();
  }
});

describe('measure formulas share one validation, missing-result and failure contract', () => {
  const measureFormulas: [string, unknown[]][] = [
    ['VALUE', []],
    ['MEMBERVALUE', ['region', 'EU']],
    ['LISTVALUE', ['region', 'EU']],
    ['LISTMEMBERVALUE', ['region', 'EU']],
  ];

  it.each(measureFormulas)('%s refuses a missing model or measure before querying', async (name, rest) => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const fetchSpy = vi.spyOn(globalThis, 'fetch');

    expect(await registered[name]('', 'cost', ...rest)).toBe('#ERROR: Model name is required.');
    expect(await registered[name]('inventory', '', ...rest)).toBe('#ERROR: Measure name is required.');
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it.each(measureFormulas)('%s reports no data and an expired sign-in as cell errors', async (name, rest) => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce({ ok: true, json: async () => ({ data: [], complete: true }) } as Response)
      .mockResolvedValueOnce({ ok: false, status: 401 } as Response);

    expect(await registered[name]('inventory', 'cost', ...rest)).toMatch(/^#N\/A No data for /);
    expect(await registered[name]('inventory', 'cost', ...rest)).toBe('#CONNECT! Session expired. Re-open the Tessallite panel and sign in.');
  });
});

describe('TESSALLITE.VALUE argument validation', () => {
  it.each([
    { input: 'omitted', filters: ['region'] },
    { input: 'null', filters: ['region', null] },
    { input: 'empty in a second pair', filters: ['region', 'EU', 'year', ''] },
  ])('rejects a filter value that is $input before querying', async ({ filters }) => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({ data: [{ cost: 123 }] }),
    } as Response);

    const result = await registered['VALUE']('inventory', 'cost', ...filters);

    expect(result).toBe('#ERROR: Each filter requires a dimension name and a non-empty value.');
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('uses the active model only when the formula model matches the stored slug', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve({
        data: [{ shipping_cost: 123, shipment_reference: '123456789012345678' }],
      }),
    } as Response);

    const results = await Promise.all([
      registered['VALUE']('inventory', 'shipping_cost'),
      registered['VALUE']('inventory', 'shipment_reference'),
    ]);

    expect(results).toEqual([123, '123456789012345678']);
    expect(fetch).toHaveBeenCalledWith(
      'https://test.tessallite.com/api/v1/plugin/execute',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({
          project_id: 'proj-1',
          model_id: 'model-1',
          measures: ['shipping_cost', 'shipment_reference'],
          dimensions: undefined,
          filters: undefined,
          persona_id: undefined,
        }),
      }),
    );
  });

  it('R7-03: retries a requested scalar omitted from an incomplete plugin response', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({
          data: [{ region: 'EU', cost: '123456789012345678' }],
          complete: false,
        }),
      } as Response)
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({ data: [{ cost: '234567890123456789' }], complete: true }),
      } as Response);

    const eu = registered['VALUE']('inventory', 'cost', 'region', 'EU');
    const us = registered['VALUE']('inventory', 'cost', 'region', 'US');

    expect(await Promise.all([eu, us])).toEqual(['123456789012345678', '234567890123456789']);
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    expect(fetchSpy.mock.calls[1]?.[1]).toEqual(expect.objectContaining({
      body: JSON.stringify({
        project_id: 'proj-1',
        model_id: 'model-1',
        measures: ['cost'],
        dimensions: undefined,
        filters: [{ dimension: 'region', operator: 'eq', values: ['US'] }],
        persona_id: undefined,
      }),
    }));
  });

  it('fails closed when the formula model differs from the active model', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const fetchSpy = vi.spyOn(globalThis, 'fetch');

    const result = await registered['VALUE']('sales', 'shipping_cost');

    expect(result).toContain('#ERROR');
    expect(result).toContain('Formula model does not match the selected model');
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('Bug-10184: coalesces the 18-cell Add all KPIs burst', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const kpis = Array.from({ length: 6 }, (_, index) => ({
      id: `kpi-${index + 1}`,
      name: `kpi_${index + 1}`,
      display_name: `KPI ${index + 1}`,
    }));
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
      const url = String(input);
      if (url.includes('/kpis?')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve(kpis) } as Response);
      }
      const id = Number(url.match(/kpi-(\d+)\/evaluate/)?.[1] ?? 0);
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({
          value: id,
          goal: id * 10,
          status: 1,
          trend: null,
          status_label: null,
          trend_label: null,
          formatted_value: null,
          formatted_goal: null,
        }),
      } as Response);
    });

    const pending = kpis.flatMap((kpi) => [
      registered['KPI']('inventory', kpi.name, 'value'),
      registered['KPI']('inventory', kpi.name, 'goal'),
      registered['KPI']('inventory', kpi.name, 'status'),
    ]);

    await expect(Promise.all(pending)).resolves.toEqual(kpis.flatMap((_, index) => [index + 1, (index + 1) * 10, 1]));
    // One shared initial read; every actual HTTP response must recheck the
    // current workbook context before the values may enter a cell/cache.
    expect(mockGetFunctionRuntimeContext).toHaveBeenCalledTimes(1 + fetchSpy.mock.calls.length);
    expect(mockSetCfHeartbeat).toHaveBeenCalledTimes(1);
    expect(fetchSpy).toHaveBeenCalledTimes(7);
  });

  it('Bug-10184: settles the KPI burst when the workbook session is never restored', async () => {
    mockGetFunctionRuntimeContext.mockImplementation(() => new Promise(() => { /* never restored */ }));
    const fetchSpy = vi.spyOn(globalThis, 'fetch');
    vi.useFakeTimers();

    const pending = Array.from({ length: 18 }, () =>
      registered['KPI']('inventory', 'Shipping Cost', 'value'));
    await vi.advanceTimersByTimeAsync(25_100);

    const results = await Promise.all(pending);
    expect(results).toHaveLength(18);
    expect(results.every(result => String(result).includes('Excel could not read the Tessallite session context'))).toBe(true);
    expect(mockGetFunctionRuntimeContext).toHaveBeenCalledTimes(1);
    expect(mockSetCfHeartbeat).not.toHaveBeenCalled();
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('Bug-10184: DIAG reports a session that is never restored', async () => {
    (globalThis as Record<string, unknown>).OfficeRuntime = {
      storage: { getItems: () => Promise.resolve({}) },
    };
    mockGetFunctionRuntimeContext.mockImplementation(() => new Promise(() => { /* never restored */ }));
    vi.useFakeTimers();

    const pending = registered['DIAG']();
    await vi.advanceTimersByTimeAsync(25_100);

    await expect(pending).resolves.toBe('STOR=OK | CTX=TIMEOUT');
    expect(mockGetFunctionRuntimeContext).toHaveBeenCalledTimes(1);
    expect(mockSetCfHeartbeat).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// TESSALLITE.KPI argument validation
// ---------------------------------------------------------------------------

describe('TESSALLITE.KPI argument validation', () => {
  it('returns error when model is missing', async () => {
    const result = await registered['KPI']('', 'Shipping Cost', 'value');
    expect(result).toContain('#ERROR');
    expect(result).toContain('Model name is required');
  });

  it.each(['', '   '])('rejects a blank KPI name %j', async name => {
    const result = await registered['KPI']('inventory', name, 'value');
    expect(result).toContain('#ERROR');
    expect(result).toContain('KPI name is required');
  });

  it('returns error when property is missing', async () => {
    const result = await registered['KPI']('inventory', 'Shipping Cost', '');
    expect(result).toContain('#ERROR');
    expect(result).toContain('Property is required');
  });

  it('returns error for invalid property', async () => {
    const result = await registered['KPI']('inventory', 'Shipping Cost', 'invalid');
    expect(result).toContain('#ERROR');
    expect(result).toContain('Invalid property');
  });

  it('fails closed when a KPI formula references a different model', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const fetchSpy = vi.spyOn(globalThis, 'fetch');

    const result = await registered['KPI']('sales', 'Shipping Cost', 'value');

    expect(result).toContain('#ERROR');
    expect(result).toContain('Formula model does not match the selected model');
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('Bug-10184: coalesces the 18-cell Add all KPIs burst', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const kpis = Array.from({ length: 6 }, (_, index) => ({
      id: `kpi-${index + 1}`,
      name: `kpi_${index + 1}`,
      display_name: `KPI ${index + 1}`,
    }));
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
      const url = String(input);
      if (url.includes('/kpis?')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve(kpis) } as Response);
      }
      const id = Number(url.match(/kpi-(\d+)\/evaluate/)?.[1] ?? 0);
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({
          value: id,
          goal: id * 10,
          status: 1,
          trend: null,
          status_label: null,
          trend_label: null,
          formatted_value: null,
          formatted_goal: null,
        }),
      } as Response);
    });

    const pending = kpis.flatMap((kpi) => [
      registered['KPI']('inventory', kpi.name, 'value'),
      registered['KPI']('inventory', kpi.name, 'goal'),
      registered['KPI']('inventory', kpi.name, 'status'),
    ]);

    await expect(Promise.all(pending)).resolves.toEqual(kpis.flatMap((_, index) => [index + 1, (index + 1) * 10, 1]));
    // One shared initial read; every actual HTTP response must recheck the
    // current workbook context before the values may enter a cell/cache.
    expect(mockGetFunctionRuntimeContext).toHaveBeenCalledTimes(1 + fetchSpy.mock.calls.length);
    expect(mockSetCfHeartbeat).toHaveBeenCalledTimes(1);
    expect(fetchSpy).toHaveBeenCalledTimes(7);
  });

  it('Bug-10184: settles the KPI burst when the workbook session is never restored', async () => {
    mockGetFunctionRuntimeContext.mockImplementation(() => new Promise(() => { /* never restored */ }));
    const fetchSpy = vi.spyOn(globalThis, 'fetch');
    vi.useFakeTimers();

    const pending = Array.from({ length: 18 }, () =>
      registered['KPI']('inventory', 'Shipping Cost', 'value'));
    await vi.advanceTimersByTimeAsync(25_100);

    const results = await Promise.all(pending);
    expect(results).toHaveLength(18);
    expect(results.every(result => String(result).includes('Excel could not read the Tessallite session context'))).toBe(true);
    expect(mockGetFunctionRuntimeContext).toHaveBeenCalledTimes(1);
    expect(mockSetCfHeartbeat).not.toHaveBeenCalled();
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('Bug-10184: DIAG reports a session that is never restored', async () => {
    (globalThis as Record<string, unknown>).OfficeRuntime = {
      storage: { getItems: () => Promise.resolve({}) },
    };
    mockGetFunctionRuntimeContext.mockImplementation(() => new Promise(() => { /* never restored */ }));
    vi.useFakeTimers();

    const pending = registered['DIAG']();
    await vi.advanceTimersByTimeAsync(25_100);

    await expect(pending).resolves.toBe('STOR=OK | CTX=TIMEOUT');
    expect(mockGetFunctionRuntimeContext).toHaveBeenCalledTimes(1);
    expect(mockSetCfHeartbeat).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// TESSALLITE.MEMBERVALUE argument validation
// ---------------------------------------------------------------------------

describe('TESSALLITE.MEMBERVALUE argument validation', () => {
  it('returns error when dimension is missing', async () => {
    const result = await registered['MEMBERVALUE']('inv', 'cost', '', 'EU');
    expect(result).toContain('#ERROR');
    expect(result).toContain('Dimension name is required');
  });

  it('returns error when member is missing', async () => {
    const result = await registered['MEMBERVALUE']('inv', 'cost', 'region');
    expect(result).toContain('#ERROR');
    expect(result).toContain('Member value is required');
  });
});

// ---------------------------------------------------------------------------
// parseFilterArgs
// ---------------------------------------------------------------------------

describe('parseFilterArgs', () => {
  it('parses filter pairs', () => {
    const result = parseFilterArgs('region', 'EU', 'year', '2025');
    expect(result).toEqual([['region', 'EU'], ['year', '2025']]);
  });

  it('skips unused optional pairs', () => {
    const result = parseFilterArgs('region', 'EU', undefined, undefined, null, null);
    expect(result).toEqual([['region', 'EU']]);
  });

  it('returns empty array when no args', () => {
    expect(parseFilterArgs()).toEqual([]);
  });
});

describe('parseListFilterArgs', () => {
  it('decodes spilled list identities and keeps empty text', () => {
    const nullKey = '~TessalliteKey:v1:~n:bnVsbA';
    const literalKey = '~TessalliteKey:v1:~s:In5UZXNzYWxsaXRlS2V5OnYxOn5uOmJuVnNiQSI';
    const result = parseListFilterArgs('customer', nullKey, 'region', '', 'note', literalKey);
    expect(result).toEqual([['customer', null], ['region', ''], ['note', nullKey]]);
  });

  it('keeps invalid reserved-prefix text literal and rejects an omitted value', () => {
    expect(parseListFilterArgs('customer', '~TessalliteKey:v1:~bad'))
      .toEqual([['customer', '~TessalliteKey:v1:~bad']]);
    expect(parseListFilterArgs('customer', undefined)).toBeNull();
    expect(parseListFilterArgs('customer', null)).toBeNull();
    expect(parseListFilterArgs('', 'EU')).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// Legacy ID-based KPIVALUE (backward compatibility) — reachable as
// TESSALLITE.KPIVALUE (single published namespace; F-025-02).
// ---------------------------------------------------------------------------

describe('TESSALLITE.KPIVALUE (legacy ID-based)', () => {
  it.each([[42, 42], ['1234.125', 1234.125], ['9007199254740993125e-3', 9007199254740994], ['9007199254740993.125', 9007199254740994]])(
    'returns a numeric Excel value from decimal transport %s', async (value, expected) => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const mockResponse = { value, goal: 100, status: 1, trend: 1, status_label: null, trend_label: null, formatted_value: null, formatted_goal: null };
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve(mockResponse),
    } as Response);

    const result = await registered['KPIVALUE']('kpi-abc');
    expect(result).toBe(expected);
    expect(typeof result).toBe('number');
    expect(fetch).toHaveBeenCalledWith(
      // Bug-9881: KPI evaluation is a consumption read — deployed snapshot only.
      'https://test.tessallite.com/api/v1/projects/proj-1/models/model-1/kpis/kpi-abc/evaluate?deployed_only=true',
      expect.objectContaining({ method: 'POST' }),
    );
  });

  it('withholds an unsafe whole KPI without losing its fractional goal', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(JSON.stringify({
      value: '9007199254740993.0', goal: '9007199254740993.125', status: 1,
    })));

    expect(await registered['KPIVALUE']('kpi-abc')).toContain('cannot represent');
    expect(await registered['KPIGOAL']('kpi-abc')).toBe(9007199254740994);
    expect(await registered['KPISTATUS']('kpi-abc')).toBe(1);
  });

  it('returns #N/A error when value is null (Bug-6908: CF Error path)', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve({ value: null, goal: null, status: null, trend: null, status_label: null, trend_label: null, formatted_value: null, formatted_goal: null }),
    } as Response);

    const result = await registered['KPIVALUE']('kpi-null');
    // Bug-6908: makeFunctionError returns '#N/A ...' in test env (no CF Error)
    expect(result).toMatch(/^#N\/A/);
  });

  it('returns connect error when not signed in (Bug-6908)', async () => {
    storedContext = {
      jwt: null,
      profile: { id: 'profile-1', serverUrl: 'https://x.com' },
      modelContext: { projectId: 'p', modelId: 'm' },
      personaId: null,
      generation: null,
    };

    const result = await registered['KPIVALUE']('kpi-1');
    // Bug-6908: now routes through makeFunctionError -> '#CONNECT!' prefix
    expect(result).toMatch(/#CONNECT!|Sign in/);
  });

  it('returns error through makeFunctionError when no model context (Bug-6908)', async () => {
    storedContext = {
      jwt: 'jwt',
      profile: { id: 'profile-1', serverUrl: 'https://x.com' },
      modelContext: null,
      personaId: null,
      generation: null,
    };

    const result = await registered['KPIVALUE']('kpi-1');
    // Bug-6908: now routes through makeFunctionError -> '#ERROR:' prefix
    expect(result).toMatch(/#ERROR:|No model selected/);
  });

  it('threads the active persona into the evaluate URL', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1', 'persona-9');
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve({ value: 7, goal: 10, status: 1, trend: 0, status_label: null, trend_label: null, formatted_value: null, formatted_goal: null }),
    } as Response);

    await registered['KPIVALUE']('kpi-abc');
    expect(fetch).toHaveBeenCalledWith(
      'https://test.tessallite.com/api/v1/projects/proj-1/models/model-1/kpis/kpi-abc/evaluate?deployed_only=true&persona_id=persona-9',
      expect.objectContaining({ method: 'POST' }),
    );
  });

  it('does not serve a cached value across a persona switch', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1', 'persona-A');
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({ value: 1, goal: 10, status: 1, trend: 0, status_label: null, trend_label: null, formatted_value: null, formatted_goal: null }),
    } as Response);
    await registered['KPIVALUE']('kpi-x');
    const firstCallCount = (fetch as ReturnType<typeof vi.fn>).mock.calls.length;

    storedContext = { ...storedContext, personaId: 'persona-B' };
    await registered['KPIVALUE']('kpi-x');
    expect((fetch as ReturnType<typeof vi.fn>).mock.calls.length).toBe(firstCallCount + 1);
    expect(fetch).toHaveBeenLastCalledWith(
      expect.stringContaining('persona_id=persona-B'),
      expect.objectContaining({ method: 'POST' }),
    );
  });
});

describe('TESSALLITE.KPIGOAL (legacy ID-based)', () => {
  it('returns the KPI goal value', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve({ value: 42, goal: 100, status: 1, trend: 1, status_label: null, trend_label: null, formatted_value: null, formatted_goal: null }),
    } as Response);

    const result = await registered['KPIGOAL']('kpi-abc');
    expect(result).toBe(100);
  });
});

describe('TESSALLITE.KPISTATUS (legacy ID-based)', () => {
  it('returns the KPI status code', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve({ value: 42, goal: 100, status: -1, trend: 0, status_label: null, trend_label: null, formatted_value: null, formatted_goal: null }),
    } as Response);

    const result = await registered['KPISTATUS']('kpi-status-1');
    expect(result).toBe(-1);
  });

  it('returns #N/A error when status is null (Bug-6908)', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve({ value: 42, goal: 100, status: null, trend: null, status_label: null, trend_label: null, formatted_value: null, formatted_goal: null }),
    } as Response);

    const result = await registered['KPISTATUS']('kpi-status-null');
    // Bug-6908: makeFunctionError returns '#N/A ...' in test env (no CF Error)
    expect(result).toMatch(/^#N\/A/);
  });
});

describe('TESSALLITE.LISTBYID (legacy ID-based)', () => {
  it('streams named set members as a matrix', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const previewResult = {
      items: [
        { ordinal: 0, caption: 'Alpha', key: 'k1' },
        { ordinal: 1, caption: 'Beta', key: 'k2' },
        { ordinal: 2, caption: 'Gamma', key: 'k3' },
      ],
      total_count: 3,
      truncated: false,
    };
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve(previewResult),
    } as Response);

    let resultValue: unknown;
    const invocation = {
      setResult: (val: unknown) => { resultValue = val; },
      onCanceled: () => {},
    };

    registered['LISTBYID']('ns-123', invocation);

    await vi.waitFor(() => {
      expect(resultValue).toEqual([['Alpha'], ['Beta'], ['Gamma']]);
    }, { interval: 1, timeout: 100 });
  });

  it('spills SQL member keys and keeps SQL NULL distinct from literal text', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const nullKey = '~TessalliteKey:v1:~n:bnVsbA';
    const items = [
      { key: '', caption: '""' },
      { key: 'US', caption: 'US' },
      { key: 'NULL', caption: '"NULL"' },
      { key: null, caption: 'NULL' },
      { key: '(blank)', caption: '(blank)' },
      { key: '9007199254740993', caption: '9007199254740993' },
      { key: nullKey, caption: nullKey },
    ].map((item, index) => ({ ...item, ordinal: index + 1, sql_membership: true }));
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      json: async () => ({ items, total_count: items.length, truncated: false }),
    } as Response);

    const invocation = { setResult: vi.fn(), onCanceled: () => {} };
    registered['LISTBYID']('ns-sql', invocation);
    await vi.waitFor(() => {
      expect(invocation.setResult).toHaveBeenCalledWith([
        [''], ['US'], ['NULL'], [nullKey], ['(blank)'], ['9007199254740993'],
        ['~TessalliteKey:v1:~s:In5UZXNzYWxsaXRlS2V5OnYxOn5uOmJuVnNiQSI'],
      ]);
    }, { interval: 1, timeout: 100 });
  });

  it('reports a cut list instead of spilling it and fetches the list again on recalculation', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const items = Array.from({ length: 100 }, (_, i) => ({
      ordinal: i + 1, caption: `Customer ${i + 1}`, key: String(i + 1),
    }));
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      json: async () => ({ items, total_count: 101, truncated: true }),
    } as Response).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ items, total_count: 100, truncated: false }),
    } as Response);

    const invocation = { setResult: vi.fn(), onCanceled: () => {} };
    registered['LISTBYID']('ns-large', invocation);
    await vi.waitFor(() => {
      expect(invocation.setResult).toHaveBeenLastCalledWith([[expect.stringMatching(/^#N\/A.*101 members.*100.*preview limit/)]]);
    }, { interval: 1, timeout: 100 });

    registered['LISTBYID']('ns-large', invocation);
    await vi.waitFor(() => {
      expect(invocation.setResult).toHaveBeenLastCalledWith(items.map(item => [item.caption]));
    }, { interval: 1, timeout: 100 });
  });

  it('refuses a truncated SQL named list without recommending CUBESET and spills when recalculation returns complete members', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const truncatedItems = Array.from({ length: 100 }, (_, i) => ({
      ordinal: i + 1, caption: `Customer ${i + 1}`, key: String(i + 1), sql_membership: true,
    }));
    const completeItems = [
      { ordinal: 1, caption: 'Customer 1', key: '1', sql_membership: true },
      { ordinal: 2, caption: 'Customer 2', key: '2', sql_membership: true },
    ];
    vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ items: truncatedItems, total_count: 101, truncated: true }),
      } as Response)
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ items: truncatedItems, total_count: 101, truncated: true }),
      } as Response)
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ items: truncatedItems, total_count: 101, truncated: true }),
      } as Response)
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ items: completeItems, total_count: 2, truncated: false }),
      } as Response);

    const invocation = { setResult: vi.fn(), onCanceled: () => {} };
    registered['LISTBYID']('ns-sql-large', invocation);
    await vi.waitFor(() => {
      const msg = String(invocation.setResult.mock.calls[0]?.[0]?.[0]?.[0] ?? '');
      expect(msg).toMatch(/^#N\/A.*101.*100/);
      expect(msg).not.toContain('CUBESET');
    }, { interval: 1, timeout: 100 });

    for (const [locale, expected] of [['de-DE', '101'], ['fr-FR', '101']] as const) {
      vi.stubGlobal('Office', { context: { displayLanguage: locale } });
      try {
        const before = invocation.setResult.mock.calls.length;
        registered['LISTBYID']('ns-sql-large', invocation);
        await vi.waitFor(() => expect(invocation.setResult).toHaveBeenCalledTimes(before + 1), { interval: 1, timeout: 100 });
        const msg = String(invocation.setResult.mock.calls[before][0][0][0]);
        expect(msg).toContain('#N/A');
        expect(msg).toContain(expected);
        expect(msg).toContain('100');
        expect(msg).not.toContain('CUBESET');
      } finally {
        vi.unstubAllGlobals();
      }
    }

    registered['LISTBYID']('ns-sql-large', invocation);
    await vi.waitFor(() => {
      expect(invocation.setResult).toHaveBeenLastCalledWith([['1'], ['2']]);
    }, { interval: 1, timeout: 100 });
  });

  it('returns an empty matrix for an empty result instead of a fake member caption (Bug-9229)', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1', 'persona-ar');
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve({ items: [], total_count: 0, truncated: false }),
    } as Response);

    let resultValue: unknown;
    const invocation = {
      setResult: (val: unknown) => { resultValue = val; },
      onCanceled: () => {},
    };

    registered['LISTBYID']('ns-empty', invocation);

    await vi.waitFor(() => {
      expect(resultValue).toEqual([]);
    }, { interval: 1, timeout: 100 });
    expect(fetch).toHaveBeenCalledWith(
      'https://test.tessallite.com/api/v1/projects/proj-1/models/model-1/named-sets/ns-empty/preview?deployed_only=true&persona_id=persona-ar&client_kind=plugin',
      expect.objectContaining({ method: 'POST' }),
    );
  });

  it('reports why no members could be listed instead of an empty list (Bug-11068)', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve({
        items: [], total_count: 0, truncated: false,
        warnings: ['Preview is not supported for raw/advanced MDX expressions. internal.table'],
      }),
    } as Response);

    let resultValue: unknown;
    const invocation = {
      setResult: (val: unknown) => { resultValue = val; },
      onCanceled: () => {},
    };

    registered['LISTBYID']('ns-advanced', invocation);

    await vi.waitFor(() => {
      expect(resultValue).toEqual([['#N/A Preview is unavailable for advanced MDX. Use an XMLA connection.']]);
    }, { interval: 1, timeout: 100 });
  });

  it('returns error on API failure', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: false,
      status: 500,
    } as Response);

    let resultValue: unknown;
    const invocation = {
      setResult: (val: unknown) => { resultValue = val; },
      onCanceled: () => {},
    };

    registered['LISTBYID']('ns-fail', invocation);

    await vi.waitFor(() => {
      expect(resultValue).toEqual([['#ERROR: Server error. Try again later.']]);
    }, { interval: 1, timeout: 100 });
  });
});

describe('list-aware analytical functions for SQL Named List members', () => {
  const literalToken = '~TessalliteKey:v1:~n:bnVsbA';
  const encodedLiteral = '~TessalliteKey:v1:~s:In5UZXNzYWxsaXRlS2V5OnYxOn5uOmJuVnNiQSI';
  const members = [
    { key: null, value: 10 },
    { key: '', value: 20 },
    { key: 'NULL', value: 30 },
    { key: 'US', value: 40 },
    { key: literalToken, value: 99 },
  ];

  function mockListAndGovernedEndpoint(requests: Record<string, unknown>[]) {
    return vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes('/preview')) {
        return {
          ok: true,
          json: async () => ({
            items: members.map((member, index) => ({
              ordinal: index + 1, caption: String(member.key ?? ''), key: member.key, sql_membership: true,
            })),
            total_count: members.length,
            truncated: false,
          }),
        } as Response;
      }
      expect(url).toContain('/api/v1/plugin/execute');
      const body = JSON.parse(String(init?.body)) as {
        measures: string[];
        dimensions?: string[];
        filters?: { dimension: string; operator: string; values?: string[] }[];
      };
      requests.push(body);
      expect(body.measures).toEqual(['Revenue']);
      let matched = members;
      for (const filter of body.filters ?? []) {
        expect(filter.dimension).toBe('Customer');
        if (filter.operator === 'is_null') {
          matched = matched.filter(member => member.key === null);
        } else if (filter.operator === 'eq') {
          matched = matched.filter(member => member.key === filter.values?.[0]);
        } else if (filter.operator === 'in') {
          expect(filter.values).not.toContain(null);
          matched = matched.filter(member => filter.values!.includes(member.key as string));
        } else {
          throw new Error(`Unexpected operator ${filter.operator}`);
        }
      }
      const data = body.dimensions?.includes('Customer')
        ? matched.map(member => ({ Customer: member.key, Revenue: member.value }))
        : [{ Revenue: matched.reduce((sum, member) => sum + member.value, 0) }];
      return { ok: true, json: async () => ({ data, complete: true }) } as Response;
    });
  }

  it('selects all five LISTBYID members individually and together', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const requests: Record<string, unknown>[] = [];
    mockListAndGovernedEndpoint(requests);
    const invocation = { setResult: vi.fn(), onCanceled: () => {} };
    registered['LISTBYID']('ns-five', invocation);
    await vi.waitFor(() => expect(invocation.setResult).toHaveBeenCalled(), { interval: 1, timeout: 100 });
    const spilled = (invocation.setResult.mock.calls.at(-1)![0] as string[][]).map(row => row[0]);
    expect(spilled).toEqual([literalToken, '', 'NULL', 'US', encodedLiteral]);

    const results = await Promise.all(spilled.flatMap(member => [
      registered['LISTMEMBERVALUE']('inventory', 'Revenue', 'Customer', member),
      registered['LISTVALUE']('inventory', 'Revenue', 'Customer', member),
    ]));
    expect(results).toEqual([10, 10, 20, 20, 30, 30, 40, 40, 99, 99]);

    expect(requests).toHaveLength(2);
    const nullRequest = requests.find(body => (body.filters as { operator: string }[])[0].operator === 'is_null');
    const textRequest = requests.find(body => body !== nullRequest);
    expect(nullRequest).toMatchObject({ filters: [{ dimension: 'Customer', operator: 'is_null' }] });
    expect((nullRequest?.filters as { values?: string[] }[])[0].values).toBeUndefined();
    expect(textRequest).toMatchObject({ dimensions: ['Customer'] });
    const textValues = (textRequest?.filters as { operator: string; values: string[] }[])[0];
    expect(textValues.operator).toBe('in');
    expect([...textValues.values].sort()).toEqual(['', 'NULL', 'US', literalToken].sort());
  });

  it('uses is_null for SQL NULL, equality for empty text and literal prefix text for ordinary functions', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const requests: Record<string, unknown>[] = [];
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (_url, init) => {
      const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
      requests.push(body);
      const value = String((body.filters as { operator: string; values?: string[] }[])[0].operator) === 'is_null'
        ? 10
        : { '': 20, [literalToken]: 99 }[(body.filters as { values: string[] }[])[0].values[0]] ?? 0;
      return { ok: true, json: async () => ({ data: [{ Revenue: value }], complete: true }) } as Response;
    });

    expect(await registered['LISTMEMBERVALUE']('inventory', 'Revenue', 'Customer', literalToken)).toBe(10);
    expect(requests[0]).toMatchObject({ filters: [{ dimension: 'Customer', operator: 'is_null' }] });
    expect(await registered['LISTMEMBERVALUE']('inventory', 'Revenue', 'Customer', '')).toBe(20);
    expect(requests[1]).toMatchObject({ filters: [{ dimension: 'Customer', operator: 'eq', values: [''] }] });
    expect(await registered['MEMBERVALUE']('inventory', 'Revenue', 'Customer', literalToken)).toBe(99);
    expect(requests[2]).toMatchObject({
      filters: [{ dimension: 'Customer', operator: 'eq', values: [literalToken] }],
    });
    expect(await registered['VALUE']('inventory', 'Revenue', 'Customer', literalToken)).toBe(99);
    expect(requests[3]).toMatchObject({
      filters: [{ dimension: 'Customer', operator: 'eq', values: [literalToken] }],
    });
    expect(fetchSpy).toHaveBeenCalledTimes(4);
  });

  it('keeps a typed selection through batching and exact-key retry', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const requests: Record<string, unknown>[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (_url, init) => {
      const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
      requests.push(body);
      if (requests.length === 1) {
        return {
          ok: true,
          json: async () => ({ data: [{ Region: 'EU', Revenue: 10 }], complete: true }),
        } as Response;
      }
      return { ok: true, json: async () => ({ data: [{ Revenue: 15 }], complete: true }) } as Response;
    });

    const [eu, us] = await Promise.all([
      registered['LISTVALUE']('inventory', 'Revenue', 'Customer', literalToken, 'Region', 'EU'),
      registered['LISTVALUE']('inventory', 'Revenue', 'Customer', literalToken, 'Region', 'US'),
    ]);
    expect([eu, us]).toEqual([10, 15]);
    expect(requests).toHaveLength(2);
    expect(requests[0]).toMatchObject({
      dimensions: ['Region'],
      filters: [
        { dimension: 'Customer', operator: 'is_null' },
        { dimension: 'Region', operator: 'in', values: ['EU', 'US'] },
      ],
    });
    expect(requests[1]).toMatchObject({
      filters: [
        { dimension: 'Customer', operator: 'is_null' },
        { dimension: 'Region', operator: 'eq', values: ['US'] },
      ],
    });
  });

  it('rejects an empty list-aware filter value only when the value argument is absent and localizes list validation errors', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true, json: async () => ({ data: [{ Revenue: 20 }], complete: true }),
    } as Response);
    const missing = await registered['LISTVALUE']('inventory', 'Revenue', 'Customer', undefined);
    expect(missing).toContain('#ERROR');
    expect(fetchSpy).not.toHaveBeenCalled();

    for (const [locale, listFilterText, listMemberText] of [
      ['de-DE', 'Mitgliedswert', 'Mitgliedswert'],
      ['fr-FR', 'valeur de membre', 'valeur de membre'],
    ] as const) {
      vi.stubGlobal('Office', { context: { displayLanguage: locale } });
      try {
        const missingFilter = String(await registered['LISTVALUE']('inventory', 'Revenue', 'Customer', undefined));
        expect(missingFilter).toContain('#ERROR');
        expect(missingFilter).toContain(listFilterText);
        const missingMember = String(await registered['LISTMEMBERVALUE']('inventory', 'Revenue', 'Customer', undefined));
        expect(missingMember).toContain('#ERROR');
        expect(missingMember).toContain(listMemberText);
        expect(fetchSpy).not.toHaveBeenCalled();
      } finally {
        vi.unstubAllGlobals();
      }
    }

    expect(await registered['LISTVALUE']('inventory', 'Revenue', 'Customer', '')).toBe(20);
    expect(await registered['LISTMEMBERVALUE']('inventory', 'Revenue', 'Customer', '')).toBe(20);
  });
});

// ---------------------------------------------------------------------------
// Default vs Advanced routing
// ---------------------------------------------------------------------------

describe('Default vs Advanced formula routing', () => {
  it('TESSALLITE.VALUE is the default (sigma icon)', () => {
    // Verify VALUE is registered. In the UI, the sigma icon now calls
    // handleInsertMeasureAsFunction which emits =TESSALLITE.VALUE("model","measure").
    expect(registered['VALUE']).toBeDefined();
  });

  it('CUBE formulas remain available under Advanced', () => {
    // The CUBEVALUE path (handleInsertMeasureAsFormula) is still wired
    // through the CubeFormulaWizard and explicit "Advanced" UI paths.
    // This test confirms the legacy TESS.* functions are still registered.
    expect(registered['KPIVALUE']).toBeDefined();
    expect(registered['KPIGOAL']).toBeDefined();
    expect(registered['KPISTATUS']).toBeDefined();
    expect(registered['LISTBYID']).toBeDefined();
  });
});

// ---------------------------------------------------------------------------
// Bug-9749: a stalled transport must never leave a cell at #GETTING_DATA
// ---------------------------------------------------------------------------

describe('Bug-9749: request timeout ceiling', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('settles TESSALLITE.VALUE with a readable error when fetch never responds', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');

    // A fetch that never settles. This is the WWAHost AppContainer transport
    // stall documented in architecture_excel-custom-functions-runtime.md
    // ("fetch hangs (timeout), zero requests reach the server"). Before the
    // fix `apiRequest` awaited this forever, so the batcher had nothing to
    // settle and the cell stayed at #GETTING_DATA permanently.
    const signals: (AbortSignal | undefined)[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation((_url, init) => {
      signals.push((init as RequestInit | undefined)?.signal ?? undefined);
      return new Promise<Response>(() => { /* never settles */ });
    });

    vi.useFakeTimers();
    const pending = registered['VALUE']('inventory', 'cost');

    // Batcher coalesce window, then the request ceiling.
    await vi.advanceTimersByTimeAsync(50);
    await vi.advanceTimersByTimeAsync(31_000);

    const result = await pending;
    expect(String(result)).toContain('Request timed out');
    // The stalled request is cancelled, not merely abandoned.
    expect(signals[0]?.aborted).toBe(true);
  });

  it('settles when the response headers arrive but the body never does', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      json: () => new Promise(() => { /* body never arrives */ }),
    } as Response);

    vi.useFakeTimers();
    const pending = registered['VALUE']('inventory', 'cost');

    await vi.advanceTimersByTimeAsync(50);
    await vi.advanceTimersByTimeAsync(31_000);

    const result = await pending;
    expect(String(result)).toContain('Request timed out');
  });
});

it.each([
  [400, 'formula arguments'], [403, 'Check your persona'], [404, 'published names'], [408, 'timed out'], [413, 'too large'],
  [429, 'Too many requests'], [502, 'source'], [503, 'temporarily unavailable'], [504, 'timed out'],
])('explains HTTP %i in the formula cell', async (status, message) => {
  setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
  vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response('internal.table', { status }));
  const value = String(await registered['VALUE']('inventory', 'cost'));
  expect(value).toContain(message);
  expect(value).not.toContain('internal.table');
});

it('uses the Office display language for a rate limited cell', async () => {
  setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
  vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response('', { status: 429 }));
  vi.stubGlobal('Office', { context: { displayLanguage: 'fr-FR' } });
  try {
    expect(String(await registered['VALUE']('inventory', 'cost'))).toContain('Trop de demandes');
  } finally {
    vi.unstubAllGlobals();
  }
});

describe('formula validation messages', () => {
  it('invalidates refused measures on a persona change and lets fresh formulas use the new persona', async () => {
    vi.useFakeTimers();
    setAuth('jwt', 'https://test.example.com', 'p', 'm', 'A');
    storedContext.generation = '1';
    const execute = vi.spyOn(globalThis, 'fetch').mockImplementation(async (_, init) => {
      const { measures, persona_id } = JSON.parse(String(init?.body));
      if (measures.length > 1) storedContext = { ...storedContext, personaId: 'B', generation: '2' };
      if (measures.includes('sales_prior_year')) {
        return new Response(JSON.stringify({
          detail: "Time-comparison measure 'sales_prior_year' needs a date field on the report.",
        }), { status: 422 });
      }
      return new Response(JSON.stringify({ data: [{ sales: persona_id === 'A' ? 42 : 900 }] }));
    });
    const value = (measure: string) => registered['VALUE']('inventory', measure, 'region', 'EU');
    const pending = [value('sales'), value('sales_prior_year')];
    await vi.runAllTimersAsync();
    for (const result of await Promise.all(pending)) {
      expect(String(result)).toContain('Values are being refreshed');
    }
    expect(execute).toHaveBeenCalledTimes(1);

    const fresh = value('sales');
    await vi.runAllTimersAsync();
    expect(await fresh).toBe(900);
  });

  it('keeps the standalone sales value when a sibling needs a date', async () => {
    vi.useFakeTimers();
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    const execute = vi.spyOn(globalThis, 'fetch').mockImplementation(async (_, init) => {
      const { measures, filters } = JSON.parse(String(init?.body));
      if (measures.includes('sales_prior_year')) {
        return new Response(JSON.stringify({
          detail: "Time-comparison measure 'sales_prior_year' needs a date field on the report.",
        }), { status: 422 });
      }
      return new Response(JSON.stringify({ data: [{ sales: filters[0].values[0] === 'EU' ? 42 : 0 }] }));
    });
    const value = (measure: string) => registered['VALUE']('inventory', measure, 'region', 'EU');
    const standalone = value('sales');
    await vi.runAllTimersAsync();
    expect(await standalone).toBe(42);

    const sales = value('sales');
    const prior = value('sales_prior_year');
    await vi.runAllTimersAsync();
    expect(await sales).toBe(await standalone);
    expect(String(await prior)).toContain('needs a date field on the report');
    expect(String(await prior)).not.toContain('sales_prior_year');
    expect(execute).toHaveBeenCalledTimes(4);
  });

  it.each([
    [401, 'session'], [409, 'MODEL_NOT_DEPLOYED'], [422, 'row_security_misconfigured'],
    [429, 'limit'], [503, 'source_pool_exhausted'], [500, 'server'],
  ])('does not split a shared %s failure (%s)', async (status, error_type) => {
    vi.useFakeTimers();
    setAuth('jwt', 'https://test.example.com', 'p', 'm');
    const execute = vi.spyOn(globalThis, 'fetch').mockImplementation(async () =>
      new Response(JSON.stringify({ detail: { error_type, message: 'internal' } }), { status }));
    const cells = ['cost', 'sales'].map(measure => registered['VALUE']('inventory', measure));
    await vi.runAllTimersAsync();
    for (const cell of await Promise.all(cells)) expect(String(cell)).toMatch(/^#/);
    expect(execute).toHaveBeenCalledTimes(1);
  });

  it('keeps unrelated validation details out of the cell', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: false,
      status: 422,
      json: () => Promise.resolve({ detail: 'some unrelated internal validation detail' }),
    } as Response);

    const result = await registered['VALUE']('inventory', 'cost');
    expect(String(result)).not.toContain('unrelated internal validation detail');
    expect(String(result)).toMatch(/check the (Tessallite )?panel/i);
  });

  it('reports validation even when the response body is unreadable', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: false,
      status: 422,
      json: () => Promise.reject(new Error('not json')),
    } as Response);

    const result = await registered['VALUE']('inventory', 'cost');
    expect(String(result)).toContain('Invalid query');
  });
});

// ---------------------------------------------------------------------------
// Bug-8453 / Bug-9880: a row-security deny-all must reach the CELL as the
// curated explanation, not as the generic "check the panel" text.
//
// Bug-8453 made the runtime throw on the `__deny_all__` sentinel instead of
// writing the 0 a COUNT-shaped measure returns. Bug-9880 is what the user
// actually saw: `safeErrorMessage()` did not allow-list that message, so the
// explanation was replaced and the cell said nothing useful. The whole value of
// Bug-8453 is in the TEXT, so this asserts the text.
// ---------------------------------------------------------------------------
describe('row-security deny-all reaches the cell as an explanation (Bug-8453 / Bug-9880)', () => {
  it('does not write a fabricated 0, and says why', async () => {
    setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
    // A real deny-all: HTTP 200, a row containing 0, and the sentinel.
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        data: [{ cost: 0 }],
        security_rules_applied: ['__deny_all__'],
      }),
    } as Response);

    const result = await registered['VALUE']('inventory', 'cost');

    expect(result).not.toBe(0);
    expect(String(result)).toContain('Row-level security');
    expect(String(result)).toContain('not a value of zero');
    expect(String(result)).not.toContain('An error occurred. Check the Tessallite panel');
  });
});
describe('current workbook group and deployment', () => {
  it.each(['factGroupId', 'deployedVersionId', 'jwt'] as const)(
    'isolates cached KPI values when %s changes without a generation bump', async key => {
      setAuth('jwt1','https://test.example.com','project','model');
      storedContext = {...storedContext, factGroupId:'g1', deployedVersionId:'v1'};
      const fetchSpy = vi.spyOn(globalThis,'fetch')
        .mockResolvedValueOnce({ok:true,json:async()=>({value:5})} as Response)
        .mockResolvedValueOnce({ok:true,json:async()=>({value:9})} as Response);
      expect(await registered['KPIVALUE']('kpi')).toBe(5);
      storedContext = {...storedContext,[key]:'changed'};
      expect(await registered['KPIVALUE']('kpi')).toBe(9);
      expect(new URL(String(fetchSpy.mock.calls.at(-1)![0])).searchParams.get('fact_group_id'))
        .toBe(storedContext.factGroupId);
      expect((fetchSpy.mock.calls.at(-1)![1]?.headers as Record<string,string>).Authorization)
        .toBe('Bearer '+storedContext.jwt);
    });

  it('refuses an in-flight scalar after a group switch instead of publishing or caching it', async () => {
    setAuth('jwt','https://test.example.com','project','model');
    storedContext = {...storedContext,factGroupId:'g1',deployedVersionId:'v1'};
    let complete!: (response: Response) => void;
    const fetchSpy = vi.spyOn(globalThis,'fetch').mockImplementationOnce(() => new Promise(resolve => {complete=resolve;}));
    const pending = registered['VALUE']('inventory','amount');
    await vi.waitFor(() => expect(complete).toBeDefined());
    const request = JSON.parse(fetchSpy.mock.calls[0][1]!.body as string);
    expect(request.fact_group_id).toBe('g1');
    storedContext = {...storedContext,factGroupId:'g2'};
    complete({ok:true,json:async()=>({data:[{amount:47}]})} as Response);
    expect(String(await pending)).toContain('#ERROR');
    fetchSpy.mockResolvedValueOnce({ok:true,json:async()=>({data:[{amount:55}]})} as Response);
    expect(await registered['VALUE']('inventory','amount')).toBe(55);
    expect(JSON.parse(fetchSpy.mock.calls.at(-1)![1]!.body as string).fact_group_id).toBe('g2');
  });
});

it('discards an in-flight formula when the server changes without changing the profile ID', async () => {
  setAuth('jwt','https://first.example.com','project','model');
  let complete!: (response: Response) => void;
  vi.spyOn(globalThis,'fetch').mockImplementationOnce(()=>new Promise(resolve=>{complete=resolve;}));
  const pending=registered['VALUE']('inventory','amount');
  await vi.waitFor(()=>expect(complete).toBeDefined());
  storedContext={...storedContext,profile:{id:'profile-1',serverUrl:'https://second.example.com'}};
  complete({ok:true,json:async()=>({data:[{amount:47}]})} as Response);
  expect(String(await pending)).toContain('#ERROR');
});

it('refreshes SQL member references in the original scope without spilling a partial list', async () => {
  setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1', 'buyer');
  const selection = JSON.stringify({ model: 'model-1', persona: 'buyer', group: null, personas: {}, groups: {} });
  const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => ({
    ok: true, json: async () => ({ items: [{ member_ref: '[Country].[Country].[DE]' }], total_count: 1, truncated: false }),
  } as Response));
  const refresh = registered['LISTREFS'];
  expect(await refresh('list', 'Country', selection, 1)).toEqual([['[Country].[Country].[DE]']]);
  expect(String(fetch.mock.calls[0][0])).toContain('worksheet_dimension=Country');
  expect(await refresh('list', 'Country', selection, 2)).toContain('Preview and reinsert');
  for (const [body, reason] of [
    [{ warnings: ['Row-level security denied you access to every row.'] }, 'permissions grant you access to no rows'],
    [{ warnings: ['The query service is temporarily unavailable.'] }, 'Try again later'],
    [{ warnings: ['Definition unavailable in current governed scope.'] }, 'Resource not found'],
    [{ warnings: ['Access to this list is denied.'] }, 'Access denied'],
    [{ warnings: ['private.table'], items: [{ member_ref: 'secret' }], total_count: 1 }, 'could not be verified'],
    [{ items: [{ member_ref: 'secret' }], total_count: 2, truncated: true }, 'complete list'],
    [{ items: [{ member_ref: 'secret' }], total_count: 2 }, 'complete list'],
    [{ items: [{}], total_count: 1 }, 'cannot be identified'],
    [{ warnings: ['The gateway could not identify every list member in the selected dimension.'] }, 'cannot be identified'],
  ] as const) {
    fetch.mockResolvedValueOnce(new Response(JSON.stringify({ items: [], total_count: 0, truncated: false, ...body })));
    const error = await refresh('list', 'Country', selection, 1);
    expect(error).toMatch(/^#N\/A /);
    expect(error).toContain(reason);
    expect(error).not.toMatch(/reinsert|private|secret/);
  }
  fetch.mockClear();
  setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1', 'other');
  expect(await refresh('list', 'Country', selection, 1)).toContain('original model');
  expect(fetch).not.toHaveBeenCalled();
});

it('resolves KPIs by exact technical name only and never by display name', async () => {
  setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
  const kpis = [
    { id: 'a', name: 'cost', display_name: 'margin' },
    { id: 'b', name: 'margin', display_name: 'Gross margin' },
    { id: 'c', name: 'rev_gross', display_name: 'Revenue' },
    { id: 'd', name: 'rev_net', display_name: 'Revenue' },
    { id: 'e', name: 'Total', display_name: 'Upper total' },
    { id: 'f', name: 'total', display_name: 'Lower total' },
    { id: 'g', name: 'unavailable', display_name: 'Unavailable' },
  ];
  const evaluations: Record<string, { value: number | null; goal: number | null; status: number | null }> = {
    a: { value: 100, goal: 120, status: -1 },
    b: { value: 42, goal: 40, status: 1 },
    c: { value: 100, goal: null, status: null },
    d: { value: 200, goal: null, status: null },
    e: { value: 10, goal: null, status: null },
    f: { value: 20, goal: null, status: null },
    g: { value: null, goal: null, status: null },
  };
  const evaluatedIds: string[] = [];
  const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
    const url = String(input);
    if (url.includes('/kpis?')) {
      return Promise.resolve({ ok: true, json: async () => kpis } as Response);
    }
    const id = url.match(/\/kpis\/([^/]+)\/evaluate/)?.[1] ?? '';
    evaluatedIds.push(id);
    return Promise.resolve({
      ok: true,
      json: async () => ({ ...evaluations[id], trend: null }),
    } as Response);
  });

  // A name that is one KPI's technical name and another's display name is
  // refused, never resolved to either; a display name alone is unknown.
  for (const property of ['value', 'goal', 'status', 'trend']) {
    expect(await registered['KPI']('inventory', 'margin', property)).toContain(
      '"margin" is the technical name of one KPI and the display name of another');
  }
  expect(await registered['KPI']('inventory', 'cost', 'value')).toBe(100);
  expect(await registered['KPI']('inventory', 'Gross margin', 'value')).toMatch(/unknown kpi/i);
  expect(await registered['KPI']('inventory', 'Revenue', 'value')).toMatch(/unknown kpi/i);

  // Technical names are matched exactly, including case.
  expect(await registered['KPI']('inventory', 'Total', 'value')).toBe(10);
  expect(await registered['KPI']('inventory', 'total', 'value')).toBe(20);
  expect(await registered['KPI']('inventory', 'TOTAL', 'value')).toMatch(/unknown kpi/i);

  // An unavailable selected KPI is refused rather than falling back to a name.
  expect(await registered['KPI']('inventory', 'unavailable', 'value')).toMatch(/#N\/A/);

  expect(evaluatedIds).toEqual(['a', 'e', 'f', 'g']);
});

it('shows the name clash in a live scorecard and still evaluates the KPI it does not concern', async () => {
  setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
  const kpis = [
    { id: 'a', name: 'cost', display_name: 'margin' },
    { id: 'b', name: 'margin', display_name: 'Gross margin' },
  ];
  const evaluations: Record<string, { value: number; goal: number; status: number }> = {
    a: { value: 100, goal: 120, status: -1 },
    b: { value: 42, goal: 40, status: 1 },
  };
  vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
    const url = String(input);
    if (url.includes('/kpis?')) {
      return Promise.resolve({ ok: true, json: async () => kpis } as Response);
    }
    const id = url.match(/\/kpis\/([^/]+)\/evaluate/)?.[1] ?? '';
    return Promise.resolve({
      ok: true,
      json: async () => ({ ...evaluations[id], trend: null }),
    } as Response);
  });

  const { buildFormulaScorecardRows } = await import('../utils/kpiScorecard');
  const rows = buildFormulaScorecardRows([
    { id: 'a', name: 'cost', display_name: 'margin', valueMeasureName: null, goalMeasureName: null, cubeEligibility: 'undeployed' },
    { id: 'b', name: 'margin', display_name: 'Gross margin', valueMeasureName: null, goalMeasureName: null, cubeEligibility: 'undeployed' },
  ], 'inventory');
  const parse = (formula: string) => {
    const match = formula.match(/^=TESSALLITE\.KPI\("([^"]*)","([^"]*)","([^"]*)"\)$/);
    if (!match) throw new Error(`Unexpected formula: ${formula}`);
    return match.slice(1) as [string, string, string];
  };
  const evaluated = await Promise.all(rows.flatMap(row => row.slice(1).map(async formula => {
    const [model, name, property] = parse(formula);
    return registered['KPI'](model, name, property);
  })));
  expect(rows.map(row => row[0])).toEqual(['margin', 'Gross margin']);
  expect(evaluated.slice(0, 3)).toEqual([100, 120, -1]);
  for (const cell of evaluated.slice(3)) expect(cell).toContain('display name of another');
});

it('returns a native Excel error for a failed list preview', async () => {
  setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
  class CellError { constructor(public code: string, public message: string) {} }
  vi.stubGlobal('CustomFunctions', { Error: CellError, ErrorCode: { invalidValue: 'invalid' } });
  try {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({ ok: false, status: 500 } as Response);
    const result = await new Promise(resolve => registered['LISTBYID']('failed', { setResult: resolve }));
    expect(result).toBeInstanceOf(CellError);
    expect(result).toMatchObject({ code: 'invalid' });
  } finally {
    vi.unstubAllGlobals();
  }
});

it.each([
  [422, 'row_security_scope', 'Zugriffsregeln'],
  [500, 'timeout', 'Zeitüberschreitung'],
  [400, 'composed_query_unsupported', 'andere Felder'],
])('uses the translated service reason for a %i formula refusal', async (status, code, remedy) => {
  setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
  vi.stubGlobal('Office', { context: { displayLanguage: 'de-DE' } });
  try {
    const body = { detail: { error_type: code, message: 'internal.table' } };
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(JSON.stringify(body), { status }));
    const value = String(await registered['VALUE']('inventory', 'cost'));
    expect(value).toContain(remedy);
    expect(value).not.toContain('internal.table');
  } finally {
    vi.unstubAllGlobals();
  }
});

it('refuses warned list members in the Office language without leaking the warning', async () => {
  setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
  vi.stubGlobal('Office', { context: { displayLanguage: 'fr-FR' } });
  try {
    const body = { items: [{ caption: 'West' }], warnings: ['internal.table'], total_count: 1 };
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(JSON.stringify(body)));
    const invocation = { setResult: vi.fn(), onCanceled: () => {} };
    registered['LISTBYID']('regions', invocation);
    await vi.waitFor(() => expect(invocation.setResult).toHaveBeenCalled());
    expect(invocation.setResult.mock.calls[0][0]).toEqual([['#N/A Liste invérifiable. Faites vérifier sa définition.']]);
    expect(await registered['VALUE']('', 'cost')).toContain('Indiquez le nom du modèle');
  } finally {
    vi.unstubAllGlobals();
  }
});

it('delivers a translated list refusal as a native Excel error', async () => {
  setAuth('jwt-token', 'https://test.tessallite.com', 'proj-1', 'model-1');
  class CellError {
    constructor(readonly code: string, readonly message: string) {}
  }
  vi.stubGlobal('CustomFunctions', { Error: CellError, ErrorCode: { notAvailable: '#N/A' } });
  vi.stubGlobal('Office', { context: { displayLanguage: 'fr' } });
  try {
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response('internal.table', { status: 403 }));
    const invocation = { setResult: vi.fn(), onCanceled: () => {} };
    registered['LISTBYID']('regions', invocation);
    await vi.waitFor(() => expect(invocation.setResult).toHaveBeenCalled());
    const error = invocation.setResult.mock.calls[0][0];
    expect(error).toBeInstanceOf(CellError);
    expect(error.message).toContain('Vérifiez votre persona');
    expect(error.message).not.toContain('internal.table');
    const selection = JSON.stringify({ model: 'model-1', persona: null, group: null, personas: {}, groups: {} });
    for (const [status, reason] of [[403, 'Accès refusé'], [401, 'Session expirée']] as const) {
      fetch.mockResolvedValueOnce(new Response('internal.table', { status }));
      await expect(registered['LISTREFS']('regions', 'Region', selection, 1)).rejects.toMatchObject({
        code: '#N/A', message: expect.stringContaining(reason),
      });
    }
  } finally {
    vi.unstubAllGlobals();
  }
});
