import type { RevertResponse } from "../../api/versionsApi";

type Translate = (key: string, vars?: Record<string, string | number>) => string;

export function restoreEffects(t: Translate, published: boolean): string {
  const retirement = t("versions.restoreAggregatePolicy");
  return published ? `${retirement} ${t("versions.restoreRefreshPolicy")}` : retirement;
}

/**
 * What a finished revert did, for the Versions dialog and the pending-change
 * discard that reuses Revert: whether the restored definition was deployed,
 * then the server's notes on preserved governance and inferred join types.
 */
export function revertOutcomeNote(t: Translate, data: RevertResponse | undefined): string | null {
  if (!data) return null;
  const published =
    data.published === undefined
      ? null
      : t(data.published ? "versions.revertPublishedNote" : "versions.revertNotPublishedNote");
  return [
    published,
    data.published === undefined ? null : restoreEffects(t, data.published),
    data.governance_preserved_note,
    data.join_types_note,
    ...(data.restore_warnings ?? []),
  ]
    .filter(Boolean)
    .join(" ") || null;
}
