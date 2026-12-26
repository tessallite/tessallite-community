import { isAxiosError } from "axios";
import { isAggregateRebuildable } from "../Refresh/eligibility";
import { lazy, Suspense, useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useT } from "../../i18n";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  IconButton,
  Stack,
  Switch,
  Tab,
  Tabs,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import CloseIcon from "@mui/icons-material/Close";
import RefreshIcon from "@mui/icons-material/Refresh";
import {
  aggregatesApi,
  dataQualityApi,
  modelsApi,
  optimizerApiClient,
  schedulerApiClient,
} from "../../api/client";
import { useAggregates, useModel } from "../../api/hooks";
import type {
  AggregateDefinition,
  AggregateROI,
  ModelUpdate,
  RefreshPolicy,
  IncrementalOptions,
} from "../../api/types";
import { useBuilderStore } from "../../store/builderStore";
import { useCanAuthorModel } from "../../auth/useCanAuthorModel";
import AggregateCard from "../Aggregates/AggregateCard";
import PredictiveControls from "../Aggregates/PredictiveControls";
import { FrequencyPicker, RebuildMethodPicker, cronToPreset, presetToCron } from "../Refresh";
import type { RebuildMethod } from "../Refresh";
import { buildAggregateRefreshPolicy } from "../Refresh/policyPayload";
import IncrementalColumnSelect from "../Refresh/IncrementalColumnSelect";
import AggregateDrawer from "./AggregateDrawer";
import { useConfirm } from "../Confirm";
import { extractApiError } from "../../utils/extractApiError";

const SmartBuilderSection = lazy(() => import("../Aggregates/SmartBuilderSection"));
const LifecycleLogPanel = lazy(() => import("./LifecycleLogPanel"));
const PredictiveAggregatesPanel = lazy(() => import("./PredictiveAggregatesPanel"));

type AggTab = "list" | "refresh" | "smart-builder" | "predictive" | "settings";

const TAB_KEYS: Record<AggTab, string> = {
  list: "aggregates.tabs.list",
  refresh: "aggregates.tabs.refresh",
  "smart-builder": "aggregates.tabs.smartBuilder",
  predictive: "aggregates.tabs.predictive",
  settings: "aggregates.tabs.settings",
};

const REBUILD_KIND_LABELS = {
  pocket: "aggregates.rebuildKind.pocket",
  named_query: "aggregates.rebuildKind.namedQuery",
} as const;

