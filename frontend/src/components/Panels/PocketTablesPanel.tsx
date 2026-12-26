import { extractApiError } from "../../utils/extractApiError";
import { useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  Chip,
  CircularProgress,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";

import { Divider } from "@mui/material";

import { dataQualityApi, pocketsApi } from "../../api/client";
import { SavingFigures } from "../ModelHealth/SavingFigures";
import { usePockets } from "../../api/hooks";
import type { PocketDefinition } from "../../api/types";
import { isTenantAdmin } from "../../auth/currentUser";
import { useBuilderStore } from "../../store/builderStore";
import { useConfirm } from "../Confirm";
import { recordDelete } from "../Builder/emitDrawerHistory";
import { captureHistoryVisit } from "../Builder/useHistoryVisit";
import { RefreshTriggerButton } from "../Refresh";
import PocketDrawer from "./PocketDrawer";
import PocketSuggestionsPanel from "./PocketSuggestionsPanel";
import { fmtBytes } from "./pocketFormatting";
import { formatPocketFailureReason, humanizeToken, pocketStatusLabel } from "./pocketLabels";
import OlderThanModelDataChip from "../ModelFreshness/OlderThanModelDataChip";

// Bug-10581: the whole shared status vocabulary (shared/materialization/status.py),
// coloured as the aggregate card colours the same words.
const STATUS_COLOR: Record<string, "success" | "default" | "error" | "warning" | "info"> = {
  pending: "warning",
  fresh: "success",
  stale: "warning",
  invalidating: "info",
  failed: "error",
  invalid: "error",
  disabled: "default",
  retired: "default",
};

type TFn = (key: string, params?: Record<string, string>) => string;

function pocketToCreatePayload(pocket: PocketDefinition): Record<string, unknown> {
  const refreshPolicy = pocket.refresh_policy === "event"
    ? "event"
    : pocket.refresh_policy === "manual"
      ? "manual"
      : "schedule";
  return {
    target_id: pocket.target_id,
    fact_group_id: pocket.fact_group_id ?? null,
    defining_sql: pocket.defining_sql,
    refresh_policy: refreshPolicy,
    refresh_cron: pocket.refresh_policy_row?.cron_expression ?? pocket.refresh_cron,
    refresh_policy_enabled: pocket.refresh_policy_row?.is_enabled ?? false,
    incremental_column: pocket.incremental_column,
    incremental_lookback_hours: pocket.incremental_lookback_hours,
    ttl_days: pocket.ttl_days,
  };
}

export default function PocketTablesPanel() {
  const { projectId, modelId } = useParams<{ projectId: string; modelId: string }>();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const t = useT();

  const pockets = usePockets(projectId!, modelId!);
  const storeReadOnly = useBuilderStore((s) => s.readOnly);
  const canManagePockets = !storeReadOnly;  // Bug-8784: backend caller_can_author is authoritative
  // Bug-6999: create/edit are require_role("modeler") on the backend, but
  // DELETE pocket is require_role("admin") (api/pockets.py). Gating delete with
  // canManagePockets let a modeller click a Delete that always 403s, and the
  // failure was swallowed. Gate delete separately with isTenantAdmin() — the
  // same mapping api/connections.py admin routes use in explorerPrivileges.ts.
  const canDeletePockets = isTenantAdmin() && !storeReadOnly;
  // Bug-6999: a delete failure must surface, not vanish silently.
  const [deleteError, setDeleteError] = useState<string | null>(null);
  // A pocket created whose first refresh could not be started (no run).
  const [unstartedPocketId, setUnstartedPocketId] = useState<string | null>(null);
  const [refreshError, setRefreshError] = useState<string | null>(null);
  const startRefresh = useMutation({
    onMutate: () => setRefreshError(null),
    onError: (error) => setRefreshError(extractApiError(error, t("refreshButton.requestFailed"))),
    mutationFn: (pocketId: string) => pocketsApi.refresh(projectId!, modelId!, pocketId),
    onSuccess: () => {
      setUnstartedPocketId(null);
      qc.invalidateQueries({ queryKey: ["pockets", projectId, modelId] });
    },
  });

  const { data: pocketViolations = {} } = useQuery<Record<string, number>>({
    queryKey: ["pocket-violations", projectId, modelId],
    queryFn: () => dataQualityApi.pocketViolationSummary(projectId!, modelId!),
    staleTime: 60_000,
  });

  const [drawerOpen, setDrawerOpen] = useState(false);
  const [drawerMode, setDrawerMode] = useState<"create" | "edit">("create");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const selected = pockets.data?.find((pocket) => pocket.id === selectedId) ?? null;
  // F-005-13: SQL to prefill the create drawer when acting on a suggestion.
  const [initialSql, setInitialSql] = useState<string>("");
  const [initialFactGroupId, setInitialFactGroupId] = useState<string | null>(null);

  // F-005-08: pocket payoff metrics (hit ratio, time saved, storage, evictions).
  const { data: metrics } = useQuery({
    queryKey: ["metrics", projectId, modelId],
    queryFn: () => pocketsApi.getMetrics(projectId!, modelId!),
    enabled: Boolean(projectId && modelId),
    staleTime: 30_000,
  });

  // F-005-22: map pocket_id → matched_since_refresh so each fresh-but-idle
  // pocket gets a "no matches since refresh" badge, and surface the model-level
  // top skip reason when at least one fresh pocket is going unused.
  const matchedSinceRefresh = new Map<string, boolean>(
    (metrics?.top_pockets ?? []).map((p) => [p.pocket_id, p.matched_since_refresh !== false]),
  );

  const deletePocket = useMutation({
    mutationFn: ({ pocketId }: { pocketId: string; prior: Record<string, unknown> }) =>
      pocketsApi.delete(projectId!, modelId!, pocketId),
    onMutate: () => captureHistoryVisit(),
    onSuccess: (_deleted, variables, visit) => {
      // Bug-9395/F-026-10: deleting a pocket records its create payload so
      // Builder undo can restore the definition through the normal API.
      recordDelete(visit, "pocket", variables.pocketId, variables.prior);
      setDeleteError(null);
      qc.invalidateQueries({ queryKey: ["pockets", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["metrics", projectId, modelId] });
    },
    onError: (e: unknown) =>
      setDeleteError(
        t("pocketTables.deleteFailed", {
          error: extractPocketError(e) || t("errors.requestFailed"),
        }),
      ),
  });

  function openCreate() {
    setDrawerMode("create");
    setSelectedId(null);
    setInitialSql("");
    setInitialFactGroupId(null);
    setDrawerOpen(true);
  }

  // F-005-13: open the create drawer prefilled with a suggestion's model-subset
  // SQL. On save it goes through the normal validated create path (predicates
  // re-derived server-side), so the suggestion stops being display-only.
  function openCreateFromSuggestion(definingSql: string, factGroupId?: string | null) {
    setInitialFactGroupId(factGroupId ?? null);
    setDrawerMode("create");
    setSelectedId(null);
    setInitialSql(definingSql);
    setDrawerOpen(true);
  }

  function openEdit(pocket: PocketDefinition) {
    setDrawerMode("edit");
    setSelectedId(pocket.id);
    setDrawerOpen(true);
  }

  async function handleDelete(pocket: PocketDefinition) {
    const ok = await confirm({
      title: t("pocketTables.deleteConfirmTitle"),
      message: (
        <span>
          {t("pocketTables.deleteMessage", { table: pocket.physical_table_name })}
        </span>
      ),
      confirmLabel: t("pocketTables.deleteConfirm"),
    });
    if (ok) deletePocket.mutate({ pocketId: pocket.id, prior: pocketToCreatePayload(pocket) });
  }

  return (
    <Box>
      <Box display="flex" gap={1} mb={1.5}>
        <Box flexGrow={1} />
        {canManagePockets && (
          <Button size="small" variant="contained" startIcon={<AddIcon />} onClick={openCreate}>
            {t("pocketTables.createButton")}
          </Button>
        )}
      </Box>

      {metrics && metrics.total_pockets > 0 && (
        <Card variant="outlined" sx={{ mb: 1 }}>
          <CardContent sx={{ py: 1.5 }}>
            <Box display="flex" flexWrap="wrap" gap={3}>
              <MetricTile
                label={t("pocketTables.metrics.hitRatio")}
                value={`${(metrics.pocket_hit_rate * 100).toFixed(1)}%`}
              />
              <Box>
                <Typography variant="caption" color="text.secondary">
                  {t("pocketTables.metrics.windowTimeSaved")}
                </Typography>
                <SavingFigures savings={metrics.pocket_time_savings} format={fmtMs} />
              </Box>
              <MetricTile
                label={t("pocketTables.metrics.storage")}
                value={metrics.pocket_storage_bytes == null ? t("pocketTables.storageUnknown") : fmtBytes(metrics.pocket_storage_bytes)}
              />
              <MetricTile
                label={t("pocketTables.metrics.evictions24h")}
                value={String(metrics.pocket_evictions_24h)}
              />
            </Box>
          </CardContent>
        </Card>
      )}

      <Alert severity="info" sx={{ mb: 1 }}>
        {t("pocketTables.infoAlert")}
      </Alert>
      {/* F-005-22: warn when fresh pockets are not matching any traffic. */}
      {metrics && (metrics.zero_match_fresh_pockets ?? 0) > 0 && (
        <Alert severity="warning" sx={{ mb: 1 }}>
          {t("pocketTables.zeroMatchAlert", {
            count: metrics.zero_match_fresh_pockets ?? 0,
          })}
          {metrics.top_skip_reason
            ? " " +
              t("pocketTables.zeroMatchSkipReason", {
                reason: pocketSkipReasonLabel(t, metrics.top_skip_reason),
                count: metrics.top_skip_count ?? 0,
              })
            : ""}
        </Alert>
      )}
      {!canManagePockets && (
        <Alert severity="warning" sx={{ mb: 1 }}>
          {t("pocketTables.readOnlyAlert")}
        </Alert>
      )}
      {unstartedPocketId && (
        <Alert
          severity="warning"
          sx={{ mb: 1 }}
          onClose={() => setUnstartedPocketId(null)}
          action={
            <Button
              color="inherit"
              size="small"
              disabled={startRefresh.isPending}
              onClick={() => startRefresh.mutate(unstartedPocketId)}
            >
              {t("pocketTables.firstRefreshRetry")}
            </Button>
          }
        >
          {t("pocketTables.firstRefreshNotStarted")}
        </Alert>
      )}
      {refreshError && (
        <Alert severity="error" sx={{ mb: 1 }} onClose={() => setRefreshError(null)}>
          {refreshError}
        </Alert>
      )}
      {deleteError && (
        <Alert severity="error" sx={{ mb: 1 }} onClose={() => setDeleteError(null)}>
          {deleteError}
        </Alert>
      )}

      {pockets.isError && (
        <Alert severity="error" sx={{ mb: 1 }} action={<Button color="inherit" onClick={() => void pockets.refetch()}>{t("common.retry")}</Button>}>
          {extractApiError(pockets.error, t("pocketTables.loadFailed"))}
        </Alert>
      )}
      {pockets.isLoading ? (
        <CircularProgress size={20} />
      ) : !pockets.isError && (pockets.data?.length ?? 0) === 0 ? (
        <Typography variant="body2" color="text.secondary">
          {t("pocketTables.emptyMessage")}
        </Typography>
      ) : (
        <Stack spacing={1}>
          {(pockets.data ?? []).map((pocket) => (
            <Card key={pocket.id} variant="outlined">
              <CardContent sx={{ py: 1 }}>
                <Box display="flex" alignItems="center" gap={1}>
                  <Box flexGrow={1}>
                    <Typography variant="body2" fontWeight={600}>
                      {pocket.physical_table_name}
                    </Typography>
                  </Box>

                  <Chip
                    label={pocketStatusLabel(t, pocket.status)}
                    size="small"
                    color={STATUS_COLOR[pocket.status] ?? "default"}
                  />
                  {/* F-005-22: flag a fresh pocket that has not matched since refresh. */}
                  {pocket.status === "fresh" &&
                    matchedSinceRefresh.get(pocket.id) === false && (
                      <Tooltip title={t("pocketTables.noMatchTooltip")}>
                        <Chip
                          label={t("pocketTables.noMatchBadge")}
                          size="small"
                          color="warning"
                          variant="outlined"
                        />
                      </Tooltip>
                    )}
                  <Chip label={t("pocketTables.hitsLabel", { count: pocket.hit_count.toString() })} size="small" variant="outlined" />
                  {pocketViolations[pocket.id] > 0 && (
                    <Tooltip title={t("pocketTables.violationsTooltip", { count: pocketViolations[pocket.id] })}>
                      <Chip
                        label={pocketViolations[pocket.id]}
                        size="small"
                        color="error"
                        variant="outlined"
                      />
                    </Tooltip>
                  )}

                  <Button
                    size="small"
                    startIcon={<EditIcon />}
                    onClick={() => openEdit(pocket)}
                    disabled={!canManagePockets}
                  >
                    {t("common.edit")}
                  </Button>
                  {canManagePockets && <RefreshTriggerButton
                    entityId={pocket.id}
                    modelId={modelId!}
                    projectId={projectId!}
                    entityType="pocket"
                    label={t("pocketTables.rebuildButton")}
                    size="small"
                    variant="text"
                    onResult={(ok, message) => setRefreshError(ok ? null : message)}
                  />}
                  {canDeletePockets && (
                    <Button
                      size="small"
                      startIcon={<DeleteIcon />}
                      onClick={() => void handleDelete(pocket)}
                      disabled={deletePocket.isPending}
                    >
                      {t("common.delete")}
                    </Button>
                  )}
                </Box>

                {pocket.invalidation_reason && (
                  <Typography variant="caption" color="warning.main" display="block">
                    {t("pocketTables.invalidationReason", { reason: pocket.invalidation_reason })}
                  </Typography>
                )}
                {pocket.failure_reason && (
                  <Typography variant="caption" color="error" display="block" mt={0.5}>
                    {formatPocketFailureReason(t, pocket.failure_reason)}
                  </Typography>
                )}

                {pocket.predicates?.length ? (
                  <Box display="flex" flexWrap="wrap" gap={0.5} mt={0.5}>
                    {pocket.predicates.map((p) => {
                      const { value, pattern, like_escape: escape } = p.value_json ?? {};
                      const val = typeof escape === "string" ? pattern : value;
                      const operand = Array.isArray(val)
                        ? `[${val.join(", ")}]`
                        : val === null || val === undefined ? t("common.nullValue") : String(val);
                      const predicateLabel = (
                        <>
                          {p.column_name} {pocketOperatorLabel(t, p.operator)} <bdi>{operand}</bdi>
                          {typeof escape === "string" && ` ESCAPE ${JSON.stringify(escape)}`}
                        </>
                      );
                      return <Chip key={p.id} size="small" variant="outlined" label={predicateLabel} />;
                    })}
                  </Box>
                ) : null}

                <Typography variant="caption" color="text.secondary" display="block" mt={0.5}>
                  {t("pocketTables.lastRefreshLabel")}: {pocket.last_refresh_at ? formatDateTime(pocket.last_refresh_at) : t("pocketTables.neverRefreshed")}
                  <OlderThanModelDataChip
                    refreshedAt={pocket.last_refresh_at}
                    projectId={projectId}
                    modelId={modelId}
                  />
                </Typography>
              </CardContent>
            </Card>
          ))}
        </Stack>
      )}

      <Divider sx={{ my: 3 }} />

      <PocketSuggestionsPanel
        modelId={modelId!}
        onCreate={canManagePockets ? openCreateFromSuggestion : undefined}
      />

      <PocketDrawer
        open={drawerOpen && (drawerMode === "create" || selected !== null)}
        mode={drawerMode}
        projectId={projectId!}
        modelId={modelId!}
        pocket={selected}
        prefillSql={initialSql}
        prefillFactGroupId={initialFactGroupId}
        onClose={() => setDrawerOpen(false)}
        onFirstRefreshNotStarted={(id, message) => {
          setUnstartedPocketId(id);
          setRefreshError(message);
        }}
      />
    </Box>
  );
}

function MetricTile({ label, value }: { label: string; value: string }) {
  return (
    <Box>
      <Typography variant="caption" color="text.secondary" display="block">
        {label}
      </Typography>
      <Typography variant="h6" fontWeight={600}>
        <bdi>{value}</bdi>
      </Typography>
    </Box>
  );
}

function fmtMs(ms: number): string {
  if (ms < 0) return `−${fmtMs(-ms)}`;
  if (ms >= 3_600_000) return `${(ms / 3_600_000).toFixed(1)} h`;
  if (ms >= 60_000) return `${(ms / 60_000).toFixed(1)} min`;
  if (ms >= 1000) return `${(ms / 1000).toFixed(1)} s`;
  return `${Math.round(ms)} ms`;
}

function pocketOperatorLabel(t: TFn, operator: string): string {
  const key = `pocketTables.operator.${operator}`;
  const translated = t(key);
  return translated === key ? humanizeToken(operator) : translated;
}

function pocketSkipReasonLabel(t: TFn, reason: string): string {
  const key = `pocketTables.skipReason.${reason}`;
  const translated = t(key);
  return translated === key ? humanizeToken(reason) : translated;
}

// Bug-6999: pull the backend detail (403 permission, 409 dependency, etc.) so
// the delete failure is shown to the user instead of vanishing.
function extractPocketError(e: unknown): string {
  const err = e as {
    response?: { data?: { detail?: string | { message?: string } } };
    message?: string;
  };
  const detail = err?.response?.data?.detail;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object" && detail.message) return detail.message;
  return err?.message ?? "";
}
