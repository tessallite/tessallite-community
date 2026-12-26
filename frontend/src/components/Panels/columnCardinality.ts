import type { ColumnStatistics } from "../../api/types";

type Translate = (key: string, vars?: Record<string, string | number>) => string;

type CardinalitySource = Pick<
  ColumnStatistics,
  | "distinct_count"
  | "row_count"
  | "sample_rows"
  | "sample_covers_table"
  | "distinct_count_estimated"
  | "computed_at"
  | "last_error"
>;

/** How far a column's distinct count can be read as a table-wide figure.
 *
 * A partial sample's distinct count is a floor and its share is over the
 * sampled rows only; a read of the whole table counts its own rows; catalogue
 * counts and shares are estimates. Legacy shares remain approximate.
 *
 * When the latest column probe failed, `lastError` holds its explanation and
 * `retained` distinguishes previously collected statistics from a first-probe
 * failure; provenance (`partial`, `estimated`, `unrecorded`) stays independent. */
export interface ColumnCardinality {
  partial: boolean;
  estimated: boolean;
  unrecorded: boolean;
  /** Latest column-probe error when collection failed, or null after a successful probe. */
  lastError: string | null;
  /** True when the latest column probe failed. */
  failed: boolean;
  /** True when a previously collected distinct count is retained after a failed probe. */
  retained: boolean;
  /** Rows the share is over. */
  rows: number | null;
  /** Distinct share of `rows`, or null when it cannot be computed. */
  share: number | null;
}

export function columnCardinality(c: CardinalitySource, tableRowCount: number | null = null): ColumnCardinality {
  const partial = c.sample_covers_table === false && c.sample_rows != null;
  const estimated = c.distinct_count_estimated === true;
  const unrecorded = !estimated && c.sample_covers_table == null;
  const lastError = typeof c.last_error === "string" && c.last_error.trim().length > 0
    ? c.last_error.trim()
    : null;
  const failed = lastError !== null;
  const retained = failed && c.computed_at != null && c.distinct_count != null;
  // Only a recorded sample stays paired with its count across failed probes.
  const rows = c.sample_covers_table != null && c.sample_rows != null
    ? c.sample_rows
    : failed ? null : c.row_count ?? tableRowCount;
  const share = c.distinct_count == null || rows == null || rows <= 0 ? null : c.distinct_count / rows;
  return { partial, estimated, unrecorded, lastError, failed, retained, rows, share };
}

/** Show a floor for a sample and an approximation for a catalogue count. */
export function distinctLabel(t: Translate, c: CardinalitySource, card: ColumnCardinality): string {
  if (c.distinct_count == null) return "—";
  const count = c.distinct_count.toLocaleString();
  if (card.estimated) return t("statistics.estimatedValue", { value: count });
  return card.partial ? t("statistics.sampledDistinctValue", { count }) : count;
}

/** Catalogue and historical shares are approximate. */
export function shareLabel(t: Translate, card: ColumnCardinality): string {
  if (card.share == null) return "—";
  const value = `${(card.share * 100).toFixed(1)}%`;
  return card.estimated || card.unrecorded ? t("statistics.estimatedValue", { value }) : value;
}

/** Visible status when the latest column probe failed, or null when current. */
export function cardinalityFailureLabel(
  t: Translate,
  card: ColumnCardinality,
): string | null {
  if (!card.failed) return null;
  return card.retained
    ? t("statistics.retainedRefreshFailed")
    : t("statistics.refreshFailed");
}

function withFailureContext(t: Translate, detail: string, card: ColumnCardinality): string {
  if (!card.lastError) return detail;
  if (!card.retained) return t("statistics.lastError", { error: card.lastError });
  return t("statistics.retainedCardinalityTooltip", { detail, error: card.lastError });
}

function distinctCountVars(c: CardinalitySource, value: string): Record<string, string | number> {
  return c.distinct_count == null ? { value } : { count: c.distinct_count, value };
}

function rowsCountVars(card: ColumnCardinality, value: string): Record<string, string | number> {
  return card.rows == null ? { value } : { count: card.rows, value };
}

/** Distinct-value provenance and failure context, for its tooltip. */
export function distinctTooltip(t: Translate, c: CardinalitySource, card: ColumnCardinality): string {
  const distinct = c.distinct_count == null ? "—" : c.distinct_count.toLocaleString();
  const total = card.rows == null ? "—" : card.rows.toLocaleString();
  const detail = card.partial
    ? t("statistics.sampledDistinct", {
      distinctPart: t("statistics.distinctValuesCount", distinctCountVars(c, distinct)),
      rowsPart: t("statistics.rowsCount", rowsCountVars(card, total)),
    })
    : t("statistics.distinctValuesCount", distinctCountVars(c, distinctLabel(t, c, card)));
  return withFailureContext(t, detail, card);
}

/** What the share is over, plus failure context when the latest probe failed. */
export function shareTooltip(t: Translate, c: CardinalitySource, card: ColumnCardinality): string {
  if (card.share == null) {
    return withFailureContext(t, t("statistics.shareUnavailable"), card);
  }
  const distinct = c.distinct_count == null ? "—" : c.distinct_count.toLocaleString();
  const total = card.rows == null ? "—" : card.rows.toLocaleString();
  const ratioVars: Record<string, string | number> = card.rows == null
    ? { distinct, total }
    : { count: card.rows, distinct, total };
  let detail: string;
  if (card.partial) detail = t("statistics.sampledCardinalityRatio", ratioVars);
  else if (card.estimated) {
    detail = t("statistics.catalogueCardinalityRatio", {
      distinctPart: t("statistics.distinctValuesCount", distinctCountVars(c, distinct)),
      rowsPart: t("statistics.rowsCount", rowsCountVars(card, total)),
    });
  } else if (card.unrecorded) detail = t("statistics.estimatedCardinalityRatio", ratioVars);
  else detail = t("statistics.cardinalityRatio", ratioVars);
  return withFailureContext(t, detail, card);
}
