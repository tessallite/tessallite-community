/**
 * Tessallite API type definitions.
 */

import type { MeasureType } from '@tessallite/shared-ui/utils/measureKind';

export type Zone = 'filters' | 'columns' | 'values' | 'rows';

/** Optional current choices; access remains with the served binding owner. */
export interface WorkingScope {
  factGroupId?: string | null;
  modelFactGroups?: Record<string, string>;
  modelPersonas?: Record<string, string>;
  deployedVersionId?: string | null;
  principalKey?: string | null;
}

export interface FactGroup {
  id: string;
  model_id: string;
  name: string;
  slug: string;
}

export interface LoginRequest {
  tenant_id: string;
  email: string;
  password: string;
}

export interface LoginResponse {
  access_token?: string;
  token_type?: string;
}

export interface UserInfo {
  id: string;
  email: string;
  name: string;
  tenant_id: string;
}

export interface Project {
  id: string;
  name: string;
  slug: string;
}

export interface Model {
  id: string;
  name: string;
  slug: string;
  description?: string;
  deployed_version_id?: string;
  deployed: boolean;
  /** Bug-7189 / Bug-6660: the model's currency (ISO 4217), model -> project -> USD. */
  display_currency?: string;
}

export interface Measure {
  id: string;
  name: string;
  display_name: string;
  description?: string;
  effective_description?: string;
  default_agg: string;
  format?: string;
  // Derivation only: plain ('standard'), calculated or composite. Whether the
  // measure is a time variant is held by `variant_kind` and
  // `variant_of_measure_id`; whether it reads a user-defined attribute by
  // `user_defined_attribute_id`. Ask through
  // `@tessallite/shared-ui/utils/measureKind`, never by comparing this token.
  measure_type: MeasureType;
  display_folder?: string;
  /** Set when the measure reads a user-defined attribute (producer field). */
  user_defined_attribute_id?: string | null;
  /** Set when this measure is a time variant of another (producer field). */
  variant_of_measure_id?: string;
  /** e.g. 'cagr' | 'lag' | 'lead' | 'moving_avg_n' | 'last_n_periods'. */
  variant_kind?: string;
  semi_additive_behavior?: string;
  /**
   * Bug-9882: the producer's own verdict on whether this measure may be
   * combined by ADDITION. It is the product's single definition of effective
   * additivity (`shared/schemas/domains/dimensions_measures.py`,
   * `derive_is_additive`): the server has already applied non-additive
   * aggregation, semi-additive behaviour, time variance and calculated-measure
   * precedence, AND honours a modeller who declared a plain sum measure
   * non-additive — a statement nothing about the measure's SHAPE reveals.
   * Optional because an older server may not send it; consumers must fail
   * closed on its absence, never open.
   */
  is_additive?: boolean;
}

export interface Dimension {
  id: string;
  name: string;
  display_name: string;
  description?: string;
  effective_description?: string;
  data_type: string;
  source_type: 'dim' | 'calculated';
  is_time_dimension?: boolean;
  calendar_type?: string;
}

export interface Hierarchy {
  id: string;
  name: string;
  display_name?: string;
  /**
   * Producer values are `explicit` | `date_embedded` | `segment`
   * (model-service ALLOWED_HIERARCHY_TYPES). The old `'date'` literal never
   * matched the backend; kept out of the union so a stale comparison fails
   * type-check instead of silently never matching.
   */
  type: 'explicit' | 'date_embedded' | 'segment' | string;
  /**
   * Full level objects. The LIST endpoint (HierarchySummaryResponse) does
   * NOT send this field -- it sends `level_count` + `level_names` only, so
   * this is absent for every hierarchy in the library. Only code paths that
   * fetched the detail endpoint may populate it. Consumers must fall back
   * to `level_names` for display (see HierarchyCard).
   */
  levels?: HierarchyLevel[];
  /** Ordinal-ordered level names from the summary endpoint. */
  level_names?: string[];
  level_count?: number;
  calendar_type?: string | null;
  dimension_kind?: string | null;
}

export interface HierarchyLevel {
  name: string;
  level_number: number;
  time_unit?: string;
  /**
   * Technical name of the level's key-attribute dimension (e.g.
   * `business_date_month`). This is the bindable dimension the query builder
   * uses when a level is dropped into a zone (F-025-11). Populated from the
   * hierarchy detail endpoint; the summary list endpoint does not carry it.
   */
  dimensionName?: string;
}

