/** Pure helpers for the Query shapes form. Parent persistence stays JSON text. */

export const HIDDEN_FAMILIES = new Set(["guards", "review_table_coverage"]);
export const NEW_SHAPE_ID_RE = /^[a-z][a-z0-9_-]*$/;
export const MAX_SHAPE_ID_LENGTH = 80;
export const COUNT_CHOICES = [0, 1, 2, 3, 4, 5, 6];

export const CHART_CHOICES: Record<string, string[]> = {
  kpi: ["kpi", "table"],
  kpi_set: ["kpi", "table"],
  breakdown: ["bar", "h_bar", "table"],
  grouped_comparison: ["grouped_bar", "table"],
  ranking: ["h_bar", "bar", "table"],
  stacked_composition: ["pie", "bar", "h_bar", "table"],
  time_series: ["line", "bar", "table"],
  multi_metric_time: ["multi_line_wide", "table"],
  multi_series_time: ["multi_line", "table"],
  detail_table: ["table"],
  distribution: ["bar"],
};

const CHART_MANDATORY_CHECKS: Record<string, string[]> = {
  pie: ["pie_suitable"],
  line: ["time_series"],
  multi_line: ["time_series", "multi_series"],
  multi_line_wide: ["time_series"],
  bar: ["category_limit"],
  h_bar: ["category_limit"],
};

// Result condition -> presentations a rule may select. Mirrors
// RESULT_RULE_CHARTS in agent-service src/planning/result_rules.py.
export const RESULT_RULE_CHARTS: Record<string, string[]> = {
  single_row: ["kpi", "table"],
  percent_of_whole: ["pie", "table"],
};

export type ResultRule = { when: string; chart: string };

export type ShapeMatch = {
  axes?: number;
  temporal?: number;
  categories?: number;
  values?: number;
  min_values?: number;
  max_values?: number;
  min_categories?: number;
  max_categories?: number;
};

export type RendererBinding = Record<string, string>;

export type ShapeEntry = {
  id: string;
  shape: string;
  match: ShapeMatch;
  renderer_binding: RendererBinding;
  required_constraints: unknown;
  data_quality_checks: string[];
  fallback: string;
  narration_fact_contract: string;
  insight_fact_contract?: string;
  description?: string;
  planner_instructions?: string;
  narration_instructions?: string;
  result_rules?: ResultRule[];
};

export type ShapeDocument = {
  version: number;
  family_order: string[];
  families: Record<string, ShapeEntry[]>;
};

export type ListedEntry = { family: string; entry: ShapeEntry };

export type ValueRule = "any" | "exact" | "range";

export function cloneJson<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

export function serializeDocument(doc: ShapeDocument): string {
  return JSON.stringify(doc, null, 2);
}

export function isShapeDocument(value: Record<string, unknown> | null): value is ShapeDocument {
  if (!value) return false;
  if (typeof value.version !== "number") return false;
  if (!Array.isArray(value.family_order)) return false;
  if (!value.families || typeof value.families !== "object" || Array.isArray(value.families)) {
    return false;
  }
  return true;
}

export function isEditableEntry(family: string, _entry: ShapeEntry): boolean {
  return !HIDDEN_FAMILIES.has(family);
}

export function listEditable(doc: ShapeDocument): ListedEntry[] {
  return doc.family_order.flatMap((family) =>
    (doc.families[family] ?? []).map((entry) => ({ family, entry })),
  ).filter(({ family, entry }) => isEditableEntry(family, entry));
}

export function findListed(doc: ShapeDocument, id: string): ListedEntry | undefined {
  return listEditable(doc).find(({ entry }) => entry.id === id);
}

export function allEntries(doc: ShapeDocument): ShapeEntry[] {
  return Object.values(doc.families).flat();
}

export function displayName(
  entry: ShapeEntry,
  t: (key: string) => string,
): string {
  const key = `agent.shapes.names.${entry.id}`;
  const translated = t(key);
  if (translated !== key) return translated;
  if (entry.description) return entry.description;
  return entry.id.split("_").join(" ");
}

