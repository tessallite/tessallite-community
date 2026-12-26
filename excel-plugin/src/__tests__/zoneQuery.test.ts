/**
 * F-025-11 — named sets and hierarchy levels must produce BINDABLE queries.
 *
 * These payloads are checked against the shapes the query-router /plugin/execute
 * endpoint actually accepts (verified live on acme-demo/modely):
 *   - a hierarchy-level dimension `business_date_month` binds -> 200
 *   - an `in` filter over member keys (CREDIT, WALLET) binds -> 200
 * The previous code sent the named-set UUID / `uuid:level` token as a dimension
 * name, which the binder rejected with a 422.
 */
import { describe, it, expect } from 'vitest';
import { buildZoneQuery, buildLocalPivotFieldMapping, buildLocalPivotQuery, isMeasureSafeForLocalPivot, resolveZoneItemName, resolveNamedSetDimension, evaluateNamedSetZoneGate, resolveZoneAxes, pivotZoneResult, planKpiZoneAdd, planKpiZoneRemove, unsafeLocalPivotMeasures, checkResultLocalPivotFields, DuplicatePivotCoordinateError, CrossTabTooLargeError, CROSS_TAB_LIMITS, crossTabShape } from '../utils/zoneQuery';
import type { ZoneItem } from '../components/ReportBuilder/ZoneMappingGrid';
import type { Measure, Dimension, NamedSet, NamedSetPreviewResponse, Kpi } from '../types/tessallite';

const measures: Measure[] = [
  { id: 'm1', name: 'fee_amount', display_name: 'fee amount', default_agg: 'sum', measure_type: 'standard' },
];
const dimensions: Dimension[] = [
  { id: 'd1', name: 'account_type', display_name: 'account type', data_type: 'character varying', source_type: 'dim' },
  { id: 'd2', name: 'business_date_month', display_name: 'Month', data_type: 'integer', source_type: 'dim' },
];
const lists = { measures, dimensions };

describe('resolveZoneItemName', () => {
  it('resolves a plain measure/dimension UUID to its technical name', () => {
    expect(resolveZoneItemName({ id: 'm1', name: 'fee amount', zone: 'values' }, lists)).toBe('fee_amount');
    expect(resolveZoneItemName({ id: 'd1', name: 'account type', zone: 'rows' }, lists)).toBe('account_type');
  });

  it('prefers bindDimension for resolved named-set / hierarchy-level items', () => {
    const item: ZoneItem = { id: 'ns-uuid', name: 'Top Accounts', zone: 'rows', kind: 'named_set', bindDimension: 'account_type', memberKeys: ['CREDIT'] };
    expect(resolveZoneItemName(item, lists)).toBe('account_type');
  });
});

describe('resolveNamedSetDimension (Bug-6904 / Bug-1112)', () => {
  const base = { bind_dimension: null, builder_definition: null, dimensions: null, expression: '' } as Pick<NamedSet, 'bind_dimension' | 'builder_definition' | 'dimensions' | 'expression'>;

  it('prefers bind_dimension from model-service', () => {
    expect(resolveNamedSetDimension({ ...base, bind_dimension: 'channel_name' })).toBe('channel_name');
  });

  it('refuses to infer an axis from a list without a service binding', () => {
    const list = { ...base, builder_definition: { entity: 'account' }, dimensions: 'account',
      expression: '[account].[account].Members' };
    expect(resolveNamedSetDimension(list)).toBeNull();
  });
});

describe('buildZoneQuery', () => {
  it('returns null when no measure is selected', () => {
    const items: ZoneItem[] = [{ id: 'd1', name: 'account type', zone: 'rows' }];
    expect(buildZoneQuery(items, lists)).toBeNull();
  });

  it('binds a hierarchy level via its underlying dimension, not the uuid:level token', () => {
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
      // hierarchy level dropped on rows — id is the uuid:level token, but it
      // resolves to the bindable dimension name.
      { id: 'hier-uuid:1', name: 'Calendar: Month', zone: 'rows', kind: 'hierarchy_level', bindDimension: 'business_date_month' },
    ];
    const q = buildZoneQuery(items, lists);
    expect(q).not.toBeNull();
    expect(q!.measures).toEqual(['fee_amount']);
    expect(q!.dimensions).toEqual(['business_date_month']);
    // crucially: no UUID / `uuid:level` token leaks into the dimensions list
    expect(q!.dimensions?.some(d => d.includes('hier-uuid'))).toBe(false);
  });

  it('translates a named set on rows into its dimension + an `in` filter over member keys', () => {
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
      { id: 'ns-uuid', name: 'Card Accounts', zone: 'rows', kind: 'named_set', bindDimension: 'account_type', memberKeys: ['CREDIT', 'WALLET'] },
    ];
    const q = buildZoneQuery(items, lists);
    expect(q!.dimensions).toEqual(['account_type']);
    expect(q!.filters).toEqual([
      { dimension: 'account_type', operator: 'in', values: ['CREDIT', 'WALLET'] },
    ]);
    expect(q!.dimensions?.some(d => d.includes('ns-uuid'))).toBe(false);
  });

  it('translates a named set on the filters zone into an `in` filter only (no axis)', () => {
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
      { id: 'ns-uuid', name: 'Card Accounts', zone: 'filters', kind: 'named_set', bindDimension: 'account_type', memberKeys: ['CREDIT'] },
    ];
    const q = buildZoneQuery(items, lists);
    expect(q!.dimensions).toEqual([]);
    expect(q!.filters).toEqual([
      { dimension: 'account_type', operator: 'in', values: ['CREDIT'] },
    ]);
  });

  it('keeps operand-free dimension and measure predicates', () => {
    const query = buildZoneQuery([
      { id: 'm1', name: 'Amount', zone: 'values' },
      { id: 'd1', name: 'Account type', zone: 'filters', operator: 'is_null' },
      { id: 'm1', name: 'Amount', zone: 'filters', operator: 'is_not_null', values: [] },
    ], lists)!;
    expect(query.filters).toEqual([{ dimension: 'account_type', operator: 'is_null', values: [] }]);
    expect(query.measureFilters?.[0]).toMatchObject({ measureId: 'm1', operator: 'is_not_null', values: [] });
  });

  it('omits an unconfigured filter chip (no operator / no values) from explicitFilters (Bug-5289)', () => {
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
      { id: 'd2', name: 'Month', zone: 'rows' },
      // This filter chip was dragged onto the Filters zone but never configured
      // (the user did not pick an operator or enter values). Previously it would
      // emit `operator: 'set'` with no values, which the query-router rejected.
      { id: 'd1', name: 'account type', zone: 'filters' },
    ];
    const q = buildZoneQuery(items, lists);
    expect(q).not.toBeNull();
    // The unconfigured chip must be completely absent from the filters array.
    expect(q!.filters).toBeUndefined();
  });

  it('keeps explicit dimension filters alongside named-set in-filters', () => {
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
      { id: 'd2', name: 'Month', zone: 'rows' },
      { id: 'd1', name: 'account type', zone: 'filters', operator: 'eq', values: ['CREDIT'] },
      { id: 'ns-uuid', name: 'Card Accounts', zone: 'filters', kind: 'named_set', bindDimension: 'business_date_month', memberKeys: ['1', '2'] },
    ];
    const q = buildZoneQuery(items, lists);
    expect(q!.filters).toEqual([
      { dimension: 'account_type', operator: 'eq', values: ['CREDIT'] },
      { dimension: 'business_date_month', operator: 'in', values: ['1', '2'] },
    ]);
  });

  // Bug-9824: dimension filters remain row predicates while measure filters
  // carry stable identity and effective aggregation for server-side HAVING.
  it('Bug-9824: separates dimension WHERE filters from typed measure predicates', () => {
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
      { id: 'd1', name: 'account type', zone: 'rows' },
      { id: 'd1', name: 'account type', zone: 'filters', operator: 'eq', values: ['CREDIT'] },
      // A measure dropped onto the filters zone with a gt operator and numeric value,
      // exactly as the UI would configure for Bug-9824.
      { id: 'm1', name: 'fee amount', zone: 'filters', operator: 'gt', values: ['10000'] },
    ];
    const q = buildZoneQuery(items, lists);
    expect(q).not.toBeNull();
    expect(q!.measures).toEqual(['fee_amount']);
    expect(q!.dimensions).toEqual(['account_type']);
    expect(q!.filters).toEqual([
      { dimension: 'account_type', operator: 'eq', values: ['CREDIT'] },
    ]);
    expect(q!.measureFilters).toEqual([
      { measureId: 'm1', measureName: 'fee_amount', operator: 'gt', values: ['10000'], effectiveAggregation: 'sum' },
    ]);
  });

  it('omits a measure filter chip without operator/values, same as dimension (Bug-5289 parity)', () => {
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
      { id: 'd1', name: 'account type', zone: 'rows' },
      // Dropped onto filters but user never configured operator/values.
      { id: 'm1', name: 'fee amount', zone: 'filters' },
    ];
    const q = buildZoneQuery(items, lists);
    expect(q).not.toBeNull();
    // The unconfigured measure filter chip is omitted, same as Bug-5289 for dimensions.
    expect(q!.filters).toBeUndefined();
    expect(q!.measureFilters).toBeUndefined();
  });
});

