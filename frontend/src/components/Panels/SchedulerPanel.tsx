import { isAggregateRebuildable } from "../Refresh/eligibility";
/**
 * Scheduler Panel — rule-based and AI optimiser schedule configuration.
 */
import { useCallback, useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Box,
  Button,
  Divider,
  FormControlLabel,
  IconButton,
  Switch,
  TextField,
  Tooltip,
  Typography,
  Stack,
  MenuItem,
  Select,
  InputLabel,
  FormControl,
  Alert,
  CircularProgress,
} from "@mui/material";
import AutoAwesomeIcon from "@mui/icons-material/AutoAwesome";
import CachedIcon from "@mui/icons-material/Cached";
import CalculateIcon from "@mui/icons-material/Calculate";
import CameraAltIcon from "@mui/icons-material/CameraAlt";
import StorageIcon from "@mui/icons-material/Storage";
import AccountTreeIcon from "@mui/icons-material/AccountTree";
import DeleteIcon from "@mui/icons-material/Delete";
import DeleteSweepIcon from "@mui/icons-material/DeleteSweep";
import ArrowForwardIcon from "@mui/icons-material/ArrowForward";
import { useAISchedulerConfig, useAggregates } from "../../api/hooks";
import { useSessionGuard } from "../../api/auth";
import { useBuilderStore } from "../../store/builderStore";
import { aiSchedulerApi, aiOptimizerApi, optimizerApiClient, schedulerApiClient } from "../../api/client";
import type { ModelAISchedulerConfigUpdate } from "../../api/types";
import { SLAConfigPanel } from "../Settings/SLAConfigPanel";
import { SchedulerJobLedger } from "./SchedulerJobLedger";
import { ui } from "../../theme/tokens";
import { changedSchedulerSettings } from "../Refresh/changedSchedulerSettings";
import { extractApiError } from "../../utils/extractApiError";
import { useT } from "../../i18n";

// Human-readable schedule options → cron expressions
const SCHEDULE_CRON_OPTIONS = [
  { key: "scheduler.schedule.every6Hours",  cron: "0 */6 * * *"  },
  { key: "scheduler.schedule.every12Hours", cron: "0 */12 * * *" },
  { key: "scheduler.schedule.onceADay",     cron: "0 5 * * *"    },
  { key: "scheduler.schedule.onceAWeek",    cron: "0 5 * * 1"    },
];

interface Props {
  projectId: string;
  modelId: string;
  tenantId: string;
}

