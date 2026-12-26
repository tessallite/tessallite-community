import { useCallback, useEffect, useMemo, useState } from "react";
import { useT } from "../../i18n";
import { isTenantAdmin } from "../../auth/currentUser";
import { useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  CircularProgress,
  FormControl,
  FormControlLabel,
  InputLabel,
  MenuItem,
  Select,
  Slider,
  Stack,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import SearchIcon from "@mui/icons-material/Search";
import AutoAwesomeIcon from "@mui/icons-material/AutoAwesome";
import {
  aiSchedulerApi,
  aiOptimizerApi,
  optimizerApiClient,
} from "../../api/client";
import { useAISchedulerConfig, useLLMConfigs } from "../../api/hooks";
import { useSessionGuard } from "../../api/auth";
import type { ModelAISchedulerConfigUpdate } from "../../api/types";
import { changedSchedulerSettings } from "../Refresh/changedSchedulerSettings";
import { ui } from "../../theme/tokens";
import DemandCandidates from "./DemandCandidates";


interface Props {
  projectId: string;
  modelId: string;
  tenantId: string;
}

export default function SmartBuilderSection(props: Props) {
  return <SmartBuilderForm key={JSON.stringify([props.projectId, props.modelId])} {...props} />;
}

function SmartBuilderForm({ projectId, modelId, tenantId }: Props) {
  const t = useT();
  const canManageSchedule = isTenantAdmin();
  const FREQUENCY_OPTIONS = useMemo(() => [
    { label: t("smartBuilder.frequency.every6h"), cron: "0 */6 * * *" },
    { label: t("smartBuilder.frequency.every12h"), cron: "0 */12 * * *" },
    { label: t("smartBuilder.frequency.onceADay"), cron: "0 5 * * *" },
    { label: t("smartBuilder.frequency.onceAWeek"), cron: "0 5 * * 1" },
  ], [t]);
  const { data: config, isLoading } = useAISchedulerConfig(projectId, modelId);
  const { data: llmConfigs } = useLLMConfigs(projectId);
  const providersLoaded = llmConfigs !== undefined;
  const qc = useQueryClient();
  const isCurrentSession = useSessionGuard();

  const [saving, setSaving] = useState(false);
  const [running, setRunning] = useState(false);
  const [runningSweep, setRunningSweep] = useState(false);
  const [message, setMessage] = useState<{ type: "success" | "error" | "warning"; text: string } | null>(null);

  const [edits, setEdits] = useState<ModelAISchedulerConfigUpdate>({});
  useEffect(() => setEdits({}), [projectId, modelId]);
  const aiEnabled = edits.ai_enabled ?? config?.ai_enabled ?? false;
  const cron = edits.cron_expression ?? config?.cron_expression ?? "";
  const lookbackHours = edits.lookback_hours ?? config?.lookback_hours ?? "";
  const maxCreates = edits.max_creates_per_run ?? config?.max_creates_per_run ?? "";
  const dryRun = edits.dry_run ?? config?.dry_run ?? false;
  const requireReview = !(edits.enable_ai_aggregation ?? config?.enable_ai_aggregation);
  const minConfidence = edits.min_confidence ?? config?.min_confidence ?? 0.5;
  const llmConfigId = ("llm_config_id" in edits ? edits.llm_config_id : config?.llm_config_id) ?? "";
  const changed = changedSchedulerSettings(config, edits);
  const modeOnly = "enable_ai_aggregation" in changed
    ? { enable_ai_aggregation: changed.enable_ai_aggregation }
    : {};
  const update = canManageSchedule
    ? (providersLoaded ? changed : Object.fromEntries(
        Object.entries(changed).filter(([field]) => field !== "llm_config_id"),
      ) as ModelAISchedulerConfigUpdate)
    : modeOnly;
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
      setMessage({ type: "success", text: t("smartBuilder.settingsSaved") });
    } catch {
      setMessage({ type: "error", text: t("smartBuilder.saveFailed") });
    } finally {
      setSaving(false);
    }
  };

  const handleRunAI = useCallback(async () => {
    // F-011-16b: running against unsaved changes (e.g. flipping AI on then
    // clicking Run before Save) returns a raw backend 409 like "AI optimiser is
    // not enabled for model <uuid>". Block it with a clear, translated prompt to
    // save first rather than surfacing the raw detail.
    if (dirty) {
      setMessage({ type: "error", text: t("smartBuilder.saveBeforeRun") });
      return;
    }
    setRunning(true);
    setMessage(null);
    try {
      await aiOptimizerApi.triggerRun({ model_id: modelId, dry_run: dryRun });
      setMessage({ type: "success", text: t("smartBuilder.aiCheckStarted") });
    } catch (err) {
      const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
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
          text: typeof detail === "string" ? detail : t("smartBuilder.aiCheckFailed"),
        });
      }
    } finally {
      setRunning(false);
    }
  }, [modelId, dryRun, dirty, t]);

  const handleRunSweep = useCallback(async () => {
    setRunningSweep(true);
    setMessage(null);
    try {
      const result = await optimizerApiClient.runModelSweep(modelId);
      void qc.invalidateQueries({ queryKey: ["demand-candidates", tenantId, projectId, modelId] });
      const missingStats = result.notices?.some(({ reason }) => reason === "missing_statistics");
      if (result.errors && result.errors.length > 0) {
        setMessage({
          type: "error",
          text: t("smartBuilder.sweepFoundWithErrors", {
            candidates: t("smartBuilder.opportunitiesFound", { count: result.candidates_found }),
            errors: result.errors.length,
            firstError: result.errors[0],
          }) + (missingStats ? ` ${t("smartBuilder.demand.reason.missing_statistics")}` : ""),
        });
      } else if (missingStats) {
        setMessage({ type: "warning", text: t("smartBuilder.demand.reason.missing_statistics") });
      } else {
        setMessage({
          type: "success",
          text: t("smartBuilder.sweepFoundAndCreated", {
            candidates: t("smartBuilder.opportunitiesFound", { count: result.candidates_found }),
            created: t("smartBuilder.summariesCreated", { count: result.aggregates_created }),
          }),
        });
      }
    } catch (err: unknown) {
      // Bug-12175: another optimiser sweep holds the lock (HTTP 409).
      const busy = (err as { response?: { status?: number } })?.response?.status === 409;
      setMessage({ type: "error", text: t(busy ? "smartBuilder.sweepBusy" : "smartBuilder.sweepFailed") });
    } finally {
      setRunningSweep(false);
    }
    // Bug-7117: `t` was missing from this callback's dependency array, so a
    // locale switch after mount left this closure holding the translate
    // function from the render it was created in — sweep result messages
    // rendered in the stale language until something else re-created the
    // callback. Every other message-producing callback in this file already
    // lists `t` (handleSave, handleRunAI); this one did not.
  }, [modelId, projectId, qc, tenantId, t]);

  if (isLoading) return <CircularProgress size={24} />;

  return (
    <Stack spacing={2} data-testid="smart-builder-section">
      {message && (
        <Alert severity={message.type} onClose={() => setMessage(null)}>
          {message.text}
        </Alert>
      )}

      <Typography variant="caption" color="text.secondary">
        {t("smartBuilder.description")}
      </Typography>

      {/* Pattern-based */}
      <Card variant="outlined">
        <CardContent sx={{ py: 1.25, "&:last-child": { pb: 1.25 } }}>
          <Box display="flex" alignItems="center" gap={1} mb={0.5}>
            <SearchIcon fontSize="small" sx={{ color: ui.green }} />
            <Typography variant="subtitle2" fontWeight={700}>
              {t("smartBuilder.patternBasedTitle")}
            </Typography>
          </Box>
          <Typography variant="caption" color="text.secondary" display="block" mb={1.5}>
            {t("smartBuilder.patternBasedDescription")}
          </Typography>
          <Button
            variant="contained"
            size="small"
            startIcon={runningSweep ? <CircularProgress size={16} color="inherit" /> : <SearchIcon />}
            onClick={handleRunSweep}
            disabled={runningSweep}
            data-testid="run-pattern-sweep"
          >
            {runningSweep ? t("smartBuilder.checking") : t("smartBuilder.findOpportunities")}
          </Button>
          <DemandCandidates
            key={`${tenantId}/${projectId}/${modelId}`}
            projectId={projectId}
            modelId={modelId}
            tenantId={tenantId}
            sweepRunning={runningSweep}
          />
        </CardContent>
      </Card>

      {/* AI-powered */}
      <Card variant="outlined">
        <CardContent sx={{ py: 1.25, "&:last-child": { pb: 1.25 } }}>
          <Box display="flex" alignItems="center" gap={1} mb={0.5}>
            <AutoAwesomeIcon fontSize="small" sx={{ color: ui.green }} />
            <Typography variant="subtitle2" fontWeight={700}>
              {t("smartBuilder.aiPoweredTitle")}
            </Typography>
          </Box>
          <Typography variant="caption" color="text.secondary" display="block" mb={1.5}>
            {t("smartBuilder.aiPoweredDescription")}
          </Typography>

          <Stack spacing={1.5}>
            <FormControlLabel
              control={
                <Switch
                  checked={aiEnabled}
                  onChange={(e) => { setEdits({ ...edits, ai_enabled: e.target.checked }); }}
                  disabled={saving || !config || !canManageSchedule}
                  data-testid="ai-enabled-toggle"
                />
              }
              label={t("smartBuilder.aiEnabledLabel")}
            />

            <FormControl
              size="small"
              fullWidth
              disabled={saving || !config || !canManageSchedule || !aiEnabled}
            >
              <InputLabel>{t("smartBuilder.checkFrequency")}</InputLabel>
              <Select inputProps={{ "aria-label": t("smartBuilder.checkFrequency") }}
                value={cron}
                label={t("smartBuilder.checkFrequency")}
                onChange={(e) => { setEdits({ ...edits, cron_expression: e.target.value }); }}
                data-testid="ai-frequency-select"
              >
                {FREQUENCY_OPTIONS.map((o) => (
                  <MenuItem key={o.cron} value={o.cron}>
                    {o.label}
                  </MenuItem>
                ))}
                {/* F-011-16c: a custom (API-set) cron the presets don't cover is
                    shown read-only as "Custom (<cron>)" and round-trips unchanged. */}
                {!FREQUENCY_OPTIONS.some((option) => option.cron === config?.cron_expression) && (
                  <MenuItem key="__custom" value={config?.cron_expression ?? ""}>
                    {t("smartBuilder.frequency.customWithCron", { cron: config?.cron_expression ?? "" })}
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
              disabled={saving || !config || !canManageSchedule || !aiEnabled}
            />

            <TextField
              type="number"
              label={t("scheduler.maxCreates")}
              value={maxCreates}
              onChange={(e) => setEdits({ ...edits, max_creates_per_run: Number(e.target.value) })}
              inputProps={{ min: 0, max: 100, step: 1 }}
              size="small"
              disabled={saving || !config || !canManageSchedule || !aiEnabled}
            />

            <FormControlLabel
              control={
                <Switch
                  checked={dryRun}
                  onChange={(e) => { setEdits({ ...edits, dry_run: e.target.checked }); }}
                  disabled={saving || !config || !canManageSchedule || !aiEnabled}
                  data-testid="ai-dry-run-toggle"
                />
              }
              label={t("smartBuilder.dryRunLabel")}
            />

            <Box>
              <FormControlLabel
                control={
                  <Switch
                    checked={requireReview}
                    onChange={(e) => { setEdits({ ...edits, enable_ai_aggregation: !e.target.checked }); }}
                    disabled={saving || !config}
                    data-testid="ai-require-review-toggle"
                  />
                }
                label={t("smartBuilder.requireReviewLabel")}
              />
              <Typography variant="caption" color="text.secondary" display="block">
                {t("smartBuilder.approvalModeHelp")}
              </Typography>
            </Box>

            {/* F-011-06: minimum-confidence quality gate. Recommendations the
                model scores below this are logged in the decision log but not
                acted upon. */}
            <Box>
              <Typography variant="caption" color="text.secondary">
                {t("smartBuilder.minConfidenceLabel", { value: minConfidence.toFixed(2) })}
              </Typography>
              <Slider
                value={minConfidence}
                onChange={(_, v) => { setEdits({ ...edits, min_confidence: v as number }); }}
                min={0}
                max={1}
                step={0.05}
                marks={[
                  { value: 0, label: "0" },
                  { value: 0.5, label: "0.5" },
                  { value: 1, label: "1" },
                ]}
                disabled={saving || !config || !canManageSchedule || !aiEnabled}
                valueLabelDisplay="auto"
                data-testid="ai-min-confidence-slider"
              />
              <Typography variant="caption" color="text.secondary" display="block">
                {t("smartBuilder.minConfidenceHelp")}
              </Typography>
            </Box>

            <FormControl
              size="small"
              fullWidth
              disabled={saving || !config || !canManageSchedule || !aiEnabled || !providersLoaded}
            >
              <InputLabel>{t("smartBuilder.aiModelLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("smartBuilder.aiModelLabel") }}
                value={providersLoaded ? llmConfigId : ""}
                label={t("smartBuilder.aiModelLabel")}
                onChange={(e) => { setEdits({ ...edits, llm_config_id: e.target.value || null }); }}
                data-testid="ai-llm-config-select"
              >
                <MenuItem value=""><em>{t("smartBuilder.useProjectDefault")}</em></MenuItem>
                {llmConfigs?.map((c: { id: string; display_name: string }) => (
                  <MenuItem key={c.id} value={c.id}>
                    {c.display_name}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>

            <Stack direction="row" spacing={1}>
              <Button
                variant="outlined"
                size="small"
                onClick={handleSave}
                disabled={saving || !config || !dirty}
                data-testid="ai-save-settings"
              >
                {saving ? t("smartBuilder.saving") : t("smartBuilder.saveSettings")}
              </Button>
              <Button
                variant="contained"
                size="small"
                startIcon={running ? <CircularProgress size={16} color="inherit" /> : <AutoAwesomeIcon />}
                onClick={handleRunAI}
                disabled={!canManageSchedule || running || !aiEnabled}
                data-testid="run-ai-optimizer"
              >
                {running ? t("smartBuilder.running") : t("smartBuilder.runAiNow")}
              </Button>
            </Stack>
          </Stack>
        </CardContent>
      </Card>
    </Stack>
  );
}
