import type { KpiEvaluateResponse, KpiEvaluateWireResponse } from "./types";

/** Chart coordinates use JS numbers; the server's formatted labels keep exact digits. */
export function kpiEvaluationForDisplay(result: KpiEvaluateWireResponse): KpiEvaluateResponse {
  const number = (value: number | string | null | undefined) =>
    value == null ? null : Number(value);
  return {
    ...result,
    value: number(result.value),
    target: number(result.target),
    trend_pct: number(result.trend_pct),
    trend_pct_normalised: number(result.trend_pct_normalised),
    goal: number(result.goal),
  };
}
