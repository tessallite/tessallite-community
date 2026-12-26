/**
 * Builds a KPI DSL expression string from wizard form inputs.
 *
 * Each KPI type has a canonical expression pattern. The wizard generates
 * the expression automatically; the user can then edit it in the formula
 * editor if needed.
 */
import type { KpiType } from "../../api/types";
import type { KpiWizardFormState } from "./types";

export function isChildScoredComposite(type: KpiType | "" | null | undefined, expression?: string | null) {
  return type === "composite" && !expression;
}

function q(name: string): string {
  return `"${name.replace(/"/g, '""')}"`;
}

/**
 * Build an expression from the wizard form state.
 * Returns an empty string if the form doesn't have enough inputs.
 */
export function buildExpression(form: KpiWizardFormState, measures: { id: string; name: string }[]): string {
  const kpiType = form.kpi_type as KpiType;
  if (!kpiType) return "";

  const measureName = (id: string) => {
    const m = measures.find((x) => x.id === id);
    return m ? m.name : "";
  };

  switch (kpiType) {
    case "simple_measure": {
      const valueName = measureName(form.primaryMeasure);
      if (!valueName) return "";
      return `measure(${q(valueName)})`;
    }

    case "ratio": {
      // Expects numerator in primaryMeasure, denominator in secondaryMeasure
      const numName = measureName(form.primaryMeasure);
      const denName = measureName(form.secondaryMeasure);
      if (!numName || !denName) return "";
      return `safe_div(measure(${q(numName)}), measure(${q(denName)}))`;
    }

    case "variance": {
      const valueName = measureName(form.primaryMeasure);
      const compName = measureName(form.secondaryMeasure);
      if (!valueName || !compName) return "";
      return `measure(${q(valueName)}) - measure(${q(compName)})`;
    }

    case "growth_rate": {
      const valueName = measureName(form.primaryMeasure);
      const grain = form.calculation_grain || "month";
      if (!valueName) return "";
      return `pct_change(measure(${q(valueName)}), "${grain}")`;
    }

    case "moving_window": {
      const valueName = measureName(form.primaryMeasure);
      const grain = form.calculation_grain || "month";
      const windowSize = form.window_size || "3";
      if (!valueName) return "";
      return `moving_avg(measure(${q(valueName)}), "${grain}", literal(${windowSize}))`;
    }

    default:
      return "";
  }
}

/**
 * Build a target expression for validation and preview. Implicit prior-period
 * targets remain null when saved so later value edits also update the target.
 */
export function buildTargetExpression(form: KpiWizardFormState, measures: { id: string; name: string }[]): string {
  if (!form.target_type) return "";

  const measureName = (id: string) => {
    const m = measures.find((x) => x.id === id);
    return m ? m.name : "";
  };

  switch (form.target_type) {
    case "none":
      return "";

    case "static":
      if (!form.target_value) return "";
      return `literal(${form.target_value})`;

    case "measure": {
      const name = measureName(form.target_measure_id);
      if (!name) return "";
      return `measure(${q(name)})`;
    }

    case "prior_period": {
      // An explicitly saved target is authored intent. Otherwise compare the
      // complete KPI with its prior value, including growth/window operations.
      if (form.target_expression) return form.target_expression;
      const expression = form.expression || buildExpression(form, measures);
      const grain = form.target_period || form.trend_period || "month";
      if (!expression) return "";
      return `prior_period(${expression}, "${grain}")`;
    }

    case "expression":
      return form.target_expression;

    default:
      return "";
  }
}

// ---------------------------------------------------------------------------
// Template measure reference helpers
// ---------------------------------------------------------------------------

const MEASURE_CALL = String.raw`measure\s*\(\s*"((?:""|[^"])*)"\s*\)`;
const MEASURE_REF_RE = new RegExp(MEASURE_CALL, "gi");
const MEASURE_INPUT_PATTERNS: Partial<Record<KpiType, RegExp>> = {
  simple_measure: new RegExp(`^${MEASURE_CALL}$`, "i"),
  ratio: new RegExp(String.raw`^safe_(?:div|ratio)\s*\(\s*${MEASURE_CALL}\s*,\s*${MEASURE_CALL}\s*\)$`, "i"),
  variance: new RegExp(String.raw`^${MEASURE_CALL}\s*-\s*${MEASURE_CALL}$`, "i"),
};

/** Recognise the whole expression so custom arithmetic stays in the formula editor. */
export function measureInputs(kpiType: KpiWizardFormState["kpi_type"], expression: string) {
  const match = kpiType ? MEASURE_INPUT_PATTERNS[kpiType]?.exec(expression.trim()) : null;
  return match ? match.slice(1).map(name => name.replace(/""/g, '"')) : null;
}

/**
 * Extract unique measure names referenced via `measure("...")` in an expression.
 */
export function extractMeasureReferences(expression: string): string[] {
  const names: string[] = [];
  let m: RegExpExecArray | null;
  const re = new RegExp(MEASURE_REF_RE.source, MEASURE_REF_RE.flags);
  while ((m = re.exec(expression)) !== null) {
    const name = m[1].replace(/""/g, '"');
    if (!names.includes(name)) names.push(name);
  }
  return names;
}

/**
 * Rewrite an expression by replacing template measure names with mapped names.
 *
 * @param expression  The original template expression.
 * @param mapping     Map from template measure name → replacement measure name.
 * @returns           The rewritten expression.
 */
export function rewriteMeasureReferences(
  expression: string,
  mapping: Record<string, string>,
): string {
  return expression.replace(
    new RegExp(MEASURE_REF_RE.source, MEASURE_REF_RE.flags),
    (full, captured: string) => {
      const original = captured.replace(/""/g, '"');
      const replacement = mapping[original];
      if (replacement) {
        return `measure(${q(replacement)})`;
      }
      return full;
    },
  );
}

/** Recognise only the canonical moving-window expression owned by this wizard. */
export function movingWindowInputs(expression: string | null | undefined) {
  const match = /^moving_avg\(measure\("((?:""|[^"])*)"\), "(day|week|month|quarter|year)", literal\((\d+)\)\)$/.exec((expression ?? "").trim());
  return match ? { measureName: match[1].replace(/""/g, '"'), grain: match[2], windowSize: match[3] } : null;
}

/** Recognise the growth-rate expression owned by the wizard's input controls. */
export function growthRateInputs(expression: string | null | undefined) {
  const match = /^pct_change\(measure\("((?:""|[^"])*)"\), "(day|week|month|quarter|year)"\)$/.exec((expression ?? "").trim());
  return match ? { measureName: match[1].replace(/""/g, '"'), grain: match[2] } : null;
}

/** Read the outer moving average's window independently of wizard ownership. */
export function movingWindowSize(expression: string | null | undefined): string | null {
  return /^moving_avg\([\s\S]*,\s*"(?:day|week|month|quarter|year)"\s*,\s*literal\(\s*(\d+)\s*\)\s*\)$/.exec((expression ?? "").trim())?.[1] ?? null;
}