describe('evaluateNamedSetZoneGate (Bug-1112)', () => {
  const fixedSet: Pick<NamedSet, 'builder_definition' | 'list_type'> = {
    builder_definition: { type: 'fixedMembers', dimension: 'account_type', members: ['CREDIT', 'WALLET'] },
    list_type: 'fixed',
  };
  const topNSet: Pick<NamedSet, 'builder_definition' | 'list_type'> = {
    builder_definition: { type: 'topN', entity: 'account_id', count: 200, measure: 'Revenue', direction: 'top' },
    list_type: 'dynamic_top_n',
  };
  const filterSet: Pick<NamedSet, 'builder_definition' | 'list_type'> = {
    builder_definition: { type: 'filter', entity: 'account_id', conditions: [{}] },
    list_type: 'filtered',
  };
  const fullPreview: Pick<NamedSetPreviewResponse, 'truncated'> = { truncated: false };
  const truncatedPreview: Pick<NamedSetPreviewResponse, 'truncated'> = { truncated: true };

  it('allows a fixed set whose full membership was previewed', () => {
    const gate = evaluateNamedSetZoneGate(fixedSet, fullPreview);
    expect(gate.safe).toBe(true);
    expect(gate.reason).toBe('ok');
    expect(gate.truncated).toBe(false);
    expect(gate.dynamic).toBe(false);
  });

  it('blocks a fixed set whose preview was TRUNCATED (would silently under-count)', () => {
    const gate = evaluateNamedSetZoneGate(fixedSet, truncatedPreview);
    expect(gate.safe).toBe(false);
    expect(gate.truncated).toBe(true);
    expect(gate.reason).toBe('truncated');
  });

  it('allows a top-N (dynamic) set when the preview was not truncated', () => {
    const gate = evaluateNamedSetZoneGate(topNSet, fullPreview);
    expect(gate.safe).toBe(true);
    expect(gate.dynamic).toBe(true);
    expect(gate.reason).toBe('ok');
  });

  it('allows a filtered (dynamic) set when the preview was not truncated', () => {
    const gate = evaluateNamedSetZoneGate(filterSet, fullPreview);
    expect(gate.safe).toBe(true);
    expect(gate.dynamic).toBe(true);
  });

  it.each([fixedSet, topNSet])('refuses a partial string binding when a returned member is NULL', ns => {
    const preview = { truncated: false, items: [
      { ordinal: 1, key: null, caption: '(blank)' },
      { ordinal: 2, key: 'A', caption: 'A' },
    ] };
    const gate = evaluateNamedSetZoneGate(ns, preview);
    expect(gate.safe).toBe(false);
    expect(gate.reason).toBe('incomplete_keys');
  });

  it('keeps empty text and literal blank text as representable string members', () => {
    const preview = { truncated: false, items: [
      { ordinal: 1, key: '', caption: '' },
      { ordinal: 2, key: '(blank)', caption: '(blank)' },
    ] };
    expect(evaluateNamedSetZoneGate(fixedSet, preview).safe).toBe(true);
  });

  it('reports both reasons when a dynamic set is also truncated', () => {
    const gate = evaluateNamedSetZoneGate(topNSet, truncatedPreview);
    expect(gate.safe).toBe(false);
    expect(gate.truncated).toBe(true);
    expect(gate.dynamic).toBe(true);
    expect(gate.reason).toBe('truncated_dynamic');
  });

  it('retains a live reference for an expression without a fixed list type', () => {
    const raw: Pick<NamedSet, 'builder_definition' | 'list_type'> = { builder_definition: null, list_type: 'advanced_mdx' };
    expect(evaluateNamedSetZoneGate(raw, fullPreview)).toMatchObject({ safe: true, dynamic: true });
    expect(evaluateNamedSetZoneGate(raw, truncatedPreview).safe).toBe(false);
  });

  it('the silent-truncation path is closed: a blocked set never reaches the in-filter bind', () => {
    // This is the regression guard for the original defect. Previously a >limit
    // set was previewed, truncated to the first N keys, and dropped straight
    // into a zone -> buildZoneQuery emitted an `in` filter over only N keys,
    // producing a silently under-counted aggregate. Now the gate blocks the
    // drop, so no truncated membership is ever handed to buildZoneQuery.
    const gate = evaluateNamedSetZoneGate(topNSet, truncatedPreview);
    expect(gate.safe).toBe(false);

    // Demonstrate the under-count that the gate prevents: had the truncated
    // keys been bound, the query would carry a partial `in` filter.
    const truncatedKeys = ['a1', 'a2', 'a3']; // stand-in for "first N of many"
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
      { id: 'ns-uuid', name: 'Top Accounts', zone: 'filters', kind: 'named_set', bindDimension: 'account_type', memberKeys: truncatedKeys },
    ];
    const q = buildZoneQuery(items, lists);
    // The under-counted shape (what we now refuse to produce via the zone path):
    expect(q!.filters).toEqual([{ dimension: 'account_type', operator: 'in', values: truncatedKeys }]);
    // Because the gate is unsafe, the ReportBuilder handler does not call
    // addResolvedToZone, so this partial-key item is never created in the first
    // place — the analyst is steered to "Insert as CUBESET" instead.
  });
});

