import { useLogExport } from "../LogExport";
import { localInputToUtcIso } from "../../utils/logFilters";
import { useCanAuthorModel } from "../../auth/useCanAuthorModel";
import { Fragment, useMemo, useState } from "react";
import { isAxiosError } from "axios";
import { isTenantAdmin } from "../../auth/currentUser";
import { safeLocalGet } from "../../utils/safeLocalStorage";
import { useParams } from "react-router-dom";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  Collapse,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  FormControlLabel,
  IconButton,
  InputLabel,
  MenuItem,
  Paper,
  Select,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TablePagination,
  TableHead,
  TableSortLabel,
  TableRow,
  Tabs,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import RefreshIcon from "@mui/icons-material/Refresh";
import DownloadIcon from "@mui/icons-material/Download";
import AutoAwesomeIcon from "@mui/icons-material/AutoAwesome";
import CalculateIcon from "@mui/icons-material/Calculate";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import ExpandLessIcon from "@mui/icons-material/ExpandLess";
import { useQuery } from "@tanstack/react-query";
import { useQueryLogs, useModelRefreshRuns, useOptimizerRuns, useAIOptimizerRuns, useAIOptimizerRun } from "../../api/hooks";
import { logsApi } from "../../api/client";
import type { QueryLog, AIOptimizerRun, OptimizerRunEntry } from "../../api/types";
import { ui, statusColor } from "../../theme/tokens";
import { runStatusLabel, ruleSweepOutcome } from "../../utils/runStatus";
import { localizeBackendError } from "./diagnosticsErrorLabels";
import PocketDemandDiagnostics from "./PocketDemandDiagnostics";
import FieldSurfacePreview from "./FieldSurfacePreview";
import { routeLabel, routeStyle } from "@tessallite/shared-ui/utils/routePresentation";

const ACCELERATION_LABEL: Record<string, string> = {
  hit: "diagnostics.hitLabel",
  partial: "diagnostics.partialLabel",
  miss: "diagnostics.missLabel",
  cache: "diagnostics.cacheLabel",
};
const ACCELERATION_SEVERITY: Record<string, string> = {
  hit: "success",
  cache: "success",
  partial: "warning",
  miss: "default",
};

/** Served outcome of one log line, as classified by the server. */
function AccelerationChip({ log, t }: { log: QueryLog; t: (key: string) => string }) {
  if (!log.acceleration) return <>--</>;
  if (!Object.prototype.hasOwnProperty.call(ACCELERATION_LABEL, log.acceleration)) {
    return <>{t("diagnostics.unknownAcceleration")}</>;
  }
  const c = statusColor(ACCELERATION_SEVERITY[log.acceleration] ?? "default");
  return (
    <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, fontWeight: 600, fontSize: 11, bgcolor: c.bg, color: c.fg }}>
      {t(ACCELERATION_LABEL[log.acceleration])}
    </Typography>
  );
}

function RouteChip({ routeType, cacheStatus, t }: { routeType: string; cacheStatus?: string | null; t: (key: string) => string }) {
  return (
    <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, fontWeight: 500, fontSize: 11, ...routeStyle(routeType) }}>
      {routeLabel(routeType, t, cacheStatus)}
    </Typography>
  );
}

type OptimisationRow =
  | { kind: "ai"; at: number; ai: AIOptimizerRun }
  | { kind: "rule"; at: number; rule: OptimizerRunEntry; idx: number };

/**
 * One row of the unified Optimisation activity log for an AI optimiser run.
 *
 * The list endpoint returns only a lightweight summary (F-011-15); when this
 * row is expanded it fetches the full run detail — recommendations, decision
 * log, and raw LLM response — on demand. The summary fields (status, counts,
 * timestamps) render from the list payload immediately.
 */
