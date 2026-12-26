/**
 * Model Health — the dashboard that replaces the disabled "Matrix"
 * tab in the Model Builder. It contains read-only health sections:
 *
 *   A. Exposed model info (business + technical facts)
 *   B. Alerts stream (dedup-aware, paginated, dismissable)
 *   C. Aggregate refresh summary (paginated)
 *   D. Optimiser runs summary (AI + rule-based)
 *   E. Invalid objects (dims / measures / aggregates with reason)
 *
 * The summary strip at the top reads the per-severity alert counts
 * and the invalid-object totals so the modeler can see at a glance
 * whether anything needs attention without scrolling.
 *
 * Kept in one file to avoid sprawl — each section is a small
 * component defined below. Split into its own file only when a
 * section grows beyond ~100 lines.
 */
import { useMemo, useState } from "react";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Divider,
  FormControl,
  FormControlLabel,
  Checkbox,
  IconButton,
  InputLabel,
  MenuItem,
  Paper,
  Select,
  Stack,
  Switch,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TablePagination,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import RefreshIcon from "@mui/icons-material/Refresh";
import CheckCircleIcon from "@mui/icons-material/CheckCircle";
import ClearIcon from "@mui/icons-material/Clear";
import {
  alertsApi,
  aggregatesApi,
  dimensionsApi,
  measuresApi,
  schemaChangesApi,
  joinPopulationHealthApi,
  dataQualityApi,
  optimizerApiClient,
} from "../../api/client";
import type {
  DataQualityRule,
  MeasureWarning,
  ModelAlert,
  JoinPopulationHealthItem,
  SchemaChangeEvent,
} from "../../api/types";
import {
  useMetrics,
  useModelRefreshRuns,
  useAIOptimizerRuns,
  useOptimizerRuns,
  useFactGroupAssistant,
  useModel,
} from "../../api/hooks";
import HelpIconButton from "../HelpIconButton";
import { SavingFigures } from "./SavingFigures";
import ColdStartLatencySection from "./ColdStartLatencySection";
import DeployedDriftBanner from "./DeployedDriftBanner";
import LiveSourceCheckNote from "./LiveSourceCheckNote";
import RuleCheckResult from "./RuleCheckResult";
import { extractApiError } from "../../utils/extractApiError";
import { getRuleTypeLabel, getSeverityLabel } from "../../utils/dataQualityLabels";
import { runStatusLabel, ruleSweepOutcome } from "../../utils/runStatus";
import { useCanAuthorModel } from "../../auth/useCanAuthorModel";
import { codeLabel } from "../Panels/modelCodeLabels";
import { alertCategoryLabel } from "../Builder/modelValidation";
import { pocketStatusLabel } from "../Panels/pocketLabels";
import { isCompositeMeasure } from "@tessallite/shared-ui/utils/measureKind";

interface Props {
  projectId: string;
  modelId: string;
}

const SEVERITY_COLOR: Record<
  string,
  "default" | "info" | "warning" | "error" | "success"
> = {
  info: "info",
  warning: "warning",
  error: "error",
  critical: "error",
};

const ALERT_SEVERITY_ALL = "__all__";
const SEVERITY_LABEL_KEY: Record<ModelAlert["severity"], string> = {
  critical: "modelHealth.severityCritical",
  error: "modelHealth.severityError",
  warning: "modelHealth.severityWarning",
  info: "modelHealth.severityInfo",
};

export default function ModelHealthPanel(props: Props) {
  return <ModelHealth key={`${props.projectId}/${props.modelId}`} {...props} />;
}

