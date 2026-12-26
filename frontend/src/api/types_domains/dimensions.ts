// ---------------------------------------------------------------------------
// Dimensions / Measures
// ---------------------------------------------------------------------------
import type { MeasureType } from "@tessallite/shared-ui/utils/measureKind";
import type { MeasureWarning } from "./sources_schema";
export interface DimensionCreate {
  name: string;
  display_name?: string;
  description?: string | null;
  display_folder?: string | null;
  source_table_id?: string;
  source_column_name?: string;
  data_type?: string;
  user_defined_attribute_id?: string;
  is_time_dim?: boolean;
  time_grain?: string;
  calc_expression?: string | null;
}
export interface ModelAlert {
  id: string;
  model_id: string;
  severity: "info" | "warning" | "error" | "critical";
  category: string;
  title: string;
  detail: string | null;
  related_object_type: string | null;
  related_object_id: string | null;
  first_seen_at: string;
  last_seen_at: string;
  occurrence_count: number;
  resolved_at: string | null;
  dismissed_at: string | null;
  dismissed_by: string | null;
}
export interface ModelAlertCount {
  total: number;
  /** Count under the same filters as the list endpoint (drives pagination). */
  filtered_total?: number;
  by_severity: Record<string, number>;
}
export interface ModelRevalidationReport {
  invalid_dimension_count: number;
  invalid_measure_count: number;
  /** Aggregates disabled for not fitting the model. Information only: never part of model validity. */
  invalid_aggregate_count: number;
  invalid_fact_group_count?: number;
  /** Shared calculations of the model that are not composite measures and cannot be computed. */
  invalid_shared_calculation_count?: number;
  newly_valid_dimension_count: number;
  newly_valid_measure_count: number;
  newly_valid_aggregate_count: number;
  unresolved_hierarchy_issue_count: number;
  failed_pocket_count: number;
  unacknowledged_schema_drift_count: number;
  latest_recorded_schema_drift_at: string | null;
  /** True when every selected table was checked against its current source binding. */
  live_source_checked: boolean;
  /** Tables with a current source answer, present or absent. */
  source_tables_checked?: number;
  /** Selected tables without a current source answer. */
  source_tables_not_checked?: number;
  measure_warnings?: MeasureWarning[];
  /** Measures whose default date dimension is missing or no longer valid. */
  default_date_findings?: DefaultDateFinding[];
}
export interface DefaultDateFinding {
  measure_id: string;
  measure_name: string;
  reason: string;
}
export interface RedundantPartner {
  partner_column_name: string;
  partner_table_name: string;
  partner_physical_table: string;
  join_type: string;
  reason: string;
}

export interface Dimension {
  id: string;
  name: string;
  display_name: string;
  description?: string | null;
  display_folder?: string | null;
  is_hidden?: boolean;
  source_column_id: string | null;
  source_column_name: string | null;
  data_type?: string | null;
  source_table_id: string | null;
  source_table_alias: string | null;
  source_table_display_name: string | null;
  user_defined_attribute_id: string | null;
  user_defined_attribute_name: string | null;
  is_time_dim: boolean;
  time_grain: string | null;
  calc_expression?: string | null;
  calc_expression_tables?: string[] | null;
  is_invalid?: boolean;
  invalid_reason?: string | null;
  redundant_partner: RedundantPartner | null;
  high_cardinality?: boolean | null;
}
export type MeasureFormatToken =
  | "currency"
  | "percent"
  | "percent_2dp"
  | "integer"
  | "decimal_2dp"
  | "decimal_0"
  | "decimal_1"
  | "decimal_3"
  | "decimal_4"
  | "decimal_5"
  | "decimal_6";

export interface MeasureFormatSection {
  prefix: string;
  suffix: string;
  percent_suffix: string | null;
  decimal_places: number | null;
  group_digits: boolean;
  show_leading_zero: boolean;
  scale: number;
}

// #10: "by_account" is not a supported behaviour (removed from
// VALID_SEMI_ADDITIVE_BEHAVIORS). It cannot be authored; the account-column
// field (semi_additive_account_column_id) is retained on the request/response
// types only for reading pre-existing data.
export type SemiAdditiveBehavior =
  | "last_non_empty"
  | "first_non_empty"
  | "avg_of_children"
  | "min"
  | "max";