// F-025-15: the Columns zone must produce a real cross-tab, not a flat table
// identical to Rows. resolveZoneAxes splits row vs column dims; pivotZoneResult
// reshapes the flat /plugin/execute rows into side-by-side column members.
describe('F-025-15 — Columns zone cross-tab pivot', () => {
  const lists = {
    measures: [
      { id: 'm1', name: 'revenue', display_name: 'Revenue', default_agg: 'sum', measure_type: 'standard' } as Measure,
    ],
    dimensions: [
      { id: 'd1', name: 'region', display_name: 'Region', data_type: 'text', source_type: 'dim' } as Dimension,
      { id: 'd2', name: 'quarter', display_name: 'Quarter', data_type: 'text', source_type: 'dim' } as Dimension,
    ],
  };

  it('resolveZoneAxes separates row and column dimension names', () => {
    const items: ZoneItem[] = [
      { id: 'm1', name: 'Revenue', zone: 'values' },
      { id: 'd1', name: 'Region', zone: 'rows' },
      { id: 'd2', name: 'Quarter', zone: 'columns' },
    ];
    expect(resolveZoneAxes(items, lists)).toEqual({
      rowDimNames: ['region'],
      colDimNames: ['quarter'],
    });
  });

  it('pivots flat rows into a cross-tab with column members as headers', () => {
    const flat = [
      { region: 'US', quarter: 'Q1', revenue: 100 },
      { region: 'US', quarter: 'Q2', revenue: 150 },
      { region: 'UK', quarter: 'Q1', revenue: 80 },
      { region: 'UK', quarter: 'Q2', revenue: 90 },
    ];
    const titles = { region: 'Region', quarter: 'Quarter', revenue: 'Revenue' };
    const out = pivotZoneResult(flat, ['region'], ['quarter'], ['revenue'], titles);
    // Single measure -> column header is just the column-member value.
    expect(out.headers).toEqual(['Region', 'Q1', 'Q2']);
    expect(out.rows).toEqual([
      ['US', 100, 150],
      ['UK', 80, 90],
    ]);
  });

  it('with no column dims returns the flat shape (dimensions first, then measures)', () => {
    const flat = [
      { region: 'US', revenue: 250 },
      { region: 'UK', revenue: 170 },
    ];
    const titles = { region: 'Region', revenue: 'Revenue' };
    const out = pivotZoneResult(flat, ['region'], [], ['revenue'], titles);
    expect(out.headers).toEqual(['Region', 'Revenue']);
    expect(out.rows).toEqual([
      ['US', 250],
      ['UK', 170],
    ]);
  });

  it('suffixes the measure name when more than one measure is pivoted', () => {
    const flat = [
      { region: 'US', quarter: 'Q1', revenue: 100, units: 5 },
      { region: 'US', quarter: 'Q2', revenue: 150, units: 7 },
    ];
    const titles = { region: 'Region', quarter: 'Quarter', revenue: 'Revenue', units: 'Units' };
    const out = pivotZoneResult(flat, ['region'], ['quarter'], ['revenue', 'units'], titles);
    expect(out.headers).toEqual(['Region', 'Q1 — Revenue', 'Q1 — Units', 'Q2 — Revenue', 'Q2 — Units']);
    expect(out.rows).toEqual([
      ['US', 100, 5, 150, 7],
    ]);
    // Each member column names the measure it carries, not its caption.
    expect(out.columns).toEqual([
      { key: 'region', role: 'dimension' },
      { key: 'revenue', role: 'measure' }, { key: 'units', role: 'measure' },
      { key: 'revenue', role: 'measure' }, { key: 'units', role: 'measure' },
    ]);
  });

  it('fills missing cells with empty string', () => {
    const flat = [
      { region: 'US', quarter: 'Q1', revenue: 100 },
      { region: 'UK', quarter: 'Q2', revenue: 90 },
    ];
    const titles = { region: 'Region', quarter: 'Quarter', revenue: 'Revenue' };
    const out = pivotZoneResult(flat, ['region'], ['quarter'], ['revenue'], titles);
    expect(out.headers).toEqual(['Region', 'Q1', 'Q2']);
    // US has no Q2; UK has no Q1.
    expect(out.rows).toEqual([
      ['US', 100, ''],
      ['UK', '', 90],
    ]);
  });
});

/**
 * Bug-5785 — composite row/column identity keys must be unambiguous.
 *
 * Previously the pivot built its identity key by concatenating field values
 * with a fixed delimiter, so two distinct value tuples that reconstitute the
 * same string (e.g. ["a","b c"] vs ["a b","c"], or a value that itself contains
 * the delimiter) collapsed to one key and silently merged distinct pivot rows
 * or columns. The identity key is now JSON-encoded, so distinct tuples can
 * never collide regardless of their contents. Display headers still use the
 * friendly delimiter-joined label.
 */