function ModelHealth({ projectId, modelId }: Props) {
  const t = useT();
  const qc = useQueryClient();
  const model = useModel(projectId, modelId);
  const hasModelRole = model.isSuccess && model.data.caller_can_author === true;
  const authoringAllowed = useCanAuthorModel();
  const canAuthor = hasModelRole && authoringAllowed;

  const alertCount = useQuery({
    queryKey: ["alerts", projectId, modelId, "count"],
    queryFn: () => alertsApi.count(projectId, modelId),
    refetchInterval: 30000,
  });

  const revalidate = useMutation({
    mutationFn: () => alertsApi.revalidate(projectId, modelId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["alerts", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["dimensions", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["measures", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["aggregates", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["hierarchies", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["pockets", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["schema-drift", projectId, modelId] });
    },
  });

  const revalidating = revalidate.isPending;
  const revalidateResult = revalidate.data;

  return (
    <Box sx={{ p: 2, maxWidth: 1400, mx: "auto" }}>
      {/* Header */}
      <Box display="flex" alignItems="center" mb={2} gap={2}>
        <Box flexGrow={1}>
          <Typography variant="h6" fontWeight={600}>
            {t("modelHealth.title")}
          </Typography>
          <Typography variant="caption" color="text.secondary">
            {model.data?.display_name ?? ""}
            {model.data?.slug ? ` — ${model.data.slug}` : ""}
          </Typography>
        </Box>
        <HelpIconButton href="/help/concepts/model-health.html" />
        {canAuthor && <Tooltip title={t("modelHealth.revalidateTooltip")}>
          <span>
            <Button
              size="small"
              variant="outlined"
              startIcon={revalidating ? <CircularProgress size={14} /> : <RefreshIcon />}
              onClick={() => revalidate.mutate()}
              disabled={revalidating}
            >
              {t("modelHealth.recheck")}
            </Button>
          </span>
        </Tooltip>}
      </Box>

      {/* Summary strip */}
      <Paper variant="outlined" sx={{ p: 1.5, mb: 2 }}>
        {alertCount.isError ? (
          <Alert severity="error">{extractApiError(alertCount.error, t("modelHealth.alertsLoadFailed"))}</Alert>
        ) : alertCount.isPending ? (
          <CircularProgress size={18} />
        ) : (
        <Stack direction="row" spacing={3} flexWrap="wrap">
          <SummaryChip
            label={t("modelHealth.openAlerts")}
            value={alertCount.data?.total ?? 0}
            tone={(alertCount.data?.total ?? 0) > 0 ? "warning" : "default"}
          />
          <SummaryChip
            label={t("modelHealth.errors")}
            value={alertCount.data?.by_severity?.error ?? 0}
            tone={(alertCount.data?.by_severity?.error ?? 0) > 0 ? "error" : "default"}
          />
          <SummaryChip
            label={t("modelHealth.warnings")}
            value={alertCount.data?.by_severity?.warning ?? 0}
            tone="default"
          />
          <SummaryChip
            label={t("modelHealth.critical")}
            value={alertCount.data?.by_severity?.critical ?? 0}
            tone={(alertCount.data?.by_severity?.critical ?? 0) > 0 ? "error" : "default"}
          />
        </Stack>
        )}
        {revalidate.isError && (
          <Alert severity="error" sx={{ mt: 1 }}>
            {extractApiError(revalidate.error, t("modelHealth.recheckFailed"))}
          </Alert>
        )}
        {revalidateResult && (
          <>
            <Alert severity="info" sx={{ mt: 1 }}>
              {t("modelHealth.revalidationComplete")}&nbsp;
              {t("modelHealth.invalid")} {t("modelHealth.dim", { count: revalidateResult.invalid_dimension_count })} /{" "}
              {t("modelHealth.measure", { count: revalidateResult.invalid_measure_count })} /{" "}
              {t("modelHealth.factGroup", { count: revalidateResult.invalid_fact_group_count ?? 0 })} /{" "}
              {t("modelHealth.sharedCalculationCount", { count: revalidateResult.invalid_shared_calculation_count ?? 0 })}.&nbsp;
              {t("modelHealth.newlyValid")} {t("modelHealth.dim", { count: revalidateResult.newly_valid_dimension_count })} /{" "}
              {t("modelHealth.measure", { count: revalidateResult.newly_valid_measure_count })}.
              <Typography variant="body2" component="div" sx={{ mt: 0.75 }}>
                {t("modelHealth.recordedSignals", {
                  hierarchies: t("modelHealth.hierarchyIssues", { count: revalidateResult.unresolved_hierarchy_issue_count }),
                  pockets: t("modelHealth.failedPockets", { count: revalidateResult.failed_pocket_count }),
                  drift: t("modelHealth.schemaChanges", { count: revalidateResult.unacknowledged_schema_drift_count }),
                })}
                {revalidateResult.latest_recorded_schema_drift_at
                  ? ` ${t("modelHealth.latestRecordedDrift", {
                      time: formatDateTime(revalidateResult.latest_recorded_schema_drift_at),
                    })}`
                  : ""}
              </Typography>
              <LiveSourceCheckNote report={revalidateResult} />
            </Alert>
            {(revalidateResult.measure_warnings?.length ?? 0) > 0 && (
              <Alert severity="warning" sx={{ mt: 1 }}>
                <Typography variant="subtitle2" gutterBottom>
                  {t("modelHealth.misclassifiedMeasures", { count: revalidateResult.measure_warnings!.length })}
                </Typography>
                {revalidateResult.measure_warnings!.map((w: MeasureWarning) => (
                  <Typography
                    key={w.column_id}
                    variant="caption"
                    display="block"
                    sx={{ ml: 1, mb: 0.5 }}
                  >
                    <strong>{w.column_name}</strong> ({codeLabel(t, "measureWarningSeverity", w.severity)}): {w.reason}
                  </Typography>
                ))}
              </Alert>
            )}
            {(revalidateResult.default_date_findings?.length ?? 0) > 0 && (
              <Alert severity="warning" sx={{ mt: 1 }}>
                <Typography variant="subtitle2" gutterBottom>
                  {t("modelHealth.defaultDateFindings", {
                    count: revalidateResult.default_date_findings!.length,
                  })}
                </Typography>
                {revalidateResult.default_date_findings!.map((f) => (
                  <Typography
                    key={f.measure_id}
                    variant="caption"
                    display="block"
                    sx={{ ml: 1, mb: 0.5 }}
                  >
                    <strong>{f.measure_name}</strong>: {f.reason}
                  </Typography>
                ))}
              </Alert>
            )}
          </>
        )}
      </Paper>

      <DeployedDriftBanner projectId={projectId} modelId={modelId} />
      <ModelInfoSection model={model.data} />
      {canAuthor && <ColdStartLatencySection modelId={modelId} />}
      <ModelAlertsSection projectId={projectId} modelId={modelId} canDismiss={canAuthor} />
      <QueryRoutingMetricsSection projectId={projectId} modelId={modelId} canAuthor={canAuthor} />
      {canAuthor && <AggregateHealthSection projectId={projectId} modelId={modelId} />}
      {canAuthor && <DisabledAggregatesSection projectId={projectId} modelId={modelId} />}
      {canAuthor && <AggregateRefreshSummarySection projectId={projectId} modelId={modelId} />}
      <OptimiserRunsSection projectId={projectId} modelId={modelId} />
      <InvalidObjectsSection
        projectId={projectId}
        modelId={modelId}
        hasModelRole={hasModelRole}
      />
      <SharedCalculationsSection projectId={projectId} modelId={modelId} />
      <SchemaDriftSection projectId={projectId} modelId={modelId} />
      <JoinPopulationHealthSection projectId={projectId} modelId={modelId} />
      <FactGroupAssistantHealthSection projectId={projectId} modelId={modelId} />
      <DataQualitySection projectId={projectId} modelId={modelId} />
    </Box>
  );
}

// ---------------------------------------------------------------------------
// Sections
// ---------------------------------------------------------------------------

function SummaryChip({
  label,
  value,
  tone,
}: {
  label: string;
  value: number;
  tone: "default" | "warning" | "error";
}) {
  const color =
    tone === "error"
      ? "error.main"
      : tone === "warning"
      ? "warning.main"
      : "text.primary";
  return (
    <Box>
      <Typography variant="caption" color="text.secondary" display="block">
        {label}
      </Typography>
      <Typography variant="h6" sx={{ color, fontWeight: 600, lineHeight: 1 }}>
        {value}
      </Typography>
    </Box>
  );
}

function SectionHeader({ title }: { title: string }) {
  return (
    <Typography
      variant="subtitle2"
      fontWeight={600}
      sx={{ mt: 2, mb: 1, color: "text.secondary" }}
    >
      {title}
    </Typography>
  );
}

function formatByteCount(bytes: number): string {
  if (bytes < 0) return `−${formatByteCount(-bytes)}`;
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value < 10 && unit > 0 ? value.toFixed(1) : Math.round(value)} ${units[unit]}`;
}

function formatDurationMs(ms: number): string {
  if (ms < 0) return `−${formatDurationMs(-ms)}`;
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const seconds = ms / 1000;
  if (seconds < 60) return `${seconds.toFixed(1)} s`;
  const minutes = seconds / 60;
  if (minutes < 60) return `${minutes.toFixed(1)} min`;
  return `${(minutes / 60).toFixed(1)} h`;
}

export function QueryRoutingMetricsSection({
  projectId,
  modelId,
  canAuthor = false,
}: {
  projectId: string;
  modelId: string;
  canAuthor?: boolean;
}) {
  const t = useT();
  const [windowHours, setWindowHours] = useState(24);
  const metrics = useMetrics(projectId, modelId, windowHours);
  const data = metrics.data;

  const maxHourTotal = useMemo(() => {
    const totals = (data?.hourly_volume ?? []).map((h) => h.total);
    return totals.length ? Math.max(...totals, 1) : 1;
  }, [data?.hourly_volume]);

  return (
    <>
      <Stack direction="row" alignItems="center" justifyContent="space-between" sx={{ mt: 2 }}>
        <SectionHeader title={t("modelHealth.sectionQueryRouting")} />
        <FormControl size="small" sx={{ minWidth: 160 }}>
          <InputLabel id="model-health-metrics-window">{t("modelHealth.metricsWindow")}</InputLabel>
          <Select
            labelId="model-health-metrics-window"
            value={String(windowHours)}
            label={t("modelHealth.metricsWindow")}
            onChange={(e) => setWindowHours(Number(e.target.value))}
          >
            <MenuItem value="24">{t("modelHealth.metricsWindow24h")}</MenuItem>
            <MenuItem value="168">{t("modelHealth.metricsWindow7d")}</MenuItem>
            <MenuItem value="720">{t("modelHealth.metricsWindow30d")}</MenuItem>
          </Select>
        </FormControl>
      </Stack>

      {canAuthor && data?.refresh_health.some((item) => item.schedule_overdue) && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          {t("modelHealth.refreshOverdue", {
            count: data.refresh_health.filter((item) => item.schedule_overdue).length,
          })}
        </Alert>
      )}

      {metrics.isError ? (
        <Alert severity="error" sx={{ mb: 2 }}>
          {t("modelHealth.metricsLoadFailed")}
        </Alert>
      ) : metrics.isLoading ? (
        <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
          <CircularProgress size={20} />
        </Box>
      ) : !data || data.total_queries === 0 ? (
        <Paper variant="outlined" sx={{ p: 2, mb: 2 }}>
          <Typography variant="body2" color="text.secondary" textAlign="center">
            {t("modelHealth.metricsNoTraffic")}
          </Typography>
        </Paper>
      ) : (
        <>
          <Paper variant="outlined" sx={{ p: 1.5, mb: 2 }}>
            <Stack direction="row" spacing={3} flexWrap="wrap" rowGap={1.5}>
              <Box>
                <Typography variant="caption" color="text.secondary" display="block">
                  {t("modelHealth.metricsAccelerationRate")}
                </Typography>
                <Typography variant="h6" sx={{ fontWeight: 600, lineHeight: 1, color: "success.main" }}>
                  {(data.hit_rate * 100).toFixed(1)}%
                </Typography>
              </Box>
              {/* Bug-8180: hit_rate above counts every non-cache query,
                  including route_type="raw" ungrouped flat-row detail pulls
                  that no aggregate/pocket can ever serve — so it understates
                  coverage on models with detail-query traffic. eligible_hit_rate
                  excludes those from the denominator; this is the figure an
                  operator should read for "are my acceleratable queries being
                  accelerated", so it must be visible next to (not instead of)
                  the raw rate. */}
              <Box>
                <Typography variant="caption" color="text.secondary" display="block">
                  {t("modelHealth.metricsEligibleHitRate")}
                </Typography>
                <Typography
                  variant="h6"
                  sx={{ fontWeight: 600, lineHeight: 1, color: "success.main" }}
                  data-testid="metrics-eligible-hit-rate"
                >
                  {((data.eligible_hit_rate ?? 0) * 100).toFixed(1)}%
                </Typography>
              </Box>
              <SummaryChip
                label={t("modelHealth.metricsTotalQueries")}
                value={data.total_queries}
                tone="default"
              />
              <SummaryChip
                label={t("modelHealth.metricsAggregateHits")}
                value={data.aggregate_hits}
                tone="default"
              />
              <SummaryChip
                label={t("modelHealth.metricsPocketHits")}
                value={data.pocket_hits ?? 0}
                tone="default"
              />
              <SummaryChip
                label={t("modelHealth.metricsSourceHits")}
                value={data.source_hits}
                tone="default"
              />
              {/* Bug-6426: result-cache re-serves are a distinct category (not
                  real acceleration). Showing them makes the chips sum to total
                  instead of leaving an unexplained gap when cache traffic
                  exists. Hidden when zero to avoid clutter. */}
              {(data.cache_hits ?? 0) > 0 && (
                <SummaryChip
                  label={t("modelHealth.metricsCacheHits")}
                  value={data.cache_hits ?? 0}
                  tone="default"
                />
              )}
              {/* Bug-9412: live serves of a materialised Named Query are their
                  own kind of serve, not source queries. Hidden when zero, like
                  cache re-serves. */}
              {(data.named_query_hits ?? 0) > 0 && (
                <SummaryChip
                  label={t("modelHealth.metricsNamedQueryHits")}
                  value={data.named_query_hits ?? 0}
                  tone="default"
                />
              )}
              {/* Bug-8180: surfaced unconditionally (not gated on > 0 like
                  cache_hits) — a modeler needs to see zero just as much as a
                  nonzero count, because "why is eligible_hit_rate different
                  from hit_rate" is only answerable if this chip is present. */}
              <SummaryChip
                label={t("modelHealth.metricsUnacceleratableQueries")}
                value={data.unacceleratable_queries ?? 0}
                tone="default"
              />
              {canAuthor && (
                <Box>
                  <Typography variant="caption" color="text.secondary" display="block">
                    {t("modelHealth.metricsQueryBytes")}
                  </Typography>
                  <SavingFigures savings={data.query_byte_savings} format={formatByteCount} />
                </Box>
              )}
            </Stack>
            <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 1 }}>
              {t("modelHealth.metricsAccelerationHint")}
            </Typography>
            <Typography variant="caption" color="text.secondary" display="block">
              {t("modelHealth.metricsEligibleHitRateHint")}
            </Typography>
          </Paper>

          {data.hourly_volume.length > 0 && (
            <Paper variant="outlined" sx={{ p: 1.5, mb: 2 }}>
              <Typography variant="caption" color="text.secondary" display="block" sx={{ mb: 1 }}>
                {t("modelHealth.metricsHourlyVolume")}
              </Typography>
              <Box
                sx={{
                  display: "flex",
                  alignItems: "flex-end",
                  gap: 0.5,
                  height: 80,
                  overflowX: "auto",
                }}
              >
                {data.hourly_volume.map((h) => {
                  const accelerated = h.aggregate_hits + (h.pocket_hits ?? 0);
                  const acceleratedFrac = h.total > 0 ? accelerated / h.total : 0;
                  const heightFrac = h.total / maxHourTotal;
                  return (
                    <Tooltip
                      key={h.hour}
                      title={`${formatDateTime(h.hour)} — ${h.total} (${accelerated} accelerated)`}
                    >
                      <Box
                        sx={{
                          flex: "0 0 6px",
                          height: `${Math.max(heightFrac * 100, h.total > 0 ? 4 : 0)}%`,
                          minHeight: h.total > 0 ? 2 : 0,
                          bgcolor: "grey.300",
                          borderRadius: "2px 2px 0 0",
                          position: "relative",
                          overflow: "hidden",
                        }}
                      >
                        <Box
                          sx={{
                            position: "absolute",
                            bottom: 0,
                            left: 0,
                            right: 0,
                            height: `${acceleratedFrac * 100}%`,
                            bgcolor: "success.main",
                          }}
                        />
                      </Box>
                    </Tooltip>
                  );
                })}
              </Box>
            </Paper>
          )}
        </>
      )}
      {canAuthor && data && ((data.pocket_hits ?? 0) > 0 || Boolean(data.pocket_time_savings?.measured?.amount)) ? (
        <Paper variant="outlined" sx={{ p: 1.5, mb: 2 }}>
          <Typography variant="caption" color="text.secondary" display="block" sx={{ mb: 1 }}>
            {t("modelHealth.metricsPocketSavings")}
          </Typography>
          <Stack direction="row" spacing={3} flexWrap="wrap" rowGap={1.5}>
            {/* Bug-7452: share of all queries in the window a pocket served. */}
            <Box>
              <Typography variant="caption" color="text.secondary" display="block">
                {t("modelHealth.metricsPocketHitRate")}
              </Typography>
              <Typography
                variant="h6"
                sx={{ fontWeight: 600, lineHeight: 1 }}
                data-testid="metrics-pocket-hit-rate"
              >
                {((data.pocket_hit_rate ?? 0) * 100).toFixed(1)}%
              </Typography>
            </Box>
            <SavingFigures savings={data.pocket_time_savings} format={formatDurationMs} />
            <Box>
              <Typography variant="caption" color="text.secondary" display="block">
                {t("modelHealth.metricsPocketStorage")}
              </Typography>
              <Typography variant="h6" sx={{ fontWeight: 600, lineHeight: 1 }}>
                <bdi>{data.pocket_storage_bytes == null ? t("pocketTables.storageUnknown") : formatByteCount(data.pocket_storage_bytes)}</bdi>
              </Typography>
            </Box>
            <SummaryChip
              label={t("modelHealth.metricsPocketEvictions")}
              value={data.pocket_evictions_24h ?? 0}
              tone="default"
            />
          </Stack>
          {/* Bug-7452: hit counts are lifetime totals, not the window above. */}
          {(data.top_pockets ?? []).length > 0 && (
            <Box sx={{ mt: 1.5 }} data-testid="metrics-top-pockets">
              <Typography variant="caption" color="text.secondary" display="block" sx={{ mb: 0.5 }}>
                {t("modelHealth.metricsTopPockets")}
              </Typography>
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell>{t("modelHealth.metricsTopPocketTable")}</TableCell>
                    <TableCell>{t("modelHealth.metricsTopPocketStatus")}</TableCell>
                    <TableCell align="right">{t("modelHealth.metricsTopPocketHits")}</TableCell>
                    <TableCell>{t("modelHealth.metricsTopPocketLastUsed")}</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {(data.top_pockets ?? []).slice(0, 5).map((p) => (
                    <TableRow key={p.pocket_id}>
                      <TableCell sx={{ fontFamily: "monospace" }}>{p.physical_table_name}</TableCell>
                      <TableCell>{pocketStatusLabel(t, p.status)}</TableCell>
                      <TableCell align="right">{p.hit_count}</TableCell>
                      <TableCell>{p.last_access_at ? formatDateTime(p.last_access_at) : "—"}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </Box>
          )}
        </Paper>
      ) : null}

    </>
  );
}

function ModelInfoSection({ model }: { model: any }) {
  const t = useT();
  if (!model) return null;
  const business: [string, string | null | undefined][] = [
    [t("modelHealth.displayName"), model.display_name],
    [t("modelHealth.description"), model.description],
    [t("modelHealth.status"), codeLabel(t, "modelStatus", model.status)],
    [t("modelHealth.aggregationsEnabled"), model.aggregations_enabled ? t("modelHealth.yes") : t("modelHealth.no")],
    // A value that has not loaded reads as ON, the default for new models in
    // shared/model_defaults.py.
    [t("modelHealth.includeAllMeasures"), (model.include_all_measures ?? true) ? t("modelHealth.yes") : t("modelHealth.no")],
  ];
  const technical: [string, string | null | undefined][] = [
    [t("modelHealth.modelId"), model.id],
    [t("modelHealth.slug"), model.slug],
    [t("modelHealth.target"), model.target_id],
    [t("modelHealth.refreshStrategy"), model.refresh_strategy],
    [t("modelHealth.maxAggregates"), String(model.max_aggregates ?? "")],
    [t("modelHealth.createdAt"), model.created_at],
  ];
  return (
    <>
      <SectionHeader title={t("modelHealth.sectionModelInfo")} />
      <Paper variant="outlined" sx={{ p: 2, mb: 2 }}>
        <Stack direction={{ xs: "column", md: "row" }} spacing={3}>
          <Box flex={1}>
            <Typography variant="caption" color="text.secondary" fontWeight={600}>
              {t("modelHealth.businessSection")}
            </Typography>
            {business.map(([k, v]) => (
              <Box key={k} display="flex" py={0.5}>
                <Typography variant="caption" sx={{ width: 160, color: "text.secondary" }}>
                  {k}
                </Typography>
                <Typography variant="caption" sx={{ flex: 1 }}>
                  <bdi>{v ?? "—"}</bdi>
                </Typography>
              </Box>
            ))}
          </Box>
          <Divider orientation="vertical" flexItem />
          <Box flex={1}>
            <Typography variant="caption" color="text.secondary" fontWeight={600}>
              {t("modelHealth.technical")}
            </Typography>
            {technical.map(([k, v]) => (
              <Box key={k} display="flex" py={0.5}>
                <Typography variant="caption" sx={{ width: 160, color: "text.secondary" }}>
                  {k}
                </Typography>
                <Typography
                  variant="caption"
                  sx={{ flex: 1, fontFamily: "monospace", fontSize: 11 }}
                >
                  <bdi>{v ?? "—"}</bdi>
                </Typography>
              </Box>
            ))}
          </Box>
        </Stack>
      </Paper>
    </>
  );
}

function ModelAlertsSection({
  projectId,
  modelId,
  canDismiss,
}: {
  projectId: string;
  modelId: string;
  canDismiss: boolean;
}) {
  const t = useT();
  const qc = useQueryClient();
  const [page, setPage] = useState(0);
  const [rowsPerPage, setRowsPerPage] = useState(10);
  // F-030-23: surface the alerts API's own filters and stop paging past the end.
  const [severityFilter, setSeverityFilter] = useState<string>(ALERT_SEVERITY_ALL);
  const [includeResolved, setIncludeResolved] = useState(false);

  const filterOpts = useMemo(
    () => ({
      severity: severityFilter === ALERT_SEVERITY_ALL ? undefined : severityFilter,
      include_resolved: includeResolved || undefined,
    }),
    [severityFilter, includeResolved],
  );

  const alerts = useQuery({
    queryKey: ["alerts", projectId, modelId, "list", page, rowsPerPage, filterOpts],
    queryFn: () =>
      alertsApi.list(projectId, modelId, {
        ...filterOpts,
        limit: rowsPerPage,
        offset: page * rowsPerPage,
      }),
    refetchInterval: 30000,
  });

  // Real total under the active filters drives pagination so the user cannot
  // page past the last row (F-030-23).
  const filteredCount = useQuery({
    queryKey: ["alerts", projectId, modelId, "filteredCount", filterOpts],
    queryFn: () => alertsApi.count(projectId, modelId, filterOpts),
    refetchInterval: 30000,
  });
  const totalCount = filteredCount.data?.filtered_total ?? -1;

  const dismiss = useMutation({
    mutationFn: (alertId: string) => alertsApi.dismiss(projectId, modelId, alertId),
    onSuccess: () =>
      qc.invalidateQueries({ queryKey: ["alerts", projectId, modelId] }),
  });

  return (
    <>
      <SectionHeader title={t("modelHealth.alertsSection")} />
      <Stack direction="row" spacing={1.5} alignItems="center" sx={{ mb: 1 }}>
        <FormControl size="small" sx={{ minWidth: 160 }}>
          <InputLabel id="alerts-severity-filter">{t("modelHealth.filterSeverity")}</InputLabel>
          <Select
            labelId="alerts-severity-filter"
            value={severityFilter}
            label={t("modelHealth.filterSeverity")}
            onChange={(e) => { setSeverityFilter(e.target.value); setPage(0); }}
          >
            <MenuItem value={ALERT_SEVERITY_ALL}>{t("modelHealth.filterAllSeverities")}</MenuItem>
            {Object.entries(SEVERITY_LABEL_KEY).map(([severity, key]) => (
              <MenuItem key={severity} value={severity}>{t(key)}</MenuItem>
            ))}
          </Select>
        </FormControl>
        <FormControlLabel
          control={
            <Switch
              size="small"
              checked={includeResolved}
              onChange={(e) => { setIncludeResolved(e.target.checked); setPage(0); }}
            />
          }
          label={t("modelHealth.includeResolved")}
        />
      </Stack>
      {dismiss.isError && (
        <Alert severity="error" sx={{ mb: 1 }}>{extractApiError(dismiss.error, t("modelHealth.dismissFailed"))}</Alert>
      )}
      {alerts.isPending ? (
        <CircularProgress size={18} />
      ) : alerts.isError ? (
        <Alert severity="error" sx={{ mb: 2 }}>{extractApiError(alerts.error, t("modelHealth.alertsLoadFailed"))}</Alert>
      ) : (alerts.data ?? []).length === 0 ? (
        <Paper variant="outlined" sx={{ p: 2, mb: 2 }}>
          <Stack direction="row" alignItems="center" spacing={1}>
            <CheckCircleIcon fontSize="small" color="success" />
            <Typography variant="body2" color="text.secondary">
              {t("modelHealth.noAlerts")}
            </Typography>
          </Stack>
        </Paper>
      ) : (
        <TableContainer component={Paper} variant="outlined" sx={{ mb: 2 }}>
          <Table size="small">
            <TableHead>
              <TableRow sx={{ bgcolor: "grey.50" }}>
                <TableCell>{t("modelHealth.colSeverity")}</TableCell>
                <TableCell>{t("modelHealth.colCategory")}</TableCell>
                <TableCell>{t("modelHealth.colTitle")}</TableCell>
                <TableCell>{t("modelHealth.colLastSeen")}</TableCell>
                <TableCell align="right">{t("modelHealth.colCount")}</TableCell>
                {canDismiss && <TableCell align="center">{t("modelHealth.colDismiss")}</TableCell>}
              </TableRow>
            </TableHead>
            <TableBody>
              {(alerts.data ?? []).map((a: ModelAlert) => (
                <TableRow key={a.id}>
                  <TableCell>
                    <Chip
                      label={t(SEVERITY_LABEL_KEY[a.severity] ?? "modelHealth.severity")}
                      size="small"
                      color={SEVERITY_COLOR[a.severity] ?? "default"}
                    />
                  </TableCell>
                  <TableCell>
                    <Typography variant="caption">
                      {alertCategoryLabel(t, a.category)}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Tooltip title={a.detail ?? ""} placement="top">
                      <Typography variant="body2"><bdi>{a.title}</bdi></Typography>
                    </Tooltip>
                  </TableCell>
                  <TableCell sx={{ whiteSpace: "nowrap" }}>
                    <Typography variant="caption">
                      {formatDateTime(a.last_seen_at)}
                    </Typography>
                  </TableCell>
                  <TableCell align="right">{a.occurrence_count}</TableCell>
                  {canDismiss && <TableCell align="center">
                    <Tooltip title={t("modelHealth.dismissTooltip")}>
                      <IconButton
                        size="small"
                        aria-label={t("modelHealth.dismissTooltip")}
                        onClick={() => dismiss.mutate(a.id)}
                        disabled={dismiss.isPending}
                      >
                        <ClearIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                  </TableCell>}
                </TableRow>
              ))}
            </TableBody>
          </Table>
          <TablePagination
            component="div"
            count={totalCount}
            page={page}
            onPageChange={(_, p) => setPage(p)}
            rowsPerPage={rowsPerPage}
            onRowsPerPageChange={(e) => {
              setRowsPerPage(parseInt(e.target.value, 10));
              setPage(0);
            }}
            rowsPerPageOptions={[10, 25, 50]}
          />
        </TableContainer>
      )}
    </>
  );
}

export function AggregateHealthSection({
  projectId,
  modelId,
}: {
  projectId: string;
  modelId: string;
}) {
  const t = useT();
  const aggs = useQuery({
    queryKey: ["aggregates", projectId, modelId],
    queryFn: () => aggregatesApi.list(projectId, modelId),
  });

  const counts = useMemo(() => {
    const data = aggs.data ?? [];
    // Health is freshness-aware (backend `health`, with a stale-aware status
    // fallback): an active-but-stale aggregate is unhealthy because it is not
    // routable until rebuilt.
    const isHealthy = (a: (typeof data)[number]) =>
      a.health
        ? a.health === "healthy"
        : a.status === "disabled" || (a.status === "fresh" && !a.is_stale);
    const healthy = data.filter(isHealthy).length;
    const pending = data.filter((a) => a.status === "pending").length;
    const invalid = data.filter((a) => a.status === "invalid").length;
    const retired = data.filter((a) => a.status === "retired").length;
    // Built rows that are unhealthy (stale, never refreshed, being replaced or
    // last build failed) — not pending/invalid/retired, but still not serving.
    // Counted so the breakdown sums to the unhealthy total. Bug-10507: the
    // retired "active" status is now "fresh" (shared/materialization/status.py).
    const outdated = data.filter(
      (a) => ["fresh", "stale", "invalidating", "failed"].includes(a.status) && !isHealthy(a),
    ).length;
    return {
      total: data.length,
      healthy,
      pending,
      invalid,
      retired,
      outdated,
      unhealthy: data.length - healthy,
    };
  }, [aggs.data]);

  // Bug-9408 / F-102-12: empty aggregate list is ambiguous — distinguish
  // "waiting for source statistics" (had_stats=false) from a genuine empty set.
  const predictivePreview = useQuery({
    queryKey: ["predictive-preview", modelId, "model-health"],
    queryFn: () => optimizerApiClient.getPredictivePreview(modelId),
    enabled: Boolean(modelId) && !aggs.isLoading && counts.total === 0,
  });

  const emptyMessage =
    predictivePreview.data?.not_deployed === true
      ? t("modelHealth.aggHealthNotDeployed")
      : predictivePreview.data?.had_stats === false
        ? t("modelHealth.aggHealthWaitingForStats")
        : t("modelHealth.aggHealthNone");

  return (
    <>
      <SectionHeader title={t("modelHealth.sectionAggHealth")} />
      {aggs.isLoading || (counts.total === 0 && predictivePreview.isLoading) ? (
        <CircularProgress size={20} />
      ) : counts.total === 0 ? (
        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
          {emptyMessage}
        </Typography>
      ) : (
        <Paper variant="outlined" sx={{ p: 1.5, mb: 2 }}>
          <Stack direction="row" spacing={4} flexWrap="wrap" useFlexGap>
            <SummaryChip label={t("modelHealth.aggHealthHealthy")} value={counts.healthy} tone="default" />
            <SummaryChip
              label={t("modelHealth.aggHealthPending")}
              value={counts.pending}
              tone={counts.pending > 0 ? "warning" : "default"}
            />
            <SummaryChip
              label={t("modelHealth.aggHealthOutdated")}
              value={counts.outdated}
              tone={counts.outdated > 0 ? "warning" : "default"}
            />
            <SummaryChip
              label={t("modelHealth.aggHealthInvalid")}
              value={counts.invalid}
              tone={counts.invalid > 0 ? "error" : "default"}
            />
            <SummaryChip label={t("modelHealth.aggHealthRetired")} value={counts.retired} tone="default" />
            <SummaryChip
              label={t("modelHealth.aggHealthUnhealthy")}
              value={counts.unhealthy}
              tone={counts.unhealthy > 0 ? "warning" : "default"}
            />
          </Stack>
          {counts.pending > 0 && (
            <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 1 }}>
              {t("modelHealth.aggHealthPendingNote")}
            </Typography>
          )}
        </Paper>
      )}
    </>
  );
}

/**
 * Aggregates the product switched off because they no longer fit the model.
 * A warning only: an aggregate accelerates queries and is never part of the
 * model's validity, so the model can still be saved and deployed.
 */
export function DisabledAggregatesSection({
  projectId,
  modelId,
}: {
  projectId: string;
  modelId: string;
}) {
  const t = useT();
  const aggs = useQuery({
    queryKey: ["aggregates", projectId, modelId],
    queryFn: () => aggregatesApi.list(projectId, modelId),
  });
  const rows = (aggs.data ?? []).filter(
    (a) => a.status === "disabled" && Boolean(a.invalid_reason),
  );
  if (rows.length === 0) return null;

  return (
    <>
      <SectionHeader title={t("modelHealth.disabledAggregatesTitle")} />
      <Alert severity="warning" sx={{ mb: 1 }}>
        {t("modelHealth.disabledAggregatesIntro")}
      </Alert>
      <TableContainer component={Paper} variant="outlined" sx={{ mb: 2 }}>
        <Table size="small">
          <TableHead>
            <TableRow sx={{ bgcolor: "grey.50" }}>
              <TableCell>{t("modelHealth.colAggregate")}</TableCell>
              <TableCell>{t("modelHealth.colReason")}</TableCell>
              <TableCell>{t("modelHealth.colWhatToDo")}</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((a) => (
              <TableRow key={a.id}>
                <TableCell sx={{ fontFamily: "monospace", fontSize: 12 }}>
                  {a.physical_table_name}
                </TableCell>
                <TableCell sx={{ fontSize: 12 }}>{a.invalid_reason}</TableCell>
                <TableCell sx={{ fontSize: 12 }}>
                  {t("modelHealth.disabledAggregateAction", {
                    aggregate: a.physical_table_name,
                  })}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>
    </>
  );
}

/**
 * Shared calculations and composite measures that cannot be computed from the
 * model as it is. Fed by the alerts the model re-check keeps for them.
 */
export function SharedCalculationsSection({
  projectId,
  modelId,
}: {
  projectId: string;
  modelId: string;
}) {
  const t = useT();
  const alerts = useQuery({
    queryKey: ["alerts", projectId, modelId, "shared-calculations"],
    queryFn: () =>
      alertsApi.list(projectId, modelId, {
        category: "invalid_shared_calculation",
        limit: 200,
      }),
    refetchInterval: 30000,
  });
  const rows = alerts.data ?? [];

  return (
    <>
      <SectionHeader title={t("modelHealth.sharedCalculationsTitle")} />
      <TableContainer component={Paper} variant="outlined" sx={{ mb: 2 }}>
        <Table size="small">
          <TableHead>
            <TableRow sx={{ bgcolor: "grey.50" }}>
              <TableCell>{t("modelHealth.colType")}</TableCell>
              <TableCell>{t("modelHealth.colFault")}</TableCell>
              <TableCell>{t("modelHealth.colWhatToDo")}</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {alerts.isError ? (
              <TableRow>
                <TableCell colSpan={3}>
                  <Alert severity="error">{extractApiError(alerts.error, t("modelHealth.sharedCalculationsLoadFailed"))}</Alert>
                </TableCell>
              </TableRow>
            ) : alerts.isPending ? (
              <TableRow><TableCell colSpan={3}><CircularProgress size={18} /></TableCell></TableRow>
            ) : rows.length === 0 ? (
              <TableRow>
                <TableCell colSpan={3}>
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={1}
                    justifyContent="center"
                  >
                    <CheckCircleIcon fontSize="small" color="success" />
                    <Typography variant="body2" color="text.secondary">
                      {t("modelHealth.sharedCalculationsAllValid")}
                    </Typography>
                  </Stack>
                </TableCell>
              </TableRow>
            ) : (
              rows.map((a: ModelAlert) => (
                <TableRow key={a.id}>
                  <TableCell>
                    <Chip
                      label={
                        a.related_object_type === "measure"
                          ? t("modelHealth.typeCompositeMeasure")
                          : t("modelHealth.typeSharedCalculation")
                      }
                      size="small"
                      variant="outlined"
                    />
                  </TableCell>
                  <TableCell sx={{ fontSize: 12 }}>{a.title}</TableCell>
                  <TableCell sx={{ color: "error.main", fontSize: 12 }}>
                    {a.detail}
                  </TableCell>
                </TableRow>
              ))
            )}
          </TableBody>
        </Table>
      </TableContainer>
    </>
  );
}

function AggregateRefreshSummarySection({
  projectId,
  modelId,
}: {
  projectId: string;
  modelId: string;
}) {
  const t = useT();
  const runs = useModelRefreshRuns(projectId, modelId);
  // An aggregate is a model object: its refresh runs are listed for the model,
  // whichever persona the page is scoped to.
  const rows = useMemo(() => (runs.data ?? []).slice(0, 10), [runs.data]);
  return (
    <>
      <SectionHeader title={t("modelHealth.sectionAggRefresh")} />
      <TableContainer component={Paper} variant="outlined" sx={{ mb: 2 }}>
        <Table size="small">
          <TableHead>
            <TableRow sx={{ bgcolor: "grey.50" }}>
              <TableCell>{t("modelHealth.colStarted")}</TableCell>
              <TableCell>{t("modelHealth.colAggregate")}</TableCell>
              <TableCell>{t("modelHealth.colStatus")}</TableCell>
              <TableCell align="right">{t("modelHealth.colRows")}</TableCell>
              <TableCell>{t("modelHealth.colError")}</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.length === 0 ? (
              <TableRow>
                <TableCell colSpan={5}>
                  <Typography variant="body2" color="text.secondary" textAlign="center">
                    {t("modelHealth.noRefreshRuns")}
                  </Typography>
                </TableCell>
              </TableRow>
            ) : (
              rows.map((r: any) => {
                return (
                <TableRow key={r.id}>
                  <TableCell sx={{ whiteSpace: "nowrap" }}>
                    <Typography variant="caption">
                      {formatDateTime(r.started_at)}
                    </Typography>
                  </TableCell>
                  <TableCell sx={{ fontFamily: "monospace", fontSize: 11 }}>
                    {r.aggregate_table ?? "—"}
                  </TableCell>
                  <TableCell>
                    <Chip
                      label={runStatusLabel(r.status, t)}
                      size="small"
                      color={
                        r.status === "completed"
                          ? "success"
                          : r.status === "failed"
                          ? "error"
                          : "default"
                      }
                    />
                  </TableCell>
                  <TableCell align="right">
                    {r.rows_written != null ? r.rows_written.toLocaleString() : "—"}
                  </TableCell>
                  <TableCell
                    sx={{
                      color: "error.main",
                      fontSize: 11,
                      maxWidth: 360,
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                      whiteSpace: "nowrap",
                    }}
                  >
                    <Tooltip title={r.error_message ?? ""}>
                      <span>{r.error_message ?? ""}</span>
                    </Tooltip>
                  </TableCell>
                </TableRow>
                );
              })
            )}
          </TableBody>
        </Table>
      </TableContainer>
    </>
  );
}

export function OptimiserRunsSection({
  projectId,
  modelId,
}: {
  projectId: string;
  modelId: string;
}) {
  const t = useT();
  const canRead = useCanAuthorModel();
  const aiRuns = useAIOptimizerRuns("", modelId, canRead);
  const ruleRuns = useOptimizerRuns(canRead, modelId);
  const historyError = ruleRuns.isError || (canRead && aiRuns.isError);
  // Bug-6428: AI runs (AIOptimizerRun) and rule-based sweep runs
  // (OptimizerRunEntry) have different shapes. Normalise both into one row
  // model so we never read AI-only fields (started_at/status/id/
  // aggregates_skipped) off a rule entry — the old code did, producing
  // "Invalid Date" cells, blank status chips and duplicate React keys.
  const merged = useMemo(() => {
    type MergedRun = {
      key: string;
      kind: "ai" | "rule";
      timestamp: string | null;
      status: string;
      created: number;
      // null renders as an em dash: rule sweeps do not track "skipped".
      skipped: number | null;
      notices: string[];
    };
    const ai: MergedRun[] = (canRead ? aiRuns.data ?? [] : []).map((r) => ({
      key: `ai-${r.id}`,
      kind: "ai",
      timestamp: r.started_at ?? null,
      status: r.status ?? "",
      created: r.aggregates_created ?? 0,
      skipped: r.aggregates_skipped ?? 0,
      notices: [],
    }));
    // The optimizer returns only the sweeps recorded for this model.
    const rule: MergedRun[] = (ruleRuns.data ?? []).map((r, i) => ({
      key: `rule-${r.ran_at}-${i}`,
      kind: "rule",
      timestamp: r.ran_at ?? null,
      status: ruleSweepOutcome(r),
      created: r.aggregates_created ?? 0,
      skipped: null,
      notices: (r.notices ?? []).map((n) =>
        t(`diagnostics.sweepNotice.${n.reason}`, { tenant: n.tenant_id, model: n.model_id ?? "" }),
      ),
    }));
    const all = [...ai, ...rule];
    all.sort((x, y) => {
      const tx = x.timestamp ? new Date(x.timestamp).getTime() : 0;
      const ty = y.timestamp ? new Date(y.timestamp).getTime() : 0;
      return ty - tx;
    });
    return all.slice(0, 10);
  }, [aiRuns.data, ruleRuns.data, canRead, t]);

  return (
    <>
      <SectionHeader title={t("modelHealth.optimiserTitle")} />
      {!canRead && <Alert severity="info">{t("diagnostics.optimizerAccessRequired")}</Alert>}
      {historyError && <Alert severity="error">{t("diagnostics.optimizerHistoryUnavailable")}</Alert>}
      <TableContainer component={Paper} variant="outlined" sx={{ mb: 2 }}>
        <Table size="small">
          <TableHead>
            <TableRow sx={{ bgcolor: "grey.50" }}>
              <TableCell>{t("modelHealth.colStarted")}</TableCell>
              <TableCell>{t("modelHealth.colKind")}</TableCell>
              <TableCell>{t("modelHealth.colStatus")}</TableCell>
              <TableCell align="right">{t("modelHealth.colCreated")}</TableCell>
              <TableCell align="right">{t("modelHealth.colSkipped")}</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {merged.length === 0 ? (
              <TableRow>
                <TableCell colSpan={5}>
                  <Typography variant="body2" color="text.secondary" textAlign="center">
                    {canRead && !historyError ? t("modelHealth.noOptimiserRuns") : "—"}
                  </Typography>
                </TableCell>
              </TableRow>
            ) : (
              merged.map((r) => (
                <TableRow key={r.key}>
                  <TableCell sx={{ whiteSpace: "nowrap" }}>
                    <Typography variant="caption">
                      {r.timestamp && !Number.isNaN(new Date(r.timestamp).getTime())
                        ? formatDateTime(r.timestamp)
                        : "—"}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Chip
                      label={r.kind === "ai" ? t("modelHealth.kindAI") : t("modelHealth.kindRuleBased")}
                      size="small"
                      variant="outlined"
                    />
                  </TableCell>
                  <TableCell>
                    <Chip
                      label={
                        r.status === "skipped" ? t("diagnostics.sweepSkipped")
                          : r.status === "withSkips" ? t("diagnostics.sweepCompletedWithSkips")
                          : r.status ? runStatusLabel(r.status, t) : "—"
                      }
                      size="small"
                      color={
                        r.status === "completed"
                          ? "success"
                          : r.status === "failed"
                          ? "error"
                          : r.status === "withSkips"
                          ? "warning"
                          : "default"
                      }
                    />
                    {r.notices.map((notice, index) => (
                      <Typography key={index} variant="caption" display="block">{notice}</Typography>
                    ))}
                  </TableCell>
                  <TableCell align="right">{r.created}</TableCell>
                  <TableCell align="right">
                    {r.skipped === null ? "—" : r.skipped}
                  </TableCell>
                </TableRow>
              ))
            )}
          </TableBody>
        </Table>
      </TableContainer>
    </>
  );
}

function InvalidObjectsSection({
  projectId,
  modelId,
  hasModelRole,
}: {
  projectId: string;
  modelId: string;
  hasModelRole: boolean;
}) {
  const t = useT();
  const dims = useQuery({
    queryKey: ["dimensions", projectId, modelId],
    queryFn: () => dimensionsApi.list(projectId, modelId),
  });
  const measures = useQuery({
    queryKey: ["measures", projectId, modelId],
    queryFn: () => measuresApi.list(projectId, modelId),
  });

  // The unfiltered modelling catalogues carry structural faults independently
  // of the preview persona. Composite measures have their own health section.
  const rows = [
    ...(dims.data ?? []).filter((d) => d.is_invalid).map((field) => ({ field, type: "dimension" })),
    ...(measures.data ?? []).filter((m) => m.is_invalid && !isCompositeMeasure(m))
      .map((field) => ({ field, type: "measure" })),
  ];

  return (
    <>
      <SectionHeader title={t("modelHealth.invalidObjectsTitle")} />
      {hasModelRole && (
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
          {t("modelHealth.structuralScope")}
        </Typography>
      )}
      <TableContainer component={Paper} variant="outlined" sx={{ mb: 2 }}>
        <Table size="small">
          <TableHead>
            <TableRow sx={{ bgcolor: "grey.50" }}>
              <TableCell>{t("modelHealth.colType")}</TableCell>
              <TableCell>{t("modelHealth.colName")}</TableCell>
              <TableCell>{t("modelHealth.colReason")}</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {dims.isError || measures.isError ? (
              <TableRow>
                <TableCell colSpan={3}>
                  <Alert severity="error">{extractApiError(dims.error ?? measures.error, t("modelHealth.invalidObjectsLoadFailed"))}</Alert>
                </TableCell>
              </TableRow>
            ) : dims.isPending || measures.isPending ? (
              <TableRow><TableCell colSpan={3}><CircularProgress size={18} /></TableCell></TableRow>
            ) : rows.length === 0 && (
              <TableRow>
                <TableCell colSpan={3}>
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={1}
                    justifyContent="center"
                  >
                    {hasModelRole && <CheckCircleIcon fontSize="small" color="success" />}
                    <Typography variant="body2" color="text.secondary">
                      {t(hasModelRole ? "modelHealth.allValid" : "modelHealth.noVisibleInvalidObjects")}
                    </Typography>
                  </Stack>
                </TableCell>
              </TableRow>
            )}
            {rows.map(({ type, field }) => (
              <TableRow key={`${type}-${field.id}`}>
                <TableCell>
                  <Chip label={t(type === "dimension" ? "dataQuality.targetTypeDimension" : "dataQuality.targetTypeMeasure")} size="small" variant="outlined" />
                </TableCell>
                <TableCell sx={{ fontFamily: "monospace", fontSize: 12 }}>
                  {field.name}
                </TableCell>
                <TableCell sx={{ color: "error.main", fontSize: 12 }}>
                  {field.invalid_reason}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>
    </>
  );
}

// Change-type i18n key map — friendly, translated labels instead of a raw
// underscore-split of the enum value.
const SCHEMA_DRIFT_CHANGE_KEYS: Record<string, string> = {
  column_added: "modelHealth.driftChangeAdded",
  column_removed: "modelHealth.driftChangeRemoved",
  type_changed: "modelHealth.driftChangeTypeChanged",
};

export function SchemaDriftSection({
  projectId,
  modelId,
}: {
  projectId: string;
  modelId: string;
}) {
  const t = useT();
  const qc = useQueryClient();
  // Listing needs the project viewer role; acknowledging needs modeler,
  // which the model-scoped endpoint enforces.
  const canAcknowledge = useCanAuthorModel();
  const [selectedIds, setSelectedIds] = useState<string[]>([]);

  // The model-scoped list returns acknowledged events too, so the section
  // shows drift history with a clear status, not only the backlog.
  const events = useQuery({
    queryKey: ["schema-drift", projectId, modelId],
    queryFn: () => schemaChangesApi.list(projectId, modelId),
    refetchInterval: 60000,
  });

  // Impacted-object surface (Bug-7788): the schema-drift event response does
  // NOT carry the invalidated dimensions/measures per event. The remediation
  // pass records the impact as a ModelAlert with
  // related_object_type="schema_change_event" / related_object_id=event.id.
  // Join those alerts here to show what each change affected. A structured
  // per-event impacted-object list remains a backend gap (scope request).
  const impactAlerts = useQuery({
    queryKey: ["schema-drift-impact", projectId, modelId],
    queryFn: () =>
      alertsApi.list(projectId, modelId, {
        category: "schema_drift",
        include_resolved: true,
        include_dismissed: true,
        limit: 200,
      }),
    refetchInterval: 60000,
  });

  const acknowledge = useMutation({
    mutationFn: (eventId: string) => schemaChangesApi.acknowledge(projectId, modelId, eventId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["schema-drift", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["schema-drift-impact", projectId, modelId] });
    },
  });

  const rows = events.data ?? [];
  const pendingIds = rows.filter((event) => !event.acknowledged_at).map((event) => event.id);
  const selectedPending = pendingIds.filter((id) => selectedIds.includes(id));
  const bulkAcknowledge = useMutation({
    mutationFn: async (ids: string[]) => {
      const failed: string[] = [];
      for (const id of ids) {
        try {
          await schemaChangesApi.acknowledge(projectId, modelId, id);
        } catch {
          failed.push(id);
        }
      }
      setSelectedIds(failed);
      if (failed.length) throw new Error(t("modelHealth.bulkAcknowledgeFailed", { count: failed.length }));
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["schema-drift", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["schema-drift-impact", projectId, modelId] });
    },
  });
  const acknowledging = acknowledge.isPending || bulkAcknowledge.isPending;

  // Map event id -> its impact alert (title/detail describe the affected object).
  const impactByEvent = useMemo(() => {
    const m = new Map<string, ModelAlert>();
    for (const a of impactAlerts.data ?? []) {
      if (
        a.related_object_type === "schema_change_event" &&
        a.related_object_id
      ) {
        m.set(a.related_object_id, a);
      }
    }
    return m;
  }, [impactAlerts.data]);

  return (
    <>
      <SectionHeader title={t("modelHealth.schemaDrift")} />
      {canAcknowledge && pendingIds.length > 0 && (
        <Stack direction="row" alignItems="center" spacing={1}>
          <FormControlLabel
            label={t("modelHealth.selectAllDrift")}
            control={<Checkbox
              checked={selectedPending.length === pendingIds.length}
              indeterminate={selectedPending.length > 0 && selectedPending.length < pendingIds.length}
              disabled={acknowledging}
              onChange={(_, checked) => setSelectedIds(checked ? pendingIds : [])}
            />}
          />
          <Button disabled={acknowledging || selectedPending.length === 0}
            onClick={() => bulkAcknowledge.mutate(selectedPending)}>
            {t("modelHealth.acknowledgeSelected", { count: selectedPending.length })}
          </Button>
        </Stack>
      )}
      {(bulkAcknowledge.isError || acknowledge.isError) && (
        <Alert severity="error">{bulkAcknowledge.error?.message ?? t("modelHealth.acknowledgeFailed")}</Alert>
      )}
      {events.isLoading ? (
        <CircularProgress size={18} />
      ) : events.isError ? (
        <Alert severity="error" sx={{ mb: 2 }}>
          {t("modelHealth.schemaDriftLoadError")}
        </Alert>
      ) : rows.length === 0 ? (
        <Paper variant="outlined" sx={{ p: 2, mb: 2 }}>
          <Stack direction="row" alignItems="center" spacing={1}>
            <CheckCircleIcon fontSize="small" color="success" />
            <Typography variant="body2" color="text.secondary">
              {t("modelHealth.noSchemaDrift")}
            </Typography>
          </Stack>
        </Paper>
      ) : (
        <TableContainer component={Paper} variant="outlined" sx={{ mb: 2 }}>
          <Table size="small">
            <TableHead>
              <TableRow sx={{ bgcolor: "grey.50" }}>
                {canAcknowledge && <TableCell padding="checkbox" />}
                <TableCell>{t("modelHealth.colDetected")}</TableCell>
                <TableCell>{t("modelHealth.colTable")}</TableCell>
                <TableCell>{t("modelHealth.colColumn")}</TableCell>
                <TableCell>{t("modelHealth.colChange")}</TableCell>
                <TableCell>{t("modelHealth.colBreaking")}</TableCell>
                <TableCell>{t("modelHealth.colImpact")}</TableCell>
                <TableCell>{t("modelHealth.colStatus")}</TableCell>
                {canAcknowledge && <TableCell align="center">{t("modelHealth.colAcknowledge")}</TableCell>}
              </TableRow>
            </TableHead>
            <TableBody>
              {rows.map((e: SchemaChangeEvent) => {
                const impact = impactByEvent.get(e.id);
                const acknowledged = !!e.acknowledged_at;
                return (
                  <TableRow key={e.id}>
                    {canAcknowledge && <TableCell padding="checkbox">
                      {!acknowledged && <Checkbox
                        inputProps={{ "aria-label": t("modelHealth.selectDriftEvent", { name: String(e.detail?.column_name ?? e.table_name ?? e.id) }) }}
                        checked={selectedPending.includes(e.id)}
                        disabled={acknowledging}
                        onChange={(_, checked) => setSelectedIds((ids) => checked ? [...ids, e.id] : ids.filter((id) => id !== e.id))}
                      />}
                    </TableCell>}
                    <TableCell sx={{ whiteSpace: "nowrap" }}>
                      <Typography variant="caption">
                        {formatDateTime(e.detected_at)}
                      </Typography>
                    </TableCell>
                    <TableCell sx={{ fontFamily: "monospace", fontSize: 11 }}>
                      {e.table_name ?? "—"}
                    </TableCell>
                    <TableCell sx={{ fontFamily: "monospace", fontSize: 11 }}>
                      {(e.detail.column_name as string) ?? "—"}
                    </TableCell>
                    <TableCell>
                      <Chip
                        label={
                          SCHEMA_DRIFT_CHANGE_KEYS[e.change_type]
                            ? t(SCHEMA_DRIFT_CHANGE_KEYS[e.change_type])
                            : e.change_type.replace(/_/g, " ")
                        }
                        size="small"
                        color={
                          e.change_type === "column_removed"
                            ? "error"
                            : e.change_type === "type_changed"
                            ? "warning"
                            : "default"
                        }
                      />
                    </TableCell>
                    <TableCell>
                      {e.is_breaking ? (
                        <Chip label={t("modelHealth.breakingChip")} size="small" color="error" variant="outlined" />
                      ) : (
                        <Typography variant="caption" color="text.secondary">—</Typography>
                      )}
                    </TableCell>
                    <TableCell sx={{ maxWidth: 280 }}>
                      {impact ? (
                        <Tooltip title={impact.detail ?? impact.title}>
                          <Typography
                            variant="caption"
                            sx={{ display: "block", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                          >
                            {impact.title}
                          </Typography>
                        </Tooltip>
                      ) : (
                        <Typography variant="caption" color="text.secondary">
                          {t("modelHealth.driftNoImpact")}
                        </Typography>
                      )}
                    </TableCell>
                    <TableCell>
                      {acknowledged ? (
                        <Chip
                          label={t("modelHealth.driftStatusAcknowledged")}
                          size="small"
                          color="success"
                          variant="outlined"
                        />
                      ) : (
                        <Chip
                          label={t("modelHealth.driftStatusNew")}
                          size="small"
                          color="warning"
                        />
                      )}
                    </TableCell>
                    {canAcknowledge && <TableCell align="center">
                      {acknowledged ? (
                        <Typography variant="caption" color="text.secondary">—</Typography>
                      ) : (
                        <Tooltip title={t("modelHealth.acknowledgeTooltip")}>
                          <IconButton
                            size="small"
                            onClick={() => acknowledge.mutate(e.id)}
                            disabled={acknowledging}
                          >
                            <CheckCircleIcon fontSize="small" />
                          </IconButton>
                        </Tooltip>
                      )}
                    </TableCell>}
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </TableContainer>
      )}
    </>
  );
}


const JOIN_POPULATION_STATUS_COLOR: Record<
  string,
  "default" | "success" | "warning" | "error"
> = {
  OK: "success",
  WARNING: "warning",
  BLOCKED: "error",
};

/**
 * The fact-group assistant's counts; the items live in the Fact groups panel.
 * The chip speaks for the fact groups only: other model faults can still block
 * a deploy. Modeller-only: a viewer's request is refused, and the section
 * stays hidden.
 */
export function FactGroupAssistantHealthSection({
  projectId,
  modelId,
}: {
  projectId: string;
  modelId: string;
}) {
  const t = useT();
  const assistant = useFactGroupAssistant(projectId, modelId);
  if (!assistant.data) return null;
  const blocking = assistant.data.blocking;
  const open = assistant.data.items.length;
  return (
    <>
      <SectionHeader title={t("modelHealth.factGroupAssistant")} />
      <Paper variant="outlined" sx={{ p: 2, mb: 2 }}>
        <Stack direction="row" spacing={1.5} alignItems="center" flexWrap="wrap">
          <Chip
            size="small"
            color={blocking > 0 ? "error" : open > 0 ? "warning" : "success"}
            label={
              blocking > 0
                ? t("modelHealth.factGroupAssistantBlocking", { count: blocking })
                : t("modelHealth.factGroupAssistantClear")
            }
          />
          <Typography variant="caption" color="text.secondary">
            {t("modelHealth.factGroupAssistantOpen", { count: open })}
          </Typography>
        </Stack>
      </Paper>
    </>
  );
}

/**
 * Deploy-time join-population evidence. This is deliberately read-only: the
 * join declaration remains editable in Joins, while this section explains the
 * last measured status and whether it is stale after a declaration change.
 */
export function JoinPopulationHealthSection({
  projectId,
  modelId,
}: {
  projectId: string;
  modelId: string;
}) {
  const t = useT();
  const health = useQuery({
    queryKey: ["join-population-health", projectId, modelId],
    queryFn: () => joinPopulationHealthApi.get(projectId, modelId),
    refetchInterval: 60000,
  });
  const rows = health.data?.items ?? [];

  return (
    <>
      <SectionHeader title={t("modelHealth.joinPopulationHealth")} />
      <Paper variant="outlined" sx={{ p: 2, mb: 2 }}>
        <Stack direction="row" spacing={1.5} alignItems="center" flexWrap="wrap">
          <Chip
            label={
              health.data
                ? t(`modelHealth.joinPopulationStatus.${health.data.status}`)
                : t("modelHealth.joinPopulationStatus.PENDING")
            }
            size="small"
            color={JOIN_POPULATION_STATUS_COLOR[health.data?.status ?? ""] ?? "default"}
            variant={health.data ? "filled" : "outlined"}
          />
          {health.data && (
            <Typography variant="caption" color="text.secondary">
              {t("modelHealth.joinPopulationCounts", {
                evaluated: String(health.data.evaluated_count),
                count: health.data.join_count,
                total: health.data.join_count,
              })}
            </Typography>
          )}
        </Stack>
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
          {t("modelHealth.joinPopulationHelp")}
        </Typography>
        {!health.data?.warn_only && health.data?.status === "BLOCKED" && (
          <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 0.75 }}>
            {t("modelHealth.joinPopulationEnforced")}
          </Typography>
        )}
      </Paper>
      {health.isLoading ? (
        <CircularProgress size={18} />
      ) : health.isError ? (
        <Alert severity="error" sx={{ mb: 2 }}>
          {t("modelHealth.joinPopulationHealthLoadError")}
        </Alert>
      ) : rows.length === 0 ? (
        <Paper variant="outlined" sx={{ p: 2, mb: 2 }}>
          <Typography variant="body2" color="text.secondary">
            {t("modelHealth.noJoinPopulationChecks")}
          </Typography>
        </Paper>
      ) : (
        <TableContainer component={Paper} variant="outlined" sx={{ mb: 2 }}>
          <Table size="small">
            <TableHead>
              <TableRow sx={{ bgcolor: "grey.50" }}>
                <TableCell>{t("modelHealth.joinPopulationJoin")}</TableCell>
                <TableCell>{t("modelHealth.joinPopulationType")}</TableCell>
                <TableCell>{t("modelHealth.joinPopulationParticipation")}</TableCell>
                <TableCell>{t("modelHealth.joinPopulationClassification")}</TableCell>
                <TableCell>{t("modelHealth.joinPopulationStatusLabel")}</TableCell>
                <TableCell>{t("modelHealth.joinPopulationReason")}</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {rows.map((row: JoinPopulationHealthItem) => {
                const status = row.stale ? "STALE" : row.status ?? "PENDING";
                const statusColor = row.stale
                  ? "warning"
                  : JOIN_POPULATION_STATUS_COLOR[row.status ?? ""] ?? "default";
                return (
                  <TableRow key={row.join_id}>
                    <TableCell>
                      <Typography variant="body2">
                        {row.left_table_name ?? "?"} → {row.right_table_name ?? "?"}
                      </Typography>
                      <Typography variant="caption" color="text.secondary">
                        {row.left_column_name ?? "?"} = {row.right_column_name ?? "?"}
                      </Typography>
                    </TableCell>
                    <TableCell>
                      {t(`joins.type${row.join_type.charAt(0).toUpperCase()}${row.join_type.slice(1)}`)}
                    </TableCell>
                    <TableCell>
                      {t(`joins.population${row.population_participation
                        .split("_")
                        .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
                        .join("")}`)}
                    </TableCell>
                    <TableCell>
                      {row.classification
                        ? t(`modelHealth.joinPopulationClassification.${row.classification}`)
                        : t("modelHealth.joinPopulationClassification.unavailable")}
                    </TableCell>
                    <TableCell>
                      <Chip
                        label={t(`modelHealth.joinPopulationStatus.${status}`)}
                        size="small"
                        color={statusColor}
                        variant={status === "PENDING" ? "outlined" : "filled"}
                      />
                    </TableCell>
                    <TableCell>
                      <Typography variant="caption">
                        {row.reason ?? t("modelHealth.joinPopulationNoReason")}
                      </Typography>
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </TableContainer>
      )}
    </>
  );
}


function DataQualitySection({
  projectId,
  modelId,
}: {
  projectId: string;
  modelId: string;
}) {
  const t = useT();
  const { data: rules, error, isError, isPending } = useQuery<DataQualityRule[]>({
    queryKey: ["data-quality-rules", projectId, modelId],
    queryFn: () => dataQualityApi.list(projectId, modelId),
    refetchInterval: 120_000,
  });

  const requiringAttention = (rules ?? []).filter(
    (r) => r.is_enabled && (r.last_check_error || r.last_violation_count !== 0),
  );

  return (
    <>
      <Typography variant="subtitle2" gutterBottom sx={{ mt: 2 }}>
        {t("modelHealth.dataQuality")}
      </Typography>
      {isError ? (
        <Alert severity="error">{extractApiError(error, t("dataQuality.loadRulesError"))}</Alert>
      ) : isPending ? (
        <CircularProgress size={18} />
      ) : requiringAttention.length === 0 ? (
        <Typography variant="body2" color="text.secondary">
          {t("modelHealth.noDataQualityViolations")}
        </Typography>
      ) : (
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>{t("modelHealth.colRule")}</TableCell>
              <TableCell>{t("modelHealth.colRuleType")}</TableCell>
              <TableCell>{t("modelHealth.colSeverity")}</TableCell>
              <TableCell>{t("modelHealth.colViolations")}</TableCell>
              <TableCell>{t("modelHealth.colLastChecked")}</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {requiringAttention.map((rule) => (
              <TableRow key={rule.id}>
                <TableCell>{rule.name}</TableCell>
                <TableCell>{getRuleTypeLabel(rule.rule_type, t)}</TableCell>
                <TableCell>
                  <Chip
                    label={getSeverityLabel(rule.severity, t)}
                    size="small"
                    color={rule.severity === "error" ? "error" : "warning"}
                  />
                </TableCell>
                <TableCell><RuleCheckResult rule={rule} /></TableCell>
                <TableCell sx={{ whiteSpace: "nowrap" }}>
                  {rule.last_checked_at
                    ? formatDateTime(rule.last_checked_at)
                    : "—"}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
    </>
  );
}
