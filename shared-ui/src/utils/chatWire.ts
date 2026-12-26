import type { ConversationResponse, ConversationWireResponse } from "../types/conversation";
import type { Citation, TurnResponse, TurnWireResponse } from "../types/turn";

/** Transport adapters supply any host-specific legacy timestamp fallback. */
export function toConversationResponse(
  raw: ConversationWireResponse,
  fallbackTimestamp = "",
): ConversationResponse {
  return {
    id: raw.id,
    project_id: raw.project_id ?? "",
    title: raw.title ?? null,
    pinned_at: raw.pinned_at ?? null,
    started_at: raw.started_at ?? raw.created_at ?? fallbackTimestamp,
    last_active_at: raw.last_active_at ?? raw.created_at ?? fallbackTimestamp,
    deleted_at: raw.deleted_at ?? null,
    persona_id: raw.persona_id ?? null,
    model_personas: raw.model_personas ?? {},
    requires_persona_reselection: raw.requires_persona_reselection ?? false,
    pinned_model_id: raw.pinned_model_id ?? null,
  };
}

export function toTurnResponse(t: TurnWireResponse): TurnResponse {
  return {
    id: t.id,
    conversation_id: t.conversation_id ?? "",
    turn_index: t.turn_index ?? 0,
    user_message: t.user_message,
    answer_text: t.answer_text,
    status: t.status ?? "completed",
    latency_ms: t.latency_ms ?? null,
    thought_summary: t.thought_summary ?? null,
    semantic_query: t.semantic_query ?? null,
    routed_sql: t.routed_sql ?? null,
    route: t.route ?? null,
    citations: t.citations?.map((c) => ({
      kind: c.kind as Citation["kind"],
      id: c.id,
      name: c.name,
      display_name: c.display_name,
      // The agent service withholds a value the saved answer does not establish.
      value: c.value as Citation["value"],
      definition: c.definition ?? null,
      route_type: c.route_type ?? null,
      filter_grain: c.filter_grain ?? null,
      narrowed_by_row_security: c.narrowed_by_row_security ?? t.result_meta?.narrowed_by_row_security,
      persona_defaults_applied: c.persona_defaults_applied,
      cache_status: c.cache_status ?? t.result_meta?.cache_status,
      cached_parts: c.cached_parts ?? t.result_meta?.cached_parts,
      freshness: c.freshness,
    })) ?? null,
    user_feedback: t.user_feedback
      ? { vote: t.user_feedback.vote ?? "", comment: t.user_feedback.comment ?? null }
      : null,
    judge_verdict: t.judge_verdict ?? null,
    judge_reasoning: t.judge_reasoning ?? null,
    judge_metrics: t.judge_metrics ?? null,
    guardrail_actions: t.guardrail_actions ?? null,
    usage_input_tokens: t.usage_input_tokens ?? null,
    usage_output_tokens: t.usage_output_tokens ?? null,
    rendered_output: t.rendered_output ?? null,
    llm_plan: t.llm_plan ?? null,
    query_result_rows: t.query_result_rows ?? null,
    query_result_sample: t.query_result_sample ?? null,
    result_meta: t.result_meta ?? null,
    calculation_steps: t.calculation_steps?.map((cs, i) => ({
      ...cs,
      step: cs.step ?? cs.step_number ?? i + 1,
    })) ?? null,
    chart_type: t.chart_type ?? null,
    shape_id: t.shape_id ?? null,
    provider: t.provider ?? null,
    block_message: t.block_message,
    idempotency_key: t.idempotency_key ?? null,
    judge_pending: t.judge_pending ?? t.status === "judge_pending",
  };
}