describe('Bug-6730 local PivotTable zone mapping and additive safety', () => {
  const localLists = {
    measures: [
      { id: 'm-revenue', name: 'revenue', display_name: 'Revenue', is_additive: true, default_agg: 'sum', measure_type: 'standard' } as Measure,
      { id: 'm-margin', name: 'margin_rate', display_name: 'Margin Rate', default_agg: 'avg', measure_type: 'calculated' } as Measure,
      { id: 'm-inventory', name: 'ending_inventory', display_name: 'Ending Inventory', default_agg: 'sum', measure_type: 'standard', semi_additive_behavior: 'last_non_empty' } as Measure,
    ],
    dimensions: [
      { id: 'd-region', name: 'region', display_name: 'Region', data_type: 'text', source_type: 'dim' } as Dimension,
      { id: 'd-quarter', name: 'quarter', display_name: 'Quarter', data_type: 'text', source_type: 'dim' } as Dimension,
      { id: 'd-channel', name: 'channel', display_name: 'Channel', data_type: 'text', source_type: 'dim' } as Dimension,
    ],
  };

  const rowColumnFilterItems: ZoneItem[] = [
    { id: 'm-revenue', name: 'Revenue', zone: 'values' },
    { id: 'd-region', name: 'Region', zone: 'rows' },
    { id: 'd-quarter', name: 'Quarter', zone: 'columns' },
    { id: 'd-channel', name: 'Channel', zone: 'filters', operator: 'eq', values: ['Direct'] },
  ];

  it('builds native PivotTable field mapping from row, column, filter and value zones', () => {
    const annotation = {
      measures: { revenue: { title: 'Revenue', type: 'number' } },
      dimensions: {
        region: { title: 'Region', type: 'string' },
        quarter: { title: 'Quarter', type: 'string' },
        channel: { title: 'Channel', type: 'string' },
      },
      timeDimensions: {},
    };

    expect(buildLocalPivotFieldMapping(rowColumnFilterItems, localLists, annotation)).toEqual({
      rowFields: ['Region'],
      columnFields: ['Quarter'],
      dataFields: ['Revenue'],
      filterFields: ['Channel'],
    });
  });

  it('keeps filter-zone fields in the flat local pivot source query', () => {
    const baseQuery = buildZoneQuery(rowColumnFilterItems, localLists);
    expect(baseQuery).not.toBeNull();

    const plan = buildLocalPivotQuery(baseQuery!, rowColumnFilterItems, localLists);
    if (!plan.ok) throw new Error('expected a local pivot query');
    const localQuery = plan.query;

    expect(localQuery.measures).toEqual(['revenue']);
    expect(localQuery.dimensions).toEqual(['region', 'quarter', 'channel']);
    expect(localQuery.filters).toEqual([{ dimension: 'channel', operator: 'eq', values: ['Direct'] }]);
  });

  // BA-03: a measure in the Filters zone is a HAVING predicate over the
  // grouped value. Adding it to the dimensions turns "revenue by city where
  // SUM(revenue) > 10000" into a grouping by raw revenue values.
  it('BA-03: never adds a measure-filter field to the local pivot dimensions or report filters', () => {
    const items: ZoneItem[] = [
      { id: 'm-revenue', name: 'Revenue', zone: 'values' },
      { id: 'd-region', name: 'Region', zone: 'rows' },
      { id: 'm-revenue', name: 'Revenue', zone: 'filters', operator: 'gt', values: ['10000'] },
    ];
    const baseQuery = buildZoneQuery(items, localLists)!;
    expect(baseQuery.dimensions).toEqual(['region']);

    const plan = buildLocalPivotQuery(baseQuery, items, localLists);
    if (!plan.ok) throw new Error('expected a local pivot query');
    expect(plan.query.dimensions).toEqual(['region']);
    expect(plan.query.measureFilters).toEqual(baseQuery.measureFilters);
    expect(buildLocalPivotFieldMapping(items, localLists).filterFields).toEqual([]);
  });

  it('BA-03: refuses a dimension slicer that would refine the grain a measure filter is evaluated on', () => {
    const items: ZoneItem[] = [
      { id: 'm-revenue', name: 'Revenue', zone: 'values' },
      { id: 'd-region', name: 'Region', zone: 'rows' },
      { id: 'm-revenue', name: 'Revenue', zone: 'filters', operator: 'gt', values: ['10000'] },
      { id: 'd-channel', name: 'Channel', zone: 'filters', operator: 'eq', values: ['Direct'] },
    ];
    const baseQuery = buildZoneQuery(items, localLists)!;
    expect(buildLocalPivotQuery(baseQuery, items, localLists)).toEqual({ ok: false, reason: 'measure_filter_grain' });
  });

  it('BA-03: allows a measure filter with a slicer already on the rows axis (grain unchanged)', () => {
    const items: ZoneItem[] = [
      { id: 'm-revenue', name: 'Revenue', zone: 'values' },
      { id: 'd-region', name: 'Region', zone: 'rows' },
      { id: 'm-revenue', name: 'Revenue', zone: 'filters', operator: 'gt', values: ['10000'] },
      { id: 'd-region', name: 'Region', zone: 'filters', operator: 'eq', values: ['North'] },
    ];
    const plan = buildLocalPivotQuery(buildZoneQuery(items, localLists)!, items, localLists);
    expect(plan.ok).toBe(true);
    if (plan.ok) expect(plan.query.dimensions).toEqual(['region']);
  });

  it('classifies only additive standard measures as safe for free Excel re-aggregation', () => {
    expect(isMeasureSafeForLocalPivot(localLists.measures[0])).toBe(true);
    expect(isMeasureSafeForLocalPivot(localLists.measures[1])).toBe(false);
    expect(isMeasureSafeForLocalPivot(localLists.measures[2])).toBe(false);
  });

  it('uses only the service verdict even if aggregation metadata suggests otherwise', () => {
    expect(isMeasureSafeForLocalPivot({ ...localLists.measures[1], is_additive: true })).toBe(true);
    expect(isMeasureSafeForLocalPivot({ ...localLists.measures[0], is_additive: false })).toBe(false);
  });

  it('reports unsafe staged value measures before local PivotTable insertion', () => {
    const items: ZoneItem[] = [
      { id: 'm-revenue', name: 'Revenue', zone: 'values' },
      { id: 'm-margin', name: 'Margin Rate', zone: 'values' },
      { id: 'm-inventory', name: 'Ending Inventory', zone: 'values' },
      { id: 'd-region', name: 'Region', zone: 'rows' },
    ];

    expect(unsafeLocalPivotMeasures(items.slice(0, 1), undefined).map(m => m.name)).toEqual(['Revenue']);
    expect(unsafeLocalPivotMeasures(items, localLists.measures).map(m => m.name)).toEqual([
      'margin_rate',
      'ending_inventory',
    ]);
  });

  // Bug-10388 (A3-09): an Ask result's value columns resolve through the turn's
  // citations to the same catalogue verdict. avg_amount 100 and 10 must never
  // become a local grand total of 110.
  describe('checkResultLocalPivotFields (Ask result path)', () => {
    const avgAmount = {
      id: 'm-avg', name: 'avg_amount', display_name: 'Average amount',
      default_agg: 'avg', measure_type: 'standard', is_additive: false,
    } as Measure;
    const citations = [
      { kind: 'measure', name: 'revenue', id: 'm-revenue' },
      { kind: 'measure', name: 'avg_amount', id: 'm-avg' },
      { kind: 'dimension', name: 'region', id: 'd-region' },
    ];
    const catalogue = [...localLists.measures, avgAmount];

    it('refuses a non-additive value field', () => {
      expect(checkResultLocalPivotFields(['revenue', 'avg_amount'], citations, catalogue)).toEqual({ nonAdditive: ['avg_amount'], unconfirmed: [] });
    });

    it('refuses a plain sum the modeller declared non-additive', () => {
      const declared = { ...localLists.measures[0], is_additive: false } as Measure;
      expect(checkResultLocalPivotFields(['revenue'], citations, [declared])).toEqual({ nonAdditive: ['revenue'], unconfirmed: [] });
    });

    it('reports a value field that cannot be resolved, without calling it non-additive', () => {
      expect(checkResultLocalPivotFields(['revenue'], [], catalogue)).toEqual({ nonAdditive: [], unconfirmed: ['revenue'] });
      expect(checkResultLocalPivotFields(['revenue'], citations, [])).toEqual({ nonAdditive: [], unconfirmed: ['revenue'] });
    });

    it('allows an additive sum (control)', () => {
      expect(checkResultLocalPivotFields(['revenue'], citations, catalogue)).toEqual({ nonAdditive: [], unconfirmed: [] });
    });
  });
});

/**
 * Investigation: investor-demo live Excel add-in verification reported
 * "transposed table with merged headers" for a zone assignment of
 * Rows=account_type, Columns=year_no+month+channel, Values=base_amount.
 * This test exercises the exact reported configuration through the flat
 * cross-tab ("Insert Table") path to confirm no swap or merge occurs.
 */
