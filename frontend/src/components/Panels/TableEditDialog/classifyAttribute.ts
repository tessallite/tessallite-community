// The classification step for a calculated field (user-defined attribute):
// make it a measure, a dimension or a date key. Shared by the Classification
// tab and the calculated-field form (Bug-10642), so both send the same request.
import { dimensionsApi, measuresApi } from "../../../api/client";
import type { DimensionCreate, MeasureCreate } from "../../../api/types";

export type AttributeRole = "measure" | "dimension" | "date_key";

export function toDisplayName(col: string): string {
  return col
    .replace(/_/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

export async function classifyUserDefinedAttribute(
  projectId: string,
  modelId: string,
  attribute: { id: string; name: string },
  role: AttributeRole,
): Promise<void> {
  if (role === "measure") {
    const payload: MeasureCreate = {
      name: attribute.name,
      display_name: toDisplayName(attribute.name),
      default_agg: "sum",
      user_defined_attribute_id: attribute.id,
    };
    await measuresApi.create(projectId, modelId, payload);
    return;
  }
  const payload: DimensionCreate = {
    name: attribute.name,
    display_name: toDisplayName(attribute.name),
    user_defined_attribute_id: attribute.id,
    ...(role === "date_key" ? { is_time_dim: true } : {}),
  };
  await dimensionsApi.create(projectId, modelId, payload);
}
