// Bug-9023: the model's data-freshness date is the time of its most recent
// successful data refresh (model-service trust_meta.data_refreshed_at). An
// aggregate, pocket or Named Query refreshed before it is "older than the model
// data". Informational only: it does not change routing or serving.

function toTime(value: string | null | undefined): number | null {
  if (!value) return null;
  const t = Date.parse(value);
  return Number.isNaN(t) ? null : t;
}

export function isOlderThanModelData(
  objectRefreshedAt: string | null | undefined,
  modelDataRefreshedAt: string | null | undefined,
): boolean {
  const obj = toTime(objectRefreshedAt);
  const model = toTime(modelDataRefreshedAt);
  return obj !== null && model !== null && obj < model;
}
