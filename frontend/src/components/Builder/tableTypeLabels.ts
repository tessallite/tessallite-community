/**
 * Translated table-type texts for the canvas card badge and the table-type
 * legend. Colours stay in `theme/tokens.ts` (`nodeHeader`); the words live in
 * i18n so badges follow the user's language.
 */
export const TABLE_TYPES = ["fact", "dim_detail", "dim_aggregate", "calendar", "unclassified"] as const;

type T = (key: string) => string;

export function tableTypeBadge(t: T, type: string | null | undefined): string {
  switch (type) {
    case "fact": return t("tableType.badge.fact");
    case "dim_detail": return t("tableType.badge.dimDetail");
    case "dim_aggregate": return t("tableType.badge.dimAggregate");
    case "calendar": return t("tableType.badge.calendar");
    default: return t("tableType.badge.unclassified");
  }
}

export function tableTypeName(t: T, type: string | null | undefined): string {
  switch (type) {
    case "fact": return t("tableType.name.fact");
    case "dim_detail": return t("tableType.name.dimDetail");
    case "dim_aggregate": return t("tableType.name.dimAggregate");
    case "calendar": return t("tableType.name.calendar");
    default: return t("tableType.name.unclassified");
  }
}