describe('Investor-demo transpose/merge investigation -- Insert Table path', () => {
  const investorLists = {
    measures: [
      { id: 'm-ba', name: 'base_amount', display_name: 'Base Amount', default_agg: 'sum', measure_type: 'standard' } as Measure,
    ],
    dimensions: [
      { id: 'd-at', name: 'account_type', display_name: 'Account Type', data_type: 'character varying', source_type: 'dim' } as Dimension,
      { id: 'd-yr', name: 'year_no', display_name: 'Year', data_type: 'integer', source_type: 'dim' } as Dimension,
      { id: 'd-mo', name: 'business_date_calendar_month', display_name: 'Month', data_type: 'integer', source_type: 'dim' } as Dimension,
      { id: 'd-ch', name: 'channel_name', display_name: 'Channel', data_type: 'character varying', source_type: 'dim' } as Dimension,
    ],
  };

  const zoneItems: ZoneItem[] = [
    { id: 'm-ba', name: 'Base Amount', zone: 'values' },
    { id: 'd-at', name: 'Account Type', zone: 'rows' },
    { id: 'd-yr', name: 'Year', zone: 'columns' },
    { id: 'd-mo', name: 'Month', zone: 'columns' },
    { id: 'd-ch', name: 'Channel', zone: 'columns' },
  ];

  it('resolveZoneAxes places account_type on rows, year/month/channel on columns', () => {
    const axes = resolveZoneAxes(zoneItems, investorLists);
    expect(axes.rowDimNames).toEqual(['account_type']);
    expect(axes.colDimNames).toEqual(['year_no', 'business_date_calendar_month', 'channel_name']);
  });

  it('pivotZoneResult produces account_type as the leftmost row key with column combos as headers', () => {
    // Synthetic data: 3 account types x 2 years x 2 months x 2 channels.
    const data: Record<string, unknown>[] = [];
    const types = ['CREDIT', 'DEBIT', 'WALLET'];
    const years = [2025, 2026];
    const months = [1, 2];
    const channels = ['Direct', 'Online'];
    let v = 100;
    for (const at of types) {
      for (const yr of years) {
        for (const mo of months) {
          for (const ch of channels) {
            data.push({
              account_type: at,
              year_no: yr,
              business_date_calendar_month: mo,
              channel_name: ch,
              base_amount: v++,
            });
          }
        }
      }
    }
    // 3 * 2 * 2 * 2 = 24 rows
    expect(data).toHaveLength(24);

    const titles: Record<string, string> = {
      account_type: 'Account Type',
      year_no: 'Year',
      business_date_calendar_month: 'Month',
      channel_name: 'Channel',
      base_amount: 'Base Amount',
    };
    const pivoted = pivotZoneResult(
      data,
      ['account_type'],
      ['year_no', 'business_date_calendar_month', 'channel_name'],
      ['base_amount'],
      titles,
    );

    // Header structure: first column is 'Account Type' (row key),
    // then one column per unique (year, month, channel) combo.
    expect(pivoted.headers[0]).toBe('Account Type');
    // With 2 years x 2 months x 2 channels = 8 column combos, plus 1 row-key column = 9 headers.
    expect(pivoted.headers).toHaveLength(9);

    // Each combo header should be joined with ' / ', single measure so no measure suffix.
    expect(pivoted.headers).toContain('2025 / 1 / Direct');
    expect(pivoted.headers).toContain('2026 / 2 / Online');

    // 3 rows (one per account type).
    expect(pivoted.rows).toHaveLength(3);

    // Row keys are in the leftmost position -- NOT transposed.
    const rowKeys = pivoted.rows.map(r => r[0]);
    expect(rowKeys).toEqual(['CREDIT', 'DEBIT', 'WALLET']);

    // Every cell should be a number (no empty strings -- we have full cartesian data).
    for (const row of pivoted.rows) {
      for (let i = 1; i < row.length; i++) {
        expect(typeof row[i]).toBe('number');
      }
    }
  });
});

describe('pivotZoneResult composite-key identity (Bug-5785)', () => {
  // The raw NUL byte the pre-fix row key used as its join delimiter. Two tuples
  // collide under that join only when a value itself contains the delimiter, so
  // the row-axis guards below embed it via fromCharCode (keeps a control byte
  // out of the source text) to reproduce the exact pre-fix collision.
  const NUL = String.fromCharCode(0);

  it('keeps distinct composite ROW tuples separate when the pre-fix NUL join would collide', () => {
    // The pre-fix row key joined values with a raw NUL byte, so the tuples
    // ["x\0y","z"] and ["x","y\0z"] BOTH collapsed to "x\0y\0z" and merged into
    // one row. These values are chosen to collide under that exact NUL join, so
    // this test fails if the fix is reverted; JSON encoding keeps them distinct.
    const data = [
      { country: `x${NUL}y`, region: 'z', period: 'Q1', rev: 1 },
      { country: 'x', region: `y${NUL}z`, period: 'Q1', rev: 2 },
    ];
    const out = pivotZoneResult(data, ['country', 'region'], ['period'], ['rev'], {});

    // Two distinct row groups must survive — not one merged row.
    expect(out.rows).toHaveLength(2);
    const first = out.rows.find(r => r[0] === `x${NUL}y` && r[1] === 'z');
    const second = out.rows.find(r => r[0] === 'x' && r[1] === `y${NUL}z`);
    expect(first).toBeDefined();
    expect(second).toBeDefined();
    // Each row keeps its own measure value (no overwrite/merge).
    expect(first![2]).toBe(1);
    expect(second![2]).toBe(2);
  });

  it('keeps distinct composite COLUMN tuples separate when a naive join would collide', () => {
    // Column members ["a","b / c"] and ["a / b","c"] both flatten to "a / b / c".
    const data = [
      { country: 'X', c1: 'a', c2: 'b / c', rev: 10 },
      { country: 'X', c1: 'a / b', c2: 'c', rev: 20 },
    ];
    // Each tuple owns one caption whatever the input order.
    for (const rows of [data, [...data].reverse()]) {
      const out = pivotZoneResult(rows, ['country'], ['c1', 'c2'], ['rev'], {});
      const byHeader = Object.fromEntries(out.headers.map((header, i) => [header, out.rows[0][i]]));
      expect(byHeader).toEqual({ country: 'X', 'a / b / c': 20, 'a / b / c (2)': 10 });
    }
  });

  it('keeps distinct rows apart when a value contains the raw key delimiter', () => {
    // Same NUL hazard, boundary shifted: ["North"+NUL+"East", "x"] and
    // ["North", "East"+NUL+"x"] both join to one pre-fix key; JSON keeps them apart.
    const data = [
      { d1: `North${NUL}East`, d2: 'x', period: 'Q1', rev: 5 },
      { d1: 'North', d2: `East${NUL}x`, period: 'Q1', rev: 6 },
    ];
    const out = pivotZoneResult(data, ['d1', 'd2'], ['period'], ['rev'], {});
    expect(out.rows).toHaveLength(2);
    const merged = out.rows.map(r => r[2]);
    expect(merged).toContain(5);
    expect(merged).toContain(6);
  });
});

