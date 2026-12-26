import { useEffect, useState } from "react";
import { Alert, Box, Button, IconButton, Paper, Typography, type SxProps, type Theme } from "@mui/material";
import CloseIcon from "@mui/icons-material/Close";
import { useT } from "../../i18n";
import { countDiffChanges, usePendingChanges } from "../../api/versionsApi";
import { useModelEditorStore } from "../../store/useModelEditorStore";

type Props = { projectId: string; modelId: string; canReadDraft: boolean };

// Above the builder's drawers and dialogs; only the notice itself takes clicks.
const overlaySx: SxProps<Theme> = {
  position: "fixed",
  top: 0,
  left: 0,
  right: 0,
  zIndex: (theme: Theme) => theme.zIndex.modal + 50,
  pointerEvents: "none",
  display: "flex",
  justifyContent: "center",
  pt: 2,
};

/**
 * Keeps the Model Builder in step with the model draft on the server, which
 * every tab and modeller shares:
 *
 *   - applies the model service's pending-changes answer to the editor state,
 *     so the header, Deploy and the query-panel warnings say "unsaved" when the
 *     draft holds edits that are in no saved version, whoever made them;
 *   - tells the modeller when the draft has moved past the revision this tab
 *     last saw, which only another tab or modeller can cause, and offers to
 *     reload the model before they edit a stale view;
 *   - when a write is refused because the draft changed elsewhere, offers to
 *     reload the model.
 */
export default function ServerDraftSync({ projectId, modelId, canReadDraft }: Props) {
  const t = useT();
  const pending = usePendingChanges(projectId, modelId, canReadDraft);
  const openModelId = useModelEditorStore((s) => s.modelId);
  const reconcile = useModelEditorStore((s) => s.reconcileServerChanges);
  const conflict = useModelEditorStore((s) => s.revisionConflict);
  const draftRevision = useModelEditorStore((s) => s.draftRevision);
  const [dismissed, setDismissed] = useState<{ modelId: string; revision: number } | null>(null);

  useEffect(() => {
    const answer = pending.data;
    if (!answer || openModelId !== modelId) return;
    const { diff, base_version_unavailable } = answer.unsaved;
    reconcile({
      modelId,
      draftRevision: answer.draft_revision,
      comparison: diff === null ? "invalid"
        : base_version_unavailable ? "placeholder"
        : countDiffChanges(diff) > 0 ? "changed" : "clean",
    });
  }, [pending.data, openModelId, modelId, reconcile]);

  const reload = () => {
    // Every edit this tab made is already in the server draft, so leaving
    // needs no unsaved-edits prompt.
    useModelEditorStore.getState().clearModel();
    window.location.reload();
  };

  // Derived, not latched: an answer read while this tab's own write was in
  // flight is ahead only until that write's response records its revision.
  const serverRevision = openModelId === modelId ? pending.data?.draft_revision ?? null : null;
  if (
    !conflict &&
    serverRevision !== null &&
    draftRevision !== null &&
    serverRevision > draftRevision &&
    !(dismissed?.modelId === modelId && dismissed.revision === serverRevision)
  ) {
    return (
      <Box sx={overlaySx}>
        <Alert
          severity="warning"
          sx={{ maxWidth: 520, pointerEvents: "auto" }}
          action={
            // A custom action replaces the Alert's own close button.
            <>
              <Button color="inherit" size="small" onClick={reload}>
                {t("modelBuilder.draftConflictReload")}
              </Button>
              <IconButton
                color="inherit"
                size="small"
                aria-label={t("common.close")}
                onClick={() => setDismissed({ modelId, revision: serverRevision })}
              >
                <CloseIcon fontSize="small" />
              </IconButton>
            </>
          }
        >
          {t("modelBuilder.draftChangedElsewhere")}
        </Alert>
      </Box>
    );
  }

  if (!conflict) return null;

  return (
    <Box role="alertdialog" aria-labelledby="draft-conflict-title" sx={overlaySx}>
      <Paper elevation={8} sx={{ p: 3, maxWidth: 460, pointerEvents: "auto" }}>
        <Typography id="draft-conflict-title" variant="h6" gutterBottom>
          {t("modelBuilder.draftConflictTitle")}
        </Typography>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
          {t("modelBuilder.draftConflictBody")}
        </Typography>
        <Button variant="contained" onClick={reload}>
          {t("modelBuilder.draftConflictReload")}
        </Button>
      </Paper>
    </Box>
  );
}
