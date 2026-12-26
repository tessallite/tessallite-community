import { useState } from "react";
import { useT } from "../../i18n";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Divider,
  Stack,
  Typography,
} from "@mui/material";
import UndoIcon from "@mui/icons-material/Undo";
import RestartAltIcon from "@mui/icons-material/RestartAlt";
import {
  countDiffChanges,
  usePendingChanges,
  versionsApi,
} from "../../api/versionsApi";
import { useConfirm } from "../Confirm";
import { DiffBody, useDiffCategoryLabels } from "./VersionDiffPanel";
import { restoreModelDraft } from "./modelCacheInvalidation";
import { extractApiError } from "../../utils/extractApiError";

type Props = {
  projectId: string;
  modelId: string;
  /** Whether the caller may author the model (editor role AND not a read-only
   *  share link — the same signal that gates Save). Gates both discards,
   *  which POST /discard-draft (require_role("modeler")). Bug-9387: without
   *  this gate a sub-modeler saw an actionable button that 403s on click. */
  canModel: boolean;
};

/**
 * PendingChangesPanel — G-013-01 (Bug-9171). Surfaces the two pending change
 * sets a modeller must be able to SEE and ACT on:
 *
 *   - Unsaved edits: the in-editor draft vs the last SAVED version.
 *   - Saved but not deployed: the last saved version vs the DEPLOYED snapshot.
 *
 * Each set is reviewable inline (the same diff renderer the version A/B diff
 * uses) and discardable:
 *
 *   - "Discard unsaved edits" resets the draft to the last saved version
 *     (POST /discard-draft). Offered only while nothing is deployed, because
 *     the service refuses it for a deployed model.
 *   - "Discard to deployed version" restores the draft from the deployed
 *     version (POST /discard-draft with to="deployed"), discarding unsaved AND
 *     saved-but-undeployed draft changes. Every saved version is kept, the
 *     deploy pointer does not move and what the gateway serves does not change.
 *
 * Both are draft-only, audited modeller actions gated on {@link Props.canModel}.
 */
