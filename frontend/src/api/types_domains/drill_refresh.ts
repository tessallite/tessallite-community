import type { FieldCompatibilityReasonCode, Measure } from "./dimensions";

/** Synthetic rule ID returned when row-security coverage denies every row. */
export const ROW_SECURITY_DENY_ALL_RULE_ID = "__deny_all__";

// ---------------------------------------------------------------------------
// Lineage
// ---------------------------------------------------------------------------
export interface LineageNode {
  id: string;
  label: string;
  type: "source" | "semantic" | "aggregate" | "target" | "column" | "field";
  description?: string | null;
  column_id?: string | null;
  meta?: Record<string, string>;
  creation_reason?: string | null;
  status?: string | null;
  last_refreshed_at?: string | null;
  downstream_asset_count?: number;
}
export interface LineageEdge {
  source: string;
  target: string;
  label: string;
}
export interface LineageGraph {
  nodes: LineageNode[];
  edges: LineageEdge[];
  unresolved?: boolean;
}

// ---------------------------------------------------------------------------
// Query Router — validate / explain / execute
// ---------------------------------------------------------------------------
export interface QueryRouterRequest {
  model_id: string;
  raw_query: string;
  protocol?: "jdbc" | "mcp";
  dialect?: string;
  force_route?: "source" | "aggregate" | "pocket";
  persona_id?: string | null;
  /**
   * Bug-10452 / Bug-10508: the caller's persona per OTHER model a composite
   * measure's operands read (`{model_id: persona_id}`); `persona_id` stays the
   * home model's choice. Sent only when the query spans several models.
   */
  model_personas?: Record<string, string> | null;
  /** Optional constraint, independently validated against each deployed model. */
  fact_group_id?: string | null;
  model_fact_groups?: Record<string, string> | null;
  /**
   * Model-parameter overrides, keyed `app.<lowercased parameter name>` — the
   * same channel the JDBC gateway fills from `SET app.<name> = <value>`.
   *
   * Bug-9224: `ExecuteRequest.session_vars` has existed on the query-router
   * since F-029-01, but this type omitted it, so the SPA could not send an
   * override at ALL — a parameterised query always resolved to its deployed
   * default. Precedence is persona default filter > session var > deployed
   * default.
   *
   * Build the key from `session_var_key` on
   * `GET /api/v1/models/{model_id}/named-objects` rather than assembling it:
   * the gateway lower-cases the key (Postgres GUC semantics), so a
   * hand-built `app.<AuthoredCase>` silently never matches.
   */
  session_vars?: Record<string, string> | null;
  /** Most rows to return; the router fetches one more and reports `truncated`. */
  row_limit?: number | null;
}