export interface KpiNativeMetadata {
  value_measure_id?: string | null;
  value_measure_name?: string | null;
  value_governed?: boolean;
}

export interface Kpi {
  id: string;
  name: string;
  display_name: string | null;
  description: string | null;
  display_folder: string | null;
  value_measure_id: string | null;
  goal_measure_id: string | null;
  // Target (goal) definition. A KPI's goal is either a goal measure
  // (legacy `goal_measure_id`) or a v2 target: a static numeric value, or a
  // measure/expression. The KPI tab uses these to populate the Goal column
  // for static-target KPIs that have no goal measure (F-025-10).
  target_type: string | null;
  target_value: number | null;
  status_expression: string | null;
  status_graphic: string;
  trend_graphic: string;
  weight: number | null;
  parent_kpi_id: string | null;
  certification_status: string;
  replacement_id: string | null;
  owner_user_id: string | null;
  updated_at: string;
  kpi_type?: string | null;
  native_metadata?: KpiNativeMetadata | null;
  expression?: string | null;
  /**
   * Bug-6728: whether the KPI is deployed to the XMLA gateway. MDSCHEMA_KPIS
   * only serves deployed KPIs (F-017-05), so CUBE formulas for an undeployed
   * KPI are permanently #N/A until a deploy is triggered.
   */
  is_deployed?: boolean;
}

interface KpiEvaluation {
  withheld?: boolean;
  row_security_restricted?: boolean;
  evaluation_failed?: boolean;
  evaluation_failure_reason?: string | null;
  value: number | null;
  goal: number | null;
  status: number | null;
  trend: number | null;
  status_label: string | null;
  status_color?: string | null;
  trend_label: string | null;
  formatted_value: string | null;
  formatted_goal: string | null;
}

/** Exact decimal transport; chart/worksheet coordinates use JS numbers. */
export type KpiEvaluateWireResponse = Omit<KpiEvaluation, 'value' | 'goal'> & {
  value: number | string | null;
  goal: number | string | null;
};

export interface KpiEvaluateResponse extends KpiEvaluation {
  wire?: Pick<KpiEvaluateWireResponse, 'value' | 'goal'>;
}

export interface KpiBatchResult extends KpiEvaluateResponse {
  kpi_id: string;
}

/**
 * Canonical envelope returned by POST .../kpis/evaluate-batch.
 * Mirrors the backend `KPIBatchResponse` (governance_advanced.py): a
 * `results` list of per-KPI evaluations plus a total `evaluation_ms`.
 * Each result is a `KPIEvaluateResponse`; KpiBatchResult names the subset
 * the KPI tab consumes (value/goal/status/trend + formatted + labels —
 * `goal`/`formatted_goal` are the backend's populated legacy aliases of
 * `target`/`formatted_target`).
 */
export interface KpiBatchResponse {
  results: KpiBatchResult[];
  evaluation_ms: number | null;
}

export type KpiBatchWireResponse = Omit<KpiBatchResponse, 'results'> & {
  results: (KpiEvaluateWireResponse & { kpi_id: string })[];
};

export interface NamedSet {
  id: string;
  name: string;
  display_name: string | null;
  description: string | null;
  display_folder: string | null;
  scope: number;
  expression: string;
  dimensions: string | null;
  builder_definition: Record<string, unknown> | null;
  list_type: string | null;
  certification_status: string;
  replacement_id: string | null;
  owner_user_id: string | null;
  bind_dimension: string | null;
  updated_at: string;
}

export type FilterOperand = string | boolean;

export interface ListRefreshScope {
  model: string;
  persona: string | null;
  group: string | null;
  personas: Record<string, string>;
  groups: Record<string, string>;
}

export type NamedSetPreviewItem = {
  member_ref?: string;
  ordinal: number;
  caption: string;
} & (
  | { sql_membership: true; key: string | null }
  | { sql_membership?: false; key: FilterOperand | null }
);

export interface NamedSetPreviewResponse {
  bind_dimension?: string | null;
  warnings?: string[];
  items: NamedSetPreviewItem[];
  total_count: number;
  truncated: boolean;
  explanation: string | null;
}

