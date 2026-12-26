import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Button, CircularProgress } from "@mui/material";
import RefreshIcon from "@mui/icons-material/Refresh";
import { isAxiosError } from "axios";
import { tableAttributesApi } from "../../../api/client";
import type { ModelTable } from "../../../api/types";
import { useTargetAvailability } from "../../../api/hooks";
import { useT } from "../../../i18n";

interface Props {
  projectId: string;
  modelId: string;
  table: ModelTable;
  connectionId: string | null;
  onDone?: () => void;
  variant?: "outlined" | "contained" | "text";
  size?: "small" | "medium";
  label?: string;
}

/**
 * Re-discover physical columns from the source connection and persist them
 * to this model table. Surfaces in two empty-state spots inside the
 * unified dialog (Columns tab and Attributes tab) so a user can recover from
 * the three "table with no physical columns" cases (Bug-106/107/108)
 * without leaving the dialog.
 */
export default function SyncColumnsButton({
  projectId,
  modelId,
  table,
  connectionId,
  onDone,
  variant = "outlined",
  size = "small",
  label,
}: Props) {
  const t = useT();
  const qc = useQueryClient();
  const availability = useTargetAvailability(projectId, modelId);

  const defaultLabel = label ?? t("tableEditColumns.syncButton");

  const sync = useMutation({
    mutationFn: async () => {
      availability.assertAvailable("table", table.id);
      availability.assertAvailable("column", undefined);
      if (!connectionId) throw new Error(t("tableEditColumns.noConnection"));
      try {
        await tableAttributesApi.syncColumns(projectId, modelId, table.id);
      } catch (error) {
        if (isAxiosError(error) && error.response?.data?.detail?.error_code === "NO_SOURCE_COLUMNS") {
          throw new Error(t("tableEditColumns.noColumnsFound"));
        }
        throw error;
      }
    },
    onSuccess: async () => {
      await Promise.all(
        ["tableAttributes", "modelTablesWithAttributes", "userDefinedAttributes", "dimensions", "measures", "aggregates", "joins"]
          .map((key) => qc.invalidateQueries({ queryKey: [key, projectId, modelId] })),
      );
      onDone?.();
    },
  });

  return (
    <Button
      variant={variant}
      size={size}
      startIcon={sync.isPending ? <CircularProgress size={14} /> : <RefreshIcon />}
      onClick={() => sync.mutate()}
      title={availability.scoped ? t("workingTarget.draft") : ""}
      disabled={availability.scoped || !availability.allows("table", table.id) || !connectionId || sync.isPending}
    >
      {sync.isError
        ? sync.error.message ?? t("tableEditColumns.syncFailed")
        : sync.isSuccess
        ? t("tableEditColumns.synced")
        : defaultLabel}
    </Button>
  );
}
