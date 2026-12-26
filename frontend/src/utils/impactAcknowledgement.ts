import type { ImpactSummaryModel } from "../api/types_domains/model_impact";

/**
 * The service's confirm step for an edit that affects other objects.
 *
 * It answers 409 with ``code: IMPACT_ACKNOWLEDGEMENT_REQUIRED`` and a plain
 * ``message`` saying what will happen. The caller shows the message, and on
 * confirmation repeats the request with the ``X-Impact-Acknowledged`` header.
 * Returns the message, or null when *err* is not such an answer.
 */
export function impactAcknowledgementMessage(err: unknown): string | null {
  const response = (err as { response?: { status?: number; data?: unknown } } | null)?.response;
  if (!response || response.status !== 409) return null;
  const detail = (response.data as { detail?: unknown } | null)?.detail;
  if (!detail || typeof detail !== "object") return null;
  const { code, message } = detail as { code?: unknown; message?: unknown };
  if (code !== "IMPACT_ACKNOWLEDGEMENT_REQUIRED") return null;
  return typeof message === "string" && message ? message : null;
}

export function impactAcknowledgementId(err: unknown): string | null {
  const response = (err as { response?: { data?: { detail?: { analysis_id?: unknown } } } } | null)?.response;
  const value = response?.data?.detail?.analysis_id;
  return typeof value === "string" && value ? value : null;
}

/** What the service says a guarded delete does to the objects that depend on it. */
export interface DeleteImpactSummary {
  /** Dependent objects that are changed or invalidated. */
  changed: number;
  analysisId: string;
  /** Dependent objects that are removed together with the deleted object. */
  removed: number;
  /** Affected objects per object type, as the service names the types. */
  byObjectType: Record<string, number>;
}

/**
 * The service's confirm step for a delete that affects other objects.
 *
 * It answers 409 with ``code: IMPACT_ACKNOWLEDGEMENT_REQUIRED`` and the impact
 * of the delete (``impact.summary``). The caller shows the impact, and on
 * confirmation repeats the request with the ``X-Impact-Acknowledged`` header.
 * Returns the summary, or null when *err* is not such an answer.
 */
export function deleteImpactToConfirm(err: unknown): DeleteImpactSummary | null {
  return deleteImpactsToConfirm(err)?.[0] ?? null;
}

/** One submitted change can remove several fields; show every target's impact. */
export function deleteImpactsToConfirm(err: unknown): Array<DeleteImpactSummary & { targetName?: string }> | null {
  const response = (err as { response?: { status?: number; data?: unknown } } | null)?.response;
  if (!response || response.status !== 409) return null;
  const detail = (response.data as { detail?: unknown } | null)?.detail;
  if (!detail || typeof detail !== "object") return null;
  const { code, impact, additional_impacts } = detail as { code?: unknown; impact?: unknown; additional_impacts?: unknown[] };
  if (code !== "IMPACT_ACKNOWLEDGEMENT_REQUIRED") return null;
  if (additional_impacts !== undefined && !Array.isArray(additional_impacts)) return null;
  const summaries = [impact, ...(additional_impacts ?? [])].map((item) => {
    const report = item as {
      analysis_id?: unknown; summary?: ImpactSummaryModel; target?: { display_name?: string; name?: string };
    } | null;
    const summary = report?.summary;
    if (!summary || typeof summary !== "object" || typeof report?.analysis_id !== "string" || !report.analysis_id) return null;
    return {
      analysisId: report.analysis_id,
      changed: Number(summary.soft_degrade) || 0,
      removed: Number(summary.cascade_deleted) || 0,
      byObjectType: summary.by_object_type ?? {},
      ...(report?.target ? { targetName: report.target.display_name || report.target.name } : {}),
    };
  });
  // An incomplete batch response cannot be confirmed as if it were complete.
  return summaries.every((item) => item !== null) ? summaries : null;
}

/** Thrown when the modeller is asked to confirm a delete and does not. */
export class ImpactNotConfirmed extends Error {
  constructor() {
    super("The delete was not confirmed.");
    this.name = "ImpactNotConfirmed";
  }
}


/** Show only the service's dependency summary; private object names stay private. */
export function blockedDeleteMessage(
  err: unknown, t: (key: string, vars?: Record<string, string | number>) => string,
): string | null {
  const response = (err as { response?: { status?: number; data?: unknown } } | null)?.response;
  if (response?.status !== 409) return null;
  const detail = (response.data as { detail?: unknown } | null)?.detail;
  if (!detail || typeof detail !== "object") return null;
  const { code, impact } = detail as { code?: unknown; impact?: { summary?: ImpactSummaryModel } };
  if (code !== "MODEL_DEPENDENCY_CONFLICT") return null;
  const affected = Object.entries(impact?.summary?.by_object_type ?? {})
    .sort(([a], [b]) => a.localeCompare(b))
    .flatMap(([type, count]) => {
      const key = `impactGuard.objectType.${type}`;
      const label = t(key);
      return label === key ? [] : [t("impactGuard.deleteAffectedOfType", { type: label, count })];
    });
  return [t("impactGuard.deleteBlocked"), ...affected].join(" ");
}
