import { Alert } from "@mui/material";
import type { ResultMeta } from "../types/turn";
import { useChatContext } from "../providers/ChatProvider";

/**
 * The rows the turn actually displays: the visual artifact's rows when it
 * carries them, else the delivered result rows. Bug-10171 follow-up: the
 * notice counted the raw payload preview (50) while the table showed the
 * artifact's 100 rows, so it claimed fewer rows were shown than were.
 */
export function displayedResultRows(
  artifactRows: Record<string, unknown>[] | undefined,
  resultRows: Record<string, unknown>[] | undefined,
): Record<string, unknown>[] | undefined {
  if (artifactRows && artifactRows.length > 0) return artifactRows;
  return resultRows && resultRows.length > 0 ? resultRows : undefined;
}

export function isResultPreview(
  resultMeta: ResultMeta | null | undefined,
  rowsInPayload: number | undefined,
): boolean {
  return typeof rowsInPayload === "number"
    && typeof resultMeta?.rows_returned === "number"
    && rowsInPayload < resultMeta.rows_returned;
}

export function isPartialResult(resultMeta: ResultMeta | null | undefined, rowCount: number): boolean {
  return resultMeta?.completeness === "partial" || isResultPreview(resultMeta, rowCount);
}

interface ResultCompletenessNoticeProps {
  resultMeta: ResultMeta | null;
  rowsInPayload?: number;
  compact?: boolean;
}

export function ResultCompletenessNotice({
  resultMeta,
  rowsInPayload,
  compact = false,
}: ResultCompletenessNoticeProps) {
  const { t } = useChatContext();
  if (!resultMeta) return null;

  const isPreview = isResultPreview(resultMeta, rowsInPayload);
  if (resultMeta.completeness === "complete" && !isPreview) return null;

  const message = resultMeta.completeness === "partial"
    ? isPreview
      ? t("resultCompleteness.partialPreview", {
          preview: String(rowsInPayload),
          returned: String(resultMeta.rows_returned ?? 0),
        })
      : t("resultCompleteness.partial", {
          shown: String(resultMeta.rows_returned ?? 0),
          minimum: String(
            resultMeta.total_rows_lower_bound ?? resultMeta.rows_returned ?? 0,
          ),
        })
    : resultMeta.completeness === "complete"
      ? t("resultCompleteness.preview", {
          preview: String(rowsInPayload),
          returned: String(resultMeta.rows_returned ?? 0),
        })
      : t("resultCompleteness.unknown");

  return (
    <Alert
      severity={resultMeta.completeness === "partial" ? "warning" : "info"}
      variant="outlined"
      sx={{
        mb: compact ? 0.75 : 1,
        py: compact ? 0 : 0.25,
        fontSize: compact ? 10 : 12,
        "& .MuiAlert-message": { py: compact ? 0.25 : 0.5 },
      }}
    >
      {message}
    </Alert>
  );
}
