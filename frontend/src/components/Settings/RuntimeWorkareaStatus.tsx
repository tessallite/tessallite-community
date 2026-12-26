import {
  Alert, Box, Button, CircularProgress, LinearProgress, Paper, Stack,
  Table, TableBody, TableCell, TableHead, TableRow, Typography,
} from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { runtimeWorkareaApi } from "../../api/client";
import type { RuntimeWorkareaState } from "../../api/client";
import { queryErrorTypeKey } from "../../api/queryErrorTypes";
import { useT } from "../../i18n";

const states: readonly RuntimeWorkareaState[] = ["BUILDING", "PUBLISHED", "EVICTING", "RETIRED"];

function formatBytes(bytes: number): string {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(unit === 0 ? 0 : 1)} ${units[unit]}`;
}

/** Translation key for a failed status read: the router's typed reason when it sent one. */
export function workareaErrorKey(error: unknown): string {
  const detail = (error as { response?: { data?: { detail?: unknown } } } | null)?.response?.data?.detail;
  return queryErrorTypeKey(detail) ?? "runtimeWorkarea.loadError";
}

function Usage({ label, used, limit, format = String }: {
  label: string; used: number; limit: number; format?: (n: number) => string;
}) {
  const share = limit > 0 ? Math.min(100, (used / limit) * 100) : 0;
  return (
    <Box>
      <Stack direction="row" justifyContent="space-between">
        <Typography variant="body2">{label}</Typography>
        <Typography variant="body2" color="text.secondary"><bdi>{format(used)} / {format(limit)}</bdi></Typography>
      </Stack>
      <LinearProgress variant="determinate" value={share} color={share >= 90 ? "warning" : "primary"} sx={{ mt: 0.5 }} />
    </Box>
  );
}

/**
 * Read-only view of the runtime workarea that composite answers are built in:
 * the deployment's limits and how much is in use now. Limits are deployment
 * settings (RUNTIME_WORKAREA_*); this view changes nothing.
 */
export default function RuntimeWorkareaStatus() {
  const t = useT();
  const status = useQuery({ queryKey: ["runtime-workarea"], queryFn: runtimeWorkareaApi.status, retry: false });

  let body;
  if (status.isLoading) {
    body = <CircularProgress size={18} />;
  } else if (status.isError || !status.data) {
    body = <Alert severity="error">{t(workareaErrorKey(status.error))}</Alert>;
  } else {
    const s = status.data;
    body = (
      <Stack spacing={1.5}>
        <Usage label={t("runtimeWorkarea.storage")} used={s.reserved_bytes} limit={s.max_bytes} format={formatBytes} />
        <Usage label={t("runtimeWorkarea.tables")} used={s.reserved_entries} limit={s.max_live_entries} />
        <Usage label={t("runtimeWorkarea.builds")} used={s.active_builds} limit={s.max_concurrent_builds} />
        <Typography variant="caption" color="text.secondary">
          {t("runtimeWorkarea.perRequest", {
            operandRows: t("runtimeWorkarea.rowLimit", { count: s.operand_max_rows, rows: s.operand_max_rows.toLocaleString() }),
            operandBytes: formatBytes(s.operand_max_bytes),
            requestRows: t("runtimeWorkarea.rowLimit", { count: s.request_max_rows, rows: s.request_max_rows.toLocaleString() }),
            requestBytes: formatBytes(s.request_max_bytes),
          })}
        </Typography>
        <Typography variant="body2">
          {s.published_reuse_enabled
            ? t("runtimeWorkarea.reuseEnabled", {
                count: s.reuse_window_seconds,
                seconds: s.reuse_window_seconds.toLocaleString(),
              })
            : t("runtimeWorkarea.reuseDisabled")}
        </Typography>
        <Typography variant="body2">
          {t("runtimeWorkarea.stuckBuilds", { count: s.stuck_builds.toLocaleString() })}
        </Typography>
        <Table size="small" aria-label={t("runtimeWorkarea.states")}>
          <TableHead>
            <TableRow>
              <TableCell>{t("runtimeWorkarea.state")}</TableCell>
              <TableCell align="right">{t("runtimeWorkarea.count")}</TableCell>
              <TableCell align="right">{t("runtimeWorkarea.oldestAge")}</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {states.map((state) => {
              const { count, oldest_age_seconds: age } = s.states[state];
              return (
                <TableRow key={state}>
                  <TableCell component="th" scope="row">{t(`runtimeWorkarea.state.${state}`)}</TableCell>
                  <TableCell align="right">{count.toLocaleString()}</TableCell>
                  <TableCell align="right">{age === null ? t("runtimeWorkarea.noTables") : age.toLocaleString()}</TableCell>
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      </Stack>
    );
  }

  return (
    <Paper variant="outlined" sx={{ p: 2, m: 2 }} data-testid="runtime-workarea-status">
      <Stack direction="row" justifyContent="space-between" alignItems="center">
        <Typography variant="subtitle1" fontWeight={600}>{t("runtimeWorkarea.title")}</Typography>
        <Button size="small" disabled={status.isFetching} onClick={() => void status.refetch()}>{t("common.refresh")}</Button>
      </Stack>
      <Typography variant="body2" color="text.secondary" mb={1.5}>{t("runtimeWorkarea.intro")}</Typography>
      {body}
    </Paper>
  );
}