export interface FieldSurfaceScope {
  /** Authenticated identity/revision for UI cache separation only, never authority. */
  principalKey?: string | null;
  personaId?: string | null;
  factGroupId?: string | null;
  modelPersonas?: Record<string, string>;
  modelFactGroups?: Record<string, string>;
  deployedVersionId?: string | null;
}
export interface FieldTargetAvailability {
  kind: "table" | "column" | "user_defined_attribute" | "measure" | "dimension" | "hierarchy" | "hierarchy_level";
  id: string;
  table_id?: string | null;
  status: "available" | "partial" | "unavailable" | "unknown";
  reason: string | null;
}
export interface GovernedFieldSurface {
  composite_operand_models?: Record<string, string[]>;
  hidden_measures?: string[];
  hidden_dimensions?: string[];
  model_id: string;
  deployed_version_id: string;
  persona_id: string | null;
  fact_group_id: string | null;
  measures: string[];
  dimensions: string[];
  hierarchies: string[];
  measure_names: string[];
  dimension_names: string[];
  hierarchy_names?: string[];
  /** Bound explicit WHERE fields; never a picker/discovery list. */
  filter_dimensions?: string[];
  /** The fact groups of the surface; shared fields carry their own ids. */
  grouping?: { conformed_dimensions?: { id: string; name: string }[] };
  columns: string[];
  user_defined_attributes: string[];
  targets: FieldTargetAvailability[];
}
export interface TraceStep {
  stage: "parser" | "binder" | "router" | "rewriter" | "executor";
  title: string;
  detail: string;
  status: "ok" | "warn" | "error";
  data: Record<string, unknown>;
}
export interface TargetSystemInfo {
  name?: string | null;
  type?: string | null;
  location?: string | null;
}
export interface AggregateUsedInfo {
  id: string;
  physical_table_name: string;
  grain: string[];
  creation_reason?: string | null;
  status?: string | null;
}
export interface PocketUsedInfo {
  id: string;
  physical_table_name: string;
  status?: string | null;
  refresh_policy?: string | null;
}
export interface PipelineTrace {
  steps: TraceStep[];
  target_system?: TargetSystemInfo | null;
  aggregate_used?: AggregateUsedInfo | null;
  pocket_used?: PocketUsedInfo | null;
}
export interface QueryRouterFieldCompatibilityIssue {
  code: FieldCompatibilityReasonCode | string;
  severity?: "error" | "warning";
  measure_name?: string | null;
  dimension_name?: string | null;
  message: string;
  compatible_dimension_names?: string[];
}
export interface QueryRouterFieldCompatibilityFeedback {
  status: "compatible" | "incompatible" | "not_analyzed";
  issues: QueryRouterFieldCompatibilityIssue[];
}
export interface ValidateResponse {
  ok: boolean;
  limit?: number | null;
  error_type?:
    | "deployed_snapshot_unavailable"
    | "rls_cross_source_mapping"
    | "composed_query_unsupported"
    | "pocket_creator_access_revoked"
    | "query_planning_failed"
    | "query_parameter_invalid"
    | "invalid_between_bounds"
    | null;
  errors: string[];
  warnings: string[];
  requested_measures: string[];
  requested_dimensions: string[];
  dimension_types?: Record<string, string>;
  field_compatibility?: QueryRouterFieldCompatibilityFeedback | null;
}
export interface ExplainResponse {
  route_type: string;
  aggregate_id: string | null;
  pocket_id?: string | null;
  reason: string;
  rewritten_query?: string | null;
  requested_measures: string[];
  requested_dimensions: string[];
  grain: string[];
  query_fingerprint: string;
  trace: PipelineTrace;
  field_compatibility?: QueryRouterFieldCompatibilityFeedback | null;
}
export interface ExecuteResponse {
  measure_formats?: Record<string, Pick<Measure, "format" | "format_presentation">> | null;
  cache_status?: "cache_hit" | null;
  /** A newly combined answer used parts re-served from the result cache. */
  cached_parts?: boolean;
  acceleration?: "hit" | "partial" | "miss" | null;
  rows: Record<string, unknown>[];
  columns: string[];
  /** Source scalar types for bound dimension outputs. */
  column_types?: Record<string, string>;
  route_type: string;
  reason?: string;
  /** Deployed semantic definition that the query router bound for this execution. */
  executed_deployed_version_id?: string | null;
  aggregate_id: string | null;
  pocket_id?: string | null;
  execution_ms: number;
  bytes_processed: number;
  rows_returned: number;
  trace: PipelineTrace;
  field_compatibility?: QueryRouterFieldCompatibilityFeedback | null;
  // Bug-8103 / F-104-03: backend-authoritative freshness of the served result,
  // owned by the query-router/gateway serve path. Optional until that lane
  // populates it; the frontend FreshnessIndicator consumes it defensively.
  freshness?: ResultFreshness | null;
  part_routes?: Array<{ route_type: string; last_refreshed_at: string | null; cache_status?: "cache_hit" | null }> | null;
  /**
   * Bug-8449 / Bug-8453: the row-security rule ids the router applied to this
   * execution (empty when none fired). Rule IDS only — never predicate SQL.
   * Carries the `__deny_all__` sentinel when row security denied every row, so
   * a caller can tell "you are not permitted to see anything" from "there is
   * genuinely no data" instead of rendering both as an empty grid.
   */
  security_rules_applied?: string[] | null;
  /** Row security narrowed these rows, including to none (derived from the rule ids). */
  narrowed_by_row_security?: boolean;
  /** More rows matched than the request's `row_limit`; the rows are not the whole result. */
  truncated?: boolean;
  row_limit?: number | null;
}

