/** Report Builder writes live formulas or one batch of static KPI values. */
import type { Kpi, Measure } from '../types/tessallite';
import { planKpiCubeEligibility, type KpiCubeEligibility } from './measureFormulaInsert';
import { escapeLiteralString } from './officeSpike';

export interface ScorecardKpi {
  id: string;
  name: string;
  display_name: string | null;
  valueMeasureName: string | null;
  goalMeasureName: string | null;
  goalLiteral?: number | null;
  updated_at?: string;
  /**
   * Bug-6728: the XMLA eligibility of this KPI. Composite-expression KPIs
   * and undeployed KPIs cannot resolve CUBE formulas, so the scorecard
   * insert must route them to literal values or warnings.
   */
  cubeEligibility: KpiCubeEligibility;
}

export interface EvaluatedScorecardKpi extends ScorecardKpi {
  evaluatedValue?: number | null;
  evaluatedGoal?: number | null;
  evaluatedStatus?: number | null;
}

export function buildLiteralScorecardRows(
  kpis: readonly EvaluatedScorecardKpi[],
): (string | number)[][] {
  return kpis.map(kpi => [
    kpi.display_name || kpi.name,
    kpi.evaluatedValue ?? '',
    kpi.evaluatedGoal ?? kpi.goalLiteral ?? '',
    kpi.evaluatedStatus ?? '',
  ]);
}

function escapeFormulaString(s: string): string {
  return s.replace(/"/g, '""');
}

/**
 * Bug-7393 (adversarial R3): the formula-mode scorecard writes ALL four columns
 * of each row through the Excel FORMULA channel (`range.formulas`, useExcel.ts).
 * Columns 1-3 are `=TESSALLITE.KPI(...)` calls whose interpolated name is
 * quote-escaped and stays INSIDE a string literal. Column 0 is the KPI's raw
 * display label — model-author metadata that a modeller (lower privilege than
 * the analyst inserting the scorecard) or a malicious model import controls. If
 * that label begins with a formula trigger (`=`, `+`, `-`, `@`, or a leading
 * tab/CR/LF), the formula channel would parse it as a LIVE formula and execute
 * it on the analyst's machine (CWE-1236, same class as the static-insert path).
 *
 * Neutralise it with the shared literal-escape rule (`escapeLiteralString`,
 * the one rule every cell write uses, Bug-10620): a leading `'` makes Excel
 * treat the cell as literal text while the displayed label stays correct. Only
 * the label is guarded; the `=TESSALLITE.KPI(...)` formula cells are
 * intentional formulas.
 */
export function buildFormulaScorecardRows(
  kpis: readonly EvaluatedScorecardKpi[],
  modelSlug: string,
): string[][] {
  const m = escapeFormulaString(modelSlug);
  const kpiFn = 'TESSALLITE.KPI';
  return kpis.map(kpi => {
    const label = kpi.display_name || kpi.name;
    const kpiName = escapeFormulaString(kpi.name);
    return [
      // Bug-7393 (R3): the label is written to the formula channel, so a
      // formula-leading label must be neutralised before it can execute.
      escapeLiteralString(label),
      `=${kpiFn}("${m}","${kpiName}","value")`,
      `=${kpiFn}("${m}","${kpiName}","goal")`,
      `=${kpiFn}("${m}","${kpiName}","status")`,
    ];
  });
}

/**
 * Build the scorecard insert payload for one KPI given a measure id->name map.
 */
export function buildScorecardKpi(
  kpi: Kpi,
  measuresById: Map<string, Measure>,
  knownMeasureIds?: readonly string[],
  knownMeasureNames?: readonly string[],
): ScorecardKpi {
  const valueMeasureName = kpi.value_measure_id && !kpi.native_metadata?.value_governed
    ? measuresById.get(kpi.value_measure_id)?.name ?? null
    : null;
  const goalMeasureName = kpi.goal_measure_id
    ? measuresById.get(kpi.goal_measure_id)?.name ?? null
    : null;
  const goalLiteral = (kpi.goal_measure_id == null && kpi.target_type === 'static')
    ? kpi.target_value
    : null;
  return {
    id: kpi.id,
    name: kpi.name,
    display_name: kpi.display_name,
    valueMeasureName,
    goalMeasureName,
    goalLiteral,
    updated_at: kpi.updated_at,
    cubeEligibility: planKpiCubeEligibility(kpi, knownMeasureIds, knownMeasureNames),
  };
}

/**
 * Build the scorecard payload for a list of KPIs, dropping deprecated ones.
 * Threads both measure ids and names for the eligibility check.
 */
export function buildScorecardPayload(kpis: Kpi[], measures: Measure[]): ScorecardKpi[] {
  const byId = new Map(measures.map(m => [m.id, m]));
  const measureIds = measures.map(m => m.id);
  const measureNames = measures.map(m => m.name);
  return kpis
    .filter(k => k.certification_status !== 'deprecated')
    .map(k => buildScorecardKpi(k, byId, measureIds, measureNames));
}
