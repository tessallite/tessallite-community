import { useState } from "react";
import { Button, Menu, MenuItem } from "@mui/material";
import DownloadIcon from "@mui/icons-material/Download";
import { useT } from "../../../../i18n";
import type { ExecuteResponse, Measure } from "../../../../api/types";
import type { PivotModel } from "../types";
import type { TotalsModel } from "../totals";
import { pivotToCsv } from "./csv";
import { pivotToXlsx } from "./xlsx";
import { downloadText, safeFilename } from "./download";

type Props = {
  measure: Measure;
  // F-019-08: every column measure beyond the first, so the export carries
  // all measures the grid shows (not just the first column).
  extraMeasures?: Measure[];
  // The owning panel executes through the governed query path immediately
  // before serialization. A warm browser answer is not a current grant.
  prepareExport: () => Promise<PreparedPivotExport | null>;
  disabled?: boolean;
  showSubtotals?: boolean;
  showGrandTotals?: boolean;
  // Bug-7189 / Bug-6660: the model's currency (Model.display_currency).
  currency?: string | null;
};

export type PreparedPivotExport = {
  pivot: PivotModel;
  executeResult: ExecuteResponse;
  allTotals: Map<string, TotalsModel | null>;
  rowKeyOrder: string[][];
  signal: AbortSignal;
};

export default function ExportMenu({
  measure,
  extraMeasures,
  prepareExport,
  disabled,
  showSubtotals,
  showGrandTotals,
  currency,
}: Props) {
  const t = useT();
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const base = safeFilename(measure.display_name);

  function close() {
    setAnchor(null);
  }

  async function handleCsv(memberKeys = false) {
    close();
    const prepared = await prepareExport();
    if (!prepared || prepared.signal.aborted) return;
    const { pivot, allTotals, rowKeyOrder } = prepared;
    downloadText(
      `${base}${memberKeys ? "-keys" : ""}.csv`,
      "text/csv",
      pivotToCsv(pivot, measure, {
        extraMeasures,
        allTotals,
        showSubtotals,
        showGrandTotals,
        memberKeys,
        rowKeyOrder,
        labels: {
          subtotalSuffix: t("pivotGrid.total"),
          grandTotal: t("pivotGrid.grandTotal"),
          browserTotals: t("pivotGrid.exportSummedInBrowser"),
          nullMember: t("pivot.nullValue"),
          emptyMember: t("pivot.emptyValue"),
        },
      }),
    );
  }

  async function handleJson() {
    close();
    const prepared = await prepareExport();
    if (!prepared || prepared.signal.aborted) return;
    downloadText(
      `${base}.json`,
      "application/json",
      JSON.stringify(prepared.executeResult, null, 2),
    );
  }

  async function handleXlsx(memberKeys = false) {
    close();
    const prepared = await prepareExport();
    if (!prepared || prepared.signal.aborted) return;
    const { pivot, allTotals, rowKeyOrder } = prepared;
    const blob = await pivotToXlsx(pivot, measure, {
      extraMeasures,
      totals: allTotals.get(measure.name) ?? null,
      allTotals,
      showSubtotals,
      showGrandTotals,
      memberKeys,
      rowKeyOrder,
      currency,
      labels: {
        worksheetName: t("pivotGrid.pivot"),
        subtotalSuffix: t("pivotGrid.total"),
        grandTotal: t("pivotGrid.grandTotal"),
        browserTotals: t("pivotGrid.exportSummedInBrowser"),
        nullMember: t("pivot.nullValue"),
        emptyMember: t("pivot.emptyValue"),
      },
    });
    // Workbook encoding is asynchronous too; a persona change during it
    // must not turn the previous execution into a downloadable artifact.
    if (prepared.signal.aborted) return;
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${base}${memberKeys ? "-keys" : ""}.xlsx`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  }

  return (
    <>
      <Button
        size="small"
        variant="outlined"
        disabled={disabled}
        startIcon={<DownloadIcon fontSize="small" />}
        onClick={(e) => setAnchor(e.currentTarget)}
      >
        {t("exportMenu.export")}
      </Button>
      <Menu anchorEl={anchor} open={Boolean(anchor)} onClose={close}>
        <MenuItem onClick={() => handleXlsx()}>{t("exportMenu.excel")}</MenuItem>
        <MenuItem onClick={() => handleCsv()}>{t("exportMenu.csv")}</MenuItem>
        <MenuItem onClick={() => handleXlsx(true)}>{t("exportMenu.excelKeys")}</MenuItem>
        <MenuItem onClick={() => handleCsv(true)}>{t("exportMenu.csvKeys")}</MenuItem>
        <MenuItem onClick={handleJson}>{t("exportMenu.json")}</MenuItem>
      </Menu>
    </>
  );
}
