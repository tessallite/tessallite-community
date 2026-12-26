/**
 * Report Builder zone -> SemanticQuery translation.
 *
 * Pure, side-effect-free so the binding contract is unit-testable against the
 * payloads the query-router actually accepts. Extracted as part of F-025-11:
 * named-set and hierarchy-level zone items are NOT bindable by their UUID
 * token, so each carries a pre-resolved `bindDimension` (and, for named sets,
 * fixed member keys or a live list reference). This builder turns those into bindable dimension/axis
 * placements plus `in` filters over the member keys.
 */
import type { ZoneItem } from '../components/ReportBuilder/ZoneMappingGrid';
import type { SemanticQuery, Measure, MeasurePredicate, Dimension, NamedSet, NamedSetPreviewResponse, Kpi, ExecuteResponse } from '../types/tessallite';
import { isIntegralNumericType, toWorksheetValue, type WorksheetValue } from './dataTypes';
import { distinctMemberCells, distinctPivotMemberCaptions, pivotMemberCell, pivotMemberKey, type PivotMemberLabels } from './pivotMembers';
import type { DrillResultColumn } from './drillMetadata';

export class ReportQueryError extends Error {}

export interface ZoneResolutionLists {
  measures?: Measure[];
  dimensions?: Dimension[];
}

export interface NamedSetZoneGate {
  /** True when the set can be safely bound to the zone as an exact `in` filter. */
  safe: boolean;
  /** True when the preview truncated the membership (more keys than were returned). */
  truncated: boolean;
  /** True when the set's membership is dynamic (top-N / filtered) and requires live resolution. */
  dynamic: boolean;
  /** Reason code for the caller; 'ok' when safe. */
  reason: 'ok' | 'truncated' | 'truncated_dynamic' | 'incomplete_keys';
}

export function evaluateNamedSetZoneGate(
  ns: Pick<NamedSet, 'list_type'>,
  preview: Pick<NamedSetPreviewResponse, 'truncated'> & Partial<Pick<NamedSetPreviewResponse, 'items' | 'total_count'>>,
): NamedSetZoneGate {
  const truncated = preview.truncated === true || (preview.items !== undefined
    && preview.total_count !== undefined && preview.items.length !== preview.total_count);
  // The zone's IN-list cannot represent SQL NULL. Refuse the whole
  // membership rather than silently binding only its non-NULL members.
  const incompleteKeys = preview.items?.some(item => item.key == null) ?? false;
  // Only an explicitly fixed membership can be persisted as keys.
  const dynamic = ns.list_type !== 'fixed' && ns.list_type !== 'sql_fixed';

  let reason: NamedSetZoneGate['reason'] = 'ok';
  if (truncated && dynamic) reason = 'truncated_dynamic';
  else if (truncated) reason = 'truncated';
  else if (incompleteKeys) reason = 'incomplete_keys';

  return { safe: !truncated && !incompleteKeys, truncated, dynamic, reason };
}

/** An Advanced MDX list has no declared dimension: the gateway names it with the evaluated members. */
export function resolveNamedSetDimension(
  ns: Pick<NamedSet, 'bind_dimension'> & Partial<Pick<NamedSet, 'list_type'>>,
  preview?: Pick<NamedSetPreviewResponse, 'bind_dimension'>,
): string | null {
  const bound = ns.list_type === 'advanced_mdx' ? preview?.bind_dimension : ns.bind_dimension;
  return bound?.trim() || null;
}

