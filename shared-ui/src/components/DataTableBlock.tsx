import { useMemo, useState, useCallback } from "react";
import {
  Box,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TablePagination,
  TableSortLabel,
  IconButton,
  Tooltip,
  Typography,
} from "@mui/material";
import { ContentCopy } from "@mui/icons-material";
import { ErrorBoundary } from "./ErrorBoundary";
import { useChatContext } from "../providers/ChatProvider";
import { prettifyName } from "../utils/chartSpec";
import { isNumericArtifactColumn, type ArtifactNumericMetadata } from "../utils/artifactValues";
import {
  escapePlainClipboardText, quoteTsvField, spreadsheetCellText, spreadsheetMemberRows, tableCellValue,
} from "../utils/spreadsheetLiteral";

function clipboardField(value: unknown, isNumeric = false): string {
  return quoteTsvField(spreadsheetCellText(value, escapePlainClipboardText, isNumeric));
}

interface DataTableBlockProps {
  rows: Record<string, unknown>[];
  displayRows?: Record<string, string>[];
  memberLabels?: Record<string, string>[];
  /** Column order declared by the result, when provided by the host. */
  columns?: string[];
  numericMetadata?: ArtifactNumericMetadata | null;
  maxRows?: number;
  compact?: boolean;
  answerPartial?: boolean;
  exportNotice?: string;
  /**
   * Height of the scrolling area. The Excel pop-out window has a whole screen
   * to fill, where the inline default would strand the table in a short box.
   */
  maxHeight?: number | string;
  /**
   * Hide the built-in copy control. The pop-out window carries its own Copy,
   * which writes both an HTML grid and TSV; two copy buttons side by side
   * would be two controls doing visibly different things.
   */
  showCopy?: boolean;
}

type SortDir = "asc" | "desc";

type TranslateFn = (key: string, params?: Record<string, string | number>) => string;

function formatCell(value: unknown, t: TranslateFn): string {
  if (value == null) return "—";
  if (typeof value === "boolean") return value ? t("dataTable.yes") : t("dataTable.no");
  return String(value);
}

