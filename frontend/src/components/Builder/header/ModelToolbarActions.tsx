import { useEffect, useRef, useState, type ReactNode } from "react";
import { useNavigate } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Box, Button, ButtonBase, Chip, IconButton, Tooltip, Typography } from "@mui/material";
import SaveOutlinedIcon from "@mui/icons-material/SaveOutlined";
import PublishOutlinedIcon from "@mui/icons-material/PublishOutlined";
import StopCircleIcon from "@mui/icons-material/StopCircleOutlined";
import EditOutlinedIcon from "@mui/icons-material/EditOutlined";
import ErrorOutlineIcon from "@mui/icons-material/ErrorOutline";
import WarningAmberIcon from "@mui/icons-material/WarningAmber";
import { safeLocalGet } from "../../../utils/safeLocalStorage";
import { useT } from "../../../i18n";
import { formatDateTime } from "../../../i18n/dates";
import { useBuilderStore } from "../../../store/builderStore";
import { draftDeployBlock, hasNewerSavedVersion, useModelEditorStore } from "../../../store/useModelEditorStore";
import { useConfirm } from "../../Confirm";
import VersionsDialog from "../VersionsDialog";
import SaveVersionDialog from "../SaveVersionDialog";
import JoinPopulationBlockedNotice from "../../Deploy/JoinPopulationBlockedNotice";
import ModelImportExportDialog from "../../importExport/ModelImportExportDialog";
import {
  parseDeployRefusalError,
  versionsApi,
  type DeployRefusalDetail,
  type VersionItem,
} from "../../../api/versionsApi";
import { extractApiError } from "../../../utils/extractApiError";
import { adaptiveGold, palette, ui } from "../../../theme/tokens";
import { validationCounts } from "../validationCounts";
import { REQUEST_DEPLOY_EVENT } from "../ModelSetupChecklist";

type SavedVersion = Pick<VersionItem, "id" | "version_number">;

/** Dialog openers handed to the header for its Versions / Import-Export entries. */
export interface ToolbarDialogActions {
  openVersions: () => void;
  /** Null in read-only mode: import mutates the model (F-026-04). */
  openImportExport: (() => void) | null;
}

// ---------------------------------------------------------------------------
// Toolbar actions: model status group, Save, Deploy/Undeploy and the dialogs
// they own (Versions, Save, Import/Export). The header places the remaining
// controls through `renderRest`, so the Versions and Import/Export entries can
// sit in the full header row or in the compact header's More menu while the
// dialogs stay here.
// ---------------------------------------------------------------------------

