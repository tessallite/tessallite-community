/**
 * PocketDrawer — create/edit drawer for pocket tables with tabs:
 * Query (SQL editor + validate + dry-run), Schedule (cron + enabled +
 * run history), Advanced (read-only metadata).
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Drawer,
  FormControl,
  FormControlLabel,
  IconButton,
  InputLabel,
  MenuItem,
  Select,
  Stack,
  Switch,
  Tab,
  Tabs,
  TextField,
  Typography,
} from "@mui/material";
import CloseIcon from "@mui/icons-material/Close";
import DrawerExpandButton from "../DrawerExpandButton";

import { modelSettingsApi, pocketsApi } from "../../api/client";
import { useFactGroups, useModel, useTargets } from "../../api/hooks";
import type {
  PocketCreate,
  PocketDefinition,
  PocketDryRunResponse,
  PocketUpdate,
  PocketValidateResponse,
  PocketViolationItem,
} from "../../api/types";
import { useConfirm } from "../Confirm";
import { recordCreate, recordUpdate } from "../Builder/emitDrawerHistory";
import { captureHistoryVisit } from "../Builder/useHistoryVisit";
import { FrequencyPicker, RefreshRunHistory, RefreshTriggerButton, cronToPreset, presetToCron } from "../Refresh";
import SqlQueryEditor from "../Sql/SqlQueryEditor";
import { extractApiError } from "../../utils/extractApiError";
import { formatPocketFailureReason, pocketStatusLabel, pocketViolationLabel } from "./pocketLabels";

type Mode = "create" | "edit";
const DEFAULT_CRON = "0 2 * * *";
type TFn = (key: string, params?: Record<string, string>) => string;

interface Props {
  open: boolean;
  mode: Mode;
  projectId: string;
  modelId: string;
  pocket?: PocketDefinition | null;
  // F-005-13: prefill the SQL editor when opening "create" from a suggestion.
  prefillSql?: string;
  prefillFactGroupId?: string | null;
  onClose: () => void;
  // Called with the new pocket's id when it was created but its first
  // refresh could not be started (the request failed before a run existed).
  onFirstRefreshNotStarted?: (pocketId: string, message: string) => void;
}

type TabKey = "query" | "schedule" | "advanced";


/** R4 finding 7: prose for a validate-stage token; unknown tokens pass through. */
function _stageLabel(stage: string | null | undefined, t: (k: string) => string): string {
  if (!stage) return "";
  const known = ["parse", "subset", "probe", "row_security"];
  return known.includes(stage)
    ? t(`pocketTables.drawer.stage.${stage}`)
    : stage;
}

