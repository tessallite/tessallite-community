import type { Kpi } from "../api/types";

/**
 * An optional KPI field for a save payload, shared by the KPI editors.
 *
 * A filled field is sent as entered. On create (no saved KPI) an empty field
 * is left out, so the server default applies. On edit an explicit null is sent
 * only when the modeller emptied a field that held a value; a field that was
 * already empty is left out, so its stored form ('' or null) is kept and a
 * save that changes nothing writes nothing.
 */
export function optionalKpiField<T>(
  value: T | "" | null | undefined,
  saved: Kpi | null | undefined,
  key: keyof Kpi,
): T | null | undefined {
  if (value !== "" && value != null) return value;
  if (!saved) return undefined;
  const prior = saved[key];
  return prior === "" || prior == null ? undefined : null;
}
