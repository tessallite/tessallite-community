import type { JoinCreate } from "./dimensions";
import type { ModelTableCreate } from "./sources_schema";

export interface FactGroupTableBindingCreate {
  model_table_id: string;
}

export interface FactGroupTableBinding extends FactGroupTableBindingCreate {
  id: string;
  fact_group_id: string;
  created_at: string;
  updated_at: string;
}

export interface FactGroupCreate {
  name: string;
  slug?: string;
  table_bindings?: FactGroupTableBindingCreate[];
}

export interface FactGroupUpdate {
  name?: string;
  slug?: string;
  table_bindings?: FactGroupTableBindingCreate[];
}

export interface FactGroup {
  id: string;
  model_id: string;
  name: string;
  slug: string;
  table_bindings: FactGroupTableBinding[];
  created_at: string;
  updated_at: string;
}

// Fact-group and path assistant (revival plan Lane 3a). Shapes mirror
// shared/semantic/fact_group_assistant.item_payload.
export interface FactGroupPathProof {
  measured: boolean;
  equivalent: boolean | null;
  metrics: Record<string, number | string | null>;
  reason: string | null;
}

export interface FactGroupAssistantPathPair {
  key: string;
  anchor_table_id: string;
  target_table_id: string;
  planned_join_ids: string[];
  alternative_join_ids: string[];
  proof: FactGroupPathProof | null;
}

export interface FactGroupSuggestion {
  name: string;
  fact_table_ids: string[];
  member_table_ids: string[];
  fact_join_ids: string[];
}

export interface FactGroupAssistantOption {
  code: string;
  table_id?: string;
  join_id?: string;
  table_ids?: string[];
  group_ids?: string[];
  components?: string[][];
  cardinality?: string | null;
}

export type FactGroupAssistantKind =
  | "suggested_groups"
  | "group_not_connected"
  | "linked_facts_split"
  | "table_outside_group"
  | "several_paths"
  | "fact_in_two_groups";

export interface FactGroupAssistantItem {
  key: string;
  kind: FactGroupAssistantKind;
  severity: "blocking" | "warning" | "info";
  blocking: boolean;
  group_id: string | null;
  table_ids: string[];
  join_ids: string[];
  situation: "roles" | "direct_vs_indirect" | "fact_loop" | null;
  options: FactGroupAssistantOption[];
  suggestions: FactGroupSuggestion[];
  path_pairs: FactGroupAssistantPathPair[];
}

export interface FactGroupAssistantDecisionCreate {
  item_key: string;
  item_kind: string;
  option_code: string;
  option: Record<string, unknown>;
  evidence: Record<string, unknown>;
}

export interface FactGroupAssistantDecision extends FactGroupAssistantDecisionCreate {
  id: string;
  decided_by: string;
  decided_at: string | null;
}

/** Bug-10504: one write of an assistant option. A table created earlier in
 * the same apply is referred to as its ``ref`` (``@name``). */
export type FactGroupAssistantOperation =
  | {
      op: "create_table_alias";
      ref: string;
      source_id: string;
      table: ModelTableCreate;
    }
  | { op: "create_join"; join: JoinCreate; copy_population_from_join_id?: string }
  | { op: "delete_join"; join_id: string }
  | { op: "create_fact_group"; name: string; table_bindings: { model_table_id: string }[] }
  | { op: "update_fact_group"; group_id: string; table_bindings: { model_table_id: string }[] }
  | { op: "delete_fact_group"; group_id: string; confirmed_binding_ids?: string[] };

export interface FactGroupAssistantApplyRequest {
  decision: FactGroupAssistantDecisionCreate;
  operations: FactGroupAssistantOperation[];
}

export interface FactGroupAssistantApplyResponse {
  decision: FactGroupAssistantDecision;
  created_tables: Record<string, string>;
}

/** ``detail`` of a failed apply: nothing was saved. */
export interface FactGroupAssistantApplyError {
  code: "assistant_apply_step_failed";
  message: string;
  step: number;
  step_count: number;
  operation: FactGroupAssistantOperation["op"] | "record_decision";
  target: string;
  reason: string;
  reason_status: number;
  changed: false;
  fact_group_binding_ids?: string[];
}

export interface FactGroupAssistant {
  items: FactGroupAssistantItem[];
  blocking: number;
  decisions: FactGroupAssistantDecision[];
}

export interface FactGroupPathPreview {
  target_table_id: string;
  totals: Record<string, number | string | null>;
  rows: Record<string, unknown>[];
  columns: string[];
}