export default function AggregatesPanel() {
  const { projectId, modelId } = useParams<{
    projectId: string;
    modelId: string;
  }>();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const t = useT();
  const aggregateTab = useBuilderStore((s) => s.aggregateTab);
  const setAggregateTab = useBuilderStore((s) => s.setAggregateTab);
  // F-026-04: gate every mutation entry point on the shared author capability.
  const canEdit = useCanAuthorModel();

  const [selectedTab, setTab] = useState<AggTab>(aggregateTab ?? "list");
  const tab = !canEdit && ["predictive", "smart-builder"].includes(selectedTab) ? "list" : selectedTab;
  const [createOpen, setCreateOpen] = useState(false);
  // Bug-7096: grain a hierarchy suggestion seeds the create drawer with.
  const [createGrain, setCreateGrain] = useState<string[] | undefined>(undefined);
  const [editAgg, setEditAgg] = useState<AggregateDefinition | null>(null);
  const [lifecycleOpen, setLifecycleOpen] = useState(false);

  const aggregates = useAggregates(projectId!, modelId!);
  const model = useModel(projectId!, modelId!);
  const modelEnabled = (model.data?.status ?? "active") !== "disabled";
  const aggregationsEnabled = model.data?.aggregations_enabled ?? true;

  const { data: aggViolations = {} } = useQuery<Record<string, number>>({
    queryKey: ["agg-violations", projectId, modelId],
    queryFn: () => dataQualityApi.aggregateViolationSummary(projectId!, modelId!),
    staleTime: 60_000,
  });

  const { data: roiData } = useQuery<AggregateROI[]>({
    queryKey: ["agg-roi", modelId],
    enabled: canEdit && !!modelId,
    queryFn: () => optimizerApiClient.getModelROI(modelId!),
    staleTime: 120_000,
  });
  const roiByAggId = Object.fromEntries((canEdit ? roiData ?? [] : []).map((r) => [r.aggregate_id, r]));

  const toggleAggregations = useMutation({
    mutationFn: (enabled: boolean) =>
      modelsApi.update(projectId!, modelId!, { aggregations_enabled: enabled }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["models", projectId, modelId] }),
  });

  const updateModel = useMutation({
    mutationFn: (patch: ModelUpdate) => modelsApi.update(projectId!, modelId!, patch),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["models", projectId, modelId] }),
  });

  const refreshAll = useMutation({
    mutationFn: () => schedulerApiClient.refreshAll(projectId!, modelId!),
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["aggregates", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["aggregate-runs", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["aggregate-refresh-policies", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["pockets", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["namedQueries", projectId, modelId] });
    },
  });
  const refreshingAll = refreshAll.isPending;
  const refreshAllResult = refreshAll.data;
  const blockedRefreshes = refreshAllResult?.failures.filter((failure) => failure.blocked).length ?? 0;

  async function handleDeleteAgg(agg: AggregateDefinition) {
    const ok = await confirm({
      title: t("aggregates.deleteTitle"),
      message: (
        <span>
          {t("aggregates.deleteMessage", { name: agg.physical_table_name })}
        </span>
      ),
      confirmLabel: t("common.delete"),
      destructive: true,
    });
    if (ok) {
      await aggregatesApi.delete(projectId!, modelId!, agg.id);
      qc.invalidateQueries({ queryKey: ["aggregates", projectId, modelId] });
    }
  }

  function handleTabChange(_: unknown, v: AggTab) {
    setTab(v);
    setAggregateTab(v);
  }

  const activeAggCount = (aggregates.data ?? []).filter(isAggregateRebuildable).length;

  return (
    <Box data-testid="aggregates-panel">
      <Tabs
        value={tab}
        onChange={handleTabChange}
        variant="scrollable"
        scrollButtons={false}
        sx={{ borderBottom: 1, borderColor: "divider", mb: 1.5, minHeight: 36 }}
      >
        {(Object.keys(TAB_KEYS) as AggTab[]).filter((key) => canEdit || !["predictive", "smart-builder"].includes(key)).map((k) => (
          <Tab
            key={k}
            value={k}
            label={t(TAB_KEYS[k])}
            sx={{ minHeight: 36, py: 0, textTransform: "none", fontSize: 13 }}
            data-testid={`agg-tab-${k}`}
          />
        ))}
      </Tabs>

      {/* ═══ Tab: My Aggregates ═══ */}
      {tab === "list" && (
        <Box data-testid="agg-tab-content-list">
          <Box
            sx={{
              mb: 1,
              px: 1,
              py: 0.75,
              border: 1,
              borderColor: "divider",
              borderRadius: 1,
              bgcolor: "background.default",
            }}
          >
            <FormControlLabel
              control={
                <Switch
                  checked={aggregationsEnabled}
                  onChange={(e) => toggleAggregations.mutate(e.target.checked)}
                  disabled={!canEdit || toggleAggregations.isPending || !modelEnabled}
                  data-testid="agg-enable-toggle"
                />
              }
              label={t("aggregates.enableLabel")}
            />
            <FormControlLabel
              control={
                <Switch
                  checked={model.data?.include_all_measures ?? true}
                  onChange={(e) =>
                    updateModel.mutate({ include_all_measures: e.target.checked })
                  }
                  disabled={!canEdit || updateModel.isPending || !modelEnabled || !aggregationsEnabled}
                  data-testid="include-all-measures-toggle"
                />
              }
              label={t("aggregates.includeAllMeasures")}
              sx={{ ml: 0 }}
            />
          </Box>

          {canEdit && (
          <Box display="flex" gap={1} mb={1.5}>
            <Box flexGrow={1} />
            <Button
              size="small"
              variant="contained"
              startIcon={<AddIcon />}
              onClick={() => setCreateOpen(true)}
              disabled={!aggregationsEnabled || !modelEnabled}
              data-testid="agg-create-btn"
            >
              {t("aggregates.new")}
            </Button>
          </Box>
          )}

          {!modelEnabled && (
            <Alert severity="info" sx={{ mb: 1 }}>
              {t("aggregates.modelDisabled")}
            </Alert>
          )}
          {!aggregationsEnabled && (
            <Alert severity="info" sx={{ mb: 1 }}>
              {t("aggregates.summariesDisabled")}
            </Alert>
          )}

          {aggregates.isError && (
        <Alert severity="error" sx={{ mb: 1 }} action={<Button color="inherit" onClick={() => void aggregates.refetch()}>{t("common.retry")}</Button>}>
          {extractApiError(aggregates.error, t("aggregates.loadFailed"))}
        </Alert>
      )}
          {aggregates.isLoading ? (
            <CircularProgress size={20} />
          ) : !aggregates.isError && aggregates.data?.length === 0 ? (
            <Typography variant="body2" color="text.secondary">
              {t("aggregates.none")}
            </Typography>
          ) : (
            <Stack spacing={1}>
              {aggregates.data?.map((agg) => (
                <AggregateCard
                  key={agg.id}
                  agg={agg}
                  projectId={projectId!}
                  modelId={modelId!}
                  violationCount={aggViolations[agg.id] ?? 0}
                  roi={roiByAggId[agg.id]}
                  onEdit={() => setEditAgg(agg)}
                  onDelete={() => handleDeleteAgg(agg)}
                  onProtectedChange={async (value) => {
                    await aggregatesApi.update(projectId!, modelId!, agg.id, { protected: value });
                    qc.invalidateQueries({ queryKey: ["aggregates", projectId, modelId] });
                  }}
                  onPurge={async () => {
                    const ok = await confirm({
                      title: t("aggregates.purgeTitle"),
                      message: t("aggregates.purgeMessage", { name: agg.physical_table_name }),
                      confirmLabel: t("aggregates.purgeConfirm"),
                      destructive: true,
                    });
                    if (ok) {
                      await aggregatesApi.delete(projectId!, modelId!, agg.id);
                      qc.invalidateQueries({ queryKey: ["aggregates", projectId, modelId] });
                    }
                  }}
                  canEdit={canEdit}
                />
              ))}
            </Stack>
          )}

          {/* Quick actions */}
          {(canEdit || activeAggCount > 0) && (
            <Box
              sx={{
                mt: 2,
                p: 1.5,
                border: 1,
                borderColor: "divider",
                borderRadius: 1,
              }}
            >
              <Typography variant="caption" color="text.secondary" display="block" mb={1}>
                {t("aggregates.activeSummaries")} {activeAggCount}
              </Typography>
              {canEdit && (
                <Typography variant="body2" color="text.secondary" mb={1}>
                  {t("aggregates.rebuildAllScope")}
                </Typography>
              )}
              <Stack direction="row" spacing={1}>
                {canEdit && (
                <Button
                  size="small"
                  variant="outlined"
                  startIcon={
                    refreshingAll ? (
                      <CircularProgress size={14} color="inherit" />
                    ) : (
                      <RefreshIcon sx={{ fontSize: 16 }} />
                    )
                  }
                  onClick={() => refreshAll.mutate()}
                  disabled={refreshingAll}
                  data-testid="rebuild-all-btn"
                >
                  {refreshingAll ? t("aggregates.rebuilding") : t("aggregates.rebuildAll")}
                </Button>
                )}
                <Button
                  size="small"
                  variant="text"
                  onClick={() => setLifecycleOpen(true)}
                  disabled={!canEdit}
                  data-testid="view-lifecycle-btn"
                >
                  {t("aggregates.viewLifecycle")}
                </Button>
              </Stack>
              {refreshAll.isError && (
                <Alert severity="error" onClose={() => refreshAll.reset()}>
                  {extractApiError(refreshAll.error, t("aggregates.refreshAllUnknownError"))}
                </Alert>
              )}
              {refreshAllResult && (
                <Alert
                  severity={refreshAllResult.failures.length > 0 ? "warning" : refreshAllResult.rebuilt ? "success" : "info"}
                  sx={{ mt: 1 }}
                  onClose={() => refreshAll.reset()}
                  data-testid="refresh-all-result"
                >
                  {!refreshAllResult.rebuilt && !refreshAllResult.failures.length
                    ? t("aggregates.refreshAllNothing")
                    : refreshAllResult.failures.length === 0
                    ? t("aggregates.refreshAllSuccess", { count: refreshAllResult.rebuilt })
                    : t("aggregates.refreshAllPartial", {
                        ok: String(refreshAllResult.rebuilt),
                        failed: String(refreshAllResult.failures.length - blockedRefreshes),
                        blocked: String(blockedRefreshes),
                      })}
                  {refreshAllResult.failures.length > 0 && (
                    <Box component="ul" sx={{ m: 0, mt: 0.5, pl: 2.5 }}>
                      {refreshAllResult.failures.map((f) => (
                        <li key={f.id} data-testid={`refresh-all-failure-${f.id}`}>
                          {f.kind && f.kind !== "aggregate" && `${t(REBUILD_KIND_LABELS[f.kind])} `}
                          {t("aggregates.refreshAllFailedItem", { name: f.name, reason: f.blocked ? t("aggregates.refreshBlocked") : f.reason })}
                        </li>
                      ))}
                    </Box>
                  )}
                </Alert>
              )}
            </Box>
          )}
        </Box>
      )}

      {/* ═══ Tab: Refresh ═══ */}
      {tab === "refresh" && (
        <RefreshTab projectId={projectId!} modelId={modelId!} canEdit={canEdit} />
      )}

      {/* ═══ Tab: Smart Builder ═══ */}
      {tab === "smart-builder" && (
        <Suspense fallback={<CircularProgress size={24} />}>
          <Box data-testid="agg-tab-content-smart-builder">
            <SmartBuilderSection
              projectId={projectId!}
              modelId={modelId!}
              tenantId=""
            />
          </Box>
        </Suspense>
      )}

      {/* ═══ Tab: Predictive ═══ */}
      {tab === "predictive" && (
        <Box data-testid="agg-tab-content-predictive">
          <Typography variant="caption" color="text.secondary" display="block" mb={1.5}>
            {t("aggregates.predictiveDescription")}
          </Typography>
          <PredictiveControls
            model={model.data}
            disabled={!canEdit || updateModel.isPending || !modelEnabled}
            onSave={(patch) => updateModel.mutate(patch)}
          />
          <Box mt={2}>
            <Suspense fallback={<CircularProgress size={24} />}>
              <PredictiveAggregatesPanel
                requiresApproval={Boolean(model.data?.predictive_requires_approval)}
                onCreateFromGrain={
                  canEdit && modelEnabled && aggregationsEnabled
                    ? (grain) => {
                        setCreateGrain(grain);
                        setCreateOpen(true);
                      }
                    : undefined
                }
              />
            </Suspense>
          </Box>
        </Box>
      )}

      {/* ═══ Tab: Settings ═══ */}
      {tab === "settings" && (
        <Box data-testid="agg-tab-content-settings">
          <FormControlLabel
            control={
              <Switch
                checked={aggregationsEnabled}
                onChange={(e) => toggleAggregations.mutate(e.target.checked)}
                disabled={!canEdit || toggleAggregations.isPending || !modelEnabled}
                data-testid="agg-settings-enable-toggle"
              />
            }
            label={t("aggregates.enableLabel")}
          />
          <Typography variant="caption" color="text.secondary" display="block" mt={1}>
            {t("aggregates.settings.description")}
          </Typography>
        </Box>
      )}

      {/* Drawers & Dialogs */}
      <AggregateDrawer
        open={createOpen}
        mode="create"
        projectId={projectId!}
        modelId={modelId!}
        initialGrain={createGrain}
        onClose={() => {
          setCreateOpen(false);
          setCreateGrain(undefined);
        }}
      />
      <AggregateDrawer
        open={!!editAgg}
        mode="edit"
        projectId={projectId!}
        modelId={modelId!}
        aggregate={editAgg}
        onClose={() => setEditAgg(null)}
        onDeleted={() => setEditAgg(null)}
      />

      <Dialog
        open={canEdit && lifecycleOpen}
        onClose={() => setLifecycleOpen(false)}
        maxWidth="md"
        fullWidth
      >
        <DialogTitle>
          <Box display="flex" alignItems="center">
            <Typography variant="h6" flexGrow={1}>
              {t("aggregates.lifecycleLog")}
            </Typography>
            <IconButton onClick={() => setLifecycleOpen(false)} size="small">
              <CloseIcon />
            </IconButton>
          </Box>
        </DialogTitle>
        <DialogContent>
          <Suspense fallback={<CircularProgress size={24} />}>
            <LifecycleLogPanel />
          </Suspense>
        </DialogContent>
      </Dialog>
    </Box>
  );
}