export default function SchedulerPanel({ projectId, modelId, tenantId }: Props) {
  const t = useT();
  // Bug-5301: gate mutating controls when the model is opened read-only.
  const readOnly = useBuilderStore((s) => s.readOnly);
  const { data: config, isLoading } = useAISchedulerConfig(projectId, modelId);
  const aggregates = useAggregates(projectId, modelId);
  const qc = useQueryClient();
  const isCurrentSession = useSessionGuard();
  const [saving, setSaving] = useState(false);
  const [running, setRunning] = useState(false);
  const [runningSweep, setRunningSweep] = useState(false);
  const [refreshingAll, setRefreshingAll] = useState(false);
  const [runningKpiSnapshot, setRunningKpiSnapshot] = useState(false);
  const [runningKpiPurge, setRunningKpiPurge] = useState(false);
  const [runningPocketSweep, setRunningPocketSweep] = useState(false);
  const [runningPocketEviction, setRunningPocketEviction] = useState(false);
  const [message, setMessage] = useState<{
    type: "success" | "error" | "warning";
    text: string;
  } | null>(null);

  const [edits, setEdits] = useState<ModelAISchedulerConfigUpdate>({});
  useEffect(() => setEdits({}), [projectId, modelId]);
  const aiEnabled = edits.ai_enabled ?? config?.ai_enabled ?? false;
  const cron = edits.cron_expression ?? config?.cron_expression ?? "";
  const lookbackHours = edits.lookback_hours ?? config?.lookback_hours ?? "";
  const maxCreates = edits.max_creates_per_run ?? config?.max_creates_per_run ?? "";
  const dryRun = edits.dry_run ?? config?.dry_run ?? false;
  const update = changedSchedulerSettings(config, edits);
  const dirty = Object.keys(update).length > 0;

  const handleSave = async () => {
    if (!dirty) return;
    setSaving(true);
    setMessage(null);
    try {
      const saved = await aiSchedulerApi.update(projectId, modelId, update);
      if (!isCurrentSession()) return;
      qc.setQueryData(["aiSchedulerConfig", projectId, modelId], saved);
      setEdits({});
      setMessage({ type: "success", text: t("scheduler.saveSuccess") });
    } catch (err) {
      setMessage({ type: "error", text: extractApiError(err, t("scheduler.saveFailed")) });
    } finally {
      setSaving(false);
    }
  };

  const handleRunNow = useCallback(async () => {
    // Bug-7117: running against unsaved changes (e.g. flipping AI on then
    // clicking Run before Save) hits the backend with stale config and
    // surfaces a raw error such as "AI optimiser is not enabled for model
    // <uuid>" — the exact UX SmartBuilderSection's F-011-16b guard already
    // fixed for its own Run AI button. Block it here with a clear, translated
    // prompt to save first instead.
    if (dirty) {
      setMessage({ type: "error", text: t("scheduler.saveBeforeRun") });
      return;
    }
    setRunning(true);
    setMessage(null);
    try {
      await aiOptimizerApi.triggerRun({ model_id: modelId, dry_run: dryRun });
      setMessage({ type: "success", text: t("scheduler.aiOptimiserTriggered") });
    } catch (err: unknown) {
      const detail =
        (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      // 409 with code "ai_run_in_progress": another run holds the per-model
      // lock — show the translated conflict message instead of raw detail.
      if (
        typeof detail === "object" && detail !== null
        && (detail as { code?: string }).code === "ai_run_in_progress"
      ) {
        setMessage({ type: "error", text: t("aiOptimizer.runInProgress") });
      } else {
        setMessage({
          type: "error",
          text: typeof detail === "string" ? detail : t("scheduler.aiOptimiserTriggerFailed"),
        });
      }
    } finally {
      setRunning(false);
    }
  }, [tenantId, modelId, dryRun, dirty, t]);

  const handleRefreshAll = useCallback(async () => {
    setRefreshingAll(true);
    setMessage(null);
    try {
      const result = await schedulerApiClient.refreshAll(projectId, modelId);
      const blocked = result.failures.filter((failure) => failure.blocked).length;
      setMessage({
        type: result.failures.length === 0 ? "success" : "error",
        text: t("scheduler.refreshResult", {
          ok: String(result.rebuilt),
          failed: String(result.failures.length - blocked),
          blocked: String(blocked),
        }),
      });
    } catch (err) {
      setMessage({ type: "error", text: extractApiError(err, t("aggregates.refreshAllUnknownError")) });
    } finally {
      setRefreshingAll(false);
      qc.invalidateQueries({ queryKey: ["aggregates", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["aggregate-runs", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["aggregate-refresh-policies", projectId, modelId] });
    }
  }, [projectId, modelId, t, qc]);

  const handleRunSweep = useCallback(async () => {
    setRunningSweep(true);
    setMessage(null);
    try {
      const result = await optimizerApiClient.runModelSweep(modelId);
      const missingStats = result.notices?.some(({ reason }) => reason === "missing_statistics");
      const messages = [...(result.errors ?? [])];
      if (missingStats) messages.push(t("smartBuilder.demand.reason.missing_statistics"));
      setMessage({
        type: result.errors?.length ? "error" : missingStats ? "warning" : "success",
        text: messages.length ? messages.join(" ") : t("scheduler.ruleBasedResult", {
          candidates: t("scheduler.candidatesFound", { count: result.candidates_found }),
          created: t("scheduler.summariesCreated", { count: result.aggregates_created }),
        }),
      });
    } catch (err: unknown) {
      const response = (err as { response?: { status?: number; data?: { detail?: string } } })?.response;
      // Bug-12175: another optimiser sweep holds the lock (HTTP 409).
      const detail = response?.status === 409
        ? t("scheduler.ruleBasedBusy")
        : response?.data?.detail ?? t("scheduler.ruleBasedFailed");
      setMessage({ type: "error", text: detail });
    } finally {
      setRunningSweep(false);
    }
  }, [modelId, t]);

  const handleRunKpiSnapshot = useCallback(async () => {
    setRunningKpiSnapshot(true);
    setMessage(null);
    try {
      const result = await schedulerApiClient.triggerKpiSnapshotSweep(modelId);
      if (result.status === "failed") {
        setMessage({
          type: "error",
          text: t("scheduler.kpiSnapshotSweepAllFailed", {
            count: result.models_failed,
          }),
        });
      } else if (result.status === "partial") {
        setMessage({
          type: "warning",
          text: t("scheduler.kpiSnapshotSweepPartial", {
            writtenPart: t("scheduler.kpiSnapshotWritten", { count: result.snapshots_written }),
            failedPart: t("scheduler.kpiSnapshotModelsFailed", { count: result.models_failed }),
          }),
        });
      } else if (result.latest_suppressed > 0) {
        // Bug-7982 epoch-monotonicity guard (opus5 completion-round R4):
        // a suppressed write is the guard working as intended (a fresher
        // $KPIs value was already published, e.g. by the post-deploy
        // re-eval trigger), not a failure — status stays "completed". But
        // it must still be surfaced, not silently identical to a sweep
        // with nothing suppressed, so a CHRONIC condition is noticeable.
        setMessage({
          type: "warning",
          text: t("scheduler.kpiSnapshotSweepSuccessWithSuppressed", {
            written: t("scheduler.kpiSnapshotWritten", { count: result.snapshots_written }),
            suppressed: t("scheduler.kpiSuppressed", { count: result.latest_suppressed }),
          }),
        });
      } else {
        setMessage({
          type: "success",
          text: t("scheduler.kpiSnapshotSweepSuccessCount", {
            count: result.snapshots_written,
          }),
        });
      }
    } catch (err: unknown) {
      const detail =
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
        t("scheduler.kpiSnapshotSweepFailed");
      setMessage({ type: "error", text: detail });
    } finally {
      setRunningKpiSnapshot(false);
    }
  }, [modelId, t]);

  const handleRunKpiPurge = useCallback(async () => {
    setRunningKpiPurge(true);
    setMessage(null);
    try {
      const result = await schedulerApiClient.triggerKpiSnapshotPurge(modelId);
      setMessage({
        type: "success",
        text: t("scheduler.kpiSnapshotPurgeSuccess", { count: result.purged }),
      });
    } catch (err: unknown) {
      const detail =
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
        t("scheduler.kpiSnapshotPurgeFailed");
      setMessage({ type: "error", text: detail });
    } finally {
      setRunningKpiPurge(false);
    }
  }, [modelId, t]);

  const handleRunPocketSweep = useCallback(async () => {
    setRunningPocketSweep(true);
    setMessage(null);
    try {
      const result = await schedulerApiClient.triggerPocketSweep(modelId);
      setMessage(result.failed > 0 ? {
        type: result.refreshed > 0 ? "warning" : "error",
        text: t("scheduler.pocketSweepWithFailures", {
          refreshedPart: t("scheduler.pocketsRefreshed", { count: result.refreshed }),
          failedPart: t("scheduler.pocketsFailed", { count: result.failed }),
        }),
      } : {
        type: "success",
        text: t("scheduler.pocketSweepSuccess", { count: result.refreshed }),
      });
    } catch (err: unknown) {
      const detail =
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
        t("scheduler.pocketSweepFailed");
      setMessage({ type: "error", text: detail });
    } finally {
      setRunningPocketSweep(false);
    }
  }, [modelId, t]);

  const handleRunPocketEviction = useCallback(async () => {
    setRunningPocketEviction(true);
    setMessage(null);
    try {
      const result = await schedulerApiClient.triggerPocketEviction(modelId);
      setMessage({
        type: "success",
        text: t("scheduler.pocketEvictionSuccess", { count: result.evicted }),
      });
    } catch (err: unknown) {
      const detail =
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
        t("scheduler.pocketEvictionFailed");
      setMessage({ type: "error", text: detail });
    } finally {
      setRunningPocketEviction(false);
    }
  }, [modelId, t]);

  if (isLoading) return <CircularProgress size={24} />;

  const activeAggCount = (aggregates.data ?? []).filter(isAggregateRebuildable).length;

  return (
    <Stack spacing={2.5}>
      {message && (
        <Alert severity={message.type} onClose={() => setMessage(null)}>
          {message.text}
        </Alert>
      )}

      {/* ── Rule-based Optimiser ── */}
      <SchedulerSection
        icon={<CalculateIcon fontSize="small" sx={{ color: ui.green }} />}
        title={t("scheduler.ruleBasedTitle")}
        description={t("scheduler.ruleBasedDescription")}
        secondary={
          <>{t("scheduler.ruleBasedThresholds")}</>
        }
        actionLabel={t("scheduler.runRuleBasedButton")}
        actionRunningLabel={t("scheduler.running")}
        actionIcon={<CalculateIcon />}
        running={runningSweep}
        readOnly={readOnly}
        onAction={handleRunSweep}
      />

      <Divider />

      {/* ── AI Optimiser ── */}
      <SchedulerSection
        icon={<AutoAwesomeIcon fontSize="small" sx={{ color: ui.green }} />}
        title={t("scheduler.aiOptimiserTitle")}
        description={t("scheduler.aiOptimiserDescription")}
        actionLabel={t("scheduler.runAiButton")}
        actionRunningLabel={t("scheduler.running")}
        actionIcon={<AutoAwesomeIcon />}
        running={running}
        actionDisabled={!aiEnabled}
        readOnly={readOnly}
        onAction={handleRunNow}
      >
        <Stack spacing={2}>
          <FormControlLabel
            control={<Switch checked={aiEnabled} onChange={(e) => { setEdits({ ...edits, ai_enabled: e.target.checked }); }} disabled={readOnly || saving || !config} />}
            label={t("scheduler.enableAiOptimiser")}
          />

          <FormControl size="small" fullWidth disabled={readOnly || saving || !aiEnabled}>
            <InputLabel>{t("scheduler.runFrequency")}</InputLabel>
            <Select inputProps={{ "aria-label": t("scheduler.runFrequency") }}
              value={cron}
              label={t("scheduler.runFrequency")}
              onChange={(e) => { setEdits({ ...edits, cron_expression: e.target.value }); }}
            >
              {SCHEDULE_CRON_OPTIONS.map((o) => (
                <MenuItem key={o.cron} value={o.cron}>{t(o.key)}</MenuItem>
              ))}
              {/* Bug-5228: show a Custom entry for API-set crons not in presets */}
              {!SCHEDULE_CRON_OPTIONS.some((o) => o.cron === config?.cron_expression) && (
                <MenuItem key="__custom" value={config?.cron_expression ?? ""}>
                  {t("scheduler.schedule.customWithCron", { cron: config?.cron_expression ?? "" })}
                </MenuItem>
              )}
            </Select>
          </FormControl>

          <TextField
            type="number"
            label={t("scheduler.lookbackHours")}
            value={lookbackHours}
            onChange={(e) => setEdits({ ...edits, lookback_hours: Number(e.target.value) })}
            inputProps={{ min: 1, max: 8760, step: 1 }}
            size="small"
            disabled={readOnly || saving || !aiEnabled}
          />

          <TextField
            type="number"
            label={t("scheduler.maxCreates")}
            value={maxCreates}
            onChange={(e) => setEdits({ ...edits, max_creates_per_run: Number(e.target.value) })}
            inputProps={{ min: 0, max: 100, step: 1 }}
            size="small"
            disabled={readOnly || saving || !aiEnabled}
          />

          <FormControlLabel
            control={<Switch checked={dryRun} onChange={(e) => { setEdits({ ...edits, dry_run: e.target.checked }); }} />}
            label={t("scheduler.previewOnly")}
            disabled={readOnly || saving || !aiEnabled}
          />

          <Button variant="outlined" size="small" onClick={handleSave} disabled={saving || readOnly || !dirty}>
            {saving ? t("scheduler.saving") : t("scheduler.saveSettings")}
          </Button>
        </Stack>
      </SchedulerSection>

      <Divider />

      {/* ── Aggregate Refresh ── */}
      <SchedulerSection
        icon={<CachedIcon fontSize="small" sx={{ color: ui.green }} />}
        title={t("scheduler.aggregateRefreshTitle")}
        description={t("scheduler.aggregateRefreshDescription")}
        secondary={<>{t("scheduler.activeAggregates", { count: activeAggCount })}</>}
        actionLabel={t("scheduler.runAggregateRefreshButton")}
        actionRunningLabel={t("scheduler.refreshing")}
        actionIcon={<CachedIcon />}
        running={refreshingAll}
        actionDisabled={activeAggCount === 0}
        readOnly={readOnly}
        onAction={handleRefreshAll}
      />

      <Divider />

      {/* ── KPI Snapshots ── */}
      <SchedulerSection
        icon={<CameraAltIcon fontSize="small" sx={{ color: ui.green }} />}
        title={t("scheduler.kpiSnapshotsTitle")}
        description={t("scheduler.kpiSnapshotsDescription")}
        secondary={<>{t("scheduler.kpiSnapshotScheduleInfo")}</>}
        actionLabel={t("scheduler.kpiSnapshotSweepButton")}
        actionRunningLabel={t("scheduler.kpiSnapshotSweepRunning")}
        actionIcon={<CameraAltIcon />}
        running={runningKpiSnapshot}
        readOnly={readOnly}
        onAction={handleRunKpiSnapshot}
      >
        <Button
          variant="outlined"
          color="secondary"
          size="small"
          startIcon={runningKpiPurge ? <CircularProgress size={16} color="inherit" /> : <DeleteSweepIcon />}
          onClick={handleRunKpiPurge}
          disabled={readOnly || runningKpiPurge}
          sx={{ alignSelf: "flex-start" }}
        >
          {runningKpiPurge ? t("scheduler.kpiSnapshotPurgeRunning") : t("scheduler.kpiSnapshotPurgeButton")}
        </Button>
      </SchedulerSection>

      <Divider />

      {/* ── Pocket Tables ── */}
      <SchedulerSection
        icon={<StorageIcon fontSize="small" sx={{ color: ui.green }} />}
        title={t("scheduler.pocketTablesTitle")}
        description={t("scheduler.pocketTablesDescription")}
        secondary={<>{t("scheduler.pocketTablesScheduleInfo")}</>}
        actionLabel={t("scheduler.pocketSweepButton")}
        actionRunningLabel={t("scheduler.pocketSweepRunning")}
        actionIcon={<StorageIcon />}
        running={runningPocketSweep}
        readOnly={readOnly}
        onAction={handleRunPocketSweep}
      >
        <Button
          variant="outlined"
          color="secondary"
          size="small"
          startIcon={runningPocketEviction ? <CircularProgress size={16} color="inherit" /> : <DeleteSweepIcon />}
          onClick={handleRunPocketEviction}
          disabled={readOnly || runningPocketEviction}
          sx={{ alignSelf: "flex-start" }}
        >
          {runningPocketEviction ? t("scheduler.pocketEvictionRunning") : t("scheduler.pocketEvictionButton")}
        </Button>
      </SchedulerSection>

      <Divider />

      {/* ── Durable Job Ledger ── */}
      {!readOnly && <SchedulerJobLedger projectId={projectId} modelId={modelId} />}

      <Divider />

      {/* ── Dependency Chains ── */}
      <DependencyChainSection key={modelId} modelId={modelId} readOnly={readOnly} aggregates={aggregates.data ?? []} />

      <Divider />

      {/* ── SLA Configuration ── */}
      <SLAConfigPanel projectId={projectId} modelId={modelId} />
    </Stack>
  );
}

function DependencyChainSection({
  modelId,
  readOnly,
  aggregates,
}: {
  modelId: string;
  readOnly: boolean;
  aggregates: Array<{ id: string; physical_table_name: string; status: string }>;
}) {
  const t = useT();
  const qc = useQueryClient();
  const [upstreamId, setUpstreamId] = useState("");
  const [downstreamId, setDownstreamId] = useState("");

  const depsQuery = useQuery({
    queryKey: ["refresh-deps", modelId],
    queryFn: () => schedulerApiClient.getDependencies(modelId),
    enabled: Boolean(modelId) && !readOnly,
  });

  const createMut = useMutation({
    mutationFn: () => schedulerApiClient.createDependency(upstreamId, downstreamId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["refresh-deps", modelId] });
      setUpstreamId("");
      setDownstreamId("");
    },
  });

  const deleteMut = useMutation({
    mutationFn: (depId: string) => schedulerApiClient.deleteDependency(depId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["refresh-deps", modelId] });
    },
  });

  const active = aggregates.filter(isAggregateRebuildable);
  const deps = depsQuery.data?.dependencies ?? [];
  const order = depsQuery.data?.execution_order ?? [];

  const aggNameMap = new Map(aggregates.map((a) => [a.id, a.physical_table_name]));

  if (readOnly) return null;

  return (
    <Box>
      <Box display="flex" alignItems="center" gap={1} mb={1}>
        <AccountTreeIcon fontSize="small" sx={{ color: ui.green }} />
        <Typography variant="subtitle2" fontWeight={700}>
          {t("scheduler.dependencyChainsTitle")}
        </Typography>
      </Box>
      <Stack spacing={1.5}>
        <Box sx={{ p: 1.5, bgcolor: ui.mutedBg, borderRadius: 1, border: "1px solid", borderColor: "grey.200" }}>
          <Typography variant="caption" color="text.secondary" display="block">
            {t("scheduler.dependencyChainsDescription")}
          </Typography>
        </Box>

        {depsQuery.isError && (
          <Alert severity="error">
            {extractApiError(depsQuery.error, t("scheduler.failedToLoadDependencies"))}
          </Alert>
        )}
        {deleteMut.isError && (
          <Alert severity="error">
            {extractApiError(deleteMut.error, t("scheduler.failedToDeleteDependency"))}
          </Alert>
        )}

        {createMut.isError && (
          <Alert severity="error" variant="outlined">
            {(createMut.error as { response?: { data?: { detail?: string } } })?.response?.data?.detail ?? t("scheduler.failedToCreateDependency")}
          </Alert>
        )}

        {active.length >= 2 && (
          <Stack direction="row" spacing={1} alignItems="center">
            <FormControl size="small" sx={{ flex: 1 }}>
              <InputLabel>{t("scheduler.upstreamLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("scheduler.upstreamLabel") }}
                label={t("scheduler.upstreamLabel")}
                value={upstreamId}
                onChange={(e) => setUpstreamId(e.target.value)}
              >
                {active.map((a) => (
                  <MenuItem key={a.id} value={a.id} disabled={a.id === downstreamId}>
                    {a.physical_table_name}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>
            <ArrowForwardIcon fontSize="small" color="action" />
            <FormControl size="small" sx={{ flex: 1 }}>
              <InputLabel>{t("scheduler.downstreamLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("scheduler.downstreamLabel") }}
                label={t("scheduler.downstreamLabel")}
                value={downstreamId}
                onChange={(e) => setDownstreamId(e.target.value)}
              >
                {active.map((a) => (
                  <MenuItem key={a.id} value={a.id} disabled={a.id === upstreamId}>
                    {a.physical_table_name}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>
            <Button
              variant="contained"
              size="small"
              disabled={!upstreamId || !downstreamId || createMut.isPending}
              onClick={() => createMut.mutate()}
            >
              {t("common.add")}
            </Button>
          </Stack>
        )}

        {depsQuery.isSuccess && deps.length === 0 && (
          <Typography variant="caption" color="text.secondary">
            {t("scheduler.noDependencies")}
          </Typography>
        )}

        {deps.map((d) => (
          <Stack key={d.id} direction="row" alignItems="center" spacing={1} sx={{ pl: 1 }}>
            <Typography variant="body2" sx={{ fontWeight: 500 }}>
              {d.upstream_name ?? aggNameMap.get(d.upstream_aggregate_id) ?? t("joins.unknownColumn")}
            </Typography>
            <ArrowForwardIcon fontSize="small" color="action" />
            <Typography variant="body2" sx={{ fontWeight: 500 }}>
              {d.downstream_name ?? aggNameMap.get(d.downstream_aggregate_id) ?? t("joins.unknownColumn")}
            </Typography>
            <Tooltip title={t("scheduler.removeDependency")}>
              <IconButton
                size="small"
                onClick={() => deleteMut.mutate(d.id)}
                disabled={deleteMut.isPending}
              >
                <DeleteIcon fontSize="small" />
              </IconButton>
            </Tooltip>
          </Stack>
        ))}

        {order.length > 1 && (
          <Box sx={{ mt: 1 }}>
            <Typography variant="caption" color="text.secondary" fontWeight={600}>
              {t("scheduler.executionOrderLabel")}
            </Typography>
            <Typography variant="caption" color="text.secondary" display="block">
              {order.map((id) => aggNameMap.get(id) ?? id.slice(0, 8)).join(" → ")}
            </Typography>
          </Box>
        )}
      </Stack>
    </Box>
  );
}

interface SectionProps {
  icon: React.ReactNode;
  title: string;
  description: string;
  secondary?: React.ReactNode;
  actionLabel: string;
  actionRunningLabel: string;
  actionIcon: React.ReactNode;
  running: boolean;
  actionDisabled?: boolean;
  /** Bug-5301: disable all mutating controls when the model is read-only. */
  readOnly?: boolean;
  onAction: () => void;
  children?: React.ReactNode;
}

function SchedulerSection({
  icon,
  title,
  description,
  secondary,
  actionLabel,
  actionRunningLabel,
  actionIcon,
  running,
  actionDisabled,
  readOnly: sectionReadOnly,
  onAction,
  children,
}: SectionProps) {
  return (
    <Box>
      <Box display="flex" alignItems="center" gap={1} mb={1}>
        {icon}
        <Typography variant="subtitle2" fontWeight={700}>
          {title}
        </Typography>
      </Box>
      <Stack spacing={1.5}>
        <Box sx={{ p: 1.5, bgcolor: ui.mutedBg, borderRadius: 1, border: "1px solid", borderColor: "grey.200" }}>
          <Typography variant="caption" color="text.secondary" display="block" mb={secondary ? 0.5 : 0}>
            {description}
          </Typography>
          {secondary && (
            <Typography variant="caption" color="text.secondary" display="block">
              {secondary}
            </Typography>
          )}
        </Box>
        {children}
        <Button
          variant="contained"
          color="primary"
          size="small"
          startIcon={running ? <CircularProgress size={16} color="inherit" /> : actionIcon}
          onClick={onAction}
          disabled={running || actionDisabled || sectionReadOnly}
          sx={{ alignSelf: "flex-start" }}
        >
          {running ? actionRunningLabel : actionLabel}
        </Button>
      </Stack>
    </Box>
  );
}