/** Result data-freshness signal (Bug-8103). See FreshnessIndicator. */
export interface ResultFreshness {
  source_invalidated_at?: string | null;
  latest_refresh_failed?: boolean | null;
  source_invalidations?: { invalidated_at: string; last_refreshed_at: string | null }[];
  last_refreshed_at?: string | null;
  oldest_working_table_published_at?: string | null;
  is_live?: boolean;
  is_stale?: boolean;
}

// ---------------------------------------------------------------------------
// Drill-through (Phase 4C)
// ---------------------------------------------------------------------------
export interface DrillThroughFilter {
  column: string;
  op?: "eq" | "neq" | "gt" | "gte" | "lt" | "lte" | "like" | "ilike" | "in" | "between" | "is_null" | "is_not_null";
  value?: unknown;
}
export interface DrillThroughRequest {
  expected_deployed_version_id?: string;
  detail_rows?: boolean;
  fact_group_id?: string | null;
  model_fact_groups?: Record<string, string> | null;
  model_personas?: Record<string, string> | null;
  filters?: DrillThroughFilter[];
  grouping_levels?: DrillThroughFilter[];
  cursor?: string | null;
  limit?: number | null;
  persona_id?: string | null;
  hierarchy_id?: string | null;
  force_route?: "source" | "aggregate" | "pocket" | null;
  /** The clicked column's aggregate function or "AS_DEFINED" for the model calculation.
   *  An omitted value also uses the model calculation. */
  override_agg?: string | null;
}
export interface DrillThroughPageInfo {
  cursor: string;
  next_cursor: string | null;
  has_more: boolean;
}
export interface DrillDimensionOut {
  id: string;
  name: string;
  display_name: string;
}
export interface HierarchyPathEntry {
  level_name: string;
  dimension_name: string;
  value: unknown;
}
export interface DrillableHierarchy {
  hierarchy_id: string;
  hierarchy_name: string;
  current_level_name: string;
  next_level_name: string;
}
export interface DrillThroughResponse {
  model_id?: string;
  project_id?: string | null;
  persona_id?: string | null;
  complete?: boolean;
  cache_status?: "cache_hit" | null;
  reason?: string;
  freshness?: ResultFreshness | null;
  truncated?: boolean;
  columns: string[];
  column_types?: Record<string, string>;
  rows: Record<string, unknown>[];
  page: DrillThroughPageInfo;
  drill_mode: "hierarchy" | "leaf";
  drill_dimension: DrillDimensionOut | null;
  hierarchy_path: HierarchyPathEntry[];
  drillable_hierarchies: DrillableHierarchy[];
  fact_table?: string | null;
  route_type: string;
  execution_ms: number;
  bytes_processed: number;
  rows_returned: number;
  /**
   * Bug-8453 / R5 finding F2: the row-security denial channel on the drill
   * grid. The producer shipped in R4 with NO consumer on any client, so a
   * drill into a cell whose detail rows are all RLS-denied still read as
   * "no detail rows" -- a statement about the business, not about access.
   */
  security_rules_applied?: string[];
}
export interface DrillOptionsRequest {
  expected_deployed_version_id?: string;
  fact_group_id?: string | null;
  model_fact_groups?: Record<string, string> | null;
  model_personas?: Record<string, string> | null;
  grouping_levels?: DrillThroughFilter[];
  persona_id?: string | null;
}
export interface DrillOptionsResponse {
  hierarchies: DrillableHierarchy[];
}