export function countChoices(current: number | undefined): number[] {
  const extra = Number.isInteger(current) && current !== undefined ? [current] : [];
  return [...new Set([...COUNT_CHOICES, ...extra])].sort((a, b) => a - b);
}

export function valueRuleFromMatch(match: ShapeMatch): ValueRule {
  if (match.values !== undefined) return "exact";
  if (match.min_values !== undefined || match.max_values !== undefined) return "range";
  return "any";
}

export function allowedCharts(entry: ShapeEntry, originalBinding: RendererBinding): string[] {
  const current = entry.renderer_binding?.chart || "table";
  if (entry.shape === "matrix") {
    const base = originalBinding.chart ? ["stacked_bar", "table"] : ["table"];
    return [...new Set([...base, current])];
  }
  const listed = CHART_CHOICES[entry.shape] ?? ["table"];
  return [...new Set([...listed, current])];
}

function axisFromBinding(binding: RendererBinding): string {
  if (binding.segment) return binding.segment;
  if (binding.x) return binding.x;
  if (binding.y && binding.y !== "value") return binding.y;
  return "category";
}

export function rewriteChartBinding(
  entry: ShapeEntry,
  chart: string,
  originalBinding: RendererBinding,
): ShapeEntry {
  const old = { ...originalBinding };
  const axis = axisFromBinding(old);
  const resolvedAxis = axis === "value" ? "category" : axis;
  let renderer_binding: RendererBinding;
  if (chart === "table") {
    renderer_binding = {};
  } else if (chart === "h_bar") {
    renderer_binding = { chart, x: "value", y: resolvedAxis };
  } else if (chart === "bar") {
    renderer_binding = { chart, x: resolvedAxis, y: "value" };
  } else if (chart === "pie") {
    renderer_binding = { chart, segment: resolvedAxis, value: "value" };
  } else {
    renderer_binding = { ...old, chart };
  }

  const next: ShapeEntry = { ...entry, renderer_binding };
  const originalChart = originalBinding.chart || "table";
  if (chart !== "table" && chart !== originalChart) {
    const required = CHART_MANDATORY_CHECKS[chart] ?? [];
    const checks = new Set(next.data_quality_checks ?? []);
    for (const name of required) checks.add(name);
    next.data_quality_checks = [...checks];
  }
  return next;
}

export function patchEntry(
  doc: ShapeDocument,
  id: string,
  updater: (entry: ShapeEntry) => ShapeEntry,
): ShapeDocument {
  const next = cloneJson(doc);
  for (const family of Object.keys(next.families)) {
    const index = next.families[family].findIndex((entry) => entry.id === id);
    if (index >= 0) {
      next.families[family] = next.families[family].map((entry, i) =>
        i === index ? updater(cloneJson(entry)) : entry,
      );
      return next;
    }
  }
  return next;
}

export function setOptionalText(
  entry: ShapeEntry,
  key: "description" | "planner_instructions" | "narration_instructions",
  value: string,
): ShapeEntry {
  const next = { ...entry };
  if (value === "") delete next[key];
  else next[key] = value;
  return next;
}

export function resultRuleChart(entry: ShapeEntry, when: string): string {
  return entry.result_rules?.find((rule) => rule.when === when)?.chart ?? "";
}

/** Set, replace or (chart === "") remove the rule for one condition. */
export function setResultRule(entry: ShapeEntry, when: string, chart: string): ShapeEntry {
  const rules = (entry.result_rules ?? []).filter((rule) => rule.when !== when);
  if (chart !== "") rules.push({ when, chart });
  const order = Object.keys(RESULT_RULE_CHARTS);
  rules.sort((a, b) => order.indexOf(a.when) - order.indexOf(b.when));
  const next = { ...entry };
  if (rules.length === 0) delete next.result_rules;
  else next.result_rules = rules;
  return next;
}