export interface KpiZoneAddPlan {
  /**
   * 'zone_stage': the KPI's value (and, if distinct, goal) measure can be
   * staged into the pivot "Values" zone for later Table/Chart/Pivot insert.
   * 'route_to_formula': the KPI has no backing measure (a custom/expression
   * KPI -- kpi_type "custom", value_measure_id null) and CANNOT be staged:
   * buildZoneQuery/SemanticQuery only resolve zone items to measure or
   * dimension names, never a KPI expression, and the query-router has no
   * field for one. The caller must fall back to a direct KPI-native insert
   * (e.g. the formula_ref/CUBEKPIMEMBER path) instead of doing nothing.
   */
  kind: 'zone_stage' | 'route_to_formula';
  valueMeasureId?: string;
  goalMeasureId?: string;
  /**
   * Bug-6721: WHY the KPI was rerouted (route_to_formula only), so the
   * post-insert toast can state the true reason -- a genuinely measure-less
   * custom/expression KPI reads very differently to a modeller than a
   * measure-backed KPI whose value measure was deleted or persona-hidden.
   */
  routeReason?: 'no_measure' | 'unresolvable_measure';
}

/**
 * Bug-6701: decide how "Add KPI" (the Report Builder KpiCard "+" action)
 * should behave for a given KPI. Pure so the always-some-action contract is
 * unit-testable without mounting the KPI library / Report Builder tree.
 * Previously the caller checked `kpi.value_measure_id` inline and did
 * NOTHING when it was null -- a guaranteed silent no-op for every
 * custom/expression KPI in the acme-demo seed.
 *
 * Bug-6719: `knownMeasureIds`, when provided, is the set of measures the
 * caller can actually resolve (the loaded, persona-scoped measure list). A
 * KPI whose value measure is NOT in it (deleted measure, or a persona that
 * exposes the KPI but hides its measure) must be treated like a measure-less
 * KPI and routed to the KPI-native formula insert -- staging the dangling
 * UUID would leak it through `resolveZoneItemName`'s id-fallback into the
 * semantic query as a "measure name" and fail as an uninterpretable 422. An
 * unresolvable goal measure is simply not staged (mirroring the caller's
 * existing goal guard).
 */
export function planKpiZoneAdd(
  kpi: Pick<Kpi, 'value_measure_id' | 'goal_measure_id'>,
  knownMeasureIds?: readonly string[],
): KpiZoneAddPlan {
  if (!kpi.value_measure_id) return { kind: 'route_to_formula', routeReason: 'no_measure' };
  if (knownMeasureIds && !knownMeasureIds.includes(kpi.value_measure_id)) {
    return { kind: 'route_to_formula', routeReason: 'unresolvable_measure' };
  }
  const goalMeasureId =
    kpi.goal_measure_id &&
    kpi.goal_measure_id !== kpi.value_measure_id &&
    (!knownMeasureIds || knownMeasureIds.includes(kpi.goal_measure_id))
      ? kpi.goal_measure_id
      : undefined;
  return { kind: 'zone_stage', valueMeasureId: kpi.value_measure_id, goalMeasureId };
}

// Release only the measures no longer needed by another KPI or the analyst.
export function planKpiZoneRemove(items: ZoneItem[], removed: readonly string[]): ZoneItem[] {
  return items.flatMap(item => {
    if (!item.kpiIds?.length) return [item];
    const kpiIds = item.kpiIds.filter(id => !removed.includes(id));
    return kpiIds.length || item.standalone ? [{ ...item, kpiIds }] : [];
  });
}

/**
 * Resolve a single zone item to its bindable technical name.
 * A named-set / hierarchy-level item carries `bindDimension`; a plain field
 * resolves its UUID via the model's measure/dimension lists; anything else
 * falls back to its id (a deployed model name passed through directly).
 */
export function resolveZoneItemName(item: ZoneItem, lists: ZoneResolutionLists): string {
  if (item.bindDimension) return item.bindDimension;
  const m = lists.measures?.find(x => x.id === item.id);
  if (m) return m.name;
  const d = lists.dimensions?.find(x => x.id === item.id);
  if (d) return d.name;
  return item.id;
}

export function isNullOperator(operator: string): boolean {
  return operator === 'is_null' || operator === 'is_not_null';
}

