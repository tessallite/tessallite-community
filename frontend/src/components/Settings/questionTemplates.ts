// Question templates (question_patterns in the shape registry): how the agent
// recognises a question type, how the planner answers it and how the narrator
// presents it. Guidance only — a template never blocks a question.
import type { ShapeDocument } from "./shapesForm";

export type QuestionRecipe = "query" | "kpi" | "definition";

export type QuestionTemplate = {
  id: string;
  recipe_kind: string;
  description: string;
  examples: string[];
  required_slots: string[];
  compatible_tools: string[];
  required_evidence: string[];
  planner_instructions?: string;
  narration_instructions?: string;
};

type WithTemplates = ShapeDocument & {
  question_patterns?: { version: number; entries: QuestionTemplate[] };
};

export const RECIPE_TOOL: Record<QuestionRecipe, string> = {
  query: "query",
  kpi: "evaluate_kpi",
  definition: "describe_model",
};

export function listTemplates(doc: ShapeDocument | null): QuestionTemplate[] {
  return ((doc as WithTemplates | null)?.question_patterns?.entries ?? []) as QuestionTemplate[];
}

export function hasTemplates(doc: ShapeDocument | null): boolean {
  return Boolean((doc as WithTemplates | null)?.question_patterns);
}

/** A registry saved before templates existed uses the built-in set at runtime;
 * the editor shows (and on first edit copies) that set. */
export function withBuiltinTemplates(doc: ShapeDocument, builtin: ShapeDocument | null): ShapeDocument {
  return hasTemplates(doc) ? doc : withTemplates(doc, JSON.parse(JSON.stringify(listTemplates(builtin))));
}

/** The recipe shown in the editor. Earlier labels (direct_query, authored_measure, ...) are query guidance. */
export function recipeOf(template: QuestionTemplate): QuestionRecipe {
  if (template.recipe_kind === "kpi" || template.recipe_kind === "definition") return template.recipe_kind;
  return "query";
}

function withTemplates(doc: ShapeDocument, entries: QuestionTemplate[]): ShapeDocument {
  const current = (doc as WithTemplates).question_patterns;
  return { ...doc, question_patterns: { version: current?.version ?? 1, entries } } as ShapeDocument;
}

export function patchTemplate(
  doc: ShapeDocument,
  id: string,
  updater: (template: QuestionTemplate) => QuestionTemplate,
): ShapeDocument {
  return withTemplates(doc, listTemplates(doc).map((item) => (item.id === id ? updater(item) : item)));
}

export function setRecipe(template: QuestionTemplate, recipe: QuestionRecipe): QuestionTemplate {
  return { ...template, recipe_kind: recipe, compatible_tools: [RECIPE_TOOL[recipe]] };
}

export function setOptional(
  template: QuestionTemplate,
  key: "planner_instructions" | "narration_instructions",
  value: string,
): QuestionTemplate {
  const next = { ...template };
  if (value.trim()) next[key] = value;
  else delete next[key];
  return next;
}

/** One entry per non-empty line (examples) or comma (slots). */
export function splitLines(value: string): string[] {
  return value.split("\n").map((item) => item.trim()).filter(Boolean);
}
export function splitCommas(value: string): string[] {
  return value.split(",").map((item) => item.trim()).filter(Boolean);
}

export type AddResult = { ok: true; doc: ShapeDocument; id: string } | { ok: false; error: "invalid" | "duplicate" };

export function addTemplate(doc: ShapeDocument, sourceId: string, rawId: string): AddResult {
  const id = rawId.trim();
  if (!/^[a-z][a-z0-9_]{1,63}$/.test(id)) return { ok: false, error: "invalid" };
  const entries = listTemplates(doc);
  if (entries.some((item) => item.id === id)) return { ok: false, error: "duplicate" };
  const source = entries.find((item) => item.id === sourceId);
  const fresh: QuestionTemplate = source
    ? { ...JSON.parse(JSON.stringify(source)), id }
    : {
        id, recipe_kind: "query", description: "", examples: [], required_slots: ["measure"],
        compatible_tools: ["query"], required_evidence: ["governed_result"],
      };
  return { ok: true, doc: withTemplates(doc, [...entries, fresh]), id };
}

export function removeTemplate(doc: ShapeDocument, id: string): ShapeDocument {
  return withTemplates(doc, listTemplates(doc).filter((item) => item.id !== id));
}

/** Local checks that mirror the agent's registry validation. */
export function templateProblems(template: QuestionTemplate): string[] {
  const problems: string[] = [];
  if (!template.description?.trim()) problems.push("description");
  if (!template.examples?.length) problems.push("examples");
  if (!template.required_slots?.length) problems.push("required_slots");
  return problems;
}