function AIRunRow({
  run,
  expanded,
  onToggle,
  showRaw,
  onToggleRaw,
  t,
}: {
  run: AIOptimizerRun;
  expanded: boolean;
  onToggle: () => void;
  showRaw: boolean;
  onToggleRaw: () => void;
  t: (key: string, vars?: Record<string, string>) => string;
}) {
  const detail = useAIOptimizerRun(expanded ? run.id : null);
  // Prefer the fetched detail (has recommendations / decision log / raw
  // response); fall back to the summary while the detail is loading.
  const r = detail.data ?? run;
  return (
    <Fragment>
      <TableRow hover sx={{ cursor: "pointer" }} onClick={onToggle}>
        <TableCell sx={{ width: 28, px: 0.5 }}>
          <IconButton size="small">
            {expanded ? <ExpandLessIcon fontSize="small" /> : <ExpandMoreIcon fontSize="small" />}
          </IconButton>
        </TableCell>
        <TableCell sx={{ whiteSpace: "nowrap" }}>
          <Typography variant="caption">{formatDateTime(run.started_at)}</Typography>
        </TableCell>
        <TableCell>
          <Typography component="span" variant="caption" sx={{ display: "inline-flex", alignItems: "center", gap: 0.25, px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.greenBg, color: ui.green, fontWeight: 500, fontSize: 11 }}><AutoAwesomeIcon sx={{ fontSize: 12 }} /> {t("diagnostics.aiLabel")}</Typography>
          {run.is_dry_run && <Typography component="span" variant="caption" sx={{ ml: 0.5, px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.mutedBg, color: ui.muted, fontSize: 11 }}>{t("diagnostics.dryRunLabel")}</Typography>}
        </TableCell>
        <TableCell>
          {(() => { const sc = statusColor(run.status); return <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, fontWeight: 500, fontSize: 11, bgcolor: sc.bg, color: sc.fg }}>{runStatusLabel(run.status, t)}</Typography>; })()}
        </TableCell>
        <TableCell sx={{ fontFamily: "monospace", fontSize: 11 }}>{run.llm_model ?? "--"}</TableCell>
        <TableCell>{run.recommendations_count}</TableCell>
        <TableCell>
          {(() => { const sc = statusColor(run.aggregates_created > 0 ? "success" : "default"); return <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, fontWeight: 500, fontSize: 11, bgcolor: sc.bg, color: sc.fg }}>{run.aggregates_created}</Typography>; })()}
        </TableCell>
      </TableRow>
      <TableRow>
        <TableCell colSpan={7} sx={{ py: 0, borderBottom: expanded ? undefined : "none" }}>
          <Collapse in={expanded} unmountOnExit>
            <Box sx={{ py: 1.5, px: 1 }}>
              <Box display="flex" gap={1} mb={1} flexWrap="wrap">
                <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.mutedBg, color: ui.muted, fontSize: 11 }}>{t("diagnostics.triggeredLabel")}: {r.triggered_by}</Typography>
                <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.mutedBg, color: ui.muted, fontSize: 11 }}>{t("diagnostics.providerLabel")}: {r.llm_provider ?? "—"}</Typography>
                <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.mutedBg, color: ui.muted, fontSize: 11 }}>{t("diagnostics.skippedLabel")}: {r.aggregates_skipped}</Typography>
                {(r.input_tokens != null || r.output_tokens != null) && <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.mutedBg, color: ui.muted, fontSize: 11 }}>{t("diagnostics.tokensLabel")}: <bdi>{r.input_tokens ?? 0} / {r.output_tokens ?? 0}</bdi></Typography>}
                {r.completed_at && <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.mutedBg, color: ui.muted, fontSize: 11 }}>{t("diagnostics.completedLabel")}: {formatDateTime(r.completed_at)}</Typography>}
              </Box>
              {detail.isLoading && <CircularProgress size={16} />}
              {r.error_message && <Alert severity="error" sx={{ mb: 1 }}>{localizeBackendError(r.error_message, t)}</Alert>}
              {r.analysis_notes && (
                <Box mb={1}>
                  <Typography variant="caption" fontWeight={600} display="block" mb={0.5}>{t("diagnostics.analysisNotesLabel")}</Typography>
                  <Typography variant="caption" display="block" color="text.secondary"><bdi>{r.analysis_notes}</bdi></Typography>
                </Box>
              )}
              {r.recommendations && r.recommendations.length > 0 && (
                <>
                  <Typography variant="caption" fontWeight={600} display="block" mb={0.5}>{t("diagnostics.recommendationsLabel")}</Typography>
                  {r.recommendations.map((rec, idx) => (
                    <Box key={rec.id ?? idx} sx={{ p: 1, mb: 0.5, border: "1px solid", borderColor: "divider", borderRadius: 1, bgcolor: ui.mutedBg }}>
                      <Box display="flex" gap={0.5} flexWrap="wrap" mb={0.5}>
                        <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.mutedBg, color: ui.muted, fontSize: 11 }}>{rec.status === "awaiting_review" ? t("diagnostics.sentForReview") : rec.status}</Typography>
                      </Box>
                      <Typography variant="caption" display="block"><strong>{t("diagnostics.grainLabel")}:</strong> {rec.grain.join(", ")}</Typography>
                      <Typography variant="caption" display="block"><strong>{t("diagnostics.measuresLabel")}:</strong> {rec.measures.map((m) => (m.aggregation_function ? `${m.name} (${m.aggregation_function})` : m.name)).join(", ")}</Typography>
                      {rec.rationale && <Typography variant="caption" display="block" color="text.secondary" mt={0.5}><bdi>{rec.rationale}</bdi></Typography>}
                    </Box>
                  ))}
                </>
              )}
              {r.diagnostics_log && r.diagnostics_log.length > 0 && (
                <Box mt={1}>
                  <Typography variant="caption" fontWeight={600} display="block" mb={0.5}>{t("diagnostics.decisionLogLabel")}</Typography>
                  {r.diagnostics_log.map((entry, di) => (
                    <Box key={di} mb={0.25}>
                      <Box display="flex" gap={0.5} alignItems="baseline">
                        <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: entry.step === "materialise" ? ui.greenBg : ui.mutedBg, color: entry.step === "materialise" ? ui.green : ui.muted, fontSize: 10, fontWeight: 500, minWidth: 60, textAlign: "center" }}>
                          {entry.step}
                        </Typography>
                        <Typography variant="caption" sx={{ fontSize: 11 }}><bdi>{entry.message}</bdi></Typography>
                      </Box>
                      {entry.code_map && Object.keys(entry.code_map).length > 0 && (
                        <Box sx={{ ml: "68px", mt: 0.25, p: 0.5, borderRadius: 0.5, bgcolor: ui.mutedBg, fontFamily: "monospace", fontSize: 10, lineHeight: 1.6, maxHeight: 120, overflow: "auto" }}>
                          {Object.entries(entry.code_map).map(([code, name]) => (
                            <Box key={code}>{code} &rarr; {name}</Box>
                          ))}
                        </Box>
                      )}
                    </Box>
                  ))}
                </Box>
              )}
              {r.raw_llm_response && (
                <Box mt={1}>
                  <Button size="small" variant="text" onClick={(e) => { e.stopPropagation(); onToggleRaw(); }}>
                    {showRaw ? t("diagnostics.hideRawLlmResponse") : t("diagnostics.showRawLlmResponse")}
                  </Button>
                  <Collapse in={showRaw}>
                    <Paper variant="outlined" sx={{ p: 1, mt: 0.5, fontFamily: "monospace", fontSize: 11, whiteSpace: "pre-wrap", wordBreak: "break-word", maxHeight: 200, overflow: "auto", bgcolor: ui.mutedBg }}>
                      {r.raw_llm_response}
                    </Paper>
                  </Collapse>
                </Box>
              )}
            </Box>
          </Collapse>
        </TableCell>
      </TableRow>
    </Fragment>
  );
}