// BA-02: NULL and the empty string are different groups in the grouped result.
// Building identity from display text merged them and kept the last row only,
// so the answer depended on source row order.
describe('pivotZoneResult NULL / empty-string identity (BA-02)', () => {
  const labels = { nullLabel: '(null)', emptyLabel: '(empty)' };
  const rowAxis = (data: Record<string, unknown>[]) =>
    pivotZoneResult(data, ['country'], ['channel'], ['amount'], {}, labels);

  it('keeps NULL and empty-string ROW members as separate rows in either input order', () => {
    const a = { country: null, channel: 'API', amount: 100 };
    const b = { country: '', channel: 'API', amount: 200 };
    for (const data of [[a, b], [b, a]]) {
      const out = rowAxis(data);
      expect(out.rows).toHaveLength(2);
      expect(out.rows.map(r => r[1]).sort()).toEqual([100, 200]);
    }
    // The first-seen row keeps its value regardless of order.
    expect(rowAxis([a, b]).rows).toEqual([['(null)', 100], ['(empty)', 200]]);
    expect(rowAxis([b, a]).rows).toEqual([['(empty)', 200], ['(null)', 100]]);
  });

  it('keeps NULL and empty-string COLUMN members as separate, distinctly labelled columns', () => {
    const data = [
      { country: 'X', channel: null, amount: 100 },
      { country: 'X', channel: '', amount: 200 },
    ];
    const out = rowAxis(data);
    // Ascending column order places empty text before NULL (PostgreSQL NULLS LAST).
    expect(out.headers).toEqual(['country', '(empty)', '(null)']);
    expect(out.rows).toEqual([['X', 200, 100]]);
  });

  it('keeps NULL, empty, their literal spellings, case variants and a row-header lookalike as distinct column headers', () => {
    const data = [
      { country: 'GB', channel: null, amount: 10 },
      { country: 'GB', channel: '(null)', amount: 20 },
      { country: 'GB', channel: '', amount: 30 },
      { country: 'GB', channel: '(empty)', amount: 40 },
      { country: 'GB', channel: 'web', amount: 50 },
      { country: 'GB', channel: 'Web', amount: 60 },
      { country: 'GB', channel: 'Country', amount: 70 },
    ];
    const expected = {
      Country: 'GB', '(null)': 10, '\\(null)': 20, '(empty)': 30, '\\(empty)': 40,
      Web: 60, 'web (2)': 50, 'Country (2)': 70,
    };
    for (const rows of [data, [...data].reverse()]) {
      const out = pivotZoneResult(rows, ['country'], ['channel'], ['amount'], { country: 'Country' }, labels);
      expect(new Set(out.headers.map(header => header.toLowerCase())).size).toBe(out.headers.length);
      expect(Object.fromEntries(out.headers.map((header, i) => [header, out.rows[0][i]]))).toEqual(expected);
    }
  });

  it('distinguishes a missing field from NULL and from a string that spells a tag', () => {
    const data = [
      { channel: 'API', amount: 1 },
      { country: null, channel: 'API', amount: 2 },
      { country: 'n', channel: 'API', amount: 3 },
      { country: 'null', channel: 'API', amount: 4 },
    ];
    expect(rowAxis(data).rows.map(r => r[1])).toEqual([1, 2, 3, 4]);
  });

  it('keeps a number and its text spelling as separate members', () => {
    const data = [
      { country: 1, channel: 'API', amount: 10 },
      { country: '1', channel: 'API', amount: 20 },
    ];
    expect(rowAxis(data).rows).toHaveLength(2);
  });

  it('refuses a duplicate coordinate instead of silently keeping the last row', () => {
    const data = [
      { country: 'X', channel: 'API', amount: 100 },
      { country: 'X', channel: 'API', amount: 200 },
    ];
    expect(() => rowAxis(data)).toThrow(DuplicatePivotCoordinateError);
  });

  it('leaves ordinary members and the flat (no column axis) path unchanged', () => {
    const data = [
      { country: 'A', channel: 'API', amount: 1 },
      { country: 'B', channel: 'Web', amount: 2 },
    ];
    expect(rowAxis(data)).toEqual({
      headers: ['country', 'API', 'Web'],
      rows: [['A', 1, ''], ['B', '', 2]],
      columns: [
        { key: 'country', role: 'dimension' },
        { key: 'amount', role: 'measure' }, { key: 'amount', role: 'measure' },
      ],
    });
    const flat = pivotZoneResult(
      [{ country: null, amount: 1, active: false }, { country: '', amount: 2, active: true }],
      ['country', 'active'], [], ['amount'], {},
    );
    expect(flat.rows).toEqual([['', false, 1], ['', true, 2]]);
  });
});

describe('planKpiZoneAdd', () => {
  const baseKpi: Kpi = {
    id: 'kpi-1',
    name: 'net_margin_kpi',
    display_name: 'Net Margin',
    description: null,
    display_folder: null,
    value_measure_id: null,
    goal_measure_id: null,
    target_type: null,
    target_value: null,
    status_expression: null,
    status_graphic: 'Traffic Light',
    trend_graphic: 'Standard Arrow',
    weight: null,
    parent_kpi_id: null,
    certification_status: 'draft',
    replacement_id: null,
    owner_user_id: null,
    updated_at: '2026-01-01T00:00:00Z',
  };

  // Bug-6701: every KPI in the acme-demo seed is kpi_type "custom" -- a
  // computed expression with NO value_measure_id. The old inline check
  // (`if (kpi.value_measure_id) { ... }`) fell through to nothing for this
  // exact shape, making "Add KPI" a guaranteed silent no-op. The plan must
  // NEVER be silent: it always resolves to a concrete action.
  it('routes a custom/expression KPI (no value_measure_id) to the formula path, never silently', () => {
    const plan = planKpiZoneAdd(baseKpi);
    expect(plan.kind).toBe('route_to_formula');
    expect(plan.valueMeasureId).toBeUndefined();
    // Bug-6721: measure-less is the 'no_measure' reason (custom-KPI wording).
    expect(plan.routeReason).toBe('no_measure');
  });

  it('stages a measure-backed KPI into the Values zone', () => {
    const kpi: Kpi = { ...baseKpi, value_measure_id: 'm-value', goal_measure_id: null };
    const plan = planKpiZoneAdd(kpi);
    expect(plan.kind).toBe('zone_stage');
    expect(plan.valueMeasureId).toBe('m-value');
    expect(plan.goalMeasureId).toBeUndefined();
  });

  it('stages both value and goal measures when they differ', () => {
    const kpi: Kpi = { ...baseKpi, value_measure_id: 'm-value', goal_measure_id: 'm-goal' };
    const plan = planKpiZoneAdd(kpi);
    expect(plan.kind).toBe('zone_stage');
    expect(plan.valueMeasureId).toBe('m-value');
    expect(plan.goalMeasureId).toBe('m-goal');
  });

  it('omits a goal measure identical to the value measure (no duplicate zone item)', () => {
    const kpi: Kpi = { ...baseKpi, value_measure_id: 'm-shared', goal_measure_id: 'm-shared' };
    const plan = planKpiZoneAdd(kpi);
    expect(plan.kind).toBe('zone_stage');
    expect(plan.goalMeasureId).toBeUndefined();
  });
});

describe('planKpiZoneRemove', () => {
  const value: ZoneItem = { id: 'value', name: 'Revenue', zone: 'values', kpiIds: ['plan'] };
  const goal: ZoneItem = { id: 'goal', name: 'Target', zone: 'values', kpiIds: ['plan'] };

  it('releases both staged measures, including when only one chip remains', () => {
    for (const items of [[value, goal], [value], [goal], []]) {
      expect(planKpiZoneRemove(items, ['plan'])).toEqual([]);
    }
  });

  it('keeps an independently staged measure and an unrelated filter', () => {
    const filter: ZoneItem = { id: value.id, name: value.name, zone: 'filters' };
    const revenue = { ...value, standalone: true };
    expect(planKpiZoneRemove([revenue, goal, filter], ['plan']))
      .toEqual([{ ...revenue, kpiIds: [] }, filter]);
    expect(planKpiZoneRemove([goal], ['expression'])).toEqual([goal]);
  });
});

