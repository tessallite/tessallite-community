import { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
} from "@mui/material";
import RestartAltIcon from "@mui/icons-material/RestartAlt";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { schedulerApiClient } from "../../api/client";
import { extractApiError } from "../../utils/extractApiError";
import { useT } from "../../i18n";

const statusKey = ["demo-reseed-status"];

/**
 * System Administration control to reseed the demo tenant. Activates the dormant
 * `demo-reseed` scheduler job (POST /scheduler/trigger/demo-reseed) and polls its
 * status.
 */
export default function DemoReseedButton() {
  const t = useT();
  const client = useQueryClient();
  const [confirmOpen, setConfirmOpen] = useState(false);
  // Set while this visit follows a reset, so an old result is not announced.
  const [followed, setFollowed] = useState(false);
  const [polling, setPolling] = useState(false);

  // Read on every visit: a reset started earlier may still be running.
  const status = useQuery({
    queryKey: statusKey,
    queryFn: () => schedulerApiClient.reseedDemoStatus(),
    retry: false,
    refetchOnMount: "always",
    refetchInterval: (query) => polling && query.state.status !== "error" ? 3000 : false,
  });

  const state = status.data?.state;
  useEffect(() => {
    if (state === "queued" || state === "running") {
      setFollowed(true);
      setPolling(true);
    } else if (state === "completed" || state === "failed") setPolling(false);
  }, [state, status.dataUpdatedAt]);

  const start = useMutation({
    mutationFn: () => schedulerApiClient.reseedDemo(),
    onSuccess: () => {
      setConfirmOpen(false);
      setFollowed(true);
      setPolling(true);
      void client.resetQueries({ queryKey: statusKey });
    },
  });

  const unknown = status.isError;
  const running = polling && !unknown;

  return (
    <Box>
      <Button
        variant="outlined"
        color="warning"
        startIcon={running ? <CircularProgress size={16} /> : <RestartAltIcon />}
        disabled={polling || status.isPending || unknown || start.isPending}
        onClick={() => { start.reset(); setConfirmOpen(true); }}
      >
        {t("demoReseed.button")}
      </Button>

      {unknown && (
        <Alert
          severity="warning"
          sx={{ mt: 1 }}
          action={
            <Button disabled={status.isFetching} onClick={() => void status.refetch()}>
              {t("demoReseed.retryStatus")}
            </Button>
          }
        >
          {t("demoReseed.statusUnknown")}
        </Alert>
      )}
      {running && (
        <Alert severity="info" sx={{ mt: 1 }}>
          {t("demoReseed.running")}
        </Alert>
      )}
      {followed && !polling && state === "completed" && (
        <Alert severity="success" sx={{ mt: 1 }}>
          {t("demoReseed.completed")}
        </Alert>
      )}
      {followed && !polling && state === "failed" && (
        <Alert severity="error" sx={{ mt: 1 }}>
          {t("demoReseed.failed")}
        </Alert>
      )}

      <Dialog open={confirmOpen} onClose={() => setConfirmOpen(false)}>
        <DialogTitle>{t("demoReseed.confirmTitle")}</DialogTitle>
        <DialogContent>
          <DialogContentText>{t("demoReseed.confirmRebuild")}</DialogContentText>
          {start.isError && (
            <Alert severity="error">
              {extractApiError(start.error, t("demoReseed.startFailed"))}
            </Alert>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setConfirmOpen(false)}>{t("common.cancel")}</Button>
          <Button
            color="warning"
            variant="contained"
            disabled={start.isPending}
            onClick={() => start.mutate()}
          >
            {t("demoReseed.confirm")}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