/**
 * Stored parse -> bind -> route trace for one logged query (F-030-25).
 *
 * RouteLog stages were write-only and reachable only via the new
 * ``/logs/queries/{id}/trace`` endpoint (F-030-16); this renders them inline
 * in the query-detail dialog so a modeler can see why a query routed as it did
 * without raw DB access. Fetched lazily on expand so opening a log is cheap.
 */
function RouteTraceSection({ projectId, queryLogId }: { projectId: string; queryLogId: string }) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const trace = useQuery({
    queryKey: ["queryTrace", projectId, queryLogId],
    queryFn: () => logsApi.queryTrace(projectId, queryLogId),
    enabled: open,
  });
  return (
    <Box mt={2}>
      <Button
        size="small"
        variant="text"
        startIcon={open ? <ExpandLessIcon fontSize="small" /> : <ExpandMoreIcon fontSize="small" />}
        onClick={() => setOpen((v) => !v)}
      >
        {open ? t("diagnostics.hideRouteTrace") : t("diagnostics.showRouteTrace")}
      </Button>
      <Collapse in={open}>
        {trace.isLoading ? (
          <Box sx={{ p: 1 }}><CircularProgress size={16} /></Box>
        ) : trace.isError ? (
          <Alert severity="error">
            {t(isAxiosError(trace.error) && trace.error.response?.status === 403
              ? "diagnostics.routeTraceForbidden" : "diagnostics.routeTraceFailed")}
          </Alert>
        ) : (trace.data ?? []).length === 0 ? (
          <Typography variant="caption" color="text.secondary" sx={{ display: "block", p: 1 }}>
            {t("diagnostics.noRouteTrace")}
          </Typography>
        ) : (
          <Box mt={0.5}>
            {(trace.data ?? []).map((stage, i) => (
              <Box key={i} mb={0.5}>
                <Typography
                  component="span"
                  variant="caption"
                  sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.mutedBg, color: ui.muted, fontSize: 10, fontWeight: 600, textTransform: "uppercase" }}
                >
                  {stage.route_stage}
                </Typography>
                <Paper variant="outlined" sx={{ p: 1, mt: 0.25, fontFamily: "monospace", fontSize: 11, whiteSpace: "pre-wrap", wordBreak: "break-word", maxHeight: 200, overflow: "auto", bgcolor: ui.mutedBg }}>
                  {JSON.stringify(stage.detail, null, 2)}
                </Paper>
              </Box>
            ))}
          </Box>
        )}
      </Collapse>
    </Box>
  );
}

export default function DiagnosticsPanel() {
  const { projectId, modelId } = useParams();
  return <ModelDiagnostics key={JSON.stringify([projectId, modelId])} />;
}