export default function PocketDrawer({
  open,
  mode,
  projectId,
  modelId,
  pocket,
  prefillSql,
  prefillFactGroupId,
  onClose,
  onFirstRefreshNotStarted,
}: Props) {
  const qc = useQueryClient();
  const confirm = useConfirm();
  const t = useT();
  const targets = useTargets(projectId, modelId);
  const factGroups = useFactGroups(projectId, modelId);
  const model = useModel(projectId, modelId);
  const settings = useQuery({
    queryKey: ["model-settings", projectId, modelId],
    queryFn: () => modelSettingsApi.list(projectId, modelId),
    enabled: open && mode === "create",
  });
  const defaultTarget = settings.isSuccess
    ? String(settings.data.items.find((item) => item.key === "pocket.target_id")?.effective_value
      || model.data?.target_id || "")
    : "";

  const [tab, setTab] = useState<TabKey>("query");
  const [expanded, setExpanded] = useState(false);
  const [targetId, setTargetId] = useState<string>("");
  const [definingSql, setDefiningSql] = useState<string>("");
  const [factGroupId, setFactGroupId] = useState("");
  const [initialFactGroupId, setInitialFactGroupId] = useState("");

  const [cron, setCron] = useState<string>(DEFAULT_CRON);
  // Bug-7002: default to enabled so a new schedule pocket is not inert.
  const [enabled, setEnabled] = useState<boolean>(true);
  const [incrementalColumn, setIncrementalColumn] = useState<string>("");
  const [lookbackHours, setLookbackHours] = useState<number>(24);
  // F-005-21: refresh trigger — "schedule" (cron sweep) or "event"
  // (re-materialise when the source schema for the model drifts).
  // Bug-7002: support "manual" pocket creation (no schedule at all).
  const [refreshPolicy, setRefreshPolicy] = useState<"schedule" | "event" | "manual">("schedule");
  const [initialRefreshPolicy, setInitialRefreshPolicy] = useState<"schedule" | "event" | "manual">("schedule");

  const [initialTargetId, setInitialTargetId] = useState<string>("");
  const [initialSql, setInitialSql] = useState<string>("");
  const [initialCron, setInitialCron] = useState<string>(DEFAULT_CRON);
  const [initialEnabled, setInitialEnabled] = useState<boolean>(true);
  const [initialIncrementalColumn, setInitialIncrementalColumn] = useState<string>("");
  const [initialLookbackHours, setInitialLookbackHours] = useState<number>(24);

  const [validateResult, setValidateResult] = useState<PocketValidateResponse | null>(null);
  const [dryRunResult, setDryRunResult] = useState<PocketDryRunResponse | null>(null);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [submitViolations, setSubmitViolations] = useState<PocketViolationItem[] | null>(null);

  useEffect(() => {
    if (!open) return;
    const nextTarget = mode === "edit" && pocket ? pocket.target_id : defaultTarget;
    // F-005-13: a "create from suggestion" open prefills the SQL editor.
    const nextSql = mode === "edit" && pocket ? pocket.defining_sql : (prefillSql ?? "");
    const nextIncCol = mode === "edit" && pocket ? (pocket.incremental_column ?? "") : "";
    const nextLookback = mode === "edit" && pocket ? (pocket.incremental_lookback_hours ?? 24) : 24;
    // Bug-7002: initialise to the pocket's persisted refresh_policy, including "manual".
    const nextPolicy: "schedule" | "event" | "manual" =
      mode === "edit" && pocket
        ? (pocket.refresh_policy === "event" ? "event" : pocket.refresh_policy === "manual" ? "manual" : "schedule")
        : "schedule";
    const nextGroup = mode === "edit" && pocket ? (pocket.fact_group_id ?? "") : (prefillFactGroupId ?? "");
    setFactGroupId(nextGroup);
    setInitialFactGroupId(nextGroup);
    setTargetId(nextTarget);
    setDefiningSql(nextSql);
    setIncrementalColumn(nextIncCol);
    setLookbackHours(nextLookback);
    setRefreshPolicy(nextPolicy);
    setInitialRefreshPolicy(nextPolicy);
    setInitialTargetId(nextTarget);
    setInitialSql(nextSql);
    setInitialIncrementalColumn(nextIncCol);
    setInitialLookbackHours(nextLookback);
    setTab("query");
    setValidateResult(null);
    setDryRunResult(null);
    setSubmitError(null);
    setSubmitViolations(null);
  }, [open, mode, pocket?.id, projectId, modelId, prefillSql, prefillFactGroupId]);

  const editedPolicyFor = useRef<{ identity: string; cron: boolean; enabled: boolean; refreshPolicy: boolean } | null>(null);

  useEffect(() => {
    if (!open) {
      editedPolicyFor.current = null;
      return;
    }
    if (mode === "edit" && !pocket?.id) return;
    // Schedule defaults belong to a new drawer session or a different pocket,
    // never to target-list or pocket-object refreshes. The persisted policy is
    // loaded separately below for edits.
    editedPolicyFor.current = null;
    setCron(DEFAULT_CRON);
    setEnabled(true);
    setInitialCron(DEFAULT_CRON);
    setInitialEnabled(true);
  }, [open, mode, pocket?.id, projectId, modelId]);

  useEffect(() => {
    if (!open || mode !== "edit" || !pocket) return;
    const identity = `${projectId}:${modelId}:${pocket.id}`;
    if (!editedPolicyFor.current || editedPolicyFor.current.identity !== identity) {
      editedPolicyFor.current = { identity, cron: false, enabled: false, refreshPolicy: false };
    }
    const nextPolicy = pocket.refresh_policy === "event" ? "event" : pocket.refresh_policy === "manual" ? "manual" : "schedule";
    if (!editedPolicyFor.current.refreshPolicy) setRefreshPolicy(nextPolicy);
    setInitialRefreshPolicy(nextPolicy);
  }, [open, mode, projectId, modelId, pocket?.id, pocket?.refresh_policy]);

  useEffect(() => {
    if (!open || mode !== "create" || targetId || !defaultTarget) return;
    setTargetId(defaultTarget);
    setInitialTargetId(defaultTarget);
  }, [open, mode, targetId, defaultTarget]);

  const policyQuery = useQuery({
    queryKey: ["pocket-policy", projectId, modelId, pocket?.id],
    enabled: open && mode === "edit" && Boolean(pocket?.id),
    queryFn: () => pocketsApi.getPolicy(projectId, modelId, pocket!.id),
    retry: false,
  });

  useEffect(() => {
    if (!open || mode !== "edit" || !pocket?.id || !policyQuery.data) return;
    const identity = `${projectId}:${modelId}:${pocket.id}`;
    // Keep server refreshes authoritative until the modeller changes a policy
    // field. This covers cached-then-fresh React Query results without letting
    // unrelated pocket/target object refreshes reset local policy edits.
    if (!editedPolicyFor.current || editedPolicyFor.current.identity !== identity) {
      editedPolicyFor.current = { identity, cron: false, enabled: false, refreshPolicy: false };
    }
    const edits = editedPolicyFor.current;
    const nextCron = policyQuery.data.cron_expression ?? "";
    const nextEnabled = policyQuery.data.is_enabled;
    if (!edits.cron) setCron(nextCron);
    if (!edits.enabled) setEnabled(nextEnabled);
    setInitialCron(nextCron);
    setInitialEnabled(nextEnabled);
  }, [open, mode, projectId, modelId, pocket?.id, policyQuery.data]);

  const policyReady = mode !== "edit" || (policyQuery.isSuccess && !policyQuery.isFetching && !policyQuery.isError);
  const policyIdentity = `${projectId}:${modelId}:${pocket?.id ?? ""}`;
  const markPolicyEdited = (field: "cron" | "enabled" | "refreshPolicy") => {
    if (mode !== "edit" || !pocket?.id) return;
    const current = editedPolicyFor.current;
    if (!current || current.identity !== policyIdentity) {
      editedPolicyFor.current = { identity: policyIdentity, cron: false, enabled: false, refreshPolicy: false };
    }
    if (editedPolicyFor.current) editedPolicyFor.current[field] = true;
  };

  const runsQuery = useQuery({
    queryKey: ["pocket-runs", projectId, modelId, pocket?.id],
    enabled: open && mode === "edit" && Boolean(pocket?.id),
    queryFn: () => pocketsApi.listRuns(projectId, modelId, pocket!.id),
  });

  const validateMutation = useMutation({
    mutationFn: () =>
      pocketsApi.validate(projectId, modelId, {
        defining_sql: definingSql,
        fact_group_id: factGroupId || null,
        target_id: targetId || null,
      }),
    onSuccess: (data) => setValidateResult(data),
    onError: (err: unknown) => setValidateResult({ ok: false, stage: "parse", error: extractError(err, t) }),
  });

  const dryRunMutation = useMutation({
    mutationFn: () =>
      pocketsApi.dryRun(projectId, modelId, {
        defining_sql: definingSql,
        fact_group_id: factGroupId || null,
        target_id: targetId || null,
      }),
    onSuccess: (data) => setDryRunResult(data),
    onError: (err: unknown) => setDryRunResult({ ok: false, error: extractError(err, t) }),
  });

  const saveMutation = useMutation({
    mutationFn: async () => {
      setSubmitError(null);
      setSubmitViolations(null);
      // F-005-21: an "event" pocket refreshes on source drift, not on a cron,
      // so its schedule policy is disabled.  Bug-7002: "manual" pockets have
      // no schedule at all.
      const isEvent = refreshPolicy === "event";
      const isManual = refreshPolicy === "manual";
      if (mode === "create") {
        // Bug-6998: include refresh_cron in the single create POST so the
        // backend validates and provisions the schedule atomically. The
        // former two-request flow (create then setPolicy) caused a race
        // where the pocket existed without a schedule.
        // Bug-7837: send refresh_policy_enabled so the backend honours the
        // switch state atomically — no second setPolicy call needed.
        const payload: PocketCreate = {
          target_id: targetId,
          defining_sql: definingSql,
          fact_group_id: factGroupId || null,
          refresh_policy: refreshPolicy,
          refresh_cron: (isEvent || isManual) ? null : (cron || null),
          refresh_policy_enabled: isManual ? false : (isEvent ? false : enabled),
          incremental_column: incrementalColumn || null,
          incremental_lookback_hours: incrementalColumn ? lookbackHours : null,
        };
        const created = await pocketsApi.create(projectId, modelId, payload);
        // A new pocket holds no data until its first refresh. Report a
        // refused enqueue without undoing the saved definition.
        try {
          await pocketsApi.refresh(projectId, modelId, created.id);
        } catch (err) {
          onFirstRefreshNotStarted?.(created.id, extractApiError(err, t("refreshButton.requestFailed")));
        }
        return {
          result: created,
          history: { kind: "create" as const, id: created.id, data: payload as unknown as Record<string, unknown> },
        };
      }
      if (!pocket) throw new Error(t("pocket.noPocketError"));
      const sqlChanged = definingSql !== initialSql;
      const groupChanged = factGroupId !== initialFactGroupId;
      const incChanged = incrementalColumn !== initialIncrementalColumn || lookbackHours !== initialLookbackHours;
      const policyChanged =
        refreshPolicy !== initialRefreshPolicy ||
        cron !== initialCron ||
        enabled !== initialEnabled;
      const patchBody: PocketUpdate = {};
      if (sqlChanged || groupChanged || incChanged || policyChanged) {
        if (groupChanged) patchBody.fact_group_id = factGroupId || null;
        if (sqlChanged) patchBody.defining_sql = definingSql;
        if (refreshPolicy !== initialRefreshPolicy) patchBody.refresh_policy = refreshPolicy;
        if (incChanged) {
          patchBody.incremental_column = incrementalColumn || null;
          patchBody.incremental_lookback_hours = incrementalColumn ? lookbackHours : null;
        }
      }
      const nextPolicy = {
        cron_expression: (isEvent || isManual) ? null : (cron || null),
        is_enabled: (isEvent || isManual) ? false : enabled,
      };
      if (Object.keys(patchBody).length > 0 || policyChanged) {
        await pocketsApi.updateCompound(projectId, modelId, pocket.id, {
          definition: patchBody,
          policy: nextPolicy,
        });
      }
      const priorBody: PocketUpdate = {};
      if (patchBody.fact_group_id !== undefined) priorBody.fact_group_id = initialFactGroupId || null;
      if (patchBody.defining_sql !== undefined) priorBody.defining_sql = initialSql;
      if (patchBody.refresh_policy !== undefined) priorBody.refresh_policy = initialRefreshPolicy;
      if (patchBody.incremental_column !== undefined) {
        priorBody.incremental_column = initialIncrementalColumn || null;
        priorBody.incremental_lookback_hours = initialIncrementalColumn ? initialLookbackHours : null;
      }
      const priorPolicy = {
        cron_expression: initialCron || null,
        is_enabled: initialEnabled,
      };
      const historyData = {
        ...patchBody,
        ...(policyChanged ? { __policy: nextPolicy } : {}),
      };
      const historyPrior = {
        ...priorBody,
        ...(policyChanged ? { __policy: priorPolicy } : {}),
      };
      return {
        result: pocket,
        history: Object.keys(historyData).length > 0
          ? {
              kind: "update" as const,
              id: pocket.id,
              prior: historyPrior as unknown as Record<string, unknown>,
              data: historyData as unknown as Record<string, unknown>,
            }
          : null,
      };
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: ({ history }, _variables, visit) => {
      // Bug-9395/F-026-10: pocket definition and refresh-policy writes are
      // reversible through the pocket adapter. The adapter strips history
      // metadata before sending the normal definition/policy requests.
      if (history?.kind === "create") {
        recordCreate(visit, "pocket", history.id, history.data);
      } else if (history?.kind === "update") {
        recordUpdate(visit, "pocket", history.id, history.prior, history.data);
      }
      qc.invalidateQueries({ queryKey: ["pockets", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["pocket-policy", projectId, modelId] });
      onClose();
    },
    onError: (err: unknown) => {
      const { message, violations } = extractErrorAndViolations(err, t);
      setSubmitError(message);
      setSubmitViolations(violations);
    },
  });

  const [refreshResult, setRefreshResult] = useState<{ ok: boolean; message: string }>();
  useEffect(() => setRefreshResult(undefined), [open, pocket?.id]);

  const canSave = useMemo(() => {
    if (mode === "create") {
      return Boolean(targetId && definingSql.trim());
    }
    // Compound edits always include policy state, so never save from cached,
    // unresolved, or failed policy data as if it were current user intent.
    return Boolean(pocket && policyReady);
  }, [mode, pocket, targetId, definingSql, policyReady]);

  const isDirty = useMemo(() => {
    if (saveMutation.isPending) return false;
    return (
      targetId !== initialTargetId ||
      definingSql !== initialSql ||
      factGroupId !== initialFactGroupId ||
      cron !== initialCron ||
      enabled !== initialEnabled ||
      incrementalColumn !== initialIncrementalColumn ||
      lookbackHours !== initialLookbackHours ||
      refreshPolicy !== initialRefreshPolicy
    );
  }, [targetId, initialTargetId, definingSql, initialSql, factGroupId, initialFactGroupId, cron, initialCron, enabled, initialEnabled, incrementalColumn, initialIncrementalColumn, lookbackHours, initialLookbackHours, refreshPolicy, initialRefreshPolicy, saveMutation.isPending]);

  async function handleClose() {
    if (!isDirty) {
      onClose();
      return;
    }
    const ok = await confirm({
      title: t("pocketTables.drawer.discardTitle"),
      message: t("pocketTables.drawer.discardMessage"),
      confirmLabel: t("pocketTables.drawer.discardButton"),
      destructive: true,
    });
    if (ok) onClose();
  }

  const previousFailure = pocket?.status === "stale" && Boolean(pocket.invalidation_reason);
  const isFailed = mode === "edit" && !previousFailure && Boolean(pocket?.failure_reason || pocket?.status === "failed");

  const title = mode === "create"
    ? t("pocketTables.drawer.newTitle")
    : t("pocketTables.drawer.editTitle", { table: pocket?.physical_table_name ?? "" });

  return (
    <Drawer anchor="right" open={open} onClose={handleClose} sx={{ zIndex: (t) => t.zIndex.drawer + 3 }} PaperProps={{ sx: { width: expanded ? "100vw" : 720, maxWidth: "100vw" } }}>
      <Box display="flex" alignItems="center" px={2} py={1} borderBottom={1} borderColor="divider">
        <Typography variant="h6" flexGrow={1}>
          {title}
        </Typography>
        {mode === "edit" && pocket && (
          <RefreshTriggerButton
            entityType="pocket"
            entityId={pocket.id}
            projectId={projectId}
            modelId={modelId}
            label={t("pocketTables.drawer.refreshNow")}
            onResult={(ok, message) => setRefreshResult({ ok, message })}
          />
        )}
        <DrawerExpandButton expanded={expanded} onToggle={() => setExpanded((v) => !v)} />
        <IconButton onClick={handleClose}>
          <CloseIcon />
        </IconButton>
      </Box>

      <Tabs value={tab} onChange={(_, v) => setTab(v as TabKey)} sx={{ px: 2 }}>
        <Tab value="query" label={t("pocketTables.drawer.tabQuery")} />
        <Tab value="schedule" label={t("pocketTables.drawer.tabSchedule")} />
        <Tab value="advanced" label={t("pocketTables.drawer.tabAdvanced")} disabled={mode === "create"} />
      </Tabs>

      <Box flexGrow={1} overflow="auto" px={2} py={2}>
        {mode === "edit" && policyQuery.isError && (
          <Alert
            severity="error"
            sx={{ mb: 1 }}
            action={
              <Button color="inherit" size="small" onClick={() => void policyQuery.refetch()}>
                {t("common.retry")}
              </Button>
            }
          >
            {t("pocketTables.drawer.policyLoadFailed")}
          </Alert>
        )}
        {tab === "query" && (
          <Stack spacing={1.5}>
            <FormControl size="small" fullWidth>
              <InputLabel>{t("pocketTables.drawer.targetLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("pocketTables.drawer.targetLabel") }}
                value={targetId}
                label={t("pocketTables.drawer.targetLabel")}
                onChange={(e) => setTargetId(String(e.target.value))}
                disabled={mode === "edit"}
              >
                {(targets.data ?? []).map((t) => (
                  <MenuItem key={t.id} value={t.id}>
                    {t.display_name}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>

            <TextField
              select
              label={t("pocketTables.drawer.factGroupLabel")}
              size="small"
              fullWidth
              value={factGroupId}
              onChange={(e) => {
                setFactGroupId(e.target.value);
                setValidateResult(null);
                setDryRunResult(null);
              }}
              disabled={factGroups.isLoading || factGroups.isError}
              helperText={factGroups.isError
                ? t("pocketTables.drawer.factGroupsUnavailable")
                : t("pocketTables.drawer.factGroupHelp")}
            >
              <MenuItem value="">{t("pocketTables.drawer.wholeModel")}</MenuItem>
              {(factGroups.data ?? []).map((group) => (
                <MenuItem key={group.id} value={group.id}>{group.name}</MenuItem>
              ))}
              {factGroupId && !(factGroups.data ?? []).some((group) => group.id === factGroupId) && (
                <MenuItem value={factGroupId}>{t("pocketTables.drawer.factGroupUnavailable")}</MenuItem>
              )}
            </TextField>

            {mode === "edit" && pocket?.invalidation_reason && (
              <Alert severity="warning" variant="outlined" sx={{ py: 0.5 }}>
                {t("pocketTables.invalidationReason", { reason: pocket.invalidation_reason })}
              </Alert>
            )}
            {mode === "edit" && pocket?.failure_reason && (
              <Alert severity="error" variant="outlined" sx={{ py: 0.5 }}>
                {t(previousFailure ? "pocketTables.previousFailure" : "pocketTables.drawer.failedValidation", {
                  error: formatPocketFailureReason(t, pocket.failure_reason),
                })}
              </Alert>
            )}

            <Alert severity="info" variant="outlined" sx={{ py: 0.5 }}>
              {t("pocketTables.drawer.sqlHelp")}
            </Alert>

            <SqlQueryEditor
              sql={definingSql}
              onSqlChange={setDefiningSql}
              onValidate={() => validateMutation.mutate()}
              onDryRun={() => dryRunMutation.mutate()}
              validating={validateMutation.isPending}
              dryRunning={dryRunMutation.isPending}
              readOnly={mode === "edit" && !isFailed}
              placeholder={t("pocketTables.drawer.sqlPlaceholder")}
              minHeight={180}
            />

            {validateResult && (
              <Alert
                severity={
                  !validateResult.ok
                    ? "error"
                    : validateResult.warning
                      ? "info"
                      : "success"
                }
                onClose={() => setValidateResult(null)}
              >
                {/* R4 finding 7: the API stage is an enum token; rendering it
                    raw showed the modeller "failed at row_security". Map known
                    tokens to prose, fall back to the token for an unknown one
                    so a new stage degrades visibly rather than silently. */}
                {validateResult.ok ? (
                  <>
                    {t("pocketTables.drawer.validatedAt", { stage: _stageLabel(validateResult.stage, t) })}
                    {validateResult.columns && validateResult.columns.length > 0 && (
                      <> {t("pocketTables.drawer.columns", { cols: validateResult.columns.join(", ") })}</>
                    )}
                    {validateResult.warning && <> {validateResult.warning}</>}
                  </>
                ) : validateResult.violations && validateResult.violations.length > 0 ? (
                  <>
                    <Box mb={0.5}>
                      {t("pocketTables.drawer.failedAt", { stage: _stageLabel(validateResult.stage, t) })}
                    </Box>
                    <ViolationList items={validateResult.violations} t={t} />
                  </>
                ) : (
                  <>{t("pocketTables.drawer.failedAtWithError", { stage: _stageLabel(validateResult.stage, t), error: validateResult.error ?? "" })}</>
                )}
              </Alert>
            )}

            {dryRunResult && (
              <Alert
                severity={dryRunResult.ok ? "success" : "error"}
                onClose={() => setDryRunResult(null)}
              >
                {dryRunResult.ok ? (
                  <>
                    {t("pocketTables.drawer.dryRunSuccess", {
                      count: dryRunResult.row_count ?? 0,
                      rows: dryRunResult.row_count?.toLocaleString() ?? "0",
                      ms: String(dryRunResult.elapsed_ms ?? 0),
                    })}
                  </>
                ) : (
                  <>{t("pocketTables.drawer.dryRunFailed", { error: dryRunResult.error ?? "" })}</>
                )}
              </Alert>
            )}
          </Stack>
        )}

        {tab === "schedule" && (
          <Stack spacing={1.5} data-testid="pocket-schedule-tab">
            {/* F-005-21: refresh trigger — scheduled cron vs source-drift event. */}
            <TextField
              select
              label={t("pocketTables.drawer.refreshTrigger")}
              size="small"
              fullWidth
              value={refreshPolicy}
              onChange={(e) => {
                const v = e.target.value;
                setRefreshPolicy(v === "event" ? "event" : v === "manual" ? "manual" : "schedule");
                markPolicyEdited("refreshPolicy");
                markPolicyEdited("cron");
                markPolicyEdited("enabled");
              }}
              disabled={!policyReady}
              helperText={
                refreshPolicy === "event"
                  ? t("pocketTables.drawer.refreshTriggerEventHelp")
                  : refreshPolicy === "manual"
                    ? t("pocketTables.drawer.refreshTriggerManualHelp")
                    : t("pocketTables.drawer.refreshTriggerScheduleHelp")
              }
            >
              <MenuItem value="schedule">{t("pocketTables.drawer.refreshTriggerSchedule")}</MenuItem>
              <MenuItem value="event">{t("pocketTables.drawer.refreshTriggerEvent")}</MenuItem>
              <MenuItem value="manual">{t("pocketTables.drawer.refreshTriggerManual")}</MenuItem>
            </TextField>
            <FormControlLabel
              control={
                <Switch
                  checked={enabled}
                  onChange={(_, v) => { setEnabled(v); markPolicyEdited("enabled"); }}
                  disabled={!policyReady || refreshPolicy === "event" || refreshPolicy === "manual"}
                />
              }
              label={t("pocketTables.drawer.enableScheduled")}
            />
            <FrequencyPicker
              value={cronToPreset(cron)}
              onChange={(preset) => { setCron(presetToCron(preset) ?? ""); markPolicyEdited("cron"); }}
              disabled={!policyReady || refreshPolicy === "event" || refreshPolicy === "manual" || !enabled}
            />

            <Typography variant="subtitle2" fontWeight={700} mt={2}>
              {t("pocketTables.drawer.rebuildMethod")}
            </Typography>
            <Typography variant="body2" color="text.secondary" mb={0.5}>
              {t("pocketTables.drawer.rebuildMethodHelp")}
            </Typography>
            <TextField
              label={t("pocketTables.drawer.incrementalColumn")}
              size="small"
              fullWidth
              value={incrementalColumn}
              onChange={(e) => setIncrementalColumn(e.target.value.trim())}
              placeholder={t("pocketTables.drawer.columnPlaceholder")}
              helperText={t("pocketTables.drawer.columnHelper")}
            />
            <TextField
              label={t("pocketTables.drawer.lookbackHours")}
              type="number"
              size="small"
              fullWidth
              value={lookbackHours}
              onChange={(e) => setLookbackHours(Math.max(1, Number(e.target.value) || 24))}
              disabled={!incrementalColumn}
              inputProps={{ min: 1 }}
            />
            <Alert severity="info" variant="outlined" sx={{ py: 0.5 }}>
              {incrementalColumn
                ? t("pocketTables.drawer.incrementalNote", { hours: String(lookbackHours), column: incrementalColumn })
                : t("pocketTables.drawer.fullRebuildNote")}
            </Alert>

            <Typography variant="subtitle2" fontWeight={700} mt={2}>
              {t("pocketTables.drawer.recentRebuilds")}
            </Typography>
            {runsQuery.isLoading ? (
              <CircularProgress size={18} />
            ) : (
              <RefreshRunHistory runs={runsQuery.data ?? []} limit={10} />
            )}
          </Stack>
        )}

        {tab === "advanced" && pocket && (
          <Stack spacing={1}>
            <KV label={t("pocketTables.drawer.kvStatus")} value={pocketStatusLabel(t, pocket.status)} />
            <KV label={t("pocketTables.drawer.kvPhysicalTable")} value={pocket.physical_table_name} />
            <KV label={t("pocketTables.drawer.kvCreated")} value={formatDateTime(pocket.created_at)} />
            <KV
              label={t("pocketTables.drawer.kvLastRefresh")}
              value={pocket.last_refresh_at ? formatDateTime(pocket.last_refresh_at) : t("pocketTables.drawer.never")}
            />
            <KV label={t("pocketTables.drawer.kvRowCount")} value={pocket.row_count?.toLocaleString() ?? t("common.na")} />
            <KV label={t("pocketTables.drawer.kvStorage")} value={pocket.storage_bytes?.toLocaleString() ?? t("common.na")} />
            <KV label={t("pocketTables.drawer.kvHitCount")} value={String(pocket.hit_count)} />
          </Stack>
        )}
      </Box>

      {refreshResult && (
        <Alert severity={refreshResult.ok ? "success" : "error"} sx={{ mx: 2, mb: 1 }}>
          {refreshResult.message}
        </Alert>
      )}

      {submitError && (
        <Alert severity="error" sx={{ mx: 2, mb: 1 }}>
          <Box mb={submitViolations && submitViolations.length > 0 ? 0.5 : 0}>
            {submitError}
          </Box>
          {submitViolations && submitViolations.length > 0 && (
            <ViolationList items={submitViolations} t={t} />
          )}
        </Alert>
      )}

      <Box display="flex" justifyContent="flex-end" gap={1} p={2} borderTop={1} borderColor="divider">
        <Button onClick={handleClose}>{t("common.cancel")}</Button>
        <Button
          variant="contained"
          onClick={() => saveMutation.mutate()}
          disabled={!canSave || saveMutation.isPending}
        >
          {saveMutation.isPending ? <CircularProgress size={16} /> : t("common.save")}
        </Button>
      </Box>
    </Drawer>
  );
}

function ViolationList({ items, t }: { items: PocketViolationItem[]; t: TFn }) {
  return (
    <Box component="ul" sx={{ m: 0, pl: 2.5 }}>
      {items.map((v, i) => (
        <li key={`${v.code}-${i}`}>
          <Typography variant="body2" component="span">
            <strong>{pocketViolationLabel(t, v.code)}:</strong> {v.message}
          </Typography>
          {v.suggestion && (
            <Typography variant="caption" component="div" color="text.secondary">
              {v.suggestion}
            </Typography>
          )}
        </li>
      ))}
    </Box>
  );
}

function KV({ label, value }: { label: string; value: string }) {
  return (
    <Box display="flex" gap={2}>
      <Typography variant="body2" color="text.secondary" sx={{ width: 160 }}>
        {label}
      </Typography>
      <Typography variant="body2"><bdi>{value}</bdi></Typography>
    </Box>
  );
}

function extractError(err: unknown, tFn: (key: string) => string): string {
  return extractErrorAndViolations(err, tFn).message;
}

/**
 * Map an API failure onto the message (and violation list) the drawer shows.
 *
 * Exported for test: this is the contract that decides whether a user is told
 * their SQL is wrong or that the check could not run (Bug-8162), and it is
 * worth pinning directly rather than through the whole drawer.
 */
export function extractErrorAndViolations(err: unknown, tFn: (key: string) => string): {
  message: string;
  violations: PocketViolationItem[] | null;
} {
  // Bug-8162: a 503 means the query validator could not be reached, so the SQL
  // was never judged. Rendering the server's prose here would read as a verdict
  // on the user's SQL; it is not one.
  const status = (err as { response?: { status?: number } })?.response?.status;
  if (status === 503) {
    return { message: tFn("errors.validatorUnavailable"), violations: null };
  }
  const detail = (
    err as { response?: { data?: { detail?: unknown } } }
  )?.response?.data?.detail;
  if (detail && typeof detail === "object") {
    // Bug-6998: Pydantic 422 responses return detail as an array of
    // { loc, msg, type } objects. Render each as a violation-like entry
    // so the user sees which field failed validation.
    if (Array.isArray(detail)) {
      const violations: PocketViolationItem[] = (detail as { loc?: unknown[]; msg?: string; type?: string }[]).map(
        (entry) => ({
          code: String(entry.type ?? "validation_error"),
          message: `${(entry.loc ?? []).join(" > ")}: ${entry.msg ?? ""}`.trim(),
        }),
      );
      return {
        message: tFn("errors.validationFailed"),
        violations: violations.length > 0 ? violations : null,
      };
    }
    const obj = detail as { message?: string; violations?: PocketViolationItem[] };
    if (Array.isArray(obj.violations)) {
      return {
        message: obj.message || tFn("pocketTables.drawer.notValidSubset"),
        violations: obj.violations,
      };
    }
  }
  if (typeof detail === "string") return { message: detail, violations: null };
  if (err instanceof Error) return { message: err.message, violations: null };
  return { message: tFn("errors.requestFailed"), violations: null };
}