export function DataTableBlock({
  rows,
  displayRows,
  memberLabels,
  columns: declaredColumns,
  numericMetadata,
  maxRows = 5000,
  compact = false,
  answerPartial = false,
  exportNotice,
  maxHeight,
  showCopy = true,
}: DataTableBlockProps) {
  const { t } = useChatContext();
  const [page, setPage] = useState(0);
  const [rowsPerPage, setRowsPerPage] = useState(25);
  const [sortCol, setSortCol] = useState<string | null>(null);
  const [sortDir, setSortDir] = useState<SortDir>("asc");
  const [copied, setCopied] = useState(false);

  const columns = useMemo(
    () => declaredColumns ?? Object.keys(rows[0] ?? {}),
    [declaredColumns, rows],
  );
  const displayByRow = useMemo(
    () => new Map(displayRows?.map((display, index) => [rows[index], display])),
    [rows, displayRows],
  );

  const memberLabelsByRow = useMemo(
    () => new Map(memberLabels?.length === rows.length ? memberLabels.map((labels, index) => [rows[index], labels]) : undefined),
    [rows, memberLabels],
  );

  const sorted = useMemo(() => {
    if (!sortCol) return rows;
    return [...rows].sort((a, b) => {
      const va = tableCellValue(a, sortCol);
      const vb = tableCellValue(b, sortCol);
      if (va == null && vb == null) return 0;
      if (va == null) return 1;
      if (vb == null) return -1;
      const cmp =
        typeof va === "number" && typeof vb === "number"
          ? va - vb
          : String(va).localeCompare(String(vb));
      return sortDir === "asc" ? cmp : -cmp;
    });
  }, [rows, sortCol, sortDir]);

  const paginated = useMemo(
    () => sorted.slice(page * rowsPerPage, page * rowsPerPage + rowsPerPage),
    [sorted, page, rowsPerPage],
  );

  const handleSort = useCallback(
    (col: string) => {
      if (sortCol === col) {
        setSortDir((d) => (d === "asc" ? "desc" : "asc"));
      } else {
        setSortCol(col);
        setSortDir("asc");
      }
    },
    [sortCol],
  );

  const handleCopy = useCallback(() => {
    const notices = [
      answerPartial ? t("resultCompleteness.partialLabel") : undefined,
      exportNotice,
    ].filter(Boolean).map((notice) => clipboardField(notice) + "\n").join("");
    const header = columns.map((column) => clipboardField(column)).join("\t");
    const numericColumns = new Set(columns.filter((column) => isNumericArtifactColumn(column, numericMetadata)));
    const exportRows = spreadsheetMemberRows(sorted, sorted.map((row) => memberLabelsByRow.get(row)), numericColumns);
    const body = exportRows
      .map((row) => columns.map((column) => clipboardField(tableCellValue(row, column), numericColumns.has(column))).join("\t"))
      .join("\n");
    navigator.clipboard.writeText(notices + header + "\n" + body).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    });
  }, [answerPartial, exportNotice, columns, memberLabelsByRow, numericMetadata, sorted, t]);

  if (rows.length === 0) return null;

  if (rows.length > maxRows) {
    return (
      <Box sx={{ mt: 1, p: 1.5, bgcolor: "action.hover", borderRadius: 1 }}>
        <Typography variant="body2" color="text.secondary">
          {t("dataTable.exceedsLimit", {
            count: rows.length.toLocaleString(),
          })}
        </Typography>
      </Box>
    );
  }

  return (
    <ErrorBoundary>
      <Box sx={{ mt: compact ? 0.5 : 1, minWidth: 0, maxWidth: "100%" }}>
        {showCopy && (
          <Box sx={{ display: "flex", justifyContent: "flex-end", mb: compact ? 0 : 0.5 }}>
            <Tooltip title={copied ? t("dataTable.copied") : t("dataTable.copy")}>
              <IconButton size="small" onClick={handleCopy} sx={compact ? { width: 22, height: 22, p: 0 } : undefined}>
                <ContentCopy sx={{ fontSize: 14 }} />
              </IconButton>
            </Tooltip>
          </Box>
        )}
        <TableContainer
          sx={{
            maxHeight: maxHeight ?? (compact ? 240 : 400),
            maxWidth: "100%",
            border: 1,
            borderColor: "divider",
            borderRadius: compact ? 0 : 1,
          }}
        >
          <Table size="small" stickyHeader>
            <TableHead>
              <TableRow>
                {columns.map((col) => (
                  <TableCell
                    key={col}
                    sx={{
                      fontWeight: 600,
                      whiteSpace: "nowrap",
                      fontSize: compact ? 10 : 12,
                      py: compact ? 0.375 : undefined,
                      px: compact ? 1 : undefined,
                      bgcolor: compact ? "action.hover" : undefined,
                    }}
                  >
                    <TableSortLabel
                      active={sortCol === col}
                      direction={sortCol === col ? sortDir : "asc"}
                      onClick={() => handleSort(col)}
                    >
                      {prettifyName(col)}
                    </TableSortLabel>
                  </TableCell>
                ))}
              </TableRow>
            </TableHead>
            <TableBody>
              {paginated.map((row, i) => (
                <TableRow key={i} hover>
                  {columns.map((col) => {
                    const value = tableCellValue(row, col);
                    const display = value == null || typeof value === "boolean"
                      ? undefined : tableCellValue(displayByRow.get(row), col);
                    return (
                      <TableCell
                        key={col}
                        sx={{
                          fontSize: compact ? 11 : 12,
                          maxWidth: 240,
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          whiteSpace: "nowrap",
                          py: compact ? 0.375 : undefined,
                          px: compact ? 1 : undefined,
                        }}
                      >
                        <bdi>{tableCellValue(memberLabelsByRow.get(row), col) ?? display ?? formatCell(value, t)}</bdi>
                      </TableCell>
                    );
                  })}
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
        <TablePagination
          component="div"
          count={sorted.length}
          page={page}
          onPageChange={(_, p) => setPage(p)}
          rowsPerPage={rowsPerPage}
          onRowsPerPageChange={(e) => {
            setRowsPerPage(parseInt(e.target.value, 10));
            setPage(0);
          }}
          rowsPerPageOptions={[10, 25, 50, 100]}
          sx={{
            borderTop: 1,
            borderColor: "divider",
            ...(compact
              ? {
                  "& .MuiTablePagination-toolbar": { minHeight: 30, px: 0.5 },
                  "& .MuiTablePagination-selectLabel, & .MuiTablePagination-displayedRows": {
                    fontSize: 10,
                  },
                }
              : {}),
          }}
        />
      </Box>
    </ErrorBoundary>
  );
}
