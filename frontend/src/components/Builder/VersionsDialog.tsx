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
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Tabs,
  Typography,
} from "@mui/material";
import CheckCircleIcon from "@mui/icons-material/CheckCircle";
import {
  parseDeployRefusalError,
  versionsApi,
  type DeployRefusalDetail,
} from "../../api/versionsApi";
import JoinPopulationBlockedNotice, {
  type DeployRefusalPanel,
} from "../Deploy/JoinPopulationBlockedNotice";
import { useModel } from "../../api/hooks";
import { isTenantAdmin } from "../../auth/currentUser";
import { useCanAuthorModel } from "../../auth/useCanAuthorModel";
import { useConfirm } from "../Confirm";
import { useModelEditorStore } from "../../store/useModelEditorStore";
import VersionDiffPanel from "./VersionDiffPanel";
import PendingChangesPanel from "./PendingChangesPanel";
import GitTimeline from "./GitTimeline";
import { restoreModelDraft } from "./modelCacheInvalidation";
import { extractApiError } from "../../utils/extractApiError";
import { restoreEffects, revertOutcomeNote } from "./revertOutcome";

type Props = {
  open: boolean;
  onClose: () => void;
  projectId: string;
  modelId: string;
  onOpenPanel?: (panel: DeployRefusalPanel) => void;
};

/**
 * Lists every saved version for the model, with Deploy + Revert actions.
 * Deploy points the runtime at the chosen version (modeler+). Revert appends a
 * new version equal to the chosen one's definition and makes it current
 * (Bug-7906: no version is deleted; history is preserved and the revert is
 * itself revertible); typed-name confirm, admin-only (Bug-7616), matching
 * versions.py require_role("admin"). Deploy/Revert failures surface an inline
 * error instead of failing silently.
 */