export function ModelToolbarActions({
  projectId,
  projectSlug,
  modelId,
  isDeployed,
  lastDeployedAt,
  readOnly = false,
  variant = "full",
  renderRest,
}: {
  projectId: string;
  projectSlug: string;
  modelId: string;
  isDeployed: boolean;
  lastDeployedAt?: string | null;
  readOnly?: boolean;
  variant?: "full" | "compact";
  renderRest?: (actions: ToolbarDialogActions) => ReactNode;
}) {
  const navigate = useNavigate();
  const tenantSlug = safeLocalGet("tenant_id", "");
  const qc = useQueryClient();
  const confirm = useConfirm();
  const t = useT();
  const comparisonIssue = useModelEditorStore((s) => s.comparisonIssue);
  const deployBlock = useModelEditorStore(draftDeployBlock);
  const lastSavedVersion = useModelEditorStore((s) => s.lastSavedVersion);
  const deployedVersion = useModelEditorStore((s) => s.deployedVersion);
  const markClean = useModelEditorStore((s) => s.markClean);
  const markDeployed = useModelEditorStore((s) => s.markDeployed);
  const setGlobalMessage = useBuilderStore((s) => s.setGlobalMessage);
  const openPanel = useBuilderStore((s) => s.openPanel);
  const issues = useBuilderStore((s) => s.validationIssues);
  const setMiniTab = useBuilderStore((s) => s.setMiniTab);
  const setValidationExpanded = useBuilderStore((s) => s.setValidationExpanded);
  const [versionsOpen, setVersionsOpen] = useState(false);
  const [importExportOpen, setImportExportOpen] = useState(false);
  const [deployRefusal, setDeployRefusal] =
    useState<DeployRefusalDetail | null>(null);

  // F-026-07: Save / Deploy / Undeploy are the most important builder actions.
  // A failure (viewer-role 403, expired session, 409 conflict, network) must
  // not be swallowed — the user has to know their version does not exist. Each
  // mutation now reports the server detail (or a translated fallback) through
  // the snackbar channel.
  // F-013-16: the Save API accepts an optional one-line summary; the toolbar
  // now collects it through SaveVersionDialog so the Versions history no
  // longer shows "N/A" for every human save.
  const saveMut = useMutation({
    mutationFn: (summary?: string) => versionsApi.create(projectId, modelId, summary),
    onSuccess: (v) => {
      markClean({ lastSavedVersion: v.version_number });
      qc.invalidateQueries({ queryKey: ["models", projectId] });
      qc.invalidateQueries({ queryKey: ["versions", projectId, modelId] });
      // The editor's unsaved state follows the server's answer after a save.
      qc.invalidateQueries({ queryKey: ["pending-changes", projectId, modelId] });
    },
    onError: (err) =>
      setGlobalMessage(extractApiError(err, t("modelBuilder.saveFailed")), "error"),
  });
  const [saveDialogOpen, setSaveDialogOpen] = useState(false);

  // Deploy publishes the saved version the modeller confirmed, by id, so a
  // save made meanwhile (here or by another modeller) cannot take its place.
  const deployMut = useMutation({
    mutationFn: (selected: SavedVersion) => versionsApi.deploy(projectId, modelId, selected.id),
    onSuccess: (data, selected) => {
      setDeployRefusal(null);
      // DeployResponse carries no version number; the confirmed selection is
      // the version the service published.
      markDeployed(modelId, { deployedVersion: selected.version_number, lastDeployedAt: data.last_deployed_at });
      qc.invalidateQueries({ queryKey: ["models", projectId] });
      qc.invalidateQueries({ queryKey: ["versions", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["pending-changes", projectId, modelId] });
    },
    onError: (err) => {
      qc.invalidateQueries({ queryKey: ["models", projectId] });
      const refusal = parseDeployRefusalError(err);
      if (refusal) {
        setDeployRefusal(refusal);
        return;
      }
      setGlobalMessage(
        extractApiError(err, t("modelBuilder.deployFailed")),
        "error",
      );
    },
  });

  const undeployMut = useMutation({
    mutationFn: () => versionsApi.undeploy(projectId, modelId),
    onSuccess: () => {
      markDeployed(modelId, { deployedVersion: null });
      qc.invalidateQueries({ queryKey: ["models", projectId] });
      qc.invalidateQueries({ queryKey: ["versions", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["pending-changes", projectId, modelId] });
    },
    onError: (err) =>
      setGlobalMessage(extractApiError(err, t("modelBuilder.undeployFailed")), "error"),
  });

  async function handleDeploy() {
    // Pending Changes can refresh while the confirmation is open.
    const canDeploy = () => {
      const editor = useModelEditorStore.getState();
      return editor.modelId === modelId && !draftDeployBlock(editor);
    };
    if (deployBlock) return;
    if (lastSavedVersion === null) {
      const ok = await confirm({
        title: t("modelBuilder.saveBeforeDeployTitle"),
        message: t("modelBuilder.saveBeforeDeployMessage"),
        confirmLabel: t("modelBuilder.saveAndDeploy"),
        destructive: false,
      });
      if (!ok || !canDeploy()) return;
      // mutateAsync rejects on failure; the mutations' onError already shows
      // the message, so swallow the rejection here to avoid an unhandled
      // promise rejection (F-026-07). If Save fails, do not attempt Deploy.
      try {
        const saved = await saveMut.mutateAsync(undefined);
        if (canDeploy()) await deployMut.mutateAsync(saved);
      } catch {
        // surfaced via onError handlers
      }
      return;
    }
    // The confirmation names a version number; resolve the saved version it
    // names before asking, and publish exactly that one.
    let selected: SavedVersion | null;
    try {
      selected = await versionsApi.savedVersion(projectId, modelId, lastSavedVersion);
    } catch (err) {
      setGlobalMessage(extractApiError(err, t("modelBuilder.deployFailed")), "error");
      return;
    }
    if (!selected) {
      qc.invalidateQueries({ queryKey: ["models", projectId] });
      setGlobalMessage(t("versions.deployVersionUnavailable", { n: String(lastSavedVersion) }), "error");
      return;
    }
    // Bug-6206: the toolbar deploy asks the same question as the Versions
    // dialog deploy (same wording), so one misclick cannot publish a version.
    const n = String(selected.version_number);
    const ok = await confirm({
      title: t("versions.deployTitle"),
      message: t("versions.deployMessage", { n }),
      confirmLabel: t("versions.deployConfirm", { n }),
      destructive: false,
    });
    if (ok && canDeploy()) deployMut.mutate(selected);
  }

  async function handleUndeploy() {
    const ok = await confirm({
      mode: "typed-name",
      title: t("modelBuilder.undeployTitle"),
      message: t("modelBuilder.undeployMessageFull"),
      confirmText: t("modelBuilder.undeploy"),
      confirmLabel: t("builder.undeploy"),
    });
    if (ok) undeployMut.mutate();
  }

  const layoutFlushMut = useMutation({
    mutationFn: () => {
      const flushFn = useBuilderStore.getState().flushCanvasLayoutNow;
      if (flushFn) return flushFn();
      return Promise.reject(new Error("Canvas is not active"));
    },
    onSuccess: () => {
      setGlobalMessage(t("versions.layoutSaved"), "success");
    },
    onError: (err) => {
      setGlobalMessage(extractApiError(err, t("builder.layoutSaveFailed")), "error");
    },
  });

  const saveDisabled = readOnly || saveMut.isPending || layoutFlushMut.isPending;
  const deploymentPending = deployMut.isPending || undeployMut.isPending;
  const deployDisabled = readOnly || Boolean(deployBlock) || deploymentPending;
  const newerSaved = hasNewerSavedVersion(lastSavedVersion, deployedVersion);
  const showDeploy = !isDeployed || newerSaved;
  const isStaleDeployment = isDeployed && !deployBlock && newerSaved;
  // The setup checklist's Deploy step runs the same Deploy action, with the
  // same confirmation, and only while Deploy is enabled.
  const deployRequestRef = useRef<() => void>(() => {});
  deployRequestRef.current = () => {
    if (!deployDisabled && showDeploy) void handleDeploy();
  };
  useEffect(() => {
    const onRequest = () => deployRequestRef.current();
    window.addEventListener(REQUEST_DEPLOY_EVENT, onRequest);
    return () => window.removeEventListener(REQUEST_DEPLOY_EVENT, onRequest);
  }, []);
  // Edited and stale states are gold with the edit icon, so colour is never
  // the only signal.
  const attention = isStaleDeployment || Boolean(deployBlock);

  const counts = validationCounts(issues);
  // The issue list lives on the Canvas tab; switch there first.
  function openIssueList() {
    setMiniTab("canvas");
    setValidationExpanded(true);
  }

  const groupItemSx = {
    display: "flex",
    alignItems: "center",
    gap: 0.5,
    px: 1,
    height: "100%",
    whiteSpace: "nowrap",
  } as const;

  function countButton(kind: "error" | "warning", n: number) {
    const label =
      kind === "error"
        ? t("statusBar.errorCount", { count: n })
        : t("statusBar.warningCount", { count: n });
    const Icon = kind === "error" ? ErrorOutlineIcon : WarningAmberIcon;
    const color = n === 0 ? "text.secondary" : kind === "error" ? "error.main" : adaptiveGold;
    const content = (
      <>
        <Icon sx={{ fontSize: 16, color }} />
        <Typography variant="body2" sx={{ fontSize: 13, color: n === 0 ? "text.secondary" : "text.primary", textDecoration: n > 0 ? "underline" : "none", textUnderlineOffset: 3 }}>
          {label}
        </Typography>
      </>
    );
    if (n === 0) {
      return (
        <Box key={kind} data-testid={`header-${kind}-count`} sx={{ ...groupItemSx, borderInlineStart: 1, borderColor: palette.slateBorder }}>
          {content}
        </Box>
      );
    }
    return (
      <Tooltip key={kind} title={t("modelHeader.openIssueList")}>
        <ButtonBase
          onClick={openIssueList}
          data-testid={`header-${kind}-count`}
          sx={{
            ...groupItemSx,
            borderInlineStart: 1,
            borderColor: palette.slateBorder,
            "&:hover": { bgcolor: "action.hover" },
            "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "primary.main", outlineOffset: -2 },
          }}
        >
          {content}
        </ButtonBase>
      </Tooltip>
    );
  }

  const draftLabel = comparisonIssue === "invalid" ? t("builder.statusInvalidDraft")
    : comparisonIssue === "placeholder" ? t("builder.statusUnavailable")
    : t("builder.statusEdited");
  const chipLabel = isDeployed
    ? deployBlock
      ? `${t("builder.statusDeployed")} v${deployedVersion ?? "?"} · ${draftLabel.toLowerCase()}`
      : isStaleDeployment
        ? `${t("builder.statusDeployed")} v${deployedVersion} · v${lastSavedVersion} ${t("builder.statusSaved").toLowerCase()}`
        : `${t("builder.statusDeployed")} v${deployedVersion ?? "?"}`
    : deployBlock
      ? draftLabel
      : lastSavedVersion
        ? `${t("builder.statusSaved")} v${lastSavedVersion}`
        : t("builder.statusEmpty");

  const showErrors = variant === "full" || counts.errors > 0;

  return (
    <>
      {deployRefusal && (
        <JoinPopulationBlockedNotice
          detail={deployRefusal}
          onClose={() => setDeployRefusal(null)}
          onOpenPanel={(panel) => {
            setDeployRefusal(null);
            openPanel(panel);
          }}
        />
      )}
      <Box
        data-testid="model-status-group"
        sx={{
          display: "flex",
          alignItems: "stretch",
          height: 32,
          border: 1,
          borderColor: palette.slateBorder,
          borderRadius: 1.5,
          overflow: "hidden",
          flexShrink: 0,
        }}
      >
        <Tooltip
          title={
            isStaleDeployment
              ? t("modelBuilder.deployedOutdatedTooltip", { deployed: String(deployedVersion), saved: String(lastSavedVersion) })
              : deployBlock
                ? (comparisonIssue ? t(deployBlock) : t("modelBuilder.editedTooltip"))
                : lastSavedVersion
                  ? t("modelBuilder.savedVersionTooltip", { version: String(lastSavedVersion) })
                  : t("modelBuilder.emptyModelTooltip")
          }
        >
          <Chip
            size="small"
            data-testid="model-status-chip"
            icon={attention ? <EditOutlinedIcon /> : undefined}
            onClick={isStaleDeployment ? () => setVersionsOpen(true) : undefined}
            label={chipLabel}
            sx={{
              height: "100%",
              borderRadius: 0,
              cursor: isStaleDeployment ? "pointer" : "default",
              bgcolor: attention ? ui.goldLight : "transparent",
              color: attention ? ui.goldDark : "text.primary",
              fontWeight: attention ? 600 : 400,
              "& .MuiChip-icon": { color: ui.goldDark, fontSize: 16 },
              "&:hover": attention ? { bgcolor: ui.goldLight } : undefined,
            }}
          />
        </Tooltip>
        {showErrors && countButton("error", counts.errors)}
        {countButton("warning", counts.warnings)}
      </Box>
      <Tooltip title={t("builder.saveTooltip")}>
        <span>
          <Button
            size="small"
            variant="contained"
            disableElevation
            startIcon={<SaveOutlinedIcon fontSize="small" />}
            onClick={() => setSaveDialogOpen(true)}
            disabled={saveDisabled}
            aria-label={t("builder.saveModelVersion")}
            data-testid="btn-save"
            sx={{ height: 32, flexShrink: 0, textTransform: "none" }}
          >
            {t("common.save")}
          </Button>
        </span>
      </Tooltip>
      {isDeployed && (
        <Tooltip title={`${t("builder.undeploy")}${lastDeployedAt ? t("modelBuilder.deployed", { when: formatDateTime(lastDeployedAt) }) : ""}`}>
          <span>
            <IconButton
              size="small"
              onClick={handleUndeploy}
              color="warning"
              disabled={readOnly || deploymentPending}
              aria-label={t("builder.undeploy")}
              data-testid="btn-undeploy"
            >
              <StopCircleIcon fontSize="small" />
            </IconButton>
          </span>
        </Tooltip>
      )}
      {showDeploy && !readOnly && (
      <Tooltip title={deployBlock ? t(deployBlock) : t("modelBuilder.deployLatestTooltip")}>
        <span>
          <Button
            size="small"
            variant="outlined"
            startIcon={<PublishOutlinedIcon fontSize="small" />}
            onClick={handleDeploy}
            disabled={deployDisabled}
            aria-label={t("builder.deployLatest")}
            data-testid="btn-deploy"
            sx={{ height: 32, flexShrink: 0, textTransform: "none" }}
          >
            {t("builder.deploy")}
          </Button>
        </span>
      </Tooltip>
      )}
      {renderRest?.({
        openVersions: () => setVersionsOpen(true),
        openImportExport: readOnly ? null : () => setImportExportOpen(true),
      })}
      <VersionsDialog
        open={versionsOpen}
        onClose={() => setVersionsOpen(false)}
        projectId={projectId}
        modelId={modelId}
        onOpenPanel={(panel) => {
          setVersionsOpen(false);
          openPanel(panel);
        }}
      />
      <SaveVersionDialog
        open={saveDialogOpen}
        busy={saveMut.isPending || layoutFlushMut.isPending}
        isDirty={Boolean(deployBlock)}
        onClose={() => setSaveDialogOpen(false)}
        onSave={async (mode, summary) => {
          setSaveDialogOpen(false);
          if (mode === "layout") {
            layoutFlushMut.mutate();
          } else {
            // Flush pending canvas layout before snapshotting so the version
            // captures the latest node positions (not a stale debounce state).
            const flushFn = useBuilderStore.getState().flushCanvasLayoutNow;
            if (flushFn) {
              try { await flushFn(); } catch { /* non-fatal for version save */ }
            }
            saveMut.mutate(summary);
          }
        }}
      />
      <ModelImportExportDialog
        open={importExportOpen}
        onClose={() => setImportExportOpen(false)}
        projectId={projectId}
        projectSlug={projectSlug}
        onModelImported={(newModelId) =>
          navigate(
            `/tenants/${tenantSlug}/projects/${projectId}/models/${newModelId}`,
          )
        }
      />
    </>
  );
}
