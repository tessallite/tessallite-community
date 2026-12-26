import templates from "./expressionTemplates.json";
import { extractMeasureReferences } from "../expressionBuilder";

export const EXPRESSION_TEMPLATES = templates;

export function resolveFormulaTemplate(template: typeof templates[number], ids: string[],
  measures: { id: string; name: string }[]) {
  const refs = extractMeasureReferences(template.expression);
  if (refs.length !== template.placeholderCount) return null;
  const mapping: Record<string, string> = {};
  const labels: Record<string, string> = {};
  for (let index = 0; index < template.placeholderCount; index++) {
    const measure = measures.find(m => m.id === ids[index]);
    if (!measure?.name) return null;
    mapping[refs[index]] = measure.id;
    labels[refs[index]] = measure.name;
  }
  return { expression: template.expression, mapping, labels };
}
