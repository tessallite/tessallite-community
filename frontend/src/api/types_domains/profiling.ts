import type { SavingFigure, WindowSavings } from "./aggregates_pockets";

// ---------------------------------------------------------------------------
// Cost / ROI Advisor
// ---------------------------------------------------------------------------
export interface AggregateROI {
  aggregate_id: string;
  physical_table_name: string;
  status: string;
  hit_count: number;
  storage_bytes: number | null;
  agg_row_count: number | null;
  /** Measured saving per day at the rate set for the model's source. null when
   *  not serving, no rate is set or no served query has a source run to compare with. */
  estimated_saving_per_day: number | null;
  daily_cost_savings?: WindowSavings | null;
  cost_rate_unit?: string | null;
  /** Hits per MB — a space-utilisation ratio, not dollars. null when the
   *  aggregate is not serving or its storage is unmeasured. */
  storage_efficiency: number | null;
  /** Legacy alias of storage_efficiency, retained for backward compatibility. */
  roi_score: number | null;
}

export interface ROISummaryItem {
  model_id: string;
  model_name: string;
  aggregate_count: number;
  total_hit_count: number;
  /** null when any retained table has unmeasured storage. */
  total_storage_bytes: number | null;
  /** Highest measured daily saving among serving aggregates only. */
  top_estimated_saving_per_day: number | null;
  top_pre_build_saving?: SavingFigure | null;
  /** null when no serving aggregate's storage is measured. */
  top_roi_score: number | null;
}

// ---------------------------------------------------------------------------
// Table Profiling
// ---------------------------------------------------------------------------
export interface ProfiledColumn {
  column_name: string;
  data_type: string;
  is_nullable: boolean;
  /** PRIMARY KEY membership from the source catalogue (Bug-8618). */
  is_primary_key?: boolean;
  /** FOREIGN KEY membership from the source catalogue (Bug-10643); absent when unknown. */
  is_foreign_key?: boolean;
  approx_distinct: number | null;
  /** Exact decimal string when approx_distinct exceeds the JS safe-integer range. */
  approx_distinct_str?: string | null;
  /** Present when the source cannot compute a distinct count for this column. */
  cardinality_skip_reason?: string;
  cardinality_ratio: number | null;
  /** Suggested from type, declared keys and cardinality; the modeller confirms it. */
  suggested_role: "measure" | "dimension" | "time_dimension" | "ignore";
  /** Always "sum" from profiling (Bug-10643); the modeller confirms or changes it. */
  suggested_agg: string | null;
}
export interface ProfiledTable {
  /** Qualifier of the profiled relation; null for a session-relative registered name. */
  schema: string | null;
  table: string;
  /** Set when a registered model table was profiled; results match by this id. */
  model_table_id?: string;
  /**
   * F-014-13: the `/profile` endpoint only ever emits `fact`, `dim_aggregate`,
   * or `dim_detail` (see `_classify_table`). `unclassified` and `calendar` are
   * retained in the union so this type stays assignable to the shared
   * `table_type` vocabulary used by the SourcesPanel edit/guard logic
   * (e.g. the `classification !== "unclassified"` guard); they are never
   * produced by profiling itself.
   */
  classification: "fact" | "dim_aggregate" | "dim_detail" | "unclassified" | "calendar";
  row_count: number | null;
  /** Exact decimal string when row_count exceeds the JS safe-integer range. */
  row_count_str?: string | null;
  /**
   * False when the source connector could not return per-column distinct counts
   * for this table, so cardinality-based auto-classify signals were skipped and
   * the suggestions are weaker. Surfaced as a degradation note in the wizard.
   */
  cardinality_available?: boolean;
  columns: ProfiledColumn[];
}