function ModelDiagnostics() {
  const fullLogAccess = isTenantAdmin();
  const canReadOptimizer = useCanAuthorModel();
  const t = useT();
  const { tenantId, projectId, modelId } = useParams<{ tenantId: string; projectId: string; modelId: string }>();
  const resolvedTenantId = tenantId || safeLocalGet("tenant_id", "");
  const [tab, setTab] = useState(0);
  const [selectedLog, setSelectedLog] = useState<QueryLog | null>(null);
  const [expandedAIRun, setExpandedAIRun] = useState<string | null>(null);
  const [showRawLLM, setShowRawLLM] = useState<string | null>(null);
  const [logStatusFilter, setLogStatusFilter] = useState<string>("all");
  const [logRouteFilter, setLogRouteFilter] = useState<string>("all");
  const [logClientKindFilter, setLogClientKindFilter] = useState<string>("all");
  const [logUserFilter, setLogUserFilter] = useState<string>("");
  const [logDateFrom, setLogDateFrom] = useState<string>("");
  const [logDateTo, setLogDateTo] = useState<string>("");
  // Bug-7451: probe traffic (introspect/discover-members) is excluded by
  // default.  The checkbox lets a modeler opt in when they need to audit it.
  const [logIncludeProbes, setLogIncludeProbes] = useState(false);

  const csv = useLogExport();
  const [logPage, setLogPage] = useState(0);
  const queryLogFilters = useMemo(() => ({
    modelId: modelId!,
    page: logPage + 1,
    pageSize: 100,
    status: logStatusFilter === "all" ? undefined : logStatusFilter,
    routeType: logRouteFilter === "all" ? undefined : logRouteFilter,
    clientKind: logClientKindFilter === "all" ? undefined : logClientKindFilter,
    userIdentity: logUserFilter || undefined,
    dateFrom: localInputToUtcIso(logDateFrom),
    dateTo: localInputToUtcIso(logDateTo, true),
    includeProbes: logIncludeProbes || undefined,
  }), [logPage, modelId, logStatusFilter, logRouteFilter, logClientKindFilter, logUserFilter, logDateFrom, logDateTo, logIncludeProbes]);

  const queryLogs = useQueryLogs(projectId!, queryLogFilters);

  const refreshRuns = useModelRefreshRuns(projectId!, canReadOptimizer ? modelId! : "");
  const optimizerRuns = useOptimizerRuns(canReadOptimizer, modelId);
  const aiRuns = useAIOptimizerRuns(resolvedTenantId, modelId, canReadOptimizer);
  const historyError = optimizerRuns.isError || (canReadOptimizer && aiRuns.isError);
  const historyFetching = optimizerRuns.isFetching || (canReadOptimizer && aiRuns.isFetching);
  const historyLoading = optimizerRuns.isLoading || (canReadOptimizer && aiRuns.isLoading);

  // F-011-14: merge AI runs (keyed on started_at) and rule-based runs (keyed on
  // ran_at) into one list sorted newest-first, so the activity log reads
  // chronologically instead of "all AI then all rule-based".
  const mergedOptimisationRows = useMemo<OptimisationRow[]>(() => {
    const rows: OptimisationRow[] = [];
    for (const ai of canReadOptimizer ? aiRuns.data ?? [] : []) {
      rows.push({ kind: "ai", at: new Date(ai.started_at).getTime(), ai });
    }
    (optimizerRuns.data ?? []).forEach((rule, idx) => {
      rows.push({ kind: "rule", at: new Date(rule.ran_at).getTime(), rule, idx });
    });
    rows.sort((a, b) => b.at - a.at);
    return rows;
  }, [aiRuns.data, optimizerRuns.data, canReadOptimizer]);

  return (
    <Box>
      <Tabs
        value={tab}
        onChange={(_, v) => setTab(v)}
        variant="scrollable"
        scrollButtons={false}
        sx={{ borderBottom: 1, borderColor: "divider", mb: 1, minHeight: 36 }}
      >
        <Tab label={t("diagnostics.tabQueryLog")} sx={{ minHeight: 36, py: 0, textTransform: "none", fontSize: 13 }} />
        <Tab label={t("diagnostics.tabOptimisation")} sx={{ minHeight: 36, py: 0, textTransform: "none", fontSize: 13 }} />
        <Tab label={t("diagnostics.tabAggregations")} sx={{ minHeight: 36, py: 0, textTransform: "none", fontSize: 13 }} />
        <Tab label={t("diagnostics.tabFieldSurface")} sx={{ minHeight: 36, py: 0, textTransform: "none", fontSize: 13 }} />
      </Tabs>

      {tab === 3 && projectId && modelId && <FieldSurfacePreview projectId={projectId} modelId={modelId} />}

      {/* ── Query Log ── */}
      {tab === 0 && (
        <Box>
          <Box display="flex" alignItems="center" mb={1} gap={1} flexWrap="wrap">
            <Typography variant="subtitle2" fontWeight={600} sx={{ mr: "auto" }}>
              {t("diagnostics.queryLogTitle")}
            </Typography>
            <TextField
              size="small"
              label={t("diagnostics.dateFromLabel")}
              type="datetime-local"
              value={logDateFrom}
              onChange={(e) => { setLogPage(0); setLogDateFrom(e.target.value); }}
              InputLabelProps={{ shrink: true, sx: { fontSize: 12 } }}
              sx={{ width: 180, "& input": { fontSize: 12, height: 14 } }}
            />
            <TextField
              size="small"
              label={t("diagnostics.dateToLabel")}
              type="datetime-local"
              value={logDateTo}
              onChange={(e) => { setLogPage(0); setLogDateTo(e.target.value); }}
              InputLabelProps={{ shrink: true, sx: { fontSize: 12 } }}
              sx={{ width: 180, "& input": { fontSize: 12, height: 14 } }}
            />
            <TextField
              size="small"
              label={t("diagnostics.userLabel")}
              value={logUserFilter}
              onChange={(e) => { setLogPage(0); setLogUserFilter(e.target.value); }}
              placeholder={t("diagnostics.userPlaceholder")}
              InputLabelProps={{ sx: { fontSize: 12 } }}
              sx={{ width: 140, "& input": { fontSize: 12, height: 14 } }}
            />
            <FormControl size="small" sx={{ minWidth: 90 }}>
              <InputLabel sx={{ fontSize: 12 }}>{t("diagnostics.statusLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("diagnostics.statusLabel") }}
                value={logStatusFilter}
                label={t("diagnostics.statusLabel")}
                onChange={(e) => { setLogPage(0); setLogStatusFilter(e.target.value); }}
                sx={{ fontSize: 12, height: 30 }}
              >
                <MenuItem value="all">{t("diagnostics.statusAll")}</MenuItem>
                <MenuItem value="success">{t("diagnostics.statusSuccess")}</MenuItem>
                <MenuItem value="error">{t("diagnostics.statusError")}</MenuItem>
              </Select>
            </FormControl>
            <FormControl size="small" sx={{ minWidth: 100 }}>
              <InputLabel sx={{ fontSize: 12 }}>{t("diagnostics.routeLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("diagnostics.routeLabel") }}
                value={logRouteFilter}
                label={t("diagnostics.routeLabel")}
                onChange={(e) => { setLogPage(0); setLogRouteFilter(e.target.value); }}
                sx={{ fontSize: 12, height: 30 }}
              >
                <MenuItem value="all">{t("diagnostics.routeAll")}</MenuItem>
                <MenuItem value="source">{t("diagnostics.routeSource")}</MenuItem>
                <MenuItem value="aggregate">{t("diagnostics.routeAggregate")}</MenuItem>
                <MenuItem value="pocket">{t("diagnostics.routePocket")}</MenuItem>
                <MenuItem value="named_query">{t("route.named_query")}</MenuItem>
                <MenuItem value="composite">{t("route.composite")}</MenuItem>
                <MenuItem value="introspect">{t("diagnostics.routeIntrospect")}</MenuItem>
              </Select>
            </FormControl>
            <FormControl size="small" sx={{ minWidth: 120 }}>
              <InputLabel id="query-log-client-kind-label" sx={{ fontSize: 12 }}>{t("diagnostics.clientLabel")}</InputLabel>
              <Select
                labelId="query-log-client-kind-label"
                id="query-log-client-kind"
                value={logClientKindFilter}
                label={t("diagnostics.clientLabel")}
                onChange={(e) => { setLogPage(0); setLogClientKindFilter(e.target.value); }}
                sx={{ fontSize: 12, height: 30 }}
              >
                <MenuItem value="all">{t("diagnostics.clientAll")}</MenuItem>
                <MenuItem value="unlabelled">{t("diagnostics.clientUnlabelled")}</MenuItem>
                <MenuItem value="looker_studio">{t("diagnostics.clientLookerStudio")}</MenuItem>
                <MenuItem value="looker_cloud">{t("diagnostics.clientLookerCloud")}</MenuItem>
                <MenuItem value="plugin">{t("diagnostics.clientPlugin")}</MenuItem>
                <MenuItem value="drill">{t("diagnostics.clientDrill")}</MenuItem>
                <MenuItem value="headless">{t("diagnostics.clientHeadless")}</MenuItem>
                <MenuItem value="agent">{t("diagnostics.clientAgent")}</MenuItem>
                <MenuItem value="mcp">{t("diagnostics.clientMcp")}</MenuItem>
                <MenuItem value="rest">{t("diagnostics.clientRest")}</MenuItem>
                <MenuItem value="kpi">{t("diagnostics.clientKpi")}</MenuItem>
                <MenuItem value="hierarchy_preview">{t("diagnostics.clientHierarchyPreview")}</MenuItem>
                <MenuItem value="maintenance">{t("diagnostics.clientMaintenance")}</MenuItem>
              </Select>
            </FormControl>
            <FormControlLabel
              control={
                <Checkbox
                  size="small"
                  checked={logIncludeProbes}
                  onChange={(e) => { setLogPage(0); setLogIncludeProbes(e.target.checked); }}
                />
              }
              label={
                <Typography variant="caption" sx={{ fontSize: 11 }}>
                  {t("diagnostics.includeProbesLabel")}
                </Typography>
              }
              sx={{ ml: 0, mr: 0 }}
            />
            {fullLogAccess && (
              <Tooltip title={t("diagnostics.exportCsvTooltip")}>
                <IconButton size="small" disabled={csv.pending || !projectId}
                  onClick={() => csv.download("query_log_export.csv", () => logsApi.exportCsv(projectId!, queryLogFilters))} aria-label={t("diagnostics.exportCsvTooltip")}>
                  <DownloadIcon fontSize="small" />
                </IconButton>
              </Tooltip>
            )}
            <Tooltip title={t("common.refresh")}>
              <IconButton
                size="small"
                onClick={() => queryLogs.refetch()}
                disabled={queryLogs.isFetching}
              >
                {queryLogs.isFetching ? (
                  <CircularProgress size={16} />
                ) : (
                  <RefreshIcon fontSize="small" />
                )}
              </IconButton>
            </Tooltip>
          </Box>

          {csv.notice}
          {queryLogs.isError ? (
            <Alert severity="error">{t("diagnostics.logLoadFailed")}</Alert>
          ) : queryLogs.isLoading ? (
            <CircularProgress size={20} />
          ) : (
            <TableContainer component={Paper} variant="outlined">
              <Table size="small">
                <TableHead>
                  <TableRow sx={{ bgcolor: ui.tableHeaderBg }}>
                    <TableCell>{t("diagnostics.timestampHeader")}</TableCell>
                    <TableCell>{t("diagnostics.userHeader")}</TableCell>
                    <TableCell>{t("diagnostics.queryHeader")}</TableCell>
                    <TableCell>{t("diagnostics.statusHeader")}</TableCell>
                    <TableCell>{t("diagnostics.hitMissHeader")}</TableCell>
                    <TableCell>{t("diagnostics.sourceHeader")}</TableCell>
                    <TableCell>{t("diagnostics.msHeader")}</TableCell>
                    <TableCell>{t("diagnostics.rowsHeader")}</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {queryLogs.data?.items.map((l) => (
                    <TableRow
                      key={l.id}
                      hover
                      sx={{ cursor: "pointer" }}
                      onClick={() => setSelectedLog(l)}
                    >
                      <TableCell sx={{ whiteSpace: "nowrap" }}>
                        <Typography variant="caption">
                          {formatDateTime(l.created_at)}
                        </Typography>
                      </TableCell>
                      <TableCell sx={{ maxWidth: 120, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                        <Tooltip title={l.display_identity || l.user_identity || ""}>
                          <Typography variant="caption" sx={{ fontSize: 11 }}>{l.display_identity || l.user_identity || "--"}</Typography>
                        </Tooltip>
                      </TableCell>
                      <TableCell sx={{ maxWidth: 320 }}>
                        <Typography
                          variant="caption"
                          sx={{
                            fontFamily: "monospace",
                            fontSize: 11,
                            display: "block",
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                            whiteSpace: "nowrap",
                          }}
                        >
                          {l.raw_query}
                        </Typography>
                      </TableCell>
                      <TableCell>
                        {l.status === "error" ? (
                          <Tooltip title={l.error_type || t("diagnostics.errorLabel")}>
                            <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, fontWeight: 600, fontSize: 11, bgcolor: ui.redBg, color: ui.red }}>{t("diagnostics.errorLabel")}</Typography>
                          </Tooltip>
                        ) : (
                          <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, fontWeight: 600, fontSize: 11, bgcolor: ui.greenLight, color: ui.green }}>{t("diagnostics.okLabel")}</Typography>
                        )}
                      </TableCell>
                      <TableCell>
                        <AccelerationChip log={l} t={t} />
                      </TableCell>
                      <TableCell>
                        <RouteChip routeType={l.route_type} cacheStatus={l.cache_status} t={t} />
                      </TableCell>
                      <TableCell>{l.execution_ms ?? "--"}</TableCell>
                      <TableCell>{l.rows_returned ?? "--"}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          )}

          {queryLogs.data && (
            <TablePagination component="div" count={queryLogs.data.total}
              page={logPage} rowsPerPage={queryLogFilters.pageSize} rowsPerPageOptions={[]}
              onPageChange={(_, next) => setLogPage(next)} />
          )}

          {/* Query Detail Dialog */}
          <Dialog
            open={!!selectedLog}
            onClose={() => setSelectedLog(null)}
            maxWidth="md"
            fullWidth
          >
            <DialogTitle>{t("diagnostics.queryDetailTitle")}</DialogTitle>
            {selectedLog && (
              <DialogContent>
                <Box display="flex" gap={1} mb={2} flexWrap="wrap">
                  {selectedLog.status === "error" ? (
                    <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, fontWeight: 600, fontSize: 11, bgcolor: ui.redBg, color: ui.red }}>{t("diagnostics.errorLabel")}</Typography>
                  ) : (
                    <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, fontWeight: 600, fontSize: 11, bgcolor: ui.greenLight, color: ui.green }}>{t("diagnostics.okLabel")}</Typography>
                  )}
                  <AccelerationChip log={selectedLog} t={t} />
                  <RouteChip routeType={selectedLog.route_type} cacheStatus={selectedLog.cache_status} t={t} />
                  <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.mutedBg, color: ui.muted, fontSize: 11 }}><bdi>{selectedLog.execution_ms ?? "--"} ms</bdi></Typography>
                  <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.mutedBg, color: ui.muted, fontSize: 11 }}>{selectedLog.rows_returned ?? "--"} {t("diagnostics.rowsLabel")}</Typography>
                  <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.mutedBg, color: ui.muted, fontSize: 11 }}>{selectedLog.protocol}</Typography>
                  {selectedLog.client_kind && (
                    <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.mutedBg, color: ui.muted, fontSize: 11 }}>
                      {t(`diagnostics.clientKindLabel.${selectedLog.client_kind}`)}
                    </Typography>
                  )}
                </Box>

                <Typography variant="caption" color="text.secondary" display="block" mb={0.5}>{t("diagnostics.timestampLabel")}</Typography>
                <Typography variant="body2" mb={2}>{formatDateTime(selectedLog.created_at)}</Typography>

                {(selectedLog.display_identity || selectedLog.user_identity) && (
                  <>
                    <Typography variant="caption" color="text.secondary" display="block" mb={0.5}>{t("diagnostics.userLabel")}</Typography>
                    <Typography variant="body2" mb={2}>{selectedLog.display_identity || selectedLog.user_identity}</Typography>
                  </>
                )}

                <Typography variant="caption" color="text.secondary" display="block" mb={0.5}>{t("diagnostics.originalQueryLabel")}</Typography>
                <Paper variant="outlined" sx={{ p: 1.5, mb: 2, fontFamily: "monospace", fontSize: 12, whiteSpace: "pre-wrap", wordBreak: "break-word", bgcolor: ui.mutedBg, maxHeight: 200, overflow: "auto" }}>
                  {selectedLog.raw_query}
                </Paper>

                {selectedLog.rewritten_query && (
                  <>
                    <Typography variant="caption" color="text.secondary" display="block" mb={0.5}>{t("diagnostics.rewrittenQueryLabel")}</Typography>
                    <Paper variant="outlined" sx={{ p: 1.5, mb: 2, fontFamily: "monospace", fontSize: 12, whiteSpace: "pre-wrap", wordBreak: "break-word", bgcolor: ui.mutedBg, maxHeight: 200, overflow: "auto" }}>
                      {selectedLog.rewritten_query}
                    </Paper>
                  </>
                )}

                {selectedLog.security_rules_applied != null &&
                  (!Array.isArray(selectedLog.security_rules_applied) ||
                    selectedLog.security_rules_applied.length > 0) && (
                  <>
                    <Typography variant="caption" color="text.secondary" display="block" mb={0.5}>{t("diagnostics.securityRulesLabel")}</Typography>
                    <Paper variant="outlined" sx={{ p: 1.5, mb: 2, fontFamily: "monospace", fontSize: 12, whiteSpace: "pre-wrap", wordBreak: "break-word", bgcolor: ui.mutedBg, maxHeight: 200, overflow: "auto" }}>
                      {JSON.stringify(selectedLog.security_rules_applied, null, 2)}
                    </Paper>
                  </>
                )}

                {selectedLog.status === "error" && (
                  <>
                    <Typography variant="caption" color="text.secondary" display="block" mb={0.5}>{t("diagnostics.errorTypeLabel")}</Typography>
                    <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, fontWeight: 600, fontSize: 11, bgcolor: ui.redBg, color: ui.red, mb: 1, display: "inline-block" }}>{selectedLog.error_type}</Typography>
                    {selectedLog.error_detail && (
                      <>
                        <Typography variant="caption" color="text.secondary" display="block" mb={0.5} mt={1}>{t("diagnostics.errorDetailLabel")}</Typography>
                        <Paper variant="outlined" sx={{ p: 1.5, mb: 2, fontFamily: "monospace", fontSize: 12, whiteSpace: "pre-wrap", wordBreak: "break-word", bgcolor: ui.redBg, maxHeight: 200, overflow: "auto" }}>
                          {localizeBackendError(selectedLog.error_detail, t)}
                        </Paper>
                      </>
                    )}
                  </>
                )}

                {selectedLog.aggregate_id && (
                  <>
                    <Typography variant="caption" color="text.secondary" display="block" mb={0.5}>{t("diagnostics.aggregateIdLabel")}</Typography>
                    <Typography variant="body2" sx={{ fontFamily: "monospace", fontSize: 12 }} mb={2}>{selectedLog.aggregate_id}</Typography>
                  </>
                )}
                {selectedLog.pocket_id && (
                  <>
                    <Typography variant="caption" color="text.secondary" display="block" mb={0.5}>{t("diagnostics.pocketIdLabel")}</Typography>
                    <Typography variant="body2" sx={{ fontFamily: "monospace", fontSize: 12 }} mb={2}>{selectedLog.pocket_id}</Typography>
                  </>
                )}

                <Typography variant="caption" color="text.secondary" display="block" mb={0.5}>{t("diagnostics.queryFingerprintLabel")}</Typography>
                <Typography variant="body2" sx={{ fontFamily: "monospace", fontSize: 11 }}>{selectedLog.query_fingerprint}</Typography>

                {projectId && fullLogAccess && (
                  <RouteTraceSection projectId={projectId} queryLogId={selectedLog.id} />
                )}
              </DialogContent>
            )}
            <DialogActions>
              <Button onClick={() => setSelectedLog(null)}>{t("common.close")}</Button>
            </DialogActions>
          </Dialog>
        </Box>
      )}

      {/* ── Optimisation (unified AI + Rule-based log) ── */}
      {tab === 1 && (
        <Box>
          {canReadOptimizer && modelId && <PocketDemandDiagnostics modelId={modelId} />}
          <Box display="flex" alignItems="center" mb={1} gap={1}>
            <Typography variant="subtitle2" fontWeight={600} flexGrow={1}>
              {t("diagnostics.optimisationLogTitle")}
            </Typography>
            {canReadOptimizer && (
              <Tooltip title={t("common.refresh")}>
                <span>
                  <IconButton
                    aria-label={t("common.refresh")}
                    size="small"
                    disabled={historyFetching}
                    onClick={() => {
                      if (optimizerRuns.canRead) optimizerRuns.refetch();
                      aiRuns.refetch();
                    }}
                  >
                    {historyFetching ? <CircularProgress size={16} /> : <RefreshIcon fontSize="small" />}
                  </IconButton>
                </span>
              </Tooltip>
            )}
          </Box>

          {!canReadOptimizer && <Alert severity="info">{t("diagnostics.optimizerAccessRequired")}</Alert>}
          {historyError && <Alert severity="error">{t("diagnostics.optimizerHistoryUnavailable")}</Alert>}
          {historyLoading && mergedOptimisationRows.length === 0 ? (
            <CircularProgress size={20} />
          ) : (
            <TableContainer component={Paper} variant="outlined">
              <Table size="small">
                <TableHead>
                  <TableRow sx={{ bgcolor: ui.tableHeaderBg }}>
                    <TableCell />
                    <TableCell>{t("diagnostics.timestampHeader")}</TableCell>
                    <TableCell>{t("diagnostics.originHeader")}</TableCell>
                    <TableCell>{t("diagnostics.statusHeader")}</TableCell>
                    <TableCell>{t("diagnostics.llmHeader")}</TableCell>
                    <TableCell>{t("diagnostics.candidatesHeader")}</TableCell>
                    <TableCell>{t("diagnostics.createdHeader")}</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {/* F-011-14: AI and rule-based runs are merged into one
                      chronologically-sorted activity log (newest first), rather
                      than rendering all AI runs then all rule-based runs. */}
                  {mergedOptimisationRows.map((row) =>
                    row.kind === "ai" ? (
                      <AIRunRow
                        key={`ai-${row.ai.id}`}
                        run={row.ai}
                        expanded={expandedAIRun === row.ai.id}
                        onToggle={() => setExpandedAIRun(expandedAIRun === row.ai.id ? null : row.ai.id)}
                        showRaw={showRawLLM === row.ai.id}
                        onToggleRaw={() => setShowRawLLM(showRawLLM === row.ai.id ? null : row.ai.id)}
                        t={t}
                      />
                    ) : (
                      <TableRow key={`rule-${row.idx}`}>
                        <TableCell />
                        <TableCell sx={{ whiteSpace: "nowrap" }}>
                          <Typography variant="caption">{formatDateTime(row.rule.ran_at)}</Typography>
                        </TableCell>
                        <TableCell>
                          <Typography component="span" variant="caption" sx={{ display: "inline-flex", alignItems: "center", gap: 0.25, px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.purpleBg, color: ui.purple, fontWeight: 500, fontSize: 11 }}><CalculateIcon sx={{ fontSize: 12 }} /> {t("diagnostics.ruleBasedLabel")}</Typography>
                        </TableCell>
                        <TableCell>
                          {(() => {
                            const notices = row.rule.notices ?? [];
                            const status = ruleSweepOutcome(row.rule);
                            const sc = statusColor(status === "withSkips" ? "warning" : status);
                            const label = {
                              failed: "diagnostics.statusError",
                              skipped: "diagnostics.sweepSkipped",
                              withSkips: "diagnostics.sweepCompletedWithSkips",
                              completed: "diagnostics.completedStatus",
                            }[status];
                            return (
                              <Stack spacing={0.25} alignItems="flex-start">
                                <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: sc.bg, color: sc.fg }}>
                                  {t(label)}
                                </Typography>
                                {notices.map((notice, index) => (
                                  <Typography key={index} variant="caption">
                                    {t(`diagnostics.sweepNotice.${notice.reason}`, {
                                      tenant: notice.tenant_id,
                                      model: notice.model_id ?? "",
                                    })}
                                  </Typography>
                                ))}
                              </Stack>
                            );
                          })()}
                        </TableCell>
                        <TableCell>--</TableCell>
                        <TableCell>{row.rule.candidates_found}</TableCell>
                        <TableCell>
                          {(() => { const sc = statusColor(row.rule.aggregates_created > 0 ? "success" : "default"); return <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, fontWeight: 500, fontSize: 11, bgcolor: sc.bg, color: sc.fg }}>{row.rule.aggregates_created}</Typography>; })()}
                          {row.rule.errors.length > 0 && (
                            <Tooltip title={row.rule.errors.join("\n")}>
                              <Typography component="span" variant="caption" sx={{ ml: 0.5, px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.redBg, color: ui.red, fontWeight: 500, fontSize: 11 }}>{row.rule.errors.length} {t("diagnostics.errorsSuffix")}</Typography>
                            </Tooltip>
                          )}
                        </TableCell>
                      </TableRow>
                    )
                  )}
                  {canReadOptimizer && !historyError && mergedOptimisationRows.length === 0 && (
                    <TableRow>
                      <TableCell colSpan={7}>
                        <Typography variant="body2" color="text.secondary" textAlign="center">
                          {t("diagnostics.noOptimiserRuns")}
                        </Typography>
                      </TableCell>
                    </TableRow>
                  )}
                </TableBody>
              </Table>
            </TableContainer>
          )}
        </Box>
      )}

      {/* ── Aggregations ── */}
      {tab === 2 && !canReadOptimizer && <Alert severity="info">{t("diagnostics.refreshAccessRequired")}</Alert>}
      {tab === 2 && canReadOptimizer && (
        <Box>
          <Box display="flex" alignItems="center" mb={1} gap={1}>
            <Typography variant="subtitle2" fontWeight={600} flexGrow={1}>
              {t("diagnostics.aggregationRefreshHistoryTitle")}
            </Typography>
            <Tooltip title={t("common.refresh")}>
              <IconButton size="small" onClick={() => refreshRuns.refetch()} disabled={refreshRuns.isFetching}>
                {refreshRuns.isFetching ? <CircularProgress size={16} /> : <RefreshIcon fontSize="small" />}
              </IconButton>
            </Tooltip>
          </Box>

          {refreshRuns.isLoading ? (
            <CircularProgress size={20} />
          ) : refreshRuns.data?.length === 0 ? (
            <Typography variant="body2" color="text.secondary">{t("diagnostics.noRefreshRuns")}</Typography>
          ) : (
            <TableContainer component={Paper} variant="outlined">
              <Table size="small">
                <TableHead>
                  <TableRow sx={{ bgcolor: ui.tableHeaderBg }}>
                    <TableCell sortDirection="desc"><TableSortLabel active direction="desc" hideSortIcon={false}>{t("diagnostics.startedHeader")}</TableSortLabel></TableCell>
                    <TableCell>{t("diagnostics.aggregateHeader")}</TableCell>
                    <TableCell>{t("diagnostics.statusHeader")}</TableCell>
                    <TableCell>{t("diagnostics.modeHeader")}</TableCell>
                    <TableCell align="right">{t("diagnostics.rowsHeader")}</TableCell>
                    <TableCell align="right">{t("diagnostics.durationHeader")}</TableCell>
                    <TableCell>{t("diagnostics.triggeredByHeader")}</TableCell>
                    <TableCell>{t("diagnostics.detailsHeader")}</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {refreshRuns.data?.map((r) => {
                    const originKey = `diagnostics.refreshOrigin.${r.triggered_by}`;
                    const originLabel = t(originKey);
                    const isFailed = r.status === "failed";
                    const isRunning = r.status === "running";
                    const rowsText =
                      r.rows_written != null ? r.rows_written.toLocaleString() : "--";
                    const durationText =
                      r.duration_ms != null
                        ? r.duration_ms >= 1000
                          ? `${(r.duration_ms / 1000).toFixed(2)}s`
                          : `${r.duration_ms}ms`
                        : isRunning
                        ? "…"
                        : "--";
                    const detailText = isFailed
                      ? localizeBackendError(r.error_message, t) ?? t("diagnostics.failedNoError")
                      : r.status === "completed"
                      ? t("diagnostics.rowsWritten", { count: r.rows_written ?? rowsText, rows: rowsText })
                      : "";
                    return (
                      <TableRow key={r.id}>
                        <TableCell sx={{ whiteSpace: "nowrap" }}>
                          <Typography variant="caption">
                            {formatDateTime(r.started_at)}
                          </Typography>
                        </TableCell>
                        <TableCell
                          sx={{
                            fontFamily: "monospace",
                            fontSize: 11,
                            maxWidth: 200,
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                            whiteSpace: "nowrap",
                          }}
                        >
                          <Tooltip title={r.aggregate_table ?? r.aggregate_definition_id}>
                            <span>{r.aggregate_table ?? "—"}</span>
                          </Tooltip>
                        </TableCell>
                        <TableCell>
                          {(() => { const sc = statusColor(r.status); return <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, fontWeight: 500, fontSize: 11, bgcolor: sc.bg, color: sc.fg }}>{runStatusLabel(r.status, t)}</Typography>; })()}
                        </TableCell>
                        <TableCell>{r.refresh_mode}</TableCell>
                        <TableCell align="right">{rowsText}</TableCell>
                        <TableCell align="right">{durationText}</TableCell>
                        <TableCell>{originLabel === originKey ? r.triggered_by : originLabel}</TableCell>
                        <TableCell
                          sx={{
                            maxWidth: 360,
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                            whiteSpace: "nowrap",
                            color: isFailed ? "error.main" : "text.secondary",
                            fontSize: 12,
                          }}
                        >
                          <Tooltip title={detailText} placement="top">
                            <span>{detailText}</span>
                          </Tooltip>
                        </TableCell>
                      </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
            </TableContainer>
          )}
        </Box>
      )}
    </Box>
  );
}