/** Lane 4: a composite measure's typed expression over its operands. */
export type CompositeExprNode =
  | { const: number | string | boolean }
  | { ref: { operand_id: string; measure_id: string } }
  | { op: string; args: CompositeExprNode[] };

export interface CompositeOperand {
  id: string;
  model_id: string;
  measure_id: string;
  fact_group_id?: string | null;
}

export interface CompositeProgram {
  operands: CompositeOperand[];
  combine: CompositeExprNode;
}

export interface MeasureCreate {
  name: string;
  display_name?: string;
  description?: string | null;
  display_folder?: string | null;
  is_hidden?: boolean;
  source_table_id?: string;
  source_column_name?: string;
  user_defined_attribute_id?: string;
  /** Derivation only: plain ("standard"), calculated or composite. */
  measure_type?: MeasureType;
  expression?: string;
  calc_agg_mode?: "expression_as_written" | "per_row_then_aggregate";
  default_agg: "sum" | "avg" | "count" | "count_distinct" | "min" | "max";
  data_type?: string;
  format?: string | null;
  is_additive?: boolean;
  semi_additive_behavior?: SemiAdditiveBehavior | null;
  semi_additive_account_column_id?: string | null;
  variant_kind?: string | null;
  variant_of_measure_id?: string | null;
  variant_n?: number | null;
  calendar_model_table_id?: string | null;
  hierarchy_id?: string | null;
  date_dimension_column_id?: string | null;
  /** Default date dimension when it is a user-defined attribute of type date. */
  date_dimension_uda_id?: string | null;
  cross_model_source_model_id?: string | null;
  cross_model_source_measure_id?: string | null;
  /** Lane 4: required when measure_type is "composite". */
  composite_program?: CompositeProgram | null;
}
export interface Measure {
  id: string;
  name: string;
  display_name: string;
  description?: string | null;
  display_folder?: string | null;
  is_hidden?: boolean;
  declared_is_hidden?: boolean | null;
  source_is_hidden?: boolean | null;
  source_column_id: string | null;
  source_column_name: string | null;
  source_column_data_type?: string | null;
  source_table_id: string | null;
  user_defined_attribute_id: string | null;
  user_defined_attribute_name: string | null;
  /**
   * Derivation only: plain ("standard"), calculated or composite. Backing is
   * `user_defined_attribute_id`; time variant is `variant_kind`. Ask through
   * `@tessallite/shared-ui/utils/measureKind`.
   */
  measure_type: MeasureType;
  expression: string | null;
  referenced_measure_names?: string[];
  calc_agg_mode?: "expression_as_written" | "per_row_then_aggregate" | null;
  default_agg: string;
  data_type: string;
  format: string | null;
  format_presentation?: { sections: MeasureFormatSection[]; excel_pattern: string } | null;
  is_additive: boolean;
  non_additive_declared?: boolean | null;
  semi_additive_behavior?: SemiAdditiveBehavior | null;
  semi_additive_account_column_id?: string | null;
  is_invalid?: boolean;
  invalid_reason?: string | null;
  redundant_partner: RedundantPartner | null;
  variant_kind?: string | null;
  variant_of_measure_id?: string | null;
  variant_n?: number | null;
  eligible_variant_kinds?: string[] | null;
  calendar_model_table_id?: string | null;
  hierarchy_id?: string | null;
  resolved_calendar_id?: string | null;
  resolved_date_col_id?: string | null;
  date_dimension_column_id?: string | null;
  /** Default date dimension when it is a user-defined attribute of type date. */
  date_dimension_uda_id?: string | null;
  cross_model_source_model_id?: string | null;
  cross_model_source_measure_id?: string | null;
  /** Lane 4: set on composite measures. */
  composite_program?: CompositeProgram | null;
}

export interface ValidateMeasureExpressionRequest {
  expression: string;
  self_measure_id?: string | null;
  calc_agg_mode?: string | null;
  default_agg?: MeasureCreate["default_agg"];
  measure_name?: string | null;
  sample?: boolean;
}

