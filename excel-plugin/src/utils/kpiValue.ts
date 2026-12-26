import type { KpiEvaluateResponse } from '../types/tessallite';

export function kpiWorksheetOutcome(
  evaluation?: Pick<KpiEvaluateResponse, 'evaluation_failed' | 'row_security_restricted' | 'withheld'>,
): 'missing' | 'withheld' | 'failed' | 'restricted' | 'ok' {
  if (!evaluation) return 'missing';
  if (evaluation.withheld) return 'withheld';
  if (evaluation.row_security_restricted) return 'restricted';
  if (evaluation.evaluation_failed) return 'failed';
  return 'ok';
}

/** Convert decimal transport only for Excel numbers; retain exact formatted labels. */
export function kpiForDisplay<T extends {
  value: number | string | null;
  goal: number | string | null;
}>(result: T) {
  return {
    ...result,
    wire: { value: result.value, goal: result.goal },
    value: result.value == null ? null : Number(result.value),
    goal: result.goal == null ? null : Number(result.goal),
  };
}
