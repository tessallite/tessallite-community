// Conformed (shared) dimensions: one project identity, bound per model to one
// Dimension of each FactGroup that shares it. Mirrors
// shared/schemas/domains/conformed_dimensions.py.

export interface FactGroupDimensionBindingCreate {
  fact_group_id: string;
  dimension_id: string;
}

export interface FactGroupDimensionBinding extends FactGroupDimensionBindingCreate {
  id: string;
  model_id: string;
  fact_group_name?: string | null;
  dimension_name?: string | null;
  conformed_dimension_id: string;
  created_at: string;
  updated_at: string;
}

export interface ConformedDimensionCreate {
  name: string;
  display_name?: string | null;
  bindings: FactGroupDimensionBindingCreate[];
}

export interface ConformedDimensionUpdate {
  name?: string;
  display_name?: string | null;
  bindings?: FactGroupDimensionBindingCreate[];
}

/** `bindings` lists this model's bindings only; empty for an identity bound only in other models. */
export interface ConformedDimension {
  id: string;
  project_id: string;
  /** Owning model; null when the owner was deleted. Name is unique per owner (project.model.object). */
  owner_model_id?: string | null;
  owner_model_slug?: string | null;
  name: string;
  display_name?: string | null;
  bindings: FactGroupDimensionBinding[];
  created_at: string;
  updated_at: string;
}

/** One dimension of this model assessed against the identity's binding in another model. */
export interface ConformedDimensionCandidate {
  dimension_id: string;
  dimension_name: string;
  column_name: string;
  data_type: string;
  type_match: boolean;
  level_match: boolean | null;
  overlap: number | null;
  matched_values: number | null;
  sampled_values: number | null;
  /** Names look alike. A hint only: never part of the rank. */
  name_hint: boolean;
  notes: string[];
}

export interface ConformedDimensionCandidates {
  conformed_dimension_id: string;
  reference_model_id: string;
  reference_dimension_id: string;
  reference_dimension_name: string;
  reference_column_name: string;
  candidates: ConformedDimensionCandidate[];
}