export interface ValidateMeasureExpressionResponse {
  valid: boolean;
  referenced_measure_ids: string[];
  referenced_measure_names: string[];
  error: string | null;
  sample_value?: string | null;
  sample_error?: string | null;
}

export interface ValidateCompositeMeasureRequest {
  composite_program: CompositeProgram;
  measure_name?: string | null;
  sample?: boolean;
}

export interface ValidateCompositeMeasureResponse {
  valid: boolean;
  error: string | null;
  sample_value?: string | null;
  sample_error?: string | null;
}

export type FieldCompatibilityReasonCode =
  | "NO_JOIN_PATH"
  | "AMBIGUOUS_JOIN_PATH"
  | "MANY_TO_MANY_UNSUPPORTED"
  | "MEASURE_DEPENDENCY_UNREACHABLE"
  | "HIDDEN_FIELD_UNAVAILABLE"
  | "UNKNOWN_FIELD"
  | "SEMANTIC_COMPATIBILITY_NOT_ANALYZED";

export interface FieldCompatibilityIssue {
  code: FieldCompatibilityReasonCode;
  severity?: "error" | "warning";
  message: string;
  measure_id: string;
  dimension_id: string;
  compatible_dimension_ids: string[];
  compatible_dimension_names: string[];
}

export interface MeasureFieldCompatibility {
  name: string | null;
  compatible_dimension_ids: string[];
  incompatible_dimensions: Record<string, FieldCompatibilityIssue>;
}

export interface MultiMeasureFieldCompatibility {
  selected_measure_ids: string[];
  common_dimension_ids: string[];
  common_dimension_names: string[];
  conflicts_by_measure: Array<{
    measure_id: string;
    measure_name: string;
    incompatible_dimension_names: string[];
    compatible_dimension_names: string[];
  }>;
  suggested_actions: string[];
}

export interface FieldCompatibilityResponse {
  model_id: string;
  version_id: string | null;
  generated_at: string;
  status: "compatible" | "incompatible";
  measures: Record<string, MeasureFieldCompatibility>;
  multi_measure: MultiMeasureFieldCompatibility | null;
  field_surface?: import("./drill_refresh").GovernedFieldSurface;
}

// ---------------------------------------------------------------------------
// Joins
// ---------------------------------------------------------------------------
/**
 * How many rows on each side of a join match. SEPARATE from `join_type`,
 * which says which rows survive. Cardinality never changes the generated SQL;
 * it is fan-out metadata. `null` means the modeller has not declared it.
 * Mirrors `JoinCardinality` in shared/schemas/domains/aggregates_security.py.
 */
export type JoinCardinality =
  | "one_to_one"
  | "one_to_many"
  | "many_to_one"
  | "many_to_many";

/**
 * Whether the modeller INTENDS this join's row-filtering / row-multiplying
 * effect to define the model's population. A THIRD, independent property of
 * the same join (`join_type` says which rows survive, `cardinality` says how
 * many rows match, this says whether that effect is deliberate). Governs
 * whether the join may be elided by a query that does not reference it.
 * Mirrors `PopulationParticipation` in
 * shared/schemas/domains/aggregates_security.py.
 * docs/architecture/architecture_join-population-governance.md contract 2.
 */
export type PopulationParticipation =
  | "preserve_base_rows"
  | "population_defining"
  | "enrichment_only"
  | "undeclared";

export type PopulationParticipationSource = "default" | "manual" | "auto" | string;

export interface JoinKeyOperand {
  kind: "physical" | "user_defined";
  id: string;
}

export interface JoinKeyPair {
  left: JoinKeyOperand;
  right: JoinKeyOperand;
}

export interface JoinCreate {
  left_table_id: string;
  right_table_id: string;
  join_type: "inner" | "left" | "right" | "full";
  cardinality?: JoinCardinality | null;
  // Optional on write — the backend defaults to "preserve_base_rows" (the
  // pre-existing elision behaviour) when omitted.
  population_participation?: PopulationParticipation;
  left_column_name?: string;
  right_column_name?: string;
  key_pairs?: JoinKeyPair[];
}
export interface Join {
  id: string;
  left_table_id: string;
  right_table_id: string;
  join_type: string;
  cardinality?: string | null;
  // Always present on read (server default "preserve_base_rows"); free-form
  // string, not the write-side Literal — a historical/imported row may carry
  // a value read-side coercion has not yet folded onto the vocabulary.
  population_participation: string;
  /** Server-owned provenance; introspection may only revise default-owned rows. */
  population_participation_source: PopulationParticipationSource;
  left_column_id: string | null;
  right_column_id: string | null;
  key_pairs?: JoinKeyPair[] | null;
  key_pair_labels?: string[];
  left_column_name: string | null;
  right_column_name: string | null;
  warnings?: string[];
}