export default function PendingChangesPanel({
  projectId,
  modelId,
  canModel,
}: Props) {
  const t = useT();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const labels = useDiffCategoryLabels();

  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [showUnsaved, setShowUnsaved] = useState(false);
  const [showSaved, setShowSaved] = useState(false);

  const pending = usePendingChanges(projectId, modelId, true);

  const discardMut = useMutation({
    mutationFn: ({ to, version }: { to: "saved" | "deployed"; version: number }) =>
      restoreModelDraft(qc, projectId, modelId, () =>
        versionsApi.discardDraft(projectId, modelId, to, version)),
    onSuccess: (data) => {
      setError(null);
      setNote([data?.join_types_note, ...(data?.restore_warnings ?? [])].filter(Boolean).join(" ") || null);
    },
    onError: (e: unknown) => {
      setError(
        t("pendingChanges.discardFailed", {
          error: extractApiError(e, "") || t("errors.requestFailed"),
        }),
      );
      // The versions shown may be the reason for the refusal.
      void qc.invalidateQueries({ queryKey: ["pending-changes", projectId, modelId] });
    },
  });

  async function handleDiscardUnsaved(baseVersion: number) {
    const ok = await confirm({
      title: t("pendingChanges.discardUnsavedTitle"),
      message: t("pendingChanges.discardUnsavedMessage", { n: String(baseVersion) }),
      confirmLabel: t("pendingChanges.discardUnsavedConfirm"),
      destructive: true,
    });
    if (ok) discardMut.mutate({ to: "saved", version: baseVersion });
  }

  async function handleDiscardToDeployed(deployedVersion: number) {
    const ok = await confirm({
      mode: "typed-name",
      title: t("pendingChanges.discardToDeployedTitle", { n: String(deployedVersion) }),
      message: (
        <span>{t("pendingChanges.discardToDeployedMessage", { n: String(deployedVersion) })}</span>
      ),
      confirmText: t("pendingChanges.discardToDeployedConfirmText"),
      confirmLabel: t("pendingChanges.discardToDeployedConfirm"),
    });
    if (ok) discardMut.mutate({ to: "deployed", version: deployedVersion });
  }

  if (pending.isLoading) {
    return (
      <Box sx={{ p: 4, textAlign: "center" }}>
        <CircularProgress size={24} />
      </Box>
    );
  }
  if (pending.isError || !pending.data) {
    const message = (pending.error as { response?: { status?: number } } | null)?.response?.status === 409
      ? extractApiError(pending.error, t("pendingChanges.loadFailed"))
      : t("pendingChanges.loadFailed");
    return (
      <Typography variant="body2" color="error.main" sx={{ py: 2 }}>
        {message}
      </Typography>
    );
  }

  const { unsaved, saved_undeployed } = pending.data;
  const unsavedDiff = unsaved.base_version_unavailable ? null : unsaved.diff;
  const unsavedCount = unsavedDiff === null ? null : countDiffChanges(unsavedDiff);
  const hasUnsavedChanges = unsavedCount !== null && unsavedCount > 0;
  const savedCount = countDiffChanges(saved_undeployed.diff);
  const busy = discardMut.isPending;
  const deployedVersion = saved_undeployed.deployed_version;
  const baseVersion = unsaved.base_version;
  const canDiscardToSaved = canModel && deployedVersion === null &&
    baseVersion !== null && !unsaved.base_version_unavailable &&
    (hasUnsavedChanges || unsaved.diff === null);
  const canDiscardToDeployed = canModel && deployedVersion !== null &&
    (savedCount > 0 || hasUnsavedChanges || unsaved.diff === null);
  const nothingPending = unsavedCount === 0 && savedCount === 0;

  return (
    <Box>
      {error && (
        <Alert severity="error" sx={{ mb: 2 }} onClose={() => setError(null)}>
          {error}
        </Alert>
      )}
      {note && (
        <Alert severity="success" sx={{ mb: 2 }} onClose={() => setNote(null)}>
          {note}
        </Alert>
      )}

      {nothingPending && (
        <Typography color="text.secondary" sx={{ py: 3, textAlign: "center" }}>
          {t("pendingChanges.noPending")}
        </Typography>
      )}

      {/* -------- Unsaved edits: draft vs last saved -------- */}
      <Box mb={3}>
        <Stack direction="row" alignItems="center" spacing={1} flexWrap="wrap">
          <Typography variant="subtitle2" fontWeight={700}>
            {t("pendingChanges.unsavedTitle")}
          </Typography>
          {unsaved.base_version != null && !unsaved.base_version_unavailable && (
            <Typography variant="caption" color="text.secondary">
              {t("pendingChanges.baseSaved", { n: String(unsaved.base_version) })}
            </Typography>
          )}
          {unsavedCount !== null && (
            <Chip
              size="small"
              label={
                t("versionDiff.changes", { count: unsavedCount })
              }
            />
          )}
        </Stack>

        {baseVersion === null && unsavedCount !== null && (
          <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
            {t("pendingChanges.neverSaved")}
          </Typography>
        )}
        {unsaved.base_version_unavailable && (
          <Alert severity="warning" sx={{ mt: 1 }}>
            {t("pendingChanges.baseUnavailable")}
          </Alert>
        )}
        {unsaved.draft_error && (
          <Alert severity="error" sx={{ mt: 1 }}>
            {t("pendingChanges.draftComparisonUnavailable", { reason: unsaved.draft_error })}
          </Alert>
        )}

        {(hasUnsavedChanges || canDiscardToSaved) && (
          <Stack direction="row" spacing={1} sx={{ mt: 1 }} flexWrap="wrap">
            {hasUnsavedChanges && (
              <Button size="small" onClick={() => setShowUnsaved((v) => !v)}>
                {showUnsaved
                  ? t("pendingChanges.hideChanges")
                  : t("pendingChanges.reviewChanges")}
              </Button>
            )}
            {canDiscardToSaved && (
              <Button
                size="small"
                color="warning"
                variant="outlined"
                startIcon={<UndoIcon />}
                disabled={busy}
                onClick={() => handleDiscardUnsaved(baseVersion)}
              >
                {t("pendingChanges.discardUnsaved")}
              </Button>
            )}
          </Stack>
        )}
        {!canModel && hasUnsavedChanges && (
          <Typography variant="caption" color="text.secondary" sx={{ display: "block", mt: 0.5 }}>
            {t("pendingChanges.readOnlyHint")}
          </Typography>
        )}
        {showUnsaved && unsavedDiff !== null && (
          <Box sx={{ mt: 1 }}>
            <DiffBody diff={unsavedDiff} labels={labels} />
          </Box>
        )}
      </Box>

      <Divider sx={{ mb: 3 }} />

      {/* -------- Saved but not deployed: last saved vs deployed -------- */}
      <Box>
        <Stack direction="row" alignItems="center" spacing={1} flexWrap="wrap">
          <Typography variant="subtitle2" fontWeight={700}>
            {t("pendingChanges.savedUndeployedTitle")}
          </Typography>
          {saved_undeployed.deployed_version != null && (
            <Typography variant="caption" color="text.secondary">
              {t("pendingChanges.baseDeployed", {
                n: String(saved_undeployed.deployed_version),
              })}
            </Typography>
          )}
          <Chip
            size="small"
            label={
              t("versionDiff.changes", { count: savedCount })
            }
          />
        </Stack>

        {saved_undeployed.deployed_version == null && (
          <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
            {t("pendingChanges.nothingDeployed")}
          </Typography>
        )}

        {(savedCount > 0 || canDiscardToDeployed) && (
          <Stack direction="row" spacing={1} sx={{ mt: 1 }} flexWrap="wrap">
            {savedCount > 0 && (
              <Button size="small" onClick={() => setShowSaved((v) => !v)}>
                {showSaved
                  ? t("pendingChanges.hideChanges")
                  : t("pendingChanges.reviewChanges")}
              </Button>
            )}
            {canDiscardToDeployed && (
              <Button
                size="small"
                color="warning"
                variant="outlined"
                startIcon={<RestartAltIcon />}
                disabled={busy}
                onClick={() => handleDiscardToDeployed(deployedVersion)}
              >
                {t("pendingChanges.discardToDeployed")}
              </Button>
            )}
          </Stack>
        )}
        {canDiscardToDeployed && (
          <Typography variant="caption" color="text.secondary" sx={{ display: "block", mt: 0.5 }}>
            {t("pendingChanges.discardToDeployedHint")}
          </Typography>
        )}
        {showSaved && (
          <Box sx={{ mt: 1 }}>
            <DiffBody diff={saved_undeployed.diff} labels={labels} />
          </Box>
        )}
      </Box>
    </Box>
  );
}
