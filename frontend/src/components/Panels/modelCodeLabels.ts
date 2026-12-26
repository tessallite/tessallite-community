/**
 * User labels for the codes the model service stores on model objects:
 * hierarchy types, dimension kinds, time units and calculations,
 * key-attribute sources, measure-warning severities and model
 * statuses. Model Health alert categories and pocket statuses have their own
 * labels in `components/Builder/modelValidation.ts` and
 * `components/Panels/pocketLabels.ts`. Calendar types use `calendarOptions.ts`.
 *
 * A screen shows such a code through `codeLabel`, never as stored. Each known
 * code has an en.json key `<family>.<code in camelCase>`. A code without a key
 * (a value a newer service sends) is shown as stored, so it stays visible.
 * `src/i18n/i18n.test.ts` checks that every code listed here has its key.
 */
import type {
  HierarchyCreate,
  HierarchyDimensionKind,
  HierarchyTimeCalc,
  HierarchyTimeUnit,
} from "../../api/types";

type Translate = (key: string, vars?: Record<string, string | number>) => string;

export const HIERARCHY_TYPES: HierarchyCreate["type"][] = ["explicit", "date_embedded", "segment"];
export const DIMENSION_KINDS: HierarchyDimensionKind[] = ["time", "geo", "entity"];
export const TIME_UNITS: HierarchyTimeUnit[] = [
  "year",
  "half",
  "quarter",
  "month",
  "week",
  "day",
  "hour",
  "none",
];
/** The grains a time dimension may declare; a dimension may also be minute-grained. */
export const TIME_GRAINS = ["year", "quarter", "month", "week", "day", "hour", "minute"] as const;
export const TIME_CALCS: HierarchyTimeCalc[] = [
  "lag",
  "parallel_period",
  "period_to_date",
  "range",
  "moving_window",
];

/** The code families and the en.json key prefix of each. */
export const CODE_LABEL_FAMILIES = {
  hierarchyType: "hierarchyType",
  dimensionKind: "hierarchyDimensionKind",
  timeUnit: "timeUnit",
  timeCalc: "hierarchyTimeCalc",
  attributeSource: "attributeSource",
  measureWarningSeverity: "measureWarning.severity",
  modelStatus: "modelStatus",
} as const;

export type CodeLabelFamily = keyof typeof CODE_LABEL_FAMILIES;

/** `date_embedded` -> `dateEmbedded`. */
export function codeLabelKey(family: CodeLabelFamily, code: string): string {
  const suffix = code.replace(/_([a-z0-9])/g, (_, c: string) => c.toUpperCase());
  return `${CODE_LABEL_FAMILIES[family]}.${suffix}`;
}

export function codeLabel(t: Translate, family: CodeLabelFamily, code: string | null | undefined): string {
  if (!code) return "";
  const key = codeLabelKey(family, code);
  const label = t(key);
  return label === key ? code : label;
}