// ---------------------------------------------------------------------------
// Aggregates
// ---------------------------------------------------------------------------
export interface AggregateCreate {
  target_id: string;
  grain: string[];
  measure_names: string[];
  include_quantiles?: boolean;
  include_stats?: boolean;
  creation_reason?: string;
  confirm_redundant_grain?: boolean;
}
export interface AggregateDefinition {
  fact_group_id?: string | null;
  id: string;
  physical_table_name: string;
  grain: string[];
  grain_physical_cols: string[] | null;
  invalid_reason: string | null;
  measure_names: string[];
  status: string;
  // Lifecycle health includes definitions deliberately held by the modeller.
  // Only a fresh, built, non-stale aggregate serves queries.
  health?: "healthy" | "unhealthy";
  // Bug-13269: grain keys the build could not resolve; queries needing them
  // are answered from the source.
  unresolved_grain_keys?: string[];
  include_quantiles: boolean;
  include_stats?: boolean;
  estimated_hit_rate: number | null;
  source_row_count?: number | null;
  agg_row_count?: number | null;
  creation_reason: string;
  // F-010-18 — set by the feedback sweep when a predictive aggregate's grain
  // receives real query traffic; drives the "Validated" badge on the card.
  predictive_validated_at?: string | null;
  rationale: string | null;
  is_stale: boolean;
  protected: boolean;
  // Most recent successful refresh; compared with the model's data-freshness
  // date (Bug-9023) to mark an aggregate older than the model data.
  last_refreshed_at?: string | null;
  created_at: string;
  retired_at: string | null;
}
export interface AggregateUpdate {
  status?: string;
  include_quantiles?: boolean;
  include_stats?: boolean;
  protected?: boolean;
}
export interface IncrementalOptions {
  columns: Array<{ id: string; name: string; label: string }>;
  unavailable_reason: "statistics" | "connection" | "target" | "crossDatabase" | "variant" | "grain" | null;
  selected_column_id: string | null;
}

export interface RefreshPolicyCreate {
  refresh_mode: "scheduled" | "incremental";
  cron_expression?: string | null;
  incremental_column?: string | null;
  /** Bug-10651: the chosen model column's id; wins over the name. */
  incremental_column_id?: string | null;
  incremental_lookback?: number | null;
  incremental_append_only?: boolean;
  full_rebuild_interval_days?: number | null;
  is_enabled?: boolean;
  /** Include the original policy values verbatim, or null if it was unconfigured. */
  expected_policy?: Pick<RefreshPolicy, "id" | "updated_at" | "incremental_append_only"> | null;
}
export interface RefreshPolicy {
  id: string;
  aggregate_definition_id: string;
  refresh_mode: string;
  cron_expression: string | null;
  incremental_column: string | null;
  incremental_column_id: string | null;
  incremental_lookback: number | null;
  incremental_append_only: boolean;
  full_rebuild_interval_days: number | null;
  is_enabled: boolean;
  created_at: string;
  updated_at: string;
}
export interface RefreshRun {
  id: string;
  aggregate_definition_id: string;
  aggregate_table: string | null;
  status: string;
  refresh_mode: string;
  started_at: string;
  completed_at: string | null;
  duration_ms: number | null;
  rows_written: number | null;
  triggered_by: string;
  error_message: string | null;
}

export interface PocketPredicateInput {
  column_name: string;
  operator: string;
  value: unknown;
}

