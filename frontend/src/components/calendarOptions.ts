import { calendarApi } from "../api/client";

export function calendarTypesQuery(projectId: string, modelId: string, sourceId: string) {
  return {
    queryKey: ["calendarTypes", projectId, modelId, sourceId],
    queryFn: () => calendarApi.types(projectId, modelId, sourceId),
    staleTime: 5 * 60 * 1000,
  };
}

export function calendarTypeLabel(
  t: (key: string, vars?: Record<string, string | number>) => string,
  type: string,
  pattern?: string | null,
) {
  if (type === "retail_445" && pattern) return t("calendar.retailPatternValue", { pattern });
  const labels: Record<string, string> = {
    iso_week: "isoWeek",
    retail_445: "retail445",
    thai_buddhist: "thaiBuddhist",
  };
  const key = `calendar.${labels[type] ?? type}`;
  const label = t(key);
  return label === key ? type : label;
}
