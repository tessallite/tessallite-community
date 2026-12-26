import type { Measure, MeasureCreate } from "../../api/types";
import { isCalculatedMeasure, isCompositeMeasure, isTimeVariantMeasure } from "@tessallite/shared-ui/utils/measureKind";

/**
 * Bug-10503: the only fields model-service accepts on a composite measure
 * PATCH (measures.py update_measure). A composite is defined by its program;
 * source, expression, aggregation and variant fields are refused with 400.
 */
const COMPOSITE_FIELDS = [
  "name",
  "display_name",
  "description",
  "display_folder",
  "format",
  "is_hidden",
  "measure_type",
  "composite_program",
] as const;

/**
 * Fields a calculated measure cannot carry: it reads other measures, so
 * model-service refuses a PATCH that names a source or a time variant, even
 * with null (measures.py update_measure). Leaving them out loses nothing.
 */
const NOT_ON_CALCULATED = [
  "source_table_id",
  "source_column_name",
  "user_defined_attribute_id",
  "variant_kind",
  "variant_of_measure_id",
  "variant_n",
] as const;

/** Keep only the fields a composite measure write accepts. */
export function compositePatchPayload(
  payload: Record<string, unknown>,
): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const key of COMPOSITE_FIELDS) {
    if (key in payload) out[key] = payload[key];
  }
  return out;
}

/**
 * Map a persisted measure to a create-shaped payload so undo/redo can restore
 * it (Bug-8227). Used to build the inverse op for a delete (re-create) and the
 * prior-values op for an update.
 */
export function measureToPayload(m: Measure): Record<string, unknown> {
  if (isCompositeMeasure(m)) {
    // Bug-10503: undo of an edit PATCHes these fields back and undo of a
    // delete re-creates from them, so the program must travel with them.
    return {
      name: m.name,
      display_name: m.display_name || m.name,
      description: m.description ?? null,
      display_folder: m.display_folder ?? null,
      format: m.format,
      is_hidden: Boolean(m.declared_is_hidden ?? m.is_hidden),
      measure_type: m.measure_type,
      composite_program: m.composite_program ?? null,
    };
  }
  // Use ?? null (not ?? undefined) so undo actively resets a newly-set field
  // (null->value) back to null via the PATCH, instead of omitting the key and
  // silently leaving the new value (Fable review finding 3).
  const payload: Record<string, unknown> = {
    name: m.name,
    display_name: m.display_name || m.name,
    description: m.description ?? null,
    display_folder: m.display_folder ?? null,
    source_table_id: m.source_column_name ? m.source_table_id : null,
    source_column_name: m.source_column_name ?? null,
    user_defined_attribute_id: m.user_defined_attribute_id ?? null,
    measure_type: m.measure_type,
    expression: m.expression ?? null,
    calc_agg_mode: m.calc_agg_mode ?? null,
    default_agg: (m.default_agg as MeasureCreate["default_agg"]) || "sum",
    data_type: m.data_type,
    format: m.format,
    is_hidden: Boolean(m.declared_is_hidden ?? m.is_hidden),
    is_additive: !m.non_additive_declared,
    semi_additive_behavior: m.semi_additive_behavior ?? null,
    semi_additive_account_column_id: m.semi_additive_account_column_id ?? null,
    variant_kind: m.variant_kind ?? null,
    variant_of_measure_id: m.variant_of_measure_id ?? null,
    variant_n: m.variant_n ?? null,
    calendar_model_table_id: m.calendar_model_table_id ?? null,
    hierarchy_id: m.hierarchy_id ?? null,
    date_dimension_column_id: m.date_dimension_column_id ?? null,
    date_dimension_uda_id: m.date_dimension_uda_id ?? null,
    cross_model_source_model_id: m.cross_model_source_model_id ?? null,
    cross_model_source_measure_id: m.cross_model_source_measure_id ?? null,
  };
  if (isCalculatedMeasure(m) && !isTimeVariantMeasure(m)) {
    for (const key of NOT_ON_CALCULATED) delete payload[key];
  }
  return payload;
}