export interface PocketCreate {
  fact_group_id?: string | null;
  target_id: string;
  defining_sql: string;
  refresh_policy?: "schedule" | "manual" | "event";
  refresh_cron?: string | null;
  // Bug-7837: send the schedule enabled state atomically on create so the
  // backend provisions the PocketRefreshPolicy row in one transaction.
  refresh_policy_enabled?: boolean | null;
  incremental_column?: string | null;
  incremental_lookback_hours?: number | null;
  ttl_days?: number;
  predicates?: PocketPredicateInput[];
}

export interface PocketUpdate {
  fact_group_id?: string | null;
  defining_sql?: string;
  refresh_policy?: "schedule" | "manual" | "event";
  refresh_cron?: string | null;
  incremental_column?: string | null;
  incremental_lookback_hours?: number | null;
  ttl_days?: number;
}

export interface PocketCompoundEdit {
  definition: PocketUpdate;
  policy: { cron_expression?: string | null; is_enabled: boolean };
}

export interface PocketPredicate {
  id: string;
  pocket_definition_id: string;
  column_name: string;
  operator: string;
  value_json: Record<string, unknown>;
  created_at: string;
}

export interface PocketDefinition {
  created_by?: string | null;
  fact_group_id?: string | null;
  creation_origin?: "unknown" | "manual" | "auto";
  id: string;
  model_id: string;
  target_id: string;
  physical_table_name: string;
  target_schema: string | null;
  defining_sql: string;
  query_fingerprint: string;
  predicate_set_hash: string;
  row_count: number | null;
  storage_bytes: number | null;
  refresh_policy: string;
  refresh_cron: string | null;
  incremental_column: string | null;
  incremental_lookback_hours: number | null;
  ttl_days: number;
  status: string;
  failure_reason: string | null;
  invalidation_reason?: string | null;
  last_refresh_at: string | null;
  last_access_at: string | null;
  last_match_at: string | null;
  hit_count: number;
  time_saved_ms_total: number;
  // Bug-6991: align to PocketDefinitionResponse (aggregates_security.py).
  // Derived-grain row manifest (Bug-7359). NOT descriptive since
  // Bug-8018/Bug-8393: row_manifest.columns records the output columns the
  // built pocket table exposes and is what admits the pocket under active
  // row-level security. active_refresh_run_id is the live pointer to the
  // refresh run those columns describe; the pair is only trusted while the two
  // agree. Read-only in the UI.
  row_manifest?: Record<string, unknown> | null;
  active_refresh_run_id?: string | null;
  created_at: string;
  updated_at: string;
  retired_at: string | null;
  predicates: PocketPredicate[];
  // Optional child refresh-policy row (PocketRefreshPolicyResponse); null when
  // the pocket has no schedule configured.
  refresh_policy_row?: PocketRefreshPolicy | null;
}

export interface PocketRefreshRun {
  id: string;
  pocket_definition_id: string;
  refresh_mode: string;
  status: string;
  started_at: string;
  completed_at: string | null;
  rows_written: number | null;
  bytes_processed: number | null;
  error_message: string | null;
  triggered_by: string;
}

export interface PocketRefreshPolicy {
  id: string;
  pocket_definition_id: string;
  cron_expression: string | null;
  is_enabled: boolean;
  created_at: string;
  updated_at: string;
}

export interface PocketViolationItem {
  code: string;
  message: string;
  suggestion?: string | null;
}

export interface PocketValidateResponse {
  ok: boolean;
  stage: string;
  error?: string | null;
  warning?: string | null;
  columns?: string[] | null;
  violations?: PocketViolationItem[] | null;
}

export interface PocketDryRunResponse {
  ok: boolean;
  row_count?: number | null;
  elapsed_ms?: number | null;
  error?: string | null;
}

/** One model dimension judged as a measure's default date dimension. */
export interface DefaultDateDimensionOption {
  dimension_id: string;
  dimension_name: string;
  display_name: string;
  kind: "column" | "uda" | null;
  column_id: string | null;
  uda_id: string | null;
  table_id: string | null;
  table_name: string | null;
  data_type: string | null;
  /** null when eligible; otherwise why the dimension is not offered. */
  reason: "not_date_type" | "not_joined" | "no_typed_backing" | "other_fact_table" | null;
}

export interface DefaultDateDimensionOptions {
  eligible: DefaultDateDimensionOption[];
  ineligible: DefaultDateDimensionOption[];
}
