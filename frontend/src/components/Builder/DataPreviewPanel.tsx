import { useEffect, useState } from "react";
import type { AxiosError } from "axios";
import { extractApiError } from "../../utils/extractApiError";
import { useT } from "../../i18n";
import { useQuery } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogContent,
  DialogTitle,
  FormControl,
  IconButton,
  MenuItem,
  Select,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import CloseIcon from "@mui/icons-material/Close";
import NavigateBeforeIcon from "@mui/icons-material/NavigateBefore";
import NavigateNextIcon from "@mui/icons-material/NavigateNext";
import { modelTablesApi } from "../../api/client";

interface Props {
  open: boolean;
  onClose: () => void;
  projectId: string;
  modelId: string;
  tableId: string;
  tableName: string;
  contextKey?: string;
  beforeQuery?: () => void;
}

const PAGE_SIZES = [25, 50, 100];

type PreviewError = Error & Pick<AxiosError, "response">;

// The preview answers 503 or 504 for a temporary failure of the source or of a
// service, and another status for a refusal the same request would meet again.
function canRetryPreview(error: PreviewError) {
  const status = error.response?.status;
  return status == null || status === 503 || status === 504;
}

export default function DataPreviewPanel({
  open,
  onClose,
  projectId,
  modelId,
  tableId,
  tableName,
  contextKey,
  beforeQuery,
}: Props) {
  const t = useT();
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(50);

  // Bug-5802: reset pagination when the table changes so the user does not
  // land on an out-of-range page for a different table.
  useEffect(() => {
    setPage(0);
  }, [tableId, contextKey]);

  const preview = useQuery({
    queryKey: ["table-preview", projectId, modelId, tableId, page, pageSize, ...(contextKey ? [contextKey] : [])],
    queryFn: async () => {
      beforeQuery?.();
      const data = await modelTablesApi.preview(projectId, modelId, tableId, page, pageSize, page === 0);
      beforeQuery?.();
      return data;
    },
    enabled: open,
    retry: (failures, error) => failures < 1 && canRetryPreview(error),
  });

  // Only show backend detail. Transport errors can carry internal request text.
  const error: PreviewError | null = preview.error;
  const fallback = t("dataPreview.failedToLoad");
  const totalRows = preview.data?.total_rows;
  const columns = preview.data?.columns ?? [];
  const rows = preview.data?.rows ?? [];
  const hasMore = preview.data?.has_more ?? false;

  return (
    <Dialog open={open} onClose={onClose} maxWidth="lg" fullWidth>
      <DialogTitle>
        <Box display="flex" alignItems="center" justifyContent="space-between">
          <Typography variant="subtitle1" fontWeight={700}>
            {t("dataPreview.title", { tableName })}
          </Typography>
          <IconButton size="small" onClick={onClose}>
            <CloseIcon fontSize="small" />
          </IconButton>
        </Box>
      </DialogTitle>
      <DialogContent>
        {preview.isLoading && (
          <Box display="flex" justifyContent="center" py={4}>
            <CircularProgress />
          </Box>
        )}

        {preview.isError && (
          <Alert severity="error" sx={{ mb: 2 }}>
            {extractApiError({ response: error?.response }, fallback).trim() || fallback}
            {canRetryPreview(preview.error) && (
              <Button size="small" onClick={() => preview.refetch()}>
                {t("dataPreview.retry")}
              </Button>
            )}
          </Alert>
        )}

        {preview.isSuccess && (
          <>
            <Box display="flex" alignItems="center" gap={2} mb={1}>
              {totalRows != null && (
                <Typography variant="caption" color="text.secondary">
                  {t("dataPreview.totalRows", { count: totalRows, formatted: totalRows.toLocaleString() })}
                </Typography>
              )}
              <Box flexGrow={1} />
              <Typography variant="caption" color="text.secondary">
                {t("dataPreview.rowsPerPage")}
              </Typography>
              <FormControl size="small" sx={{ minWidth: 70 }}>
                <Select inputProps={{ "aria-label": t("dataPreview.rowsPerPage") }}
                  value={pageSize}
                  onChange={(e) => {
                    setPageSize(Number(e.target.value));
                    setPage(0);
                  }}
                  sx={{ height: 28, fontSize: 12 }}
                >
                  {PAGE_SIZES.map((s) => (
                    <MenuItem key={s} value={s}>
                      {s}
                    </MenuItem>
                  ))}
                </Select>
              </FormControl>
              <IconButton
                size="small"
                disabled={page === 0}
                onClick={() => setPage((p) => Math.max(0, p - 1))}
              >
                <NavigateBeforeIcon fontSize="small" />
              </IconButton>
              <Typography variant="caption">{t("dataPreview.pageLabel", { page: String(page + 1) })}</Typography>
              <IconButton
                size="small"
                disabled={!hasMore}
                onClick={() => setPage((p) => p + 1)}
              >
                <NavigateNextIcon fontSize="small" />
              </IconButton>
            </Box>

            <TableContainer sx={{ maxHeight: 480, overflow: "auto" }}>
              <Table size="small" stickyHeader>
                <TableHead>
                  <TableRow>
                    {columns.map((col) => (
                      <TableCell
                        key={col}
                        sx={{
                          fontWeight: 600,
                          fontSize: 12,
                          fontFamily: "monospace",
                          whiteSpace: "nowrap",
                        }}
                      >
                        {col}
                      </TableCell>
                    ))}
                  </TableRow>
                </TableHead>
                <TableBody>
                  {rows.map((row, idx) => (
                    <TableRow key={idx} hover>
                      {columns.map((col) => (
                        <TableCell
                          key={col}
                          sx={{
                            fontSize: 12,
                            whiteSpace: "nowrap",
                            maxWidth: 300,
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                          }}
                        >
                          {row[col] == null ? (
                            <Typography
                              variant="caption"
                              sx={{ color: "text.disabled", fontStyle: "italic" }}
                            >
                              {t("common.nullValue")}
                            </Typography>
                          ) : (
                            String(row[col])
                          )}
                        </TableCell>
                      ))}
                    </TableRow>
                  ))}
                  {rows.length === 0 && (
                    <TableRow>
                      <TableCell colSpan={columns.length || 1} align="center">
                        <Typography variant="body2" color="text.secondary">
                          {t("dataPreview.noData")}
                        </Typography>
                      </TableCell>
                    </TableRow>
                  )}
                </TableBody>
              </Table>
            </TableContainer>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}
