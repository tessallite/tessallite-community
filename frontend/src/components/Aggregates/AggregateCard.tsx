import { useState, useEffect } from "react";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";
import { useQuery } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  Chip,
  Collapse,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import EditIcon from "@mui/icons-material/Edit";
import DeleteIcon from "@mui/icons-material/Delete";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import ExpandLessIcon from "@mui/icons-material/ExpandLess";
import LockIcon from "@mui/icons-material/Lock";
import LockOpenIcon from "@mui/icons-material/LockOpen";
import SaveIcon from "@mui/icons-material/Save";
import { aggregatesApi } from "../../api/client";
import type { AggregateDefinition, AggregateROI } from "../../api/types";
import { ui, statusColor } from "../../theme/tokens";
import OlderThanModelDataChip from "../ModelFreshness/OlderThanModelDataChip";
import { RefreshTriggerButton, RefreshRunHistory } from "../Refresh";
import { savingBaseline } from "../ModelHealth/SavingFigures";
import { cronToLabel } from "../Refresh/FrequencyPicker";

type TFn = (key: string, vars?: Record<string, string>) => string;

/** A saving in the customer's own currency, in the viewer's locale (Bug-12178). */
function formatSaving(value: number): string {
  return value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function friendlyStatus(
  status: string,
  isStale: boolean,
  disabledBySystem: boolean,
  t: TFn,
): { label: string; severity: string } {
  // Disabled because it no longer fits the model: never shown as outdated,
  // because it is not rebuilt while disabled.
  if (disabledBySystem) return { label: t("aggCard.statusDisabled"), severity: "invalid" };
  // The lifecycle status decides the label; is_stale only qualifies an
  // active aggregate.
  switch (status) {
    case "fresh":
      return isStale
        ? { label: t("aggCard.statusOutdated"), severity: "stale" }
        : { label: t("aggCard.statusActive"), severity: "active" };
    case "awaiting_review":
      return { label: t("aggregate.awaitingReview"), severity: "warning" };
    case "disabled":
      return { label: t("aggCard.statusDisabled"), severity: "default" };
    case "invalid":
      return { label: t("aggCard.statusNeedsAttention"), severity: "invalid" };
    case "retired":
      return { label: t("aggCard.statusRetired"), severity: "retired" };
    case "pending":
      return { label: t("aggCard.statusPending"), severity: "warning" };
    // Bug-10507: the rest of the shared status vocabulary
    // (shared/materialization/status.py).
    case "stale":
      return { label: t("aggCard.statusOutdated"), severity: "stale" };
    case "invalidating":
      return { label: t("aggCard.statusRefreshing"), severity: "running" };
    case "failed":
      return { label: t("aggCard.statusFailed"), severity: "failed" };
    default:
      return { label: status, severity: "default" };
  }
}

interface Props {
  agg: AggregateDefinition;
  projectId: string;
  modelId: string;
  violationCount?: number;
  roi?: AggregateROI;
  scheduleCron?: string | null;
  onEdit: () => void;
  onDelete: () => void;
  onPurge?: () => void;
  onProtectedChange?: (value: boolean) => void;
  /** F-026-04: when false, hide every mutation affordance (edit, rebuild,
   *  delete) so a viewer / read-only share link sees an inspect-only card. */
  canEdit?: boolean;
}

export default function AggregateCard({
  agg,
  projectId,
  modelId,
  violationCount = 0,
  roi,
  scheduleCron,
  onEdit,
  onDelete,
  onPurge,
  onProtectedChange,
  canEdit = true,
}: Props) {
  const t = useT();
  const [showHistory, setShowHistory] = useState(false);
  const [feedback, setFeedback] = useState<{ ok: boolean; msg: string } | null>(null);
  const [localProtected, setLocalProtected] = useState(agg.protected);
  useEffect(() => setLocalProtected(agg.protected), [agg.protected, agg.id]);
  const protectedDirty = localProtected !== agg.protected;

  const disabledBySystem = agg.status === "disabled" && Boolean(agg.invalid_reason);
  const heldByModeller = agg.status === "disabled" && !disabledBySystem;
  const status = friendlyStatus(agg.status, agg.is_stale, disabledBySystem, t);
  const colors = statusColor(status.severity);
  // Derived health. Prefer the backend-derived `health` (which is freshness-
  // aware: an active-but-stale/never-refreshed aggregate is unhealthy because
  // the query-router won't route it until rebuilt). Fall back to status + stale
  // for older cached rows: healthy = disabled by the modeller, or
  // active-and-not-stale.
  const health: "healthy" | "unhealthy" =
    agg.health ??
    (heldByModeller || (agg.status === "fresh" && !agg.is_stale)
      ? "healthy"
      : "unhealthy");
  const healthDescription = heldByModeller ? "aggCard.healthHeld"
    : health === "healthy" ? "aggCard.healthHealthy" : "aggCard.healthUnhealthy";
  // F-010-18 — a predictive aggregate whose grain later saw real query traffic
  // gets stamped by the feedback sweep; surface that as a "Validated" badge.
  const isValidatedPredictive =
    agg.creation_reason === "predictive" && Boolean(agg.predictive_validated_at);

  const runsQuery = useQuery({
    queryKey: ["aggregate-runs", projectId, modelId, agg.id],
    queryFn: () => aggregatesApi.getRuns(projectId, modelId, agg.id),
    enabled: showHistory,
  });

  return (
    <Card variant="outlined" data-testid={`aggregate-card-${agg.id}`}>
      <CardContent sx={{ py: 1, "&:last-child": { pb: 1 } }}>
        {/* Row 1: name + status + actions */}
        <Box display="flex" alignItems="center" gap={1}>
          <Typography variant="body2" fontWeight={600} noWrap sx={{ flexGrow: 1 }}>
            {agg.physical_table_name}
          </Typography>
          <OlderThanModelDataChip
            refreshedAt={agg.last_refreshed_at}
            projectId={projectId}
            modelId={modelId}
          />
          {violationCount > 0 && (
            <Tooltip title={t("aggCard.dataIssues", { count: violationCount })}>
              <Chip
                label={violationCount}
                size="small"
                color="error"
                variant="outlined"
                data-testid={`agg-violations-${agg.id}`}
              />
            </Tooltip>
          )}
          {agg.status === "fresh" && roi?.daily_cost_savings?.measured && (
            <Tooltip title={[
              roi.cost_rate_unit === "tb_scanned"
                ? t("aggCard.costFromQueryBytes", { count: roi.daily_cost_savings.measured.matched_runs })
                : t("aggCard.costFromMeasured", { count: roi.daily_cost_savings.measured.matched_runs }),
              t("aggCard.savingPopulation"),
            ].join(" ")}>
              <Chip
                label={t("aggCard.costEstimate", { value: formatSaving(roi.daily_cost_savings.measured.amount) })}
                size="small"
                color={roi.daily_cost_savings.measured.amount > 0 ? "success" : "default"}
                variant="outlined"
              />
            </Tooltip>
          )}
          {agg.status === "fresh" && roi?.daily_cost_savings?.estimated && (
            <Tooltip title={[
              savingBaseline(roi.daily_cost_savings.estimated, t),
              roi.cost_rate_unit === "tb_scanned" ? t("aggCard.queryBytesOnly") : "",
              t("aggCard.savingPopulation"),
            ].filter(Boolean).join(" ")}>
              <Chip
                label={t("aggCard.preBuildCostEstimate", { value: formatSaving(roi.daily_cost_savings.estimated.amount) })}
                size="small"
                variant="outlined"
              />
            </Tooltip>
          )}
          {agg.status === "fresh" && roi?.daily_cost_savings && !roi.daily_cost_savings.measured && !roi.daily_cost_savings.estimated && (
            <Chip label={t("aggCard.costUnknown")} size="small" variant="outlined" />
          )}
          {agg.status === "fresh" && roi && roi.storage_efficiency != null && (
            <Tooltip title={t("aggCard.usageScore", {
              count: roi.hit_count,
              score: String(roi.storage_efficiency),
              hits: String(roi.hit_count),
            })}>
              <Chip
                label={t("aggCard.score", { score: String(roi.storage_efficiency) })}
                size="small"
                color={roi.storage_efficiency >= 1 ? "success" : "default"}
                variant="outlined"
              />
            </Tooltip>
          )}
          {isValidatedPredictive && (
            <Tooltip
              title={t("aggCard.predictiveValidatedTooltip", {
                date: formatDateTime(agg.predictive_validated_at!),
              })}
            >
              <Chip
                label={t("aggCard.predictiveValidated")}
                size="small"
                color="success"
                variant="outlined"
                data-testid={`agg-predictive-validated-${agg.id}`}
                sx={{ fontSize: 10, height: 18 }}
              />
            </Tooltip>
          )}
          <Tooltip title={t(healthDescription)}>
            <Chip
              label={status.label}
              size="small"
              variant="outlined"
              data-testid={`agg-health-${agg.id}`}
              data-health={health}
              aria-label={heldByModeller ? t("aggCard.healthHeld") : `${status.label} (${health})`}
              sx={{
                color: colors.fg,
                borderColor: colors.fg,
                bgcolor: colors.bg,
                fontWeight: 600,
                fontSize: 10,
                height: 20,
              }}
            />
          </Tooltip>
          {canEdit && (
          <Tooltip title={t("aggCard.editTooltip")}>
            <IconButton size="small" onClick={onEdit} data-testid={`agg-edit-${agg.id}`}>
              <EditIcon fontSize="small" />
            </IconButton>
          </Tooltip>
          )}
        </Box>

        {/* Row 2: grain + measures */}
        <Typography variant="caption" color="text.secondary" display="block" mt={0.25}>
          {t("aggCard.groupedBy", { grain: agg.grain.join(", ") })}
        </Typography>
        {agg.measure_names && agg.measure_names.length > 0 && (
          <Typography variant="caption" color="text.secondary" display="block">
            {t("aggCard.measures", { names: agg.measure_names.join(", ") })}
          </Typography>
        )}

        <Typography variant="caption" color="text.secondary" display="block">
          {t("aggCard.sourceRows", { count: agg.source_row_count == null
            ? t("aggCard.countUnavailable") : agg.source_row_count.toLocaleString() })}
        </Typography>
        <Typography variant="caption" color="text.secondary" display="block">
          {t("aggCard.storedRows", { count: agg.agg_row_count == null
            ? t("aggCard.countUnavailable") : agg.agg_row_count.toLocaleString() })}
        </Typography>
        <Typography variant="caption" color="text.secondary" display="block">
          {t("aggCard.storedSourceRatio", { ratio:
            agg.source_row_count != null && agg.source_row_count > 0 && agg.agg_row_count != null
              ? (agg.agg_row_count / agg.source_row_count).toLocaleString(undefined, {
                style: "percent", maximumFractionDigits: 3,
              }) : t("aggCard.countUnavailable") })}
        </Typography>

        {/* Row 3: schedule info */}
        {scheduleCron !== undefined && (
          <Typography variant="caption" color="text.secondary" display="block">
            {t("aggCard.rebuilds", { schedule: cronToLabel(scheduleCron, t) })}
          </Typography>
        )}

        {/* Invalid state */}
        {(agg.status === "invalid" || disabledBySystem) && agg.invalid_reason && (
          <Box
            sx={{
              mt: 1,
              p: 1,
              borderRadius: 1,
              bgcolor: ui.redBg,
              border: "1px solid",
              borderColor: "error.light",
            }}
          >
            <Typography variant="caption" fontWeight={600} color="error.main" display="block">
              {agg.invalid_reason}
            </Typography>
            <Typography variant="caption" color="text.secondary" display="block" mt={0.25}>
              {disabledBySystem ? t("aggCard.hintDisabledBySystem") : t("aggCard.hintDefault")}
            </Typography>
          </Box>
        )}

        {/* Bug-13269: keys the router can never match */}
        {(agg.unresolved_grain_keys?.length ?? 0) > 0 && (
          <Box
            sx={{
              mt: 1,
              p: 1,
              borderRadius: 1,
              border: "1px solid",
              borderColor: "warning.light",
            }}
          >
            <Typography variant="caption" color="warning.main" display="block">
              {t("aggCard.unresolvedGrainKeys", { keys: agg.unresolved_grain_keys!.join(", ") })}
            </Typography>
          </Box>
        )}

        {/* Protected toggle */}
        {canEdit && (
          <Stack direction="row" spacing={0.5} mt={0.75} alignItems="center">
            <Tooltip title={localProtected ? t("aggCard.protectedOn") : t("aggCard.protectedOff")}>
              <IconButton
                size="small"
                onClick={() => setLocalProtected(v => !v)}
                data-testid={`agg-protected-toggle-${agg.id}`}
                sx={{ color: localProtected ? "primary.main" : "text.secondary" }}
              >
                {localProtected ? <LockIcon fontSize="small" /> : <LockOpenIcon fontSize="small" />}
              </IconButton>
            </Tooltip>
            <Typography variant="caption" color={localProtected ? "primary.main" : "text.secondary"}>
              {localProtected ? t("aggCard.protected") : t("aggCard.unprotected")}
            </Typography>
            {protectedDirty && onProtectedChange && (
              <Button
                size="small"
                variant="contained"
                startIcon={<SaveIcon />}
                onClick={() => { onProtectedChange(localProtected); }}
                data-testid={`agg-protected-save-${agg.id}`}
                sx={{ ml: 1, textTransform: "none", fontSize: 11, py: 0.25 }}
              >
                {t("aggCard.saveProtected")}
              </Button>
            )}
          </Stack>
        )}

        {/* Action buttons */}
        <Stack direction="row" spacing={0.5} mt={1} alignItems="center">
          {canEdit && agg.status !== "retired" && agg.status !== "awaiting_review" && (
            <RefreshTriggerButton
              entityId={agg.id}
              modelId={modelId}
              projectId={projectId}
              entityType="aggregate"
              mode="full"
              label={t("aggCard.rebuildNow")}
              size="small"
              variant="outlined"
              onResult={(ok, msg) => setFeedback({ ok, msg })}
            />
          )}
          <Button
            size="small"
            onClick={() => setShowHistory(!showHistory)}
            endIcon={showHistory ? <ExpandLessIcon /> : <ExpandMoreIcon />}
            data-testid={`agg-history-toggle-${agg.id}`}
          >
            {t("aggCard.history")}
          </Button>
          {canEdit && onPurge && agg.status === "retired" && (
            <Button
              size="small"
              color="error"
              variant="outlined"
              onClick={onPurge}
              data-testid={`agg-purge-${agg.id}`}
            >
              {t("aggCard.purge")}
            </Button>
          )}
          <Box flexGrow={1} />
          {canEdit && (
          <Tooltip title={t("aggCard.deleteTooltip")}>
            <IconButton size="small" onClick={onDelete} data-testid={`agg-delete-${agg.id}`}>
              <DeleteIcon fontSize="small" />
            </IconButton>
          </Tooltip>
          )}
        </Stack>

        {/* Feedback */}
        {feedback && (
          <Alert
            severity={feedback.ok ? "success" : "warning"}
            sx={{ mt: 0.75 }}
            onClose={() => setFeedback(null)}
          >
            {feedback.msg}
          </Alert>
        )}

        {/* Collapsible run history */}
        <Collapse in={showHistory}>
          <Box sx={{ mt: 1 }}>
            {runsQuery.isLoading ? (
              <Typography variant="caption" color="text.secondary">{t("aggCard.loading")}</Typography>
            ) : (
              <RefreshRunHistory runs={runsQuery.data ?? []} limit={5} />
            )}
          </Box>
        </Collapse>
      </CardContent>
    </Card>
  );
}