describe('planKpiZoneAdd resolvability guard (Bug-6719)', () => {
  const kpi: Pick<Kpi, 'value_measure_id' | 'goal_measure_id'> = {
    value_measure_id: 'm-value',
    goal_measure_id: 'm-goal',
  };

  // Bug-6719: a KPI whose value measure is not in the loaded (persona-scoped)
  // measure list -- deleted measure, or a persona exposing the KPI but hiding
  // its measure -- must NOT stage the dangling UUID (it would leak through
  // resolveZoneItemName's id-fallback into the semantic query as a "measure
  // name" and 422). It routes to the KPI-native formula insert instead, the
  // same treatment as a measure-less custom KPI.
  it('routes to the formula path when the value measure is not resolvable', () => {
    const plan = planKpiZoneAdd(kpi, ['m-other', 'm-goal']);
    expect(plan.kind).toBe('route_to_formula');
    // Bug-6721: the reason distinguishes this edge from a measure-less
    // custom KPI so the toast can state the true cause.
    expect(plan.routeReason).toBe('unresolvable_measure');
  });

  it('stages normally when both measures resolve', () => {
    const plan = planKpiZoneAdd(kpi, ['m-value', 'm-goal']);
    expect(plan).toEqual({ kind: 'zone_stage', valueMeasureId: 'm-value', goalMeasureId: 'm-goal' });
  });

  it('stages the value but drops an unresolvable goal measure', () => {
    const plan = planKpiZoneAdd(kpi, ['m-value']);
    expect(plan.kind).toBe('zone_stage');
    expect(plan.valueMeasureId).toBe('m-value');
    expect(plan.goalMeasureId).toBeUndefined();
  });

  it('applies no filtering when the caller has no measure list (backwards-compatible)', () => {
    const plan = planKpiZoneAdd(kpi);
    expect(plan).toEqual({ kind: 'zone_stage', valueMeasureId: 'm-value', goalMeasureId: 'm-goal' });
  });
});

// ---------------------------------------------------------------------------
// Bug-6738: whole hierarchy expands to ALL levels (coarse to fine)
// ---------------------------------------------------------------------------
describe('Bug-6738 -- whole hierarchy expands to all levels', () => {
  it('multiple hierarchy levels added coarse-to-fine all appear in the query dimensions', () => {
    // This is the expected zone state after handleAddHierarchyToZone adds
    // all levels of a date hierarchy (Year, Quarter, Month, Day).
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
      { id: 'h1:0', name: 'Calendar: Year', zone: 'rows', kind: 'hierarchy_level', bindDimension: 'order_date_year' },
      { id: 'h1:1', name: 'Calendar: Quarter', zone: 'rows', kind: 'hierarchy_level', bindDimension: 'order_date_quarter' },
      { id: 'h1:2', name: 'Calendar: Month', zone: 'rows', kind: 'hierarchy_level', bindDimension: 'order_date_month' },
      { id: 'h1:3', name: 'Calendar: Day', zone: 'rows', kind: 'hierarchy_level', bindDimension: 'order_date_day' },
    ];
    const extendedLists = {
      ...lists,
      dimensions: [
        ...lists.dimensions,
        { id: 'dy', name: 'order_date_year', display_name: 'Year', data_type: 'integer', source_type: 'dim' as const },
        { id: 'dq', name: 'order_date_quarter', display_name: 'Quarter', data_type: 'integer', source_type: 'dim' as const },
        { id: 'dm', name: 'order_date_month', display_name: 'Month', data_type: 'integer', source_type: 'dim' as const },
        { id: 'dd', name: 'order_date_day', display_name: 'date', data_type: 'date', source_type: 'dim' as const },
      ],
    };
    const q = buildZoneQuery(items, extendedLists);
    expect(q).not.toBeNull();
    // All four hierarchy levels must be in the dimensions list, coarse to fine.
    expect(q!.dimensions).toEqual([
      'order_date_year', 'order_date_quarter', 'order_date_month', 'order_date_day',
    ]);
    // No hierarchy UUID leaked into the dimensions.
    expect(q!.dimensions?.some(d => d.includes('h1'))).toBe(false);
  });

  it('a single hierarchy level only adds that one dimension (not the whole hierarchy)', () => {
    // When a single level is added (not whole hierarchy), only that level appears.
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
      { id: 'h1:2', name: 'Calendar: Month', zone: 'rows', kind: 'hierarchy_level', bindDimension: 'order_date_month' },
    ];
    const q = buildZoneQuery(items, lists);
    expect(q).not.toBeNull();
    expect(q!.dimensions).toEqual(['order_date_month']);
  });
});

// ---------------------------------------------------------------------------
// Bug-6739: zone query default ordering
// ---------------------------------------------------------------------------
describe('Bug-6739 -- zone query default ordering', () => {
  it('adds ascending ORDER BY for all dimension columns when no explicit order is given', () => {
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
      { id: 'd1', name: 'account type', zone: 'rows' },
      { id: 'd2', name: 'Month', zone: 'rows' },
    ];
    const q = buildZoneQuery(items, lists);
    expect(q).not.toBeNull();
    expect(q!.order).toEqual({ account_type: 'asc', business_date_month: 'asc' });
  });

  it('preserves an explicit user sort and does not add dimension defaults', () => {
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
      { id: 'd1', name: 'account type', zone: 'rows' },
    ];
    const q = buildZoneQuery(items, lists, 1000, { fee_amount: 'desc' });
    expect(q).not.toBeNull();
    expect(q!.order).toEqual({ fee_amount: 'desc' });
  });

  it('includes column dimensions in the default ordering', () => {
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
      { id: 'd1', name: 'account type', zone: 'rows' },
      { id: 'd2', name: 'Month', zone: 'columns' },
    ];
    const q = buildZoneQuery(items, lists);
    expect(q).not.toBeNull();
    // Both row and column dimensions get default ascending order.
    expect(q!.order).toEqual({ account_type: 'asc', business_date_month: 'asc' });
  });

  it('does not add order when there are no dimensions (measures only)', () => {
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
    ];
    const q = buildZoneQuery(items, lists);
    expect(q).not.toBeNull();
    expect(q!.order).toBeUndefined();
  });

  it('hierarchy level zone items get ordered by their bound dimension name', () => {
    const items: ZoneItem[] = [
      { id: 'm1', name: 'fee amount', zone: 'values' },
      { id: 'hier:0', name: 'Calendar: Year', zone: 'rows', kind: 'hierarchy_level', bindDimension: 'order_date_year' },
      { id: 'hier:1', name: 'Calendar: Month', zone: 'rows', kind: 'hierarchy_level', bindDimension: 'order_date_month' },
    ];
    const extendedLists = {
      ...lists,
      dimensions: [
        ...lists.dimensions,
        { id: 'd3', name: 'order_date_year', display_name: 'Year', data_type: 'integer', source_type: 'dim' as const },
        { id: 'd4', name: 'order_date_month', display_name: 'Month', data_type: 'integer', source_type: 'dim' as const },
      ],
    };
    const q = buildZoneQuery(items, extendedLists);
    expect(q).not.toBeNull();
    // Coarse-to-fine ordering: year first, then month.
    expect(q!.order).toEqual({ order_date_year: 'asc', order_date_month: 'asc' });
  });
});