// Drill-through set curation (Phase 8.A)
export interface DrillThroughSet {
  id: string;
  measure_id: string;
  source_table_id: string | null;
  detail_columns: string[] | null;
  joined_dimension_ids: string[] | null;
  row_limit_override: number | null;
  source_join_path: string[] | null;
  created_at: string;
  updated_at: string;
}
export interface DrillThroughSetUpdate {
  source_table_id?: string | null;
  detail_columns?: string[] | null;
  joined_dimension_ids?: string[] | null;
  row_limit_override?: number | null;
  source_join_path?: string[] | null;
}

export interface DrillJoinPathHop {
  join_id: string;
  left_table_id: string;
  right_table_id: string;
}
export interface DrillJoinPath {
  hops: DrillJoinPathHop[];
  /**
   * Read from each join's declared CARDINALITY, not its join type — those
   * are separate properties. "mixed" also covers a path whose fan-out is
   * undeclared on any hop.
   */
  cardinality_hint: "many-to-one" | "one-to-many" | "one-to-one" | "mixed";
}
export interface DrillJoinPathsResponse {
  paths: DrillJoinPath[];
}

// Personas (Phase 8.B). A persona maps to a gateway catalog variant
// named `<model.slug>_<persona.slug>` — the technical persona (slug
// "technical", includes_hidden_columns=true) is seeded per model.
export interface Persona {
  /** This persona is applied when no persona is requested. */
  applies_by_default?: boolean;
  /** The owner permits Automatic, including successful resolution to no persona. */
  automatic_selection_allowed?: boolean;
  /** Safe summary available even when the filter definitions are private. */
  has_mandatory_filters?: boolean;
  id: string;
  model_id: string;
  slug: string;
  name: string;
  description: string | null;
  included_measure_ids: string[];
  included_dimension_ids: string[];
  included_hierarchy_ids: string[];
  // Nothing of that kind is visible; the list above is then not read.
  no_measure_access: boolean;
  no_dimension_access: boolean;
  no_hierarchy_access: boolean;
  audience_roles: string[];
  default_filters: Record<string, unknown>;
  bypass_row_security: boolean;
  includes_hidden_columns: boolean;
  can_enable_hidden_columns?: boolean;
  restricted_column_ids?: string[] | null;
  cls_blocked_measure_ids?: string[];
  cls_blocked_dimension_ids?: string[];
  created_at: string;
  updated_at: string;
}
export interface PersonaCreate {
  slug: string;
  name: string;
  description?: string | null;
  included_measure_ids?: string[];
  included_dimension_ids?: string[];
  included_hierarchy_ids?: string[];
  no_measure_access?: boolean;
  no_dimension_access?: boolean;
  no_hierarchy_access?: boolean;
  audience_roles?: string[];
  default_filters?: Record<string, unknown>;
  bypass_row_security?: boolean;
  includes_hidden_columns?: boolean;
  // Bug-7051: persisted atomically with the persona row so create/update
  // is a single request — no two-step call that can leave a persona
  // without its intended restrictions.
  restricted_tag_ids?: string[];
}
export interface PersonaUpdate {
  slug?: string;
  name?: string;
  description?: string | null;
  included_measure_ids?: string[];
  included_dimension_ids?: string[];
  included_hierarchy_ids?: string[];
  no_measure_access?: boolean;
  no_dimension_access?: boolean;
  no_hierarchy_access?: boolean;
  audience_roles?: string[];
  default_filters?: Record<string, unknown>;
  bypass_row_security?: boolean;
  includes_hidden_columns?: boolean;
  // Bug-7051: persisted atomically with the persona update.
  restricted_tag_ids?: string[];
}
export interface PersonaResolution {
  persona_id: string;
  measure_id: string;
  measure_allowed: boolean;
  reason: string | null;
}
