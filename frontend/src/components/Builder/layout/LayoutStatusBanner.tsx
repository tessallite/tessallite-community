/**
 * The canvas layout status line: progress with Cancel while layout work is
 * pending, or a failure message with Retry when it did not complete.
 *
 * One surface for every layout operation, including the automatic placement of
 * newly added tables, so a pending or abandoned placement is never silent
 * (spec §3 Busy, §6 "User-visible errors support Retry"). Built from the shared
 * theme components, so it follows the light and dark themes like every other
 * message in the product.
 */
import { Alert, Button, Paper, Typography } from "@mui/material";
import { useT } from "../../../i18n";

export type LayoutStatus =
  | { kind: "working"; message: string; onCancel: () => void }
  | { kind: "failed"; message: string; onRetry?: () => void; onDismiss: () => void };

const MAX_WIDTH = 520;

export default function LayoutStatusBanner({ status }: { status: LayoutStatus }) {
  const t = useT();
  if (status.kind === "working") {
    return (
      <Paper
        role="status"
        aria-live="polite"
        data-testid="layout-status-working"
        variant="outlined"
        sx={{ display: "flex", alignItems: "center", gap: 1, px: 1.5, py: 0.5, maxWidth: MAX_WIDTH }}
      >
        <Typography variant="body2">{status.message}</Typography>
        <Button size="small" onClick={status.onCancel}>{t("common.cancel")}</Button>
      </Paper>
    );
  }
  return (
    <Alert
      severity="error"
      data-testid="layout-status-failed"
      sx={{ maxWidth: MAX_WIDTH, alignItems: "center" }}
      action={
        <>
          {status.onRetry && (
            <Button size="small" color="inherit" onClick={status.onRetry}>{t("common.retry")}</Button>
          )}
          <Button size="small" color="inherit" onClick={status.onDismiss}>{t("common.close")}</Button>
        </>
      }
    >
      {status.message}
    </Alert>
  );
}