/** List filter text uses commas between values and doubled quotes inside quoted values. */
export function parseFilterValueList(input: string): string[] | null {
  const entry = /\s*(?:"((?:[^"]|"")*)"\s*|([^",\s][^",]*))(,|$)/y;
  const values: string[] = [];
  while (true) {
    const match = entry.exec(input);
    if (!match) return null;
    const [, quoted, unquoted, separator] = match;
    values.push(quoted === undefined ? unquoted.trim() : quoted.replace(/""/g, '"'));
    if (!separator) return values;
  }
}

export function formatFilterValueList(values: readonly string[]): string {
  return values.map(value => (
    !value || /[",]/.test(value) || value !== value.trim()
      ? `"${value.replace(/"/g, '""')}"`
      : value
  )).join(', ');
}

/** Dimension predicates shared by query execution and compatibility context. */
export function buildZoneFilters(
  zoneItems: ZoneItem[], lists: ZoneResolutionLists,
): NonNullable<SemanticQuery['filters']> {
  const resolve = (item: ZoneItem) => resolveZoneItemName(item, lists);
  // A named set carries its own `in` constraint below; it must not also be
  // emitted as a plain filter item (which would double-constrain or, worse,
  // bind its UUID as a `set` operator on a non-existent member).
  const filterItems = zoneItems.filter(i => i.zone === 'filters' && i.kind !== 'named_set');
  const measureIds = new Set((lists.measures || []).map(m => m.id));
  const dimensionFilterItems = filterItems.filter(i => !measureIds.has(i.id));

  // Bug-5289: an unedited filter chip (no operator, no values) must be omitted
  // entirely — emitting `operator: 'set'` with no values is invalid and causes
  // the query-router to reject the request. Null checks need no operand.
  const explicitFilters = dimensionFilterItems
    .filter(f => f.operator && (isNullOperator(f.operator) || f.values?.length))
    .map(f => ({
      dimension: resolve(f),
      operator: f.operator!,
      values: isNullOperator(f.operator!) ? [] : f.values!,
    }));

  const namedSetFilters = zoneItems
    .filter(i => i.kind === 'named_set' && i.bindDimension && (i.liveSet || i.memberKeys?.length))
    .map(i => ({
      dimension: i.bindDimension as string,
      operator: 'in',
      ...(i.liveSet ? { namedSet: { id: i.id, name: i.name } } : { values: i.memberKeys }),
    }));

  return [...explicitFilters, ...namedSetFilters];
}

/**
 * Build the SemanticQuery from the current zone items.
 *
 * - Values -> measures.
 * - Rows + Columns -> dimensions (a named set / level binds via its dimension).
 * - Dimension filter items -> their configured operator/values.
 * - Measure filter items -> structured measure predicates with deployed agg.
 * - Named-set items (any zone) -> an `in` filter over their member keys on the
 *   bound dimension (F-025-11), in addition to any axis placement.
 *
 * Returns null when no measure is selected (the query is not executable).
 */
export function buildMeasureFilters(zoneItems: ZoneItem[], lists: ZoneResolutionLists): MeasurePredicate[] {
  const measureIds = new Set((lists.measures || []).map(m => m.id));
  return zoneItems
    .filter(item => item.zone === 'filters' && item.kind !== 'named_set' && measureIds.has(item.id))
    .filter(item => Boolean(item.operator && (isNullOperator(item.operator) || item.values?.length)))
    .map(item => {
      const measure = lists.measures!.find(candidate => candidate.id === item.id)!;
      return {
        measureId: measure.id,
        operator: item.operator!,
        values: isNullOperator(item.operator!) ? [] : item.values!,
        effectiveAggregation: measure.default_agg || 'sum',
      };
    });
}

export function buildZoneQuery(
  zoneItems: ZoneItem[],
  lists: ZoneResolutionLists,
  // BA-04: an explicit row count is the analyst's own top-N and is sent as a
  // user-requested limit. Omitted, the query-router applies the Excel
  // extraction allowance and reports completeness against it.
  limit?: number,
  // F-025-27: optional sort. `order` maps a resolved technical field name to a
  // direction; the query-router accepts it as order_by ([{field, direction}])
  // with injection-hardened validation. Fields not present in the query's
  // measures/dimensions are dropped so we never ask the backend to sort by an
  // unselected column.
  order?: Record<string, 'asc' | 'desc'>,
): SemanticQuery | null {
  const resolve = (i: ZoneItem) => resolveZoneItemName(i, lists);

  const measures = zoneItems.filter(i => i.zone === 'values').map(resolve);
  const rowDims = zoneItems.filter(i => i.zone === 'rows').map(resolve);
  const colDims = zoneItems.filter(i => i.zone === 'columns').map(resolve);
  const filters = buildZoneFilters(zoneItems, lists);
  // These exact active measure predicates also feed field compatibility, so
  // prospective binding and execution use the same filter contract.
  const measureFilters = buildMeasureFilters(zoneItems, lists).map(filter => ({
    ...filter,
    measureName: lists.measures?.find(m => m.id === filter.measureId)?.name,
  }));

  if (measures.length === 0) return null;

  const selectable = new Set<string>([...measures, ...rowDims, ...colDims]);
  const resolvedOrder = order
    ? Object.fromEntries(
        Object.entries(order).filter(([field]) => selectable.has(field)),
      )
    : undefined;

  // Bug-6739: when no explicit user sort is set, add a deterministic default
  // ORDER BY on dimension columns (coarse to fine, ascending). Without this,
  // tables render in arbitrary result order (e.g. months 9,4,2,10,...).
  // Dimension columns are already in coarse-to-fine order from the zone items
  // (hierarchy levels are added that way by handleAddHierarchyToZone).
  // Measures are NOT ordered (they aggregate, so sort order is meaningless).
  const allDims = [...rowDims, ...colDims];
  let finalOrder: Record<string, 'asc' | 'desc'> | undefined;
  if (resolvedOrder && Object.keys(resolvedOrder).length > 0) {
    finalOrder = resolvedOrder as Record<string, 'asc' | 'desc'>;
  } else if (allDims.length > 0) {
    // Default: all dimensions ascending (natural key order).
    const defaultOrder: Record<string, 'asc' | 'desc'> = {};
    for (const dim of allDims) {
      defaultOrder[dim] = 'asc';
    }
    finalOrder = defaultOrder;
  }

  return {
    measures,
    dimensions: allDims,
    filters: filters.length > 0 ? filters : undefined,
    measureFilters: measureFilters.length > 0 ? measureFilters : undefined,
    order: finalOrder,
    ...(limit !== undefined ? { limit, limitIsUserRequested: true } : {}),
  };
}

/**
 * F-025-15: report which resolved dimension technical names are placed on the
 * Columns axis (as opposed to Rows). The query-router returns a flat grouped
 * result regardless of zone, so the Columns placement only becomes a real
 * cross-tab when the client pivots the flat rows before inserting. This pure
 * helper gives the inserter the row/column split it needs to do that.
 */
export function resolveZoneAxes(
  zoneItems: ZoneItem[],
  lists: ZoneResolutionLists,
): { rowDimNames: string[]; colDimNames: string[] } {
  const resolve = (i: ZoneItem) => resolveZoneItemName(i, lists);
  return {
    rowDimNames: zoneItems.filter(i => i.zone === 'rows').map(resolve),
    colDimNames: zoneItems.filter(i => i.zone === 'columns').map(resolve),
  };
}

export interface LocalPivotFieldMapping {
  rowFields: string[];
  columnFields: string[];
  dataFields: string[];
  filterFields: string[];
}

function resolvedFieldTitle(
  technicalName: string,
  item: ZoneItem,
  kind: 'measure' | 'dimension',
  lists: ZoneResolutionLists,
  annotation?: ExecuteResponse['annotation'],
): string {
  const annotated =
    kind === 'measure'
      ? annotation?.measures?.[technicalName]?.title
      : annotation?.dimensions?.[technicalName]?.title;
  if (annotated) return annotated;

  if (kind === 'measure') {
    const measure = lists.measures?.find(x => x.name === technicalName || x.id === item.id);
    return measure?.display_name || measure?.name || item.name || technicalName;
  }

  const dimension = lists.dimensions?.find(x => x.name === technicalName || x.id === item.id);
  return dimension?.display_name || dimension?.name || item.name || technicalName;
}

function uniqueInOrder(values: string[]): string[] {
  return Array.from(new Set(values));
}

/**
 * Bug-6730: local PivotTables must receive the same zone placement the analyst
 * configured in Report Builder. The inserted source table is flat; Excel then
 * owns the row/column/filter/value layout through this field mapping.
 */
export function buildLocalPivotFieldMapping(
  zoneItems: ZoneItem[],
  lists: ZoneResolutionLists,
  annotation?: ExecuteResponse['annotation'],
): LocalPivotFieldMapping {
  const titleFor = (item: ZoneItem, kind: 'measure' | 'dimension') => {
    const technicalName = resolveZoneItemName(item, lists);
    return resolvedFieldTitle(technicalName, item, kind, lists, annotation);
  };

  return {
    rowFields: uniqueInOrder(zoneItems.filter(i => i.zone === 'rows').map(i => titleFor(i, 'dimension'))),
    columnFields: uniqueInOrder(zoneItems.filter(i => i.zone === 'columns').map(i => titleFor(i, 'dimension'))),
    dataFields: uniqueInOrder(zoneItems.filter(i => i.zone === 'values').map(i => titleFor(i, 'measure'))),
    // BA-03: only dimension slicers become PivotTable report filters; a
    // measure predicate is already applied by the query at its own grain.
    filterFields: uniqueInOrder(dimensionFilterZoneItems(zoneItems, lists).map(i => titleFor(i, 'dimension'))),
  };
}

/**
 * BA-03: filter-zone items that are dimension slicers. A measure in the
 * Filters zone is a predicate over the grouped value (HAVING), never a field
 * Excel can slice by, so it is excluded.
 */
function dimensionFilterZoneItems(zoneItems: ZoneItem[], lists: ZoneResolutionLists): ZoneItem[] {
  const measureIds = new Set((lists.measures || []).map(m => m.id));
  return zoneItems.filter(i => i.zone === 'filters' && !measureIds.has(i.id));
}

export type LocalPivotQueryPlan =
  | { ok: true; query: SemanticQuery }
  | { ok: false; reason: 'measure_filter_grain' };

/**
 * Local PivotTables need filter-zone dimension slicers present as source-table
 * columns so Excel can place them in report filters. The normal table/chart
 * query keeps filters as predicates only; this variant appends those slicer
 * dimensions while preserving predicates and row/column dimensions.
 *
 * BA-03: a measure predicate (`measureFilters`) is evaluated per group of the
 * query's dimensions. Appending a slicer dimension refines that grouping, so
 * "SUM(revenue) > 10000 per city" would silently become "per city and
 * channel" and qualify a different set of rows. When measure predicates are
 * present and the slicers would add a dimension, the local PivotTable is
 * refused; the ordinary table path still answers the report correctly.
 */
export function buildLocalPivotQuery(
  baseQuery: SemanticQuery,
  zoneItems: ZoneItem[],
  lists: ZoneResolutionLists,
): LocalPivotQueryPlan {
  const baseDimensions = baseQuery.dimensions || [];
  const filterDimensions = dimensionFilterZoneItems(zoneItems, lists)
    .map(i => resolveZoneItemName(i, lists));
  const dimensions = uniqueInOrder([...baseDimensions, ...filterDimensions]);

  if (baseQuery.measureFilters?.length && dimensions.length > baseDimensions.length) {
    return { ok: false, reason: 'measure_filter_grain' };
  }

  return { ok: true, query: { ...baseQuery, dimensions } };
}

export function isMeasureSafeForLocalPivot(measure: Pick<Measure, 'is_additive'>): boolean {
  return measure.is_additive === true;
}

export function unsafeLocalPivotMeasures(
  zoneItems: ZoneItem[], measures: Measure[] | undefined,
): Pick<Measure, 'name' | 'display_name'>[] {
  const fields = new Map(zoneItems.filter(item => item.zone === 'values').map(item => [item.id, item.name]));
  return [...fields].flatMap<Pick<Measure, 'name' | 'display_name'>>(([id, name]) => {
    const measure = measures?.find(m => m.id === id);
    if (!measure) return [{ name, display_name: name }];
    return isMeasureSafeForLocalPivot(measure) ? [] : [measure];
  });
}

/**
 * Bug-10388: the Ask result's local PivotTable value fields are result columns.
 * They resolve to catalogue measures through the turn's citations and then pass
 * the same gate as the Report Builder. A field that cannot be resolved is not
 * inserted either, but it is not called non-additive (Bug-19617).
 */
export function checkResultLocalPivotFields(
  dataFields: string[],
  citations: Array<{ kind: string; name: string; id?: string }> | null | undefined,
  measures: Measure[],
): { nonAdditive: string[]; unconfirmed: string[] } {
  const idByName = new Map(
    (citations ?? [])
      .filter(c => c.kind === 'measure' && c.id)
      .map(c => [c.name, c.id as string] as const),
  );
  const measureOf = (field: string) => measures.find(m => m.id === idByName.get(field));
  return {
    nonAdditive: dataFields.filter(field => {
      const measure = measureOf(field);
      return measure !== undefined && !isMeasureSafeForLocalPivot(measure);
    }),
    unconfirmed: dataFields.filter(field => !measureOf(field)),
  };
}

export interface PivotedTable {
  headers: string[];
  rows: WorksheetValue[][];
  /**
   * Role and originating field of each column, aligned with `headers`. A
   * cross-tab column is the measure it was allocated for; its member caption
   * only names the column.
   */
  columns: Required<DrillResultColumn>[];
}

/**
 * F-025-15: reshape a flat grouped result into a cross-tab when one or more
 * dimensions are on the Columns axis.
 *
 * Input is the raw `/plugin/execute` rows (records keyed by technical column
 * name) plus the row-dim / column-dim / measure key lists and a title map for
 * friendly headers. Output is `{ headers, rows, columns }` where:
 *  - the leftmost columns are the row dimensions (one column each), and
 *  - each subsequent column is a (column-member-combo × measure) pair, e.g.
 *    "Q1 — Revenue", "Q2 — Revenue", so periods sit side by side as the
 *    period-comparison template promises;
 *  - `columns` names each column's role and the field it carries.
 *
 * Without column dims the result is flat (row dims first, then measures).
 * If member labels are supplied, each row-dimension column uses distinct
 * worksheet values for distinct members, flat or cross-tab.
 * Missing cells are rendered as an empty string. Column tuples sort independently of row groups.
 */
export class DuplicatePivotCoordinateError extends Error {
  constructor() {
    super('Cross-tab source contains more than one row for the same row/column member combination');
    this.name = 'DuplicatePivotCoordinateError';
  }
}

/**
 * DR-02 (Bug-10261): bounds for the dense grid a cross-tab expands into. The
 * query row limit bounds the SPARSE input; the output is
 * rows x (row dims + column members x measures), which can be orders of
 * magnitude larger. `MAX_COLUMNS` is Excel's worksheet width (16,384 columns,
 * XFD). `MAX_CELLS` keeps the pane's in-memory grid and the worksheet write
 * within what the add-in can build and write while staying responsive; a flat
 * table at the 50,000-row plugin limit is well inside it.
 */
export const CROSS_TAB_LIMITS = { MAX_COLUMNS: 16_384, MAX_CELLS: 1_000_000 } as const;

/** Output shape of a cross-tab, known before any grid is built. */
export interface CrossTabShape {
  rows: number;
  columns: number;
  cells: number;
}

export class CrossTabTooLargeError extends Error {
  constructor(readonly shape: CrossTabShape) {
    super(`Cross-tab would need ${shape.rows} rows x ${shape.columns} columns (${shape.cells} cells)`);
    this.name = 'CrossTabTooLargeError';
  }
}

/** Dense output shape from distinct member counts; no grid is allocated. */
export function crossTabShape(
  distinctRowKeys: number,
  distinctColumnKeys: number,
  rowDimCount: number,
  measureCount: number,
): CrossTabShape {
  const columns = rowDimCount + distinctColumnKeys * measureCount;
  return { rows: distinctRowKeys, columns, cells: distinctRowKeys * columns };
}

function columnMemberTypeRank(value: unknown): number {
  if (typeof value === 'boolean') return 0;
  if (typeof value === 'number') return 1;
  if (typeof value === 'string') return 2;
  return 3;
}

function exactIntegerValue(value: unknown): bigint | null {
  if (typeof value === 'number') {
    return Number.isFinite(value) && Number.isInteger(value) ? BigInt(value) : null;
  }
  if (typeof value !== 'string') return null;
  const text = value.trim();
  if (!/^[+-]?\d+$/.test(text)) return null;
  return BigInt(text.startsWith('+') ? text.slice(1) : text);
}

function compareColumnMember(x: unknown, y: unknown, declaredType?: string): number {
  const xNull = x === null || x === undefined;
  const yNull = y === null || y === undefined;
  if (xNull || yNull) {
    if (xNull && yNull) return x === y ? 0 : x === null ? -1 : 1;
    // PostgreSQL ASC places NULL last (so DESC places NULL first).
    return xNull ? 1 : -1;
  }
  if (isIntegralNumericType(declaredType)) {
    const xi = exactIntegerValue(x);
    const yi = exactIntegerValue(y);
    if (xi !== null && yi !== null && xi !== yi) return xi < yi ? -1 : 1;
  }
  const rx = columnMemberTypeRank(x);
  const ry = columnMemberTypeRank(y);
  if (rx !== ry) return rx - ry;
  if (typeof x === 'number' && typeof y === 'number') {
    const xNan = Number.isNaN(x);
    const yNan = Number.isNaN(y);
    if (xNan || yNan) return xNan === yNan ? 0 : xNan ? 1 : -1;
    return x < y ? -1 : x > y ? 1 : 0;
  }
  if (typeof x === 'boolean' && typeof y === 'boolean') {
    return Number(x) - Number(y);
  }
  const tx = x instanceof Date ? x.toISOString() : String(x);
  const ty = y instanceof Date ? y.toISOString() : String(y);
  return tx < ty ? -1 : tx > ty ? 1 : 0;
}

export function pivotZoneResult(
  data: Record<string, unknown>[],
  rowDimKeys: string[],
  colDimKeys: string[],
  measureKeys: string[],
  titles: Record<string, string>,
  labels?: PivotMemberLabels,
  order?: Record<string, string>,
  dimensionTypes?: Record<string, string | undefined>,
): PivotedTable {
  const title = (k: string) => titles[k] ?? k;
  const memberCells = labels && rowDimKeys.map(key => distinctMemberCells(data.map(row => row[key]), labels));
  const rowMemberCells = (row: Record<string, unknown>) => rowDimKeys.map((key, index) =>
    memberCells ? memberCells[index](row[key]) : toWorksheetValue(row[key]));

  const rowDimColumns = rowDimKeys.map(key => ({ key, role: 'dimension' as const }));
  if (colDimKeys.length === 0) {
    return {
      headers: [...rowDimKeys, ...measureKeys].map(title),
      rows: data.map(row => [
        ...rowMemberCells(row),
        ...measureKeys.map(key => toWorksheetValue(row[key])),
      ]),
      columns: [...rowDimColumns, ...measureKeys.map(key => ({ key, role: 'measure' as const }))],
    };
  }

  const rowKeyOf = (r: Record<string, unknown>) => pivotMemberKey(rowDimKeys.map(k => r[k]));
  const colLabelOf = (r: Record<string, unknown>) =>
    colDimKeys.map(k => String(pivotMemberCell(r[k], labels ?? {}))).join(' / ');

  // Keep the server order for row groups, including ranked results.
  const rowOrder: string[] = [];
  const rowSeen = new Map<string, Record<string, unknown>>();
  const colOrder: string[] = [];
  const colSeen = new Map<string, Record<string, unknown>>();
  const colLabels = new Map<string, string>();
  // value lookup: rowKey -> colKey -> measureKey -> value
  const values = new Map<string, Map<string, Record<string, unknown>>>();

  for (const r of data) {
    const rk = rowKeyOf(r);
    if (!rowSeen.has(rk)) { rowSeen.set(rk, r); rowOrder.push(rk); }
    const ck = pivotMemberKey(colDimKeys.map(k => r[k]));
    if (!colSeen.has(ck)) { colSeen.set(ck, r); colOrder.push(ck); colLabels.set(ck, colLabelOf(r)); }
    if (!values.has(rk)) values.set(rk, new Map());
    const byCol = values.get(rk)!;
    // BA-02: a grouped result has exactly one row per (row, column) coordinate.
    // A second row for the same coordinate means the grouping and the axes
    // disagree; overwriting would keep whichever row came last and silently
    // drop the other group's value.
    if (byCol.has(ck)) throw new DuplicatePivotCoordinateError();
    byCol.set(ck, r);
  }

  // DR-02 (Bug-10261): the pass above is linear in the input. The dense grid
  // below is not, so refuse an unrepresentable or oversized shape before
  // building it. Members are never trimmed: a partial cross-tab would be a
  // different answer.
  const shape = crossTabShape(rowOrder.length, colOrder.length, rowDimKeys.length, measureKeys.length);
  if (shape.columns > CROSS_TAB_LIMITS.MAX_COLUMNS || shape.cells > CROSS_TAB_LIMITS.MAX_CELLS) {
    throw new CrossTabTooLargeError(shape);
  }

  colOrder.sort((left, right) => {
    const a = colSeen.get(left)!;
    const b = colSeen.get(right)!;
    for (const key of colDimKeys) {
      const cmp = compareColumnMember(a[key], b[key], dimensionTypes?.[key]);
      if (cmp !== 0) return order?.[key]?.toLowerCase() === 'desc' ? -cmp : cmp;
    }
    return left < right ? -1 : left > right ? 1 : 0;
  });

  // Headers: row-dim titles, then one column per (colMember × measure). Each
  // header is allocated from its typed member identity so NULL, empty text,
  // literal lookalikes and colliding tuples keep distinct captions; the
  // row-dim titles sort first and keep theirs.
  const proposed = new Map<string, string>(rowDimKeys.map((k, i) => [`0${JSON.stringify([i])}`, title(k)]));
  const memberHeaderKey = (ck: string, mi: number) => `1${JSON.stringify([ck, mi])}`;
  for (const ck of colOrder) {
    const label = colLabels.get(ck)!;
    measureKeys.forEach((mk, mi) => {
      // When there is a single measure, drop the redundant measure suffix.
      proposed.set(memberHeaderKey(ck, mi), measureKeys.length > 1 ? `${label} — ${title(mk)}` : label);
    });
  }
  const captions = distinctPivotMemberCaptions(proposed);
  const headers: string[] = rowDimKeys.map((_, i) => captions.get(`0${JSON.stringify([i])}`)!);
  const columns: Required<DrillResultColumn>[] = [...rowDimColumns];
  for (const ck of colOrder) {
    measureKeys.forEach((key, mi) => {
      headers.push(captions.get(memberHeaderKey(ck, mi))!);
      columns.push({ key, role: 'measure' });
    });
  }

  const rows = rowOrder.map(rk => {
    const out = rowMemberCells(rowSeen.get(rk)!);
    const byCol = values.get(rk)!;
    for (const ck of colOrder) {
      const src = byCol.get(ck);
      for (const mk of measureKeys) {
        out.push(src ? toWorksheetValue(src[mk]) : '');
      }
    }
    return out;
  });

  return { headers, rows, columns };
}