// ---------------------------------------------------------------------------
// DR-02 (Bug-10261), TP-04: the dense cross-tab shape is checked before the
// grid is built. The query row limit bounds the sparse input only.
// ---------------------------------------------------------------------------
describe('DR-02 — cross-tab shape preflight', () => {
  const diagonal = (n: number) =>
    Array.from({ length: n }, (_, i) => ({ region: `r${i}`, month: `m${i}`, revenue: i }));

  it('computes the dense footprint from distinct member counts', () => {
    expect(crossTabShape(1_000, 1_000, 1, 1)).toEqual({ rows: 1_000, columns: 1_001, cells: 1_001_000 });
    expect(crossTabShape(50_000, 50_000, 1, 1).columns).toBe(50_001);
  });

  it('refuses 50,000 sparse diagonal records before building the 2.5-billion-cell grid', () => {
    const started = performance.now();
    let caught: unknown;
    try {
      pivotZoneResult(diagonal(50_000), ['region'], ['month'], ['revenue'], {});
    } catch (e) {
      caught = e;
    }
    expect(caught).toBeInstanceOf(CrossTabTooLargeError);
    expect((caught as CrossTabTooLargeError).shape).toEqual({ rows: 50_000, columns: 50_001, cells: 2_500_050_000 });
    // Planning is linear in the input; building the grid would not finish.
    expect(performance.now() - started).toBeLessThan(5_000);
  });

  it('refuses a shape within the column limit whose cell count exceeds the budget', () => {
    expect(() => pivotZoneResult(diagonal(1_000), ['region'], ['month'], ['revenue'], {}))
      .toThrow(CrossTabTooLargeError);
    expect(crossTabShape(1_000, 1_000, 1, 1).columns).toBeLessThanOrEqual(CROSS_TAB_LIMITS.MAX_COLUMNS);
  });

  it('still builds a bounded cross-tab with keys and values intact (control)', () => {
    const data = [
      { region: 'EU', month: 'Jan', revenue: 10 },
      { region: 'EU', month: 'Feb', revenue: 20 },
      { region: 'US', month: 'Jan', revenue: 30 },
    ];
    const { headers, rows } = pivotZoneResult(data, ['region'], ['month'], ['revenue'], {});
    expect(headers).toEqual(['region', 'Feb', 'Jan']);
    expect(rows).toEqual([['EU', 20, 10], ['US', '', 30]]);
  });

  it('a flat layout of the same 50,000 records is not limited by the cross-tab budget (control)', () => {
    const { rows } = pivotZoneResult(diagonal(50_000), ['region', 'month'], [], ['revenue'], {});
    expect(rows).toHaveLength(50_000);
  });
});

it('orders sparse column members in PostgreSQL order independently of the first row group', () => {
  const numericRows = [
    { region: 'A', month: 10, amount: 3 },
    { region: 'B', month: null, amount: 1 },
    { region: 'C', month: -2, amount: 5 },
    { region: 'D', month: 2, amount: 7 },
  ];
  const labels = { nullLabel: '(null)', emptyLabel: '(empty)' };
  const numericPivot = (direction: string) => pivotZoneResult(
    numericRows, ['region'], ['month'], ['amount'], {}, labels, { month: direction },
  );
  expect(numericPivot('asc').headers).toEqual(['region', '-2', '2', '10', '(null)']);
  expect(numericPivot('asc').rows).toEqual([
    ['A', '', '', 3, ''],
    ['B', '', '', '', 1],
    ['C', 5, '', '', ''],
    ['D', '', 7, '', ''],
  ]);
  expect(numericPivot('desc').headers).toEqual(['region', '(null)', '10', '2', '-2']);
  expect(numericPivot('desc').rows).toEqual([
    ['A', '', 3, '', ''],
    ['B', 1, '', '', ''],
    ['C', '', '', '', 5],
    ['D', '', '', 7, ''],
  ]);

  const textRows = [
    { region: 'A', code: '1.2', amount: 1 },
    { region: 'A', code: '1.10', amount: 2 },
    { region: 'A', code: '1', amount: 3 },
    { region: 'A', code: '01', amount: 4 },
    { region: 'A', code: '', amount: 5 },
    { region: 'A', code: null, amount: 6 },
  ];
  const textPivot = (direction: string) => pivotZoneResult(
    textRows, ['region'], ['code'], ['amount'], {}, labels, { code: direction },
  );
  expect(textPivot('asc').headers).toEqual(['region', '(empty)', '01', '1', '1.10', '1.2', '(null)']);
  expect(textPivot('desc').headers).toEqual(['region', '(null)', '1.2', '1.10', '1', '01', '(empty)']);

  const multiAxis = [
    { region: 'A', year: 2026, quarter: 'Q1', amount: 1 },
    { region: 'A', year: 2025, quarter: 'Q1', amount: 2 },
    { region: 'A', year: 2025, quarter: 'Q4', amount: 3 },
  ];
  expect(
    pivotZoneResult(
      multiAxis, ['region'], ['year', 'quarter'], ['amount'], {}, undefined, { year: 'asc', quarter: 'desc' },
    ).headers,
  ).toEqual(['region', '2025 / Q4', '2025 / Q1', '2026 / Q1']);
});

it('orders exact large integer column members numerically from the declared type and keeps text lexicographic', () => {
  const labels = { nullLabel: '(null)', emptyLabel: '(empty)' };
  const numericRows = [
    { region: 'A', sequence: 2, amount: 20 },
    { region: 'A', sequence: '9007199254740993', amount: 90 },
    { region: 'A', sequence: '10000000000000000', amount: 100 },
    { region: 'A', sequence: null, amount: 1 },
  ];
  const numericPivot = (direction: string) => pivotZoneResult(
    numericRows, ['region'], ['sequence'], ['amount'], {}, labels, { sequence: direction },
    { sequence: 'BIGINT' },
  );
  expect(numericPivot('asc').headers).toEqual([
    'region', '2', '9007199254740993', '10000000000000000', '(null)',
  ]);
  expect(numericPivot('asc').rows).toEqual([['A', 20, 90, 100, 1]]);
  expect(numericPivot('desc').headers).toEqual([
    'region', '(null)', '10000000000000000', '9007199254740993', '2',
  ]);
  expect(numericPivot('desc').rows).toEqual([['A', 1, 100, 90, 20]]);

  const textRows = [
    { region: 'A', code: '2', amount: 20 },
    { region: 'A', code: '9007199254740993', amount: 90 },
    { region: 'A', code: '10000000000000000', amount: 100 },
    { region: 'A', code: null, amount: 1 },
  ];
  const textPivot = (direction: string) => pivotZoneResult(
    textRows, ['region'], ['code'], ['amount'], {}, labels, { code: direction },
    { code: 'text' },
  );
  expect(textPivot('asc').headers).toEqual([
    'region', '10000000000000000', '2', '9007199254740993', '(null)',
  ]);
  expect(textPivot('asc').rows).toEqual([['A', 100, 20, 90, 1]]);
  expect(textPivot('desc').headers).toEqual([
    'region', '(null)', '9007199254740993', '2', '10000000000000000',
  ]);
  expect(textPivot('desc').rows).toEqual([['A', 1, 90, 20, 100]]);
});