export default function VersionsDialog({
  open,
  onClose,
  projectId,
  modelId,
  onOpenPanel,
}: Props) {
  const t = useT();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const markDeployed = useModelEditorStore((s) => s.markDeployed);
  const [activeTab, setActiveTab] = useState<
    "history" | "pending" | "diff" | "timeline"
  >("history");
  // Bug-7616: a Deploy/Revert failure must be shown, not swallowed.
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionRefusal, setActionRefusal] =
    useState<DeployRefusalDetail | null>(null);
  // F-013-04: the backend returns a governance-preserved note on revert
  // (personas / RLS / data-tags are NOT rolled back). It was typed but never
  // rendered, so an admin believed security had been reverted. Surface it.
  const [revertNote, setRevertNote] = useState<string | null>(null);
  // Revert requires project `admin` on the backend (versions.py
  // require_role("admin")). G-013-02: that gate admits a PROJECT-scoped admin
  // binding, not only a tenant/system admin, so gating on isTenantAdmin() alone
  // hid the button from a project admin who CAN revert via the API. Use the
  // server-derived caller_can_admin (same binding precedence as the route),
  // falling back to isTenantAdmin() for list/absent responses. Backend stays
  // authoritative.
  const model = useModel(projectId, modelId);
  const canRevert = isTenantAdmin() || model.data?.caller_can_admin === true;
  // Bug-9387: discard-unsaved POSTs /discard-draft (require_role("modeler"));
  // gate it on the same authoring capability that gates Save — the builder
  // store's readOnly flag, which ModelBuilder derives from the share-link
  // parameter AND the server's per-model caller_can_author.
  const canModel = useCanAuthorModel();
  const canReadDefinition = model.data?.caller_can_author === true;
  const visibleTab = canReadDefinition ? activeTab : "history";

  const versions = useQuery({
    queryKey: ["versions", projectId, modelId],
    queryFn: () => versionsApi.list(projectId, modelId),
    enabled: open,
  });

  function showPublicationError(error: unknown, action: "deploy" | "revert") {
    const refusal = parseDeployRefusalError(error);
    setActionRefusal(refusal);
    setRevertNote(null);
    setActionError(refusal ? null : t(
      action === "deploy" ? "versions.deployFailed" : "versions.revertFailed",
      { error: extractApiError(error, "") || t("errors.requestFailed") },
    ));
  }

  const deployMut = useMutation({
    mutationFn: (versionId: string) =>
      versionsApi.deploy(projectId, modelId, versionId),
    onSuccess: (data) => {
      setActionError(null);
      setActionRefusal(null);
      // Deploying a saved version moves only the deploy pointer: the draft and
      // any unsaved edits in it stay as they are, and stay marked unsaved.
      markDeployed(modelId, {
        deployedVersion:
          versions.data?.find((v) => v.id === data.deployed_version_id)
            ?.version_number ?? null,
        lastDeployedAt: data.last_deployed_at,
      });
      qc.invalidateQueries({ queryKey: ["versions", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["models", projectId] });
      qc.invalidateQueries({ queryKey: ["pending-changes", projectId, modelId] });
    },
    onError: (error) => {
      qc.invalidateQueries({ queryKey: ["models", projectId] });
      qc.invalidateQueries({ queryKey: ["versions", projectId, modelId] });
      showPublicationError(error, "deploy");
    },
  });

  const retryGitMut = useMutation({
    mutationFn: (args: { versionId: string; operation: "save" | "deploy" }) =>
      versionsApi.retryGitSync(projectId, modelId, args.versionId, args.operation),
    onSuccess: () => {
      setActionError(null);
      qc.invalidateQueries({ queryKey: ["versions", projectId, modelId] });
    },
    // Bug-10531: keep the backend reason (e.g. retry limit reached) visible.
    onError: (e: unknown) => {
      const reason = extractApiError(e, "");
      setActionError(
        reason ? t("versions.gitRetryFailedReason", { error: reason }) : t("versions.gitRetryFailed"),
      );
    },
  });

  const revertMut = useMutation({
    mutationFn: (args: { versionId: string; confirm: string }) =>
      restoreModelDraft(qc, projectId, modelId, () =>
        versionsApi.revert(projectId, modelId, args.versionId, args.confirm)),
    onSuccess: (data) => {
      setActionError(null);
      setActionRefusal(null);
      // Revert also creates a save. The restore owner already refreshed details.
      qc.invalidateQueries({ queryKey: ["models", projectId], exact: true });
      setRevertNote(revertOutcomeNote(t, data));
    },
    onError: (error) => showPublicationError(error, "revert"),
  });
  const publicationPending = deployMut.isPending || revertMut.isPending;

  async function handleDeploy(versionId: string, n: number) {
    const ok = await confirm({
      title: t("versions.deployTitle"),
      message: t("versions.deployMessage", { n: String(n) }),
      confirmLabel: t("versions.deployConfirm", { n: String(n) }),
      destructive: false,
    });
    if (ok) deployMut.mutate(versionId);
  }

  async function handleRevert(versionId: string, n: number) {
    // Bug-6201 / F-013-01: the localized `versions.revertConfirmText` phrase is
    // typed-name UI friction ONLY — ConfirmDialog validates the typed text on
    // the client. The value SENT to the backend must be the language-neutral
    // version ID, which versions.py accepts alongside the legacy English
    // "revert to v{N}" phrase. The backend does NOT know any translated phrase,
    // so sending `confirmPhrase` 400s on every non-English locale (7 of 8
    // shipped). Sending `versionId` keeps revert usable in every locale.
    const confirmPhrase = t("versions.revertConfirmText", { n: String(n) });
    // A revert of a deployed model deploys the restored version at once.
    const deployed = (versions.data ?? []).some((v) => v.is_deployed);
    const ok = await confirm({
      mode: "typed-name",
      title: t("versions.revertTitle", { n: String(n) }),
      message: (
        <span>
          {t("versions.revertMessage", { n: String(n) })}{" "}
          {t(deployed ? "versions.revertDeployedEffect" : "versions.revertUndeployedEffect")}{" "}
          {restoreEffects(t, deployed)}
        </span>
      ),
      confirmText: confirmPhrase,
      confirmLabel: t("versions.revertConfirm", { n: String(n) }),
    });
    if (ok) revertMut.mutate({ versionId, confirm: versionId });
  }

  // Keep history in numeric version order, regardless of deployment status.
  const sortedVersions = useMemo(
    () => [...(versions.data ?? [])].sort(
      (a, b) => b.version_number - a.version_number,
    ),
    [versions.data],
  );

  return (
    <Dialog open={open} onClose={onClose} maxWidth="md" fullWidth>
      <DialogTitle>{t("versions.title")}</DialogTitle>
      <Box sx={{ borderBottom: 1, borderColor: "divider", px: 3 }}>
        <Tabs
          value={visibleTab}
          onChange={(_, v) => setActiveTab(v)}
          textColor="primary"
          indicatorColor="primary"
        >
          <Tab label={t("versions.historyTab")} value="history" />
          {canReadDefinition && <Tab label={t("versions.pendingTab")} value="pending" />}
          {canReadDefinition && (
            <Tab label={t("versions.diffTab")} value="diff" disabled={!versions.data || versions.data.length < 2} />
          )}
          {canReadDefinition && <Tab label={t("versions.timelineTab")} value="timeline" />}
        </Tabs>
      </Box>
      <DialogContent>
        {actionError && (
          <Alert severity="error" sx={{ mb: 2 }} onClose={() => setActionError(null)}>
            {actionError}
          </Alert>
        )}
        {actionRefusal && (
          <JoinPopulationBlockedNotice
            detail={actionRefusal}
            onClose={() => setActionRefusal(null)}
            onOpenPanel={onOpenPanel}
          />
        )}
        {revertNote && (
          <Alert severity="success" sx={{ mb: 2 }} onClose={() => setRevertNote(null)}>
            {revertNote}
          </Alert>
        )}
        {visibleTab === "history" && versions.isLoading && (
          <Box sx={{ p: 4, textAlign: "center" }}>
            <CircularProgress size={24} />
          </Box>
        )}
        {visibleTab === "history" && versions.data && versions.data.length === 0 && (
          <Typography color="text.secondary" sx={{ py: 4, textAlign: "center" }}>
            {t("versions.noVersions")}
          </Typography>
        )}
        {visibleTab === "pending" && (
          <PendingChangesPanel
            projectId={projectId}
            modelId={modelId}
            canModel={canModel}
          />
        )}
        {visibleTab === "diff" && versions.data && (
          <VersionDiffPanel
            projectId={projectId}
            modelId={modelId}
            versions={versions.data}
          />
        )}
        {visibleTab === "timeline" && (
          <GitTimeline projectId={projectId} modelId={modelId} />
        )}
        {visibleTab === "history" && sortedVersions.length > 0 && (
          <TableContainer sx={{ overflowX: "auto" }}>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>{t("versions.version")}</TableCell>
                  <TableCell>{t("versions.created")}</TableCell>
                  <TableCell sx={{ display: { xs: "none", md: "table-cell" } }}>
                    {t("versions.by")}
                  </TableCell>
                  {canReadDefinition && <TableCell>{t("versions.summary")}</TableCell>}
                  <TableCell>{t("versions.deployed")}</TableCell>
                  <TableCell>{t("versions.gitStatus")}</TableCell>
                  {/* Bug-10007: keep the action column inside the visible
                      dialog while the descriptive columns scroll beneath it.
                      Without this, long summaries pushed Deploy/Revert beyond
                      the right edge at a normal demo viewport. */}
                  <TableCell
                    align="right"
                    data-testid="version-actions-header"
                    sx={{
                      position: "sticky",
                      right: 0,
                      zIndex: 3,
                      minWidth: 148,
                      whiteSpace: "nowrap",
                      bgcolor: "background.paper",
                      boxShadow: "-8px 0 8px -8px rgba(0, 0, 0, 0.35)",
                    }}
                  >
                    {t("versions.actions")}
                  </TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {sortedVersions.map((v) => (
                  <TableRow key={v.id} hover>
                    <TableCell>
                      <strong>v{v.version_number}</strong>
                    </TableCell>
                    <TableCell>{formatDateTime(v.created_at)}</TableCell>
                    <TableCell sx={{ display: { xs: "none", md: "table-cell" } }}>
                      <Typography variant="body2" sx={{ fontFamily: "monospace" }}>
                        {v.created_by}
                      </Typography>
                    </TableCell>
                    {canReadDefinition && (
                      <TableCell>
                        <Typography variant="body2" color="text.secondary">
                          {v.summary || t("common.na")}
                        </Typography>
                      </TableCell>
                    )}
                    <TableCell>
                      {/* Bug-7906: a revert leaves NEWER versions in this
                          table while an older one is live, and "Deployed"
                          reads as "was deployed at some point". Name what the
                          gateway is serving right now instead. The star is the
                          favourite mark elsewhere in the product. */}
                      {v.is_deployed && (
                        <Chip
                          icon={<CheckCircleIcon />}
                          label={t("versions.currentlyServing")}
                          color="success"
                          size="small"
                        />
                      )}
                    </TableCell>
                    <TableCell>
                      {v.git_save_status && (
                        <Stack spacing={0.5}>
                          <Typography variant="caption">
                            {t("versions.gitSave")}: {t(`versions.gitOutcome.${v.git_save_status}`)}
                            {v.git_save_error ? ` (${t(`versions.gitError.${v.git_save_error}`)})` : ""}
                          </Typography>
                          {v.is_deployed && v.git_deploy_status && (
                            <Typography variant="caption">
                              {t("versions.gitDeploy")}: {t(`versions.gitOutcome.${v.git_deploy_status}`)}
                              {v.git_deploy_error ? ` (${t(`versions.gitError.${v.git_deploy_error}`)})` : ""}
                            </Typography>
                          )}
                          {canModel && v.git_save_status !== "success" && v.git_sync_attempt_limit != null &&
                            (v.git_save_attempts ?? 0) < v.git_sync_attempt_limit && !v.snapshot_unavailable && (
                            <Button size="small" onClick={() => retryGitMut.mutate({ versionId: v.id, operation: "save" })} disabled={retryGitMut.isPending}>
                              {t("versions.retryGitSave")}
                            </Button>
                          )}
                          {v.git_save_status !== "success" && v.git_sync_attempt_limit != null &&
                            (v.git_save_attempts ?? 0) >= v.git_sync_attempt_limit && (
                            <Typography variant="caption">{t("versions.gitRetryLimit")}</Typography>
                          )}
                          {canModel && v.is_deployed && v.git_save_status === "success" && v.git_deploy_status !== "success" &&
                            v.git_sync_attempt_limit != null && (v.git_deploy_attempts ?? 0) < v.git_sync_attempt_limit && !v.snapshot_unavailable && (
                            <Button size="small" onClick={() => retryGitMut.mutate({ versionId: v.id, operation: "deploy" })} disabled={retryGitMut.isPending}>
                              {t("versions.retryGitDeploy")}
                            </Button>
                          )}
                          {v.is_deployed && v.git_save_status === "success" && v.git_deploy_status !== "success" &&
                            v.git_sync_attempt_limit != null && (v.git_deploy_attempts ?? 0) >= v.git_sync_attempt_limit && (
                            <Typography variant="caption">{t("versions.gitRetryLimit")}</Typography>
                          )}
                        </Stack>
                      )}
                    </TableCell>
                    <TableCell
                      align="right"
                      data-testid="version-actions-cell"
                      sx={{
                        position: "sticky",
                        right: 0,
                        zIndex: 2,
                        minWidth: 148,
                        whiteSpace: "nowrap",
                        bgcolor: "background.paper",
                        boxShadow: "-8px 0 8px -8px rgba(0, 0, 0, 0.35)",
                      }}
                    >
                      <Stack direction="row" spacing={1} justifyContent="flex-end">
                        {/* Bug-6295: an imported placeholder version has no
                            usable snapshot. It cannot be deployed or reverted to
                            (the backend rejects both), so offer neither action
                            and label it instead. */}
                        {v.snapshot_unavailable ? (
                          <Typography variant="caption" color="text.secondary">
                            {t("versions.snapshotUnavailable")}
                          </Typography>
                        ) : (
                          <>
                            {canReadDefinition && canModel && !v.is_deployed && (
                              <Button
                                size="small"
                                variant="outlined"
                                onClick={() => handleDeploy(v.id, v.version_number)}
                                disabled={publicationPending}
                              >
                                {t("versions.deployButton")}
                              </Button>
                            )}
                            {canRevert && (
                              <Button
                                size="small"
                                variant="outlined"
                                onClick={() => handleRevert(v.id, v.version_number)}
                                disabled={publicationPending}
                              >
                                {t("versions.revertButton")}
                              </Button>
                            )}
                          </>
                        )}
                      </Stack>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>{t("versions.close")}</Button>
      </DialogActions>
    </Dialog>
  );
}
