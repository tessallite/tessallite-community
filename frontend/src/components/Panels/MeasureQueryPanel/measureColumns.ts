/**
 * Measure-selection model for the pivot panel.
 *
 * A pivot can show the same underlying measure under several aggregate
 * functions (e.g. Revenue as SUM, AVG and MAX) plus a built-in record count.
 * Each selection is expanded into a "column measure": a synthetic ``Measure``
 * whose ``name`` is a unique SELECT alias so the existing pivot / totals / grid
 * code (all keyed by ``measure.name``) keeps working without change.
 */
import type { Measure, MeasureFormatToken } from "../../../api/types";
import { isCalculatedMeasure } from "@tessallite/shared-ui/utils/measureKind";

export const RECORD_COUNT_ID = "__record_count__";
export const RECORD_COUNT_NAME = "__record_count__";

export type Translate = (key: string, params?: Record<string, string>) => string;

/** An empty aggregation uses the model's definition. Selection order matters. */
export type MeasureSel = { measureId: string; agg: string };

/** A synthetic measure representing one selection, rendered as one column. */
export type PivotColumnMeasure = Measure & {
  _alias: string;       // unique SELECT alias === overridden ``name``
  _agg: string;         // explicit aggregate function (upper-case), or empty
  _baseName: string;    // underlying source column name (for SQL)
  _measureId: string;   // underlying measure id (for drill / format)
  _scratchpad?: boolean;
  _recordCount?: boolean;
};

/** Aggregate functions a user can pick for a standard measure. */
export const AGG_OPTIONS = ["SUM", "AVG", "MIN", "MAX", "COUNT", "COUNT_DISTINCT"] as const;
export type AggOption = (typeof AGG_OPTIONS)[number];

/**
 * A calculated measure written over aggregates has one value at each grain:
 * the query router answers it with the measure's own value whatever function
 * is asked. Only a per-row calculation can be summarised by a chosen function.
 */
export function aggregationFixedByModel(measure: Measure): boolean {
  return isCalculatedMeasure(measure) && !(measure as { _scratchpad?: boolean })._scratchpad
    && measure.calc_agg_mode !== "per_row_then_aggregate";
}

export function selectedAggregation(selection: MeasureSel, measure: Measure): string {
  if (measure.id === RECORD_COUNT_ID) return "COUNT";
  const agg = (selection.agg || "").toUpperCase();
  const defaultAgg = (measure.default_agg || "SUM").toUpperCase();
  if ((measure as { _scratchpad?: boolean })._scratchpad) return agg || defaultAgg;
  if (aggregationFixedByModel(measure)) return "";
  // Only a dropdown function overrides the model's calculation. Any other saved
  // token (a copied percentile default such as P50) is not a SQL function.
  return AGG_OPTIONS.some(option => option === agg) ? agg : "";
}

/** The old picker saved defaults and user choices together. Recovery waits for all definitions. */
export function recoverLegacySelections(
  selections: MeasureSel[],
  measures: Measure[],
  balancesOnly = false,
): { selections: MeasureSel[]; choices: { index: number; measure: Measure; agg: string }[] } | null {
  const byId = new Map(measures.map(measure => [measure.id, measure]));
  const choices: { index: number; measure: Measure; agg: string }[] = [];
  const recovered: MeasureSel[] = [];
  for (const [index, selection] of selections.entries()) {
    const measure = byId.get(selection.measureId);
    if (!measure) return null;
    if (!selection.agg || measure.id === RECORD_COUNT_ID || (measure as Partial<PivotColumnMeasure>)._scratchpad) {
      recovered.push(selection);
      continue;
    }
    if (aggregationFixedByModel(measure)) {
      recovered.push({ ...selection, agg: "" });
      continue;
    }
    const agg = selection.agg.toUpperCase();
    const offered = AGG_OPTIONS.some(option => option === agg);
    // Old override maps expressed explicit choices for ordinary measures.
    // A balance can keep a manual choice distinct from its saved default.
    if (measure.semi_additive_behavior
      ? offered && agg !== (measure.default_agg || "SUM").toUpperCase()
      : balancesOnly) {
      recovered.push(selection);
      continue;
    }
    if (offered) choices.push({ index, measure, agg });
    recovered.push({ ...selection, agg: "" });
  }
  return { selections: recovered, choices };
}

/** Build the localized synthetic "Record Count" measure (COUNT(*)). */
export function recordCountMeasure(t: Translate): Measure {
  return {
    id: RECORD_COUNT_ID,
    name: RECORD_COUNT_NAME,
    display_name: t("pickerBar.recordCount"),
    description: null,
    source_column_id: null,
    source_column_name: null,
    source_table_id: null,
    user_defined_attribute_id: null,
    user_defined_attribute_name: null,
    measure_type: "standard",
    expression: null,
    default_agg: "count",
    data_type: "integer",
    format: "integer",
    is_additive: true,
    redundant_partner: null,
  };
}

function aggLabel(t: Translate, agg: string): string {
  return t(`pivot.agg.${agg.toLowerCase()}`);
}

/**
 * Deterministic, unique SELECT alias for a selection. The occurrence index keeps
 * aliases unique even when the same (measure, agg) pair is added twice.
 */
export function columnAlias(baseName: string, agg: string, idx: number): string {
  return `${baseName}__${agg.toLowerCase()}__${idx}`;
}

/**
 * Expand ordered selections into column measures. ``baseMeasures`` must already
 * include the synthetic record-count measure when it is selectable.
 */
export function buildColumnMeasures(
  selections: MeasureSel[],
  baseMeasures: Measure[],
  t: Translate,
  historicalSort?: "v2" | "v3",
  formats?: ReadonlyMap<MeasureSel, MeasureFormatToken | null>,
): PivotColumnMeasure[] {
  const byId = new Map(baseMeasures.map((m) => [m.id, m]));
  const columns: PivotColumnMeasure[] = [];
  selections.forEach((sel, idx) => {
    const base = byId.get(sel.measureId);
    if (!base) return;
    const isRecordCount = base.id === RECORD_COUNT_ID;
    const isScratchpad = (base as { _scratchpad?: boolean })._scratchpad === true;
    // Version 3 already distinguished As defined from an explicit default.
    // Preserve the decoded override only to locate the original sorted column.
    const agg = historicalSort === "v2"
      ? (isRecordCount ? "COUNT" : sel.agg || base.default_agg || "SUM").toUpperCase()
      : historicalSort === "v3" && aggregationFixedByModel(base)
        ? sel.agg
        : selectedAggregation(sel, base);
    const alias = columnAlias(base.name, agg || "as_defined", idx);
    const name = base.display_name || base.name;
    const display = agg && !isRecordCount
      ? t("pivot.measureWithAgg", { name, agg: aggLabel(t, agg) })
      : name;
    columns.push({
      ...base,
      ...(formats?.has(sel) ? { format: formats.get(sel) ?? null, format_presentation: null } : {}),
      name: alias,
      display_name: display,
      _alias: alias,
      _agg: agg,
      _baseName: base.name,
      _measureId: base.id,
      _scratchpad: isScratchpad,
      _recordCount: isRecordCount,
    });
  });
  return columns;
}