export interface Persona {
  applies_by_default?: boolean;
  id: string;
  name: string;
  slug: string;
  description?: string;
  included_measure_ids: string[];
  included_dimension_ids: string[];
  included_hierarchy_ids: string[];
}

export interface GlossaryEntry {
  id: string;
  term: string;
  definition: string;
  context_notes?: string;
  source: 'user' | 'llm' | 'llm_approved';
  status: 'approved' | 'pending' | 'rejected';
  synonyms: string[];
  sample_values?: string[];
}

export interface SemanticQuery {
  measures?: string[];
  dimensions?: string[];
  timeDimensions?: TimeDimension[];
  filters?: QueryFilter[];
  /** Predicates over grouped measure values; rendered as HAVING server-side. */
  measureFilters?: MeasurePredicate[];
  segments?: string[];
  order?: Record<string, 'asc' | 'desc'>;
  limit?: number;
  /** True only when limit is the user's intended top-N, not a display cap. */
  limitIsUserRequested?: boolean;
  offset?: number;
  timezone?: string;
  modelId?: string;
}

export interface TimeDimension {
  dimension: string;
  granularity?: string;
  dateRange?: string[];
}

export interface QueryFilter {
  namedSet?: { id: string; name: string };
  /** Bug-7386: aligned with the wire protocol field name (was 'member'). */
  dimension: string;
  operator: string;
  values?: FilterOperand[];
}

export interface MeasurePredicate {
  measureName?: string;
  /** Stable measure identity, never a display caption. */
  measureId: string;
  operator: string;
  values: string[];
  /** Copied from the deployed measure metadata for the request contract. */
  effectiveAggregation: string;
}

export interface PluginRouteTrace {
  route_type: string;
  reason: string;
  aggregate_id?: string | null;
  pocket_id?: string | null;
  rewritten_query?: string | null;
  /**
   * Bug-6389: true when the server WITHHELD the physical SQL because the
   * caller's role is below modeller — distinct from a route that produced no
   * SQL at all (both leave `rewritten_query` null).
   */
  rewritten_query_redacted?: boolean;
}

export interface ComposedDimensionIdentity {
  id: string;
  grain_rank: number;
}

export interface DimensionAnnotationField {
  title: string;
  type: string;
  identity?: ComposedDimensionIdentity;
}

export interface ExtractedChartFormats {
  measure_formats: Record<string, string | null>;
  worksheet_formats: Record<string, string>;
  currency_semantics: 'not_applicable';
}

interface PluginFilterOperands {
  operator: string;
  value: unknown;
  values: unknown[];
}

interface PluginQueryEcho {
  deployed_version_id?: string | null;
  fact_group_id?: string | null;
  measures: string[];
  dimensions: string[];
  filters: (PluginFilterOperands & { dimension: string })[];
  drill_filters?: { dimension: string; operator: string; value: unknown }[] | null;
  measure_filters: (PluginFilterOperands & { measure_id: string; effective_aggregation: string })[];
  order_by: { field: string; direction: string }[];
  limit: number;
  offset: number;
  persona_id: string | null;
}

export interface ExecuteResponse {
  /** Zero-based data row to measure names, classified before decimal rounding. */
  unsafe_whole_numbers?: Record<number, string[]>;
  query: PluginQueryEcho;
  data: Record<string, unknown>[];
  chart_members?: import('@tessallite/shared-ui/utils/artifactValues').ArtifactChartMembers;
  chart_formats?: ExtractedChartFormats;
  annotation?: {
    measures: Record<string, {
      title: string; type: string; format?: string; id?: string;
      /** Excel number format of a custom pattern; presets are mapped from `format`. */
      worksheet_format?: string;
    }>;
    dimensions: Record<string, DimensionAnnotationField>;
    timeDimensions: Record<string, DimensionAnnotationField>;
  };
  // F-025-20: route decision (aggregate/pocket/source + rewritten SQL) for the
  // Query Trace modal.
  route?: PluginRouteTrace | null;
  /**
   * Bug-8453 / R3 finding S-1: the row-security rule ids the router applied to
   * this execution. Carries `__deny_all__` when row security denied every row,
   * so the add-in can tell "your policy grants you no rows" from "this slice is
   * empty" instead of inserting a blank extract or a 0 into a workbook. Rule
   * IDS only — never predicate SQL. Classify with utils/rowSecurity.ts.
   */
  security_rules_applied?: string[];
  /** Effective row cap and explicit cap-completeness from plugin/execute. */
  row_limit?: number;
  has_more?: boolean;
  complete?: boolean;
  result_meta?: import('@tessallite/shared-ui').ResultMeta;
  delivery?: {
    rows_in_payload: number;
    is_preview: boolean;
    more_pages: boolean;
  };
}

