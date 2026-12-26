/**
 * Entry for the popped-out answer window: a chart or a table, with Save, Copy
 * and Close.
 *
 * It announces itself to the task pane, renders whatever payload comes back,
 * and owns the export controls. Save and Copy live here rather than in the
 * pane because this is a real browser window: `<a download>` works, and the
 * clipboard grants an image write to a click in a secure context. Neither is
 * dependable inside the task-pane iframe.
 *
 * The one thing this window cannot do is touch the workbook, so "Save as
 * Excel" builds the .xlsx bytes here (utils/xlsxWriter.ts) and posts them to
 * the pane, which calls `Excel.createWorkbook`. See utils/chartPopout.ts.
 */
import { StrictMode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { MouseEvent, ReactNode } from "react";
import ReactDOM from "react-dom/client";
import { getInstanceByDom } from "echarts/core";
import { hasChartSelection } from "@tessallite/shared-ui/utils/chartExportCoverage";
import {
  Alert,
  Box,
  CssBaseline,
  IconButton,
  Menu,
  MenuItem,
  Snackbar,
  ThemeProvider,
  Tooltip,
  Typography,
} from "@mui/material";
import { Close, ContentCopy, SaveAlt } from "@mui/icons-material";
import {
  ChatPresentationProvider,
  ChartBlock,
  DataTableBlock,
  VisualArtifactBlock,
  type VisualArtifact,
} from "@tessallite/shared-ui";
import { getCanonicalTableRows } from "@tessallite/shared-ui/components/VisualArtifactBlock";
import { buildAutoChartSpec, hasCompleteAutoChartRoles } from "@tessallite/shared-ui/utils/chartSpec";
import { decimalText, isNumericType } from "@tessallite/shared-ui/utils/dataType";
import { spreadsheetMemberRows } from "@tessallite/shared-ui/utils/spreadsheetLiteral";
import { chatT } from "./i18n/chatStrings";
import { strings } from "./i18n/strings";
import { theme, tokens } from "./theme";
import {
  POPOUT_READY,
  type ChartPopoutPayload,
  type PopoutKind,
  type PopoutRequest,
  type PopoutWorkbookResult,
} from "./utils/chartPopout";
import {
  bytesToBlob,
  copyImageToClipboard,
  copyTableToClipboard,
  downloadBlob,
  safeFileName,
  serialiseSvg,
  svgToPngBlob,
  toCsv,
  toTsv,
} from "./utils/popoutExport";
import { buildXlsx, bytesToBase64, WorkbookLimitError } from "./utils/xlsxWriter";

const XLSX_MIME =
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";

/**
 * Above this many base64 characters the workbook is downloaded rather than
 * posted to the task pane. Office publishes no ceiling for dialog messages and
 * hosts differ, so a very large result takes the path that cannot be silently
 * dropped. Ordinary answers are orders of magnitude below it.
 */
const WORKBOOK_MESSAGE_MAX = 900_000;

/** Room left below the toolbar row: the table also carries a pagination bar. */
const CHART_HEIGHT = "calc(100vh - 96px)";
const TABLE_HEIGHT = "calc(100vh - 150px)";

type SaveFormat = "excel" | "csv" | "tsv" | "svg" | "png";

/**
 * Save menu contents by kind. Built per render rather than held in a module
 * constant: `strings` resolves against the locale active at read time.
 */
function saveFormatsFor(kind: PopoutKind): { format: SaveFormat; label: string }[] {
  return kind === "table"
    ? [
        { format: "excel", label: strings.chartPopout.saveExcel },
        { format: "csv", label: strings.chartPopout.saveCsv },
        { format: "tsv", label: strings.chartPopout.saveTsv },
      ]
    : [
        { format: "svg", label: strings.chartPopout.saveSvg },
        { format: "png", label: strings.chartPopout.savePng },
      ];
}

/** Send an instruction to the task pane; report rather than fail silently. */
function requestFromParent(request: PopoutRequest): boolean {
  try {
    Office.context.ui.messageParent(JSON.stringify(request));
    return true;
  } catch {
    return false;
  }
}

function PopoutWindow() {
  const [payload, setPayload] = useState<ChartPopoutPayload | null>(null);
  const [status, setStatus] = useState<string | null>(null);
  const [saveAnchor, setSaveAnchor] = useState<HTMLElement | null>(null);
  // Wraps the rendered visual so the chart's live <svg> can be found for the
  // SVG and PNG exports without reaching across the whole document.
  const visualRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    Office.onReady(() => {
      Office.context.ui.addHandlerAsync(
        Office.EventType.DialogParentMessageReceived,
        (arg: { message: string }) => {
          let parsed: unknown;
          try {
            parsed = JSON.parse(arg.message);
          } catch {
            setPayload({ kind: "chart" });
            return;
          }
          // The pane sends two kinds of message down this one channel: the
          // initial payload, and later the outcome of a workbook request. Only
          // the latter carries `type`.
          if (
            parsed &&
            typeof parsed === "object" &&
            (parsed as { type?: string }).type === "workbookResult"
          ) {
            const result = parsed as PopoutWorkbookResult;
            setStatus(
              result.ok
                ? strings.chartPopout.openedInExcel
                : result.error || strings.chartPopout.workbookFailed,
            );
            return;
          }
          setPayload(parsed as ChartPopoutPayload);
        },
        () => Office.context.ui.messageParent(POPOUT_READY),
      );
    });
  }, []);

  const artifact = (payload?.artifact as VisualArtifact | undefined) ?? null;
  const [fallbackTable, setFallbackTable] = useState(false);
  const trackFallback = useCallback((element: HTMLDivElement | null) => {
    setFallbackTable(element !== null);
  }, []);

  // The chart artifact carries its own projection. The pane can supply
  // different governed rows for the fallback table.
  const rows = useMemo<Record<string, unknown>[]>(() => {
    return artifact?.rows ?? payload?.rows ?? [];
  }, [payload, artifact]);

  const canonicalTableRows = getCanonicalTableRows(artifact);
  const tableRows = canonicalTableRows ?? payload?.rows ?? rows;
  const memberLabels = canonicalTableRows ? artifact?.table_member_labels : payload?.tableMemberLabels;
  const declaredTableColumns = canonicalTableRows ? artifact?.table_columns : payload?.columns;
  const tableColumns = useMemo(
    () => declaredTableColumns?.length ? declaredTableColumns : Object.keys(tableRows[0] ?? {}),
    [declaredTableColumns, tableRows],
  );
  const missingChartRoles = payload?.missingChartRoles || (
    payload?.kind === "chart" && !artifact && rows.length > 0
    && !hasCompleteAutoChartRoles(Object.keys(rows[0] ?? {}), payload.numericMetadata?.column_roles)
  );
  const kind: PopoutKind = fallbackTable || missingChartRoles ? "table" : payload?.kind ?? "chart";
  const numericMetadata = payload?.numericMetadata;
  const chartSpec = useMemo(
    () => kind === "chart" && !artifact
      ? buildAutoChartSpec(rows, undefined, numericMetadata, payload?.chartDisplayRows, payload?.chartMembers)
      : null,
    [kind, artifact, rows, numericMetadata, payload?.chartDisplayRows, payload?.chartMembers],
  );
  const partialChart = Boolean(chartSpec?.truncated || chartSpec?.omittedMeasures);

  const columnTypes = numericMetadata?.column_types;
  const decimalColumns = useMemo(() => {
    const result = new Set(payload?.hasDecimalColumnMetadata ? payload.measureColumns : undefined);
    for (const column of tableColumns) {
      if (isNumericType(columnTypes?.[column])) result.add(column);
    }
    return [...result];
  }, [payload, tableColumns, columnTypes]);
  const exportRows = useMemo(
    () => spreadsheetMemberRows(tableRows, memberLabels, new Set(decimalColumns)),
    [tableRows, memberLabels, decimalColumns],
  );
  const baseName = payload?.title?.trim() || "tessallite-answer";
  const hasContent = (kind === "table" ? tableRows : rows).length > 0;
  const completeness = fallbackTable
    ? payload?.fallbackTableCompleteness
    : payload?.completeness;
  const missingNumberTypes = kind === "table" && !payload?.hasDecimalColumnMetadata
    && tableRows.some(row => tableColumns.some(column => {
      const value = row[column];
      return !columnTypes?.[column] && typeof value === "string" && decimalText(value) !== null;
    }));
  const canExport = hasContent && completeness === "complete" && !missingNumberTypes;

  const footer = payload?.provenance;
  const chartImage = useCallback(() => {
    const container = visualRef.current?.querySelector<HTMLElement>('[role="img"]');
    const svg = container?.querySelector<SVGSVGElement>("svg");
    if (!container || !svg) return null;
    const chart = getInstanceByDom(container);
    return {
      svg,
      caption: [
        (partialChart || (chart && hasChartSelection(chart))) && strings.chartPopout.partialChart,
        footer,
      ].filter(Boolean).join("\n"),
    };
  }, [partialChart, footer]);

  const handleCopy = useCallback(async () => {
    if (!canExport) return;
    if (kind === "table") {
      try {
        await copyTableToClipboard(tableColumns, exportRows, decimalColumns, footer);
        setStatus(strings.chartPopout.copiedTable);
      } catch {
        setStatus(strings.chartPopout.copyFailed);
      }
      return;
    }

    const chart = chartImage();
    if (!chart) {
      setStatus(strings.chartPopout.chartNotReady);
      return;
    }
    let image: Blob;
    try {
      image = await svgToPngBlob(chart.svg, chart.caption);
    } catch {
      setStatus(strings.chartPopout.chartNotReady);
      return;
    }
    try {
      await copyImageToClipboard(image);
      setStatus(strings.chartPopout.copiedChart);
    } catch {
      setStatus(strings.chartPopout.copyFailed);
    }
  }, [canExport, kind, exportRows, tableColumns, decimalColumns, footer, chartImage]);

  /**
   * Open the result as a workbook in the user's own Excel, so they save it
   * where they like with Excel's own Save. Hosts below ExcelApi 1.8, and
   * results too large to post safely, download the same bytes instead.
   */
  const saveAsExcel = useCallback(() => {
    const bytes = buildXlsx(tableColumns, exportRows, { sheetName: baseName, decimalColumns, footer });
    if (payload?.canCreateWorkbook) {
      const base64 = bytesToBase64(bytes);
      if (base64.length <= WORKBOOK_MESSAGE_MAX) {
        if (requestFromParent({ type: "createWorkbook", base64 })) {
          setStatus(strings.chartPopout.openingInExcel);
          return;
        }
        setStatus(strings.chartPopout.workbookFailed);
        return;
      }
    }
    downloadBlob(bytesToBlob(bytes, XLSX_MIME), safeFileName(baseName, "xlsx"));
    setStatus(strings.chartPopout.savedFile);
  }, [tableColumns, exportRows, decimalColumns, footer, baseName, payload]);

  const handleSave = useCallback(
    async (format: SaveFormat) => {
      setSaveAnchor(null);
      if (!canExport) return;

      if (format === "svg" || format === "png") {
        const chart = chartImage();
        if (!chart) {
          setStatus(strings.chartPopout.chartNotReady);
          return;
        }
        try {
          if (format === "svg") {
            downloadBlob(
              new Blob([serialiseSvg(chart.svg, chart.caption)], { type: "image/svg+xml;charset=utf-8" }),
              safeFileName(baseName, "svg"),
            );
          } else {
            downloadBlob(await svgToPngBlob(chart.svg, chart.caption), safeFileName(baseName, "png"));
          }
          setStatus(strings.chartPopout.savedFile);
        } catch {
          setStatus(strings.chartPopout.saveFailed);
        }
        return;
      }

      try {
        if (format === "excel") {
          saveAsExcel();
        } else if (format === "csv") {
          downloadBlob(
            new Blob([toCsv(tableColumns, exportRows, decimalColumns, footer, Office.context?.contentLanguage)], { type: "text/csv;charset=utf-8" }),
            safeFileName(baseName, "csv"),
          );
          setStatus(strings.chartPopout.savedFile);
        } else {
          downloadBlob(
            new Blob([toTsv(tableColumns, exportRows, decimalColumns, "spreadsheet", footer)], {
              type: "text/tab-separated-values;charset=utf-8",
            }),
            safeFileName(baseName, "tsv"),
          );
          setStatus(strings.chartPopout.savedFile);
        }
      } catch (error) {
        setStatus(error instanceof WorkbookLimitError ? strings.chartPopout.workbookLimit : strings.chartPopout.saveFailed);
      }
    },
    [canExport, baseName, tableColumns, exportRows, decimalColumns, footer, chartImage, saveAsExcel],
  );

  const handleClose = useCallback(() => {
    // Office closes its own dialog from the parent side; a dialog cannot
    // reliably close itself.
    if (!requestFromParent({ type: "close" })) {
      setStatus(strings.chartPopout.closeFailed);
    }
  }, []);

  if (!payload) {
    return (
      <Box sx={{ p: 3 }}>
        <Typography variant="body2" color="text.secondary">
          {strings.chartPopout.loading}
        </Typography>
      </Box>
    );
  }

  const saveOptions = saveFormatsFor(kind);
  const saveMenuOpen = canExport && Boolean(saveAnchor);
  const table = (
    <DataTableBlock
      rows={tableRows}
      displayRows={canonicalTableRows ? artifact?.table_display_rows : payload?.tableDisplayRows}
      memberLabels={memberLabels}
      columns={tableColumns}
      maxHeight={TABLE_HEIGHT}
      showCopy={false}
    />
  );

  const toolbarButton = (
    label: string,
    icon: ReactNode,
    onClick: (event: MouseEvent<HTMLElement>) => void,
    menu?: boolean,
  ) => (
    <Tooltip title={label}>
      <span>
        <IconButton
          size="small"
          aria-label={label}
          aria-haspopup={menu ? "menu" : undefined}
          aria-expanded={menu ? saveMenuOpen : undefined}
          onClick={onClick}
          disabled={!canExport}
          sx={{
            width: 28,
            height: 26,
            p: 0,
            borderRadius: 0.5,
            border: 1,
            borderColor: tokens.colorBorder,
            color: tokens.colorCharcoal,
          }}
        >
          {icon}
        </IconButton>
      </span>
    </Tooltip>
  );

  return (
    <Box
      sx={{
        height: "100vh",
        boxSizing: "border-box",
        display: "flex",
        flexDirection: "column",
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          px: 2,
          py: 1,
          borderBottom: 1,
          borderColor: tokens.colorBorderLight,
        }}
      >
        <Typography
          sx={{
            flex: 1,
            minWidth: 0,
            fontWeight: 650,
            fontSize: 14,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {payload.title ?? ""}
        </Typography>
        {toolbarButton(
          strings.chartPopout.save,
          <SaveAlt sx={{ fontSize: 16 }} />,
          (event) => setSaveAnchor(event.currentTarget),
          true,
        )}
        {toolbarButton(
          strings.chartPopout.copy,
          <ContentCopy sx={{ fontSize: 16 }} />,
          () => {
            void handleCopy();
          },
        )}
        <Tooltip title={strings.chartPopout.close}>
          <IconButton
            size="small"
            aria-label={strings.chartPopout.close}
            onClick={handleClose}
            sx={{
              width: 28,
              height: 26,
              p: 0,
              borderRadius: 0.5,
              border: 1,
              borderColor: tokens.colorBorder,
              color: tokens.colorCharcoal,
            }}
          >
            <Close sx={{ fontSize: 16 }} />
          </IconButton>
        </Tooltip>
      </Box>

      {hasContent && !canExport && (
        <Typography role="status" variant="body2" sx={{ px: 2, py: 1 }}>
          {completeness === "complete"
            ? strings.chartPopout.missingNumberTypes
            : completeness === "partial"
            ? strings.chartPopout.partialExportBlocked
            : strings.chartPopout.unknownExportBlocked}
        </Typography>
      )}
      {canExport && partialChart && (
        <Typography role="status" variant="body2" sx={{ px: 2, py: 1 }}>
          {strings.chartPopout.partialChartExport}
        </Typography>
      )}

      <Menu
        anchorEl={saveAnchor}
        open={saveMenuOpen}
        onClose={() => setSaveAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        {saveOptions.map(({ format, label }) => (
          <MenuItem
            key={format}
            dense
            onClick={() => {
              void handleSave(format);
            }}
            sx={{ fontSize: 13 }}
          >
            {label}
          </MenuItem>
        ))}
      </Menu>

      <Box ref={visualRef} sx={{ flex: 1, minHeight: 0, overflow: "auto", px: 2, pb: 2 }}>
        {hasContent && payload.number_formats_unavailable === true && (
          <Alert severity="warning" variant="outlined" sx={{ my: 1 }}>
            {chatT("turn.numberFormatsUnavailable")}
          </Alert>
        )}
        {!hasContent && !canonicalTableRows ? (
          <Typography variant="body2" color="text.secondary" sx={{ mt: 2 }}>
            {strings.chartPopout.empty}
          </Typography>
        ) : payload.kind === "table" || missingChartRoles ? (
          <>
            {missingChartRoles && (
              <Typography variant="body2" color="text.secondary" sx={{ my: 1 }}>
                {chatT("chart.missingRoles")}
              </Typography>
            )}
            {table}
          </>
        ) : artifact?.chart_type ? (
          <VisualArtifactBlock
            artifact={artifact}
            heightOverride={CHART_HEIGHT}
            showExport={false}
            tableFallback={<div ref={trackFallback}>{table}</div>}
          />
        ) : (
          <ChartBlock rows={rows} palette={payload?.palette} chartSpec={chartSpec} heightOverride={CHART_HEIGHT} showExport={false} renderer="svg" />
        )}
      </Box>

      <Snackbar
        open={status !== null}
        message={status ?? ""}
        autoHideDuration={5000}
        onClose={() => setStatus(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "center" }}
      />
    </Box>
  );
}

ReactDOM.createRoot(document.getElementById("root")!).render(
  <StrictMode>
    {/* Same theme as the task pane, so the popped-out answer looks like the
        pane it came from. CssBaseline also clears the browser's default body
        margin, which the full-height layout above depends on. */}
    <ThemeProvider theme={theme}>
      <CssBaseline />
      {/* The blocks read `t` from chat context; nothing here streams, so the
          adapter and project are inert. */}
      <ChatPresentationProvider
        adapter={{} as never}
        t={chatT}
        projectId=""
        config={null}
      >
        <PopoutWindow />
      </ChatPresentationProvider>
    </ThemeProvider>
  </StrictMode>,
);
