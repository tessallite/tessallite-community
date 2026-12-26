import type { DrillThroughResponse } from "../../../../api/types";
import { renderDimValue } from "../pivot";
import { collectDrillRows, DRILL_PAGE_LIMIT } from "@tessallite/shared-ui/utils/drillPages";
import { downloadText, safeFilename } from "../export/download";
import { csvEscape } from "../export/csv";

// F-019-20: the drill CSV export contains only the rows on the current page,
// not the full drill-through result. The filename says so explicitly so users
// do not mistake a page export for the complete set behind the clicked cell.
export function drillCurrentPageCsvFilename(measureDisplayName: string): string {
  return `${safeFilename(`${measureDisplayName}-drill-current-page`)}.csv`;
}

export function drillRowsToCsv(
  result: DrillThroughResponse,
  visibleColumns: string[],
): string {
  const cols = result.columns.filter((c) => visibleColumns.includes(c));
  const header = cols.map((c) => csvEscape(c)).join(",");
  const body = result.rows
    .map((row) =>
      cols
        .map((c) => {
          const v = row[c];
          return v === null || v === undefined ? "" : csvEscape(renderDimValue(v));
        })
        .join(","),
    )
    .join("\r\n");
  return header + "\r\n" + body + (body.length > 0 ? "\r\n" : "");
}

export async function exportDrillCsv(
  name: string,
  origin: DrillThroughResponse,
  read: (cursor: string | null, limit: number) => Promise<DrillThroughResponse | undefined>,
  current: () => boolean,
) {
  const data = await collectDrillRows(origin, cursor => read(cursor ?? null, DRILL_PAGE_LIMIT), current);
  if (!data || !current()) return;
  if (data.status === "complete") {
    downloadText(safeFilename(name) + "-drill-all.csv", "text/csv",
      drillRowsToCsv({ ...data.first, rows: data.rows }, data.first.columns));
  }
  return data.status;
}