/* ─── Refresh Tab (per-aggregate schedule management) ─── */

export function RefreshTab({ projectId, modelId, canEdit }: { projectId: string; modelId: string; canEdit: boolean }) {
  const t = useT();
  const aggregates = useAggregates(projectId, modelId);
  const qc = useQueryClient();
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState<{ message: string; failures: string[] } | null>(null);
  const activeAggs = aggregates.data?.filter(isAggregateRebuildable) ?? [];

  // Bug-8785: the editor used to seed every row from a local daily/full/blank
  // default and then POST every active aggregate on save, so an aggregate with a
  // persisted incremental/append-only policy the user never opened was silently
  // overwritten with defaults. Persisted policy is now hydrated, edits are
  // tracked separately, and only edited rows are saved.
  const aggIdsKey = activeAggs.map((a) => a.id).join(",");
  const policies = useQuery({
    queryKey: ["aggregate-refresh-policies", projectId, modelId, aggIdsKey, canEdit],
    enabled: activeAggs.length > 0,
    queryFn: async () => {
      const entries = await Promise.all(activeAggs.map(async (aggregate) => {
        const [policy, incremental] = await Promise.all([
          aggregatesApi.getPolicy(projectId, modelId, aggregate.id).catch((error: unknown) => {
            if (isAxiosError(error) && error.response?.status === 404) return null;
            throw error;
          }),
          canEdit ? aggregatesApi.getIncrementalOptions(projectId, modelId, aggregate.id) : null,
        ]);
        return [aggregate.id, { policy, incremental }] as const;
      }));
      return Object.fromEntries(entries) as Record<string, {
        policy: RefreshPolicy | null;
        incremental: IncrementalOptions | null;
      }>;
    },
  });

  type Schedule = {
    preset: string;
    method: RebuildMethod;
    incrCol: string;
    incrColId: string | null;
    // The modeller's append-only declaration, kept apart from the method: the
    // scheduler withdraws it when a reconciliation finds changed source rows,
    // and only an explicit choice by the modeller restores it.
    appendOnly: boolean;
    lookback: number;
    fullInterval: number | null;
  };
  const UNCONFIGURED: Schedule = {
    preset: "manual",
    method: "full",
    incrCol: "",
    incrColId: null,
    appendOnly: false,
    lookback: 1,
    fullInterval: null,
  };

  function fromPolicy(p: RefreshPolicy, resolvedColumnId: string | null): Schedule {
    const incremental = p.refresh_mode === "incremental";
    return {
      preset: cronToPreset(p.cron_expression),
      method: incremental ? "incremental" : "full",
      incrCol: p.incremental_column ?? "",
      incrColId: p.incremental_column_id ?? resolvedColumnId,
      appendOnly: incremental && p.incremental_append_only === true,
      lookback: p.incremental_lookback ?? 1,
      fullInterval: p.full_rebuild_interval_days,
    };
  }

  // Keep the policy the modeller started editing, including across background
  // refetches. A draft declaration must never migrate to a newer policy.
  type ScheduleEdit = {
    policy: RefreshPolicy | null;
    baseline: Schedule;
    changes: Partial<Schedule>;
  };
  const [edits, setEdits] = useState<Record<string, ScheduleEdit>>({});

  function getSchedule(aggId: string): Schedule {
    const edit = edits[aggId];
    if (edit) return { ...edit.baseline, ...edit.changes };
    const data = policies.data?.[aggId];
    return data?.policy
      ? fromPolicy(data.policy, data.incremental?.selected_column_id ?? null)
      : UNCONFIGURED;
  }

  function updateSchedule(aggId: string, patch: Partial<Schedule>) {
    const policy = policies.data?.[aggId]?.policy ?? null;
    const baseline = getSchedule(aggId);
    setEdits((previous) => {
      const edit = previous[aggId] ?? { policy, baseline, changes: {} };
      return { ...previous, [aggId]: { ...edit, changes: { ...edit.changes, ...patch } } };
    });
  }

  const dirtyIds = activeAggs.filter((aggregate) => edits[aggregate.id]).map((aggregate) => aggregate.id);
  const invalidEdit = dirtyIds.some((id) => {
    const schedule = getSchedule(id);
    return schedule.method === "incremental"
      && !policies.data?.[id]?.incremental?.columns.some((column) => column.id === schedule.incrColId);
  });

  async function handleSaveAll() {
    if (!canEdit || saving || invalidEdit || !policies.isSuccess) return;
    setSaving(true);
    setFeedback(null);
    let ok = 0;
    const failures: string[] = [];
    const finishedIds: string[] = [];
    for (const aggId of dirtyIds) {
      const s = getSchedule(aggId);
      const cron = presetToCron(s.preset);
      try {
        const payload = buildAggregateRefreshPolicy({
          method: s.method,
          cron,
          incrementalColumn: s.incrCol,
          incrementalColumnId: s.incrColId,
          appendOnlyDeclared: s.appendOnly,
          lookbackDays: s.lookback,
          fullRebuildIntervalDays: s.fullInterval,
        });
        const { policy, changes } = edits[aggId];
        payload.expected_policy = policy ? {
          id: policy.id,
          updated_at: policy.updated_at,
          incremental_append_only: policy.incremental_append_only,
        } : null;
        if (policy && !("preset" in changes)) payload.is_enabled = policy.is_enabled;
        await aggregatesApi.setPolicy(projectId, modelId, aggId, payload);
        finishedIds.push(aggId);
        ok++;
      } catch (err) {
        const name = activeAggs.find((aggregate) => aggregate.id === aggId)?.physical_table_name ?? aggId;
        const conflict = isAxiosError(err) && err.response?.status === 409;
        if (conflict) finishedIds.push(aggId);
        const reason = conflict
          ? t("aggregates.refreshPolicyConflict")
          : extractApiError(err, t("errors.requestFailed"));
        failures.push(t("aggregates.refreshAllFailedItem", { name, reason }));
      }
    }
    // Drop conflicted drafts before reloading. Replaying a stale declaration
    // with a fresh revision would bypass the conflict check.
    setEdits((previous) => {
      const remaining = { ...previous };
      for (const aggId of finishedIds) delete remaining[aggId];
      return remaining;
    });
    setFeedback({
      message: failures.length === 0
        ? t("aggregates.refreshSaveSuccess", { count: ok })
        : t("aggregates.refreshSavePartial", { ok: String(ok), failed: String(failures.length) }),
      failures,
    });
    await qc.invalidateQueries({ queryKey: ["aggregate-refresh-policies", projectId, modelId] });
    setSaving(false);
    void qc.invalidateQueries({ queryKey: ["aggregates", projectId, modelId] });
  }

  return (
    <Box data-testid="agg-tab-content-refresh">
      <Typography variant="caption" color="text.secondary" display="block" mb={1.5}>
        {t("aggregates.refreshTabDescription")}
      </Typography>

      {aggregates.isError && (
        <Alert severity="error" sx={{ mb: 1 }} action={<Button color="inherit" onClick={() => void aggregates.refetch()}>{t("common.retry")}</Button>}>
          {extractApiError(aggregates.error, t("aggregates.loadFailed"))}
        </Alert>
      )}
      {policies.isError && (
        <Alert severity="error" action={<Button color="inherit" onClick={() => void policies.refetch()}>{t("common.retry")}</Button>}>
          {extractApiError(policies.error, t("aggregates.refreshPolicyLoadFailed"))}
        </Alert>
      )}
      {aggregates.isLoading || policies.isLoading ? (
        <CircularProgress size={20} />
      ) : !aggregates.isError && activeAggs.length === 0 ? (
        <Typography variant="body2" color="text.secondary">
          {t("aggregates.noActiveSummaries")}
        </Typography>
      ) : policies.isSuccess && (
        <Stack spacing={2}>
          {activeAggs.map((agg) => {
            const s = getSchedule(agg.id);
            const availability = policies.data[agg.id]?.incremental;
            const unavailable = availability?.unavailable_reason;
            return (
              <Box
                key={agg.id}
                sx={{
                  p: 1.5,
                  border: 1,
                  borderColor: "divider",
                  borderRadius: 1,
                }}
                data-testid={`refresh-schedule-${agg.id}`}
              >
                <Typography variant="body2" fontWeight={600} mb={1}>
                  {agg.physical_table_name}
                </Typography>
                <Stack spacing={1.5}>
                  <FrequencyPicker
                    value={s.preset}
                    disabled={!canEdit || saving}
                    onChange={(v) => updateSchedule(agg.id, { preset: v })}
                  />
                  <RebuildMethodPicker
                    method={s.method}
                    disabled={!canEdit || saving}
                    incrementalUnavailable={unavailable ? t(`rebuildMethod.unavailable.${unavailable}`) : undefined}
                    incrementalSuspended={!s.appendOnly}
                    onResumeIncremental={() => updateSchedule(agg.id, { appendOnly: true })}
                    // Choosing Only new rows is the modeller's append-only declaration.
                    onMethodChange={(m) => updateSchedule(agg.id, { method: m, appendOnly: m === "incremental" })}
                    incrementalColumnField={
                      <IncrementalColumnSelect
                        // The eligible-column list is for authors only; a reader sees the saved name.
                        columns={availability?.columns ?? null}
                        columnId={s.incrColId}
                        savedName={s.incrCol}
                        disabled={!canEdit || saving}
                        onChange={(c) =>
                          updateSchedule(agg.id, { incrCol: c.name, incrColId: c.id })
                        }
                      />
                    }
                    lookbackDays={s.lookback}
                    onLookbackChange={(d) => updateSchedule(agg.id, { lookback: d })}
                    fullRebuildIntervalDays={s.fullInterval}
                    onFullRebuildIntervalChange={(d) => updateSchedule(agg.id, { fullInterval: d })}
                  />
                </Stack>
              </Box>
            );
          })}

          <Button
            variant="contained"
            size="small"
            onClick={handleSaveAll}
            disabled={!canEdit || saving || invalidEdit || dirtyIds.length === 0}
            sx={{ alignSelf: "flex-start" }}
            data-testid="refresh-save-all"
          >
            {saving ? t("common.saving") : t("aggregates.saveChanges")}
          </Button>
        </Stack>
      )}
      {feedback && (
        <Alert
          severity={feedback.failures.length ? "warning" : "success"}
          onClose={() => setFeedback(null)}
          sx={{ mt: 2 }}
        >
          {feedback.message}
          {feedback.failures.length > 0 && (
            <Box component="ul" sx={{ m: 0, mt: 0.5, pl: 2.5 }}>
              {feedback.failures.map((failure) => <li key={failure}>{failure}</li>)}
            </Box>
          )}
        </Alert>
      )}
    </Box>
  );
}
