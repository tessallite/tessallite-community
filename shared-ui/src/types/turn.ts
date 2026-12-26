export interface Citation {
  kind: "measure" | "dimension";
  id: string;
  name: string;
  display_name: string;
  value: number | string | null;
  // Bug-8181 (checkable citations, L3) — provenance so a citation chip can be
  // verified, not just displayed: the field's published business description, the route that
  // served the value (aggregate | pocket | source), and a human-readable
  // summary of the WHERE filters / GROUP BY grain that produced it. Field
  // names match the backend citation dict exactly
  // (services/agent-service/src/citations/builder.py).
  definition: string | null;
  route_type: string | null;
  filter_grain: string | null;
  narrowed_by_row_security?: boolean;
  persona_defaults_applied?: boolean;
  cache_status?: string | null;
  /** A newly combined answer used parts re-served from the result cache. */
  cached_parts?: boolean;
  freshness?: {
    is_live: boolean;
    is_stale: boolean;
    last_refreshed_at?: string | null;
    latest_refresh_failed?: boolean | null;
    source_invalidated_at?: string | null;
    source_invalidations?: { invalidated_at: string; last_refreshed_at?: string | null }[];
    oldest_working_table_published_at?: string | null;
  } | null;
}

export interface CalculationStep {
  step: number;
  step_number?: number;
  description?: string;
  name?: string;
  measure?: string | null;
  value?: unknown;
  formatted_value?: string;
  formula?: string;
  sql?: string;
  result_preview?: string;
}

export interface ChartMember {
  key: string;
  label: string;
}

export interface ResultTable {
  table_columns?: string[];
  table_rows?: Record<string, unknown>[];
  /** Columns with exact numeric text in the table payload. */
  decimal_columns?: readonly string[];
  /** Display text for table_rows, indexed in the same order. */
  table_display_rows?: Record<string, string>[];
  /** Disambiguated dimension captions, indexed in table row order. */
  table_member_labels?: Record<string, string>[];
}

export interface ResultMeta {
  route_reason?: string;
  cache_status?: string | null;
  cached_parts?: boolean;
  chart_color_palette?: string;
  drill_scope?: {
    model_id: string;
    deployed_version_id: string;
    persona_id: string | null;
    fact_group_id: string | null;
    filters?: { dimension: string; operator: string; value: unknown }[];
  };
  version: number;
  result_id: string | null;
  completeness: "complete" | "partial" | "unknown";
  overflow: boolean | null;
  reasons: string[];
  rows_returned: number | null;
  effective_row_limit: number | null;
  limit_source:
    | "user_requested"
    | "system_default"
    | "excel_query_max"
    | "derived"
    | "unknown";
  user_requested_limit: number | null;
  total_rows: number | null;
  total_rows_lower_bound: number | null;
  partial_step_indexes?: number[];
  /** Ordered output keys of the governed query result, before chart projection. */
  result_columns?: string[];
  /** Output keys whose exact decimals are serialized as strings. */
  decimal_columns?: string[];
  number_formats_unavailable?: boolean;
  /** Row security narrowed this answer, including to no rows. */
  narrowed_by_row_security?: boolean;
  /** Table presentation for HTML answers. Null means the table is hidden. */
  table?: ResultTable | null;
  /** Governed display text for the result sample, in sample row order. */
  sample_display_rows?: Record<string, string>[];
  /** Typed dimension tuples and captions, in sample row order. */
  sample_members?: ChartMember[];
  /** Disambiguated dimension captions, indexed in sample row order. */
  sample_member_labels?: Record<string, string>[];
  /** Declared types keyed by the governed query's bound dimension output names. */
  column_types?: Record<string, string>;
  /** Measure formats of this answer. A null format overrides the measure's declared one. */
  annotation?: { measures: Record<string, { format: string | null; worksheet_format?: string }> };
  /** Currency of each output column shown as money. */
  currency_columns?: Record<string, string>;
  /** Governed output roles. An omitted key has no established role. */
  column_roles?: ResultColumnRoles;
}

export type ResultColumnRoles = Partial<Record<string, "dimension" | "measure">>;

export interface TurnResponse {
  id: string;
  conversation_id: string;
  turn_index: number;
  user_message: string;
  answer_text: string | null;
  status: string;
  latency_ms: number | null;
  thought_summary: string | null;
  semantic_query: unknown | null;
  shape_id?: string | null;
  routed_sql: string | null;
  route: string | null;
  citations: Citation[] | null;
  user_feedback: { vote: string; comment: string | null } | null;
  judge_verdict: string | null;
  judge_reasoning: string | null;
  judge_metrics: Record<string, number> | null;
  guardrail_actions: unknown[] | null;
  usage_input_tokens: number | null;
  usage_output_tokens: number | null;
  rendered_output: string | null;
  llm_plan: unknown | null;
  query_result_rows: number | null;
  query_result_sample: Record<string, unknown>[] | null;
  result_meta?: ResultMeta | null;
  calculation_steps: CalculationStep[] | null;
  chart_type: string | null;
  provider: string | null;
  judge_pending: boolean | undefined;
  block_message?: string | null;
  /** The send key that reserved this turn; a client follows its own send by it. */
  idempotency_key?: string | null;
}

export type CalculationStepWire = Omit<CalculationStep, "step"> & { step?: number };

export type CitationWireResponse = Omit<
  Citation, "kind" | "value" | "definition" | "route_type" | "filter_grain"
> & Partial<Pick<Citation, "definition" | "route_type" | "filter_grain">> & {
  kind: string;
  value: unknown;
};

export type TurnWireResponse = Omit<
  Partial<TurnResponse>, "calculation_steps" | "citations" | "user_feedback"
> & Pick<TurnResponse, "id" | "user_message" | "answer_text"> & {
  calculation_steps?: CalculationStepWire[] | null;
  citations?: CitationWireResponse[] | null;
  user_feedback?: (Partial<NonNullable<TurnResponse["user_feedback"]>> & { by?: string }) | null;
};