export function patchMatchCount(
  match: ShapeMatch,
  key: "categories" | "temporal" | "axes",
  raw: string,
): ShapeMatch {
  const next = { ...match };
  if (raw === "") delete next[key];
  else next[key] = Number(raw);
  return next;
}

export function patchMatchValues(
  match: ShapeMatch,
  rule: ValueRule,
  minRaw: string,
  maxRaw: string,
): ShapeMatch {
  const next = { ...match };
  delete next.values;
  delete next.min_values;
  delete next.max_values;
  if (rule === "exact" && minRaw !== "") next.values = Number(minRaw);
  if (rule === "range") {
    if (minRaw !== "") next.min_values = Number(minRaw);
    if (maxRaw !== "") next.max_values = Number(maxRaw);
  }
  return next;
}

export function seedOriginalBindings(
  doc: ShapeDocument,
  into: Map<string, RendererBinding>,
): void {
  for (const { entry } of listEditable(doc)) {
    if (!into.has(entry.id)) {
      into.set(entry.id, cloneJson(entry.renderer_binding ?? {}));
    }
  }
}

export type AddShapeResult =
  | { ok: true; doc: ShapeDocument; id: string }
  | { ok: false; error: "invalid_id" | "duplicate" | "missing" };

export function addClonedShape(
  doc: ShapeDocument,
  sourceId: string,
  newId: string,
): AddShapeResult {
  const id = newId.trim();
  if (!NEW_SHAPE_ID_RE.test(id) || id.length > MAX_SHAPE_ID_LENGTH) {
    return { ok: false, error: "invalid_id" };
  }
  if (allEntries(doc).some((entry) => entry.id === id)) {
    return { ok: false, error: "duplicate" };
  }
  const found = findListed(doc, sourceId);
  if (!found) return { ok: false, error: "missing" };
  const next = cloneJson(doc);
  const clone = cloneJson(found.entry);
  clone.id = id;
  next.families[found.family] = [...(next.families[found.family] ?? []), clone];
  return { ok: true, doc: next, id };
}

export type RemoveShapeResult =
  | { ok: true; doc: ShapeDocument; nextId: string }
  | { ok: false; error: "last" | "hidden" | "missing" };

export function removeEditableShape(doc: ShapeDocument, id: string): RemoveShapeResult {
  const found = findListed(doc, id);
  if (!found) return { ok: false, error: "missing" };
  if (!isEditableEntry(found.family, found.entry)) return { ok: false, error: "hidden" };
  if (listEditable(doc).length <= 1) return { ok: false, error: "last" };
  const next = cloneJson(doc);
  next.families[found.family] = next.families[found.family].filter((entry) => entry.id !== id);
  if (next.families[found.family].length === 0) {
    delete next.families[found.family];
    next.family_order = next.family_order.filter((family) => family !== found.family);
  }
  const remaining = listEditable(next);
  return { ok: true, doc: next, nextId: remaining[0].entry.id };
}

export function localProblems(
  doc: ShapeDocument,
  t: (key: string, vars?: Record<string, string | number>) => string,
  form?: { valueRule: ValueRule; exactEmpty: boolean },
): string[] {
  const errors: string[] = [];
  for (const { entry } of listEditable(doc)) {
    const label = displayName(entry, t);
    for (const [key, value] of Object.entries(entry.match ?? {})) {
      if (!Number.isInteger(value) || (value as number) < 0) {
        errors.push(t("agent.shapes.countMustBeWhole", { name: label, key }));
      }
    }
    const min = entry.match.min_values;
    const max = entry.match.max_values;
    if (min !== undefined && max !== undefined && min > max) {
      errors.push(t("agent.shapes.minExceedsMax", { name: label }));
    }
  }
  if (form?.valueRule === "exact" && form.exactEmpty) {
    errors.push(t("agent.shapes.exactRequired"));
  }
  return errors;
}