export interface AgentConfig {
  enabled?: boolean;
  answer_llm_config_id?: string;
  display_name?: string;
}

export interface AgentMessage {
  id?: string;
  role: 'user' | 'assistant' | 'system';
  content: string;
  query_result?: ExecuteResponse;
  semantic_query?: SemanticQuery;
  judge_verdict?: JudgeVerdict;
  chart_type?: string;
}

export interface JudgeVerdict {
  // Matches the agent-service judge (judge.py) / turn.judged SSE event:
  // a verdict label, a reasoning narrative, and per-rubric-section scores.
  verdict: 'pass' | 'warn' | 'fail' | string;
  reasoning: string;
  metrics: Record<string, number>;
}

export interface DiscoverMembersResponse {
  complete?: boolean | null;
  truncated?: boolean;
  members: { name: string; key: string; value?: string | number | boolean | null }[];
  /**
   * Bug-8453 / R4 finding 3: the row-security denial channel on member
   * discovery. Carries `__deny_all__` when the caller may see no members at
   * all, so the picker can say so instead of rendering an empty dimension.
   * Classify with utils/rowSecurity.ts.
   */
  security_rules_applied?: string[];
}

export interface DrillOption {
  hierarchy_id: string;
  hierarchy_name: string;
  current_level_name: string;
  next_level_name: string;
}

export interface DrillThroughResponse {
  cache_status?: "cache_hit" | null;
  freshness?: {
    is_live: boolean;
    is_stale: boolean;
    last_refreshed_at?: string | null;
    latest_refresh_failed?: boolean | null;
    source_invalidated_at?: string | null;
    source_invalidations?: { invalidated_at: string; last_refreshed_at?: string | null }[];
    oldest_working_table_published_at?: string | null;
  } | null;
  truncated?: boolean;
  project_id: string | null;
  model_id: string;
  model_name: string | null;
  persona_id: string | null;
  persona_name: string | null;
  complete: boolean;
  columns: string[];
  column_types?: Record<string, string>;
  measure_column?: string | null;
  rows: Record<string, unknown>[];
  page: { cursor: string; next_cursor?: string | null; has_more: boolean };
  drill_mode: string;
  rows_returned: number;
  /**
   * Bug-8453 / R5 finding F2: the row-security denial channel on the drill
   * grid. The producer shipped in R4 with NO consumer on any client, so a
   * drill into a cell whose detail rows are all RLS-denied still read as
   * "no detail rows" -- a statement about the business, not about access.
   */
  security_rules_applied?: string[];
}

export interface AliasMapEntry {
  alias: string;
  canonical: string;
  object_type: 'measure' | 'dimension' | 'hierarchy';
}

export type FieldCompatibilityReasonCode =
  | 'NO_JOIN_PATH'
  | 'AMBIGUOUS_JOIN_PATH'
  | 'MANY_TO_MANY_UNSUPPORTED'
  | 'MEASURE_DEPENDENCY_UNREACHABLE'
  | 'HIDDEN_FIELD_UNAVAILABLE'
  | 'UNKNOWN_FIELD'
  | 'SEMANTIC_COMPATIBILITY_NOT_ANALYZED';

export interface FieldCompatibilityIssue {
  code: FieldCompatibilityReasonCode;
  severity?: 'error' | 'warning';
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
  status: 'compatible' | 'incompatible';
  measures: Record<string, MeasureFieldCompatibility>;
  multi_measure: MultiMeasureFieldCompatibility | null;
  /** Active measure-filter operands, kept distinct from projected Values measures. */
  filter_measure_ids?: string[];
  /** Whether the complete Values + HAVING request binds in the selected context. */
  query_combination_compatible?: boolean | null;
}
