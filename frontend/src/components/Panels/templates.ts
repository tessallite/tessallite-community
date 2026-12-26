import { extractMeasureReferences } from "../KpiWizard/expressionBuilder";
import templateData from "./templates.json";

export interface KpiTemplate {
  name: string;
  display_name: string;
  description: string;
  display_folder: string;
  expression: string;
  kpi_type: "simple_measure" | "ratio" | "variance" | "growth_rate" | "moving_window" | "composite";
  direction: "higher_is_better" | "lower_is_better" | "closer_is_better";
  status_graphic: string;
  trend_graphic: string;
  category: string;
}

export interface NamedSetTemplate {
  name: string;
  display_name: string;
  description: string;
  display_folder: string;
  set_expression: string;
  builder_type: "fixed" | "dynamic_top_n" | "filtered" | "advanced_mdx";
  category: string;
}

type TemplateText = "display_name" | "description";

/**
 * Bug-14746: the built-in templates are data (`templates.json`); the name,
 * description and folder a person reads are i18n text keyed by the template
 * `name` and folder, resolved when the gallery shows or applies a template.
 */
export const KPI_TEMPLATES = templateData.kpis as Omit<KpiTemplate, TemplateText>[];
export const NAMED_SET_TEMPLATES = templateData.named_sets as Omit<NamedSetTemplate, TemplateText>[];

export const KPI_CATEGORIES = [...new Set(KPI_TEMPLATES.map((t) => t.category))];
export const NS_CATEGORIES = [...new Set(NAMED_SET_TEMPLATES.map((t) => t.category))];

type Translate = (key: string) => string;

export function localizeKpiTemplate(t: Translate, tmpl: Omit<KpiTemplate, TemplateText>): KpiTemplate {
  return {
    ...tmpl,
    display_name: t(`templateGallery.kpi.${tmpl.name}.name`),
    description: t(`templateGallery.kpi.${tmpl.name}.description`),
    display_folder: t(`templateGallery.folder.${tmpl.display_folder}`),
  };
}

export function localizeNamedSetTemplate(
  t: Translate,
  tmpl: Omit<NamedSetTemplate, TemplateText>,
): NamedSetTemplate {
  return {
    ...tmpl,
    display_name: t(`templateGallery.namedSet.${tmpl.name}.name`),
    description: t(`templateGallery.namedSet.${tmpl.name}.description`),
    display_folder: t(`templateGallery.folder.${tmpl.display_folder}`),
  };
}

export interface TemplateFields {
  measures: ReadonlySet<string>;
  dimensions?: ReadonlySet<string>;
}

/**
 * Example field names of a built-in template that the open model does not
 * offer by exact technical name. Only for the built-in data in
 * `templates.json`, whose sets use flat dimension members and measure
 * references: a template is copied and then customised, so a name listed here
 * is an input the modeller still chooses, never a reason to refuse the
 * template. Authored expressions are admitted by their own validation.
 */
export function unmatchedTemplateFields(
  template: Pick<KpiTemplate, "expression"> | Pick<NamedSetTemplate, "set_expression">,
  fields: TemplateFields,
) {
  if ("expression" in template) {
    return extractMeasureReferences(template.expression).filter(name => !fields.measures.has(name));
  }
  const missing = new Set<string>();
  for (const [, measure, name] of template.set_expression.matchAll(/(\[Measures\]\.)?\[([^\]]+)\]/gi)) {
    const available = measure ? fields.measures : fields.dimensions;
    if (!available?.has(name)) missing.add(name);
  }
  return [...missing];
}
