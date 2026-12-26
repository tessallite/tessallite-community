import { Typography } from "@mui/material";
import type { ModelRevalidationReport } from "../../api/types";
import { useT } from "../../i18n";

/**
 * States how much of the model the re-check's live source probe reached.
 * Nothing is shown only when the source answered for every registered table.
 */
export default function LiveSourceCheckNote({ report }: { report: ModelRevalidationReport }) {
  const t = useT();
  if (report.live_source_checked) return null;
  const checked = report.source_tables_checked ?? 0;
  const notChecked = report.source_tables_not_checked ?? 0;
  return (
    <Typography variant="caption" component="div" color="text.secondary">
      {checked > 0
        ? t("modelHealth.liveSourcePartlyChecked", {
            checked: String(checked),
            total: String(checked + notChecked),
            notChecked: String(notChecked),
          })
        : t("modelHealth.liveSourceNotChecked")}
    </Typography>
  );
}
