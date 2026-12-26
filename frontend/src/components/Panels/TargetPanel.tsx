import { useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  IconButton,
  InputLabel,
  MenuItem,
  Select,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import EditIcon from "@mui/icons-material/Edit";
import DeleteIcon from "@mui/icons-material/Delete";
import { targetsApi } from "../../api/client";
import { useConnections, useModel, useTargets } from "../../api/hooks";
import type { Target, TargetUpdate } from "../../api/types";
import { extractApiError } from "../../utils/extractApiError";
import { useConfirm } from "../Confirm";
import { useT } from "../../i18n";

function targetLocation(config: Target["config"] | undefined, connector: string) {
  const key = connector === "bigquery" && (config?.dataset || !config?.schema)
    ? "dataset"
    : "schema";
  const value = config?.[key];
  return { key, value: typeof value === "string" ? value : "" } as const;
}

export default function TargetPanel() {
  const { projectId, modelId } = useParams<{
    projectId: string;
    modelId: string;
  }>();
  const qc = useQueryClient();
  const t = useT();

  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingTarget, setEditingTarget] = useState<Target | null>(null);
  const [stName, setStName] = useState("");
  const [stConnId, setStConnId] = useState("");
  const [locationEdit, setLocationEdit] = useState<string | null>(null);

  const targets = useTargets(projectId!, modelId!);
  const connections = useConnections(projectId!);
  const model = useModel(projectId!, modelId!);
  const connection = connections.data?.find((conn) => conn.id === stConnId);
  const connector = connection?.connection_type ?? editingTarget?.target_type ?? "";
  const location = targetLocation(editingTarget?.config, connector);
  const stSchema = locationEdit ?? location.value;
  const connectionChanged = editingTarget !== null && stConnId !== editingTarget.project_connection_id;
  const locationChanged = stSchema !== location.value;

  async function refreshTargetQueries() {
    await Promise.all([
      qc.invalidateQueries({ queryKey: ["targets", projectId, modelId] }),
      qc.invalidateQueries({ queryKey: ["models", projectId, modelId] }),
    ]);
  }

  const saveTarget = useMutation({
    mutationFn: async () => {
      if (editingTarget) {
        const updates: TargetUpdate = {};
        if (stName !== editingTarget.display_name) updates.display_name = stName;
        if (connectionChanged) {
          updates.project_connection_id = stConnId;
          updates.target_type = connector;
        }
        if (locationChanged) {
          updates.storage_namespace = stSchema || null;
        }
        return targetsApi.update(projectId!, modelId!, editingTarget.id, updates);
      }
      return targetsApi.create(projectId!, modelId!, {
        project_connection_id: stConnId,
        target_type: connector,
        display_name: stName,
        config: stSchema ? { [location.key]: stSchema } : {},
      });
    },
    onSuccess: async () => {
      await refreshTargetQueries();
      setDialogOpen(false);
    },
  });

  const deleteTarget = useMutation({
    mutationFn: (targetId: string) =>
      targetsApi.delete(projectId!, modelId!, targetId),
    onSuccess: refreshTargetQueries,
  });

  const confirm = useConfirm();
  async function handleClearTarget(target: Target) {
    const ok = await confirm({
      title: t("target.clearNamedTargetTitle", { name: target.display_name }),
      message: t(target.id === model.data?.target_id ? "target.clearMessage" : "target.clearOtherMessage"),
      confirmLabel: t("target.clearTarget"),
    });
    if (ok) deleteTarget.mutate(target.id);
  }

  function openDialog(target: Target | null = null) {
    saveTarget.reset();
    setEditingTarget(target);
    setStName(target?.display_name ?? "");
    setStConnId(target?.project_connection_id ?? "");
    setLocationEdit(null);
    setDialogOpen(true);
  }

  function closeDialog() {
    if (!saveTarget.isPending) setDialogOpen(false);
  }

  return (
    <Box>
      <Box display="flex" alignItems="center" mb={1.5}>
        <Typography variant="body2" color="text.secondary" sx={{ flex: 1 }}>
          {t("target.description")}
        </Typography>
      </Box>

      {targets.isLoading || model.isLoading ? (
        <CircularProgress size={20} />
      ) : targets.isError || model.isError ? (
        <Alert severity="error">{t("target.loadFailed")}</Alert>
      ) : targets.data?.map((target) => (
        <Card key={target.id} variant="outlined" sx={{ mb: 1 }}>
          <CardContent
            sx={{
              py: 1,
              "&:last-child": { pb: 1 },
              display: "flex",
              alignItems: "center",
              gap: 1,
            }}
          >
            <Box flexGrow={1}>
              <Typography variant="body2" fontWeight={600}>
                {target.display_name}
              </Typography>
              <Typography variant="caption" color="text.secondary" display="block" mt={0.25}>
                {[target.target_type, targetLocation(target.config, target.target_type).value,
                  target.id === model.data?.target_id ? t("target.defaultTarget") : ""]
                  .filter(Boolean).join(" · ")}
              </Typography>
            </Box>
            <Tooltip title={t("target.editTargetTooltip")}>
              <IconButton
                size="small"
                aria-label={t("target.editNamedTarget", { name: target.display_name })}
                disabled={deleteTarget.isPending}
                onClick={() => openDialog(target)}
              >
                <EditIcon fontSize="small" />
              </IconButton>
            </Tooltip>
            <Tooltip title={t("target.clearTargetTooltip")}>
              <IconButton
                size="small"
                aria-label={t("target.clearNamedTarget", { name: target.display_name })}
                disabled={deleteTarget.isPending}
                onClick={() => handleClearTarget(target)}
              >
                <DeleteIcon fontSize="small" />
              </IconButton>
            </Tooltip>
          </CardContent>
        </Card>
      ))}
      {!targets.isLoading && !targets.isError && model.isSuccess && !model.data.target_id && (
        <Box textAlign="center" py={3}>
          <Typography variant="body2" color="text.secondary" mb={2}>
            {t("target.noTarget")}
          </Typography>
          <Button variant="contained" onClick={() => openDialog()}>
            {t("target.setTarget")}
          </Button>
        </Box>
      )}
      {deleteTarget.isError && (
        <Alert severity="error">
          {extractApiError(deleteTarget.error, t("target.clearFailed"))}
        </Alert>
      )}

      {/* Create / Replace Target Dialog */}
      <Dialog
        open={dialogOpen}
        onClose={closeDialog}
        maxWidth="sm"
        fullWidth
      >
        <DialogTitle>
          {editingTarget ? t("target.editTarget") : t("target.setTarget")}
        </DialogTitle>
        <DialogContent>
          <Typography variant="body2" color="text.secondary" mb={1}>
            {t("target.dialogDescription")}
          </Typography>

          <TextField
            label={t("target.displayName")}
            fullWidth
            margin="normal"
            value={stName}
            onChange={(e) => setStName(e.target.value)}
            disabled={saveTarget.isPending}
            autoFocus
          />
          <FormControl fullWidth margin="normal">
            <InputLabel>{t("target.connection")}</InputLabel>
            <Select inputProps={{ "aria-label": t("target.connection") }}
              value={stConnId}
              label={t("target.connection")}
              onChange={(e) => setStConnId(e.target.value)}
              disabled={saveTarget.isPending}
            >
              {connections.data?.map((c) => (
                <MenuItem key={c.id} value={c.id}>
                  {c.display_name} ({c.connection_type})
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          <TextField
            label={connector === "bigquery" ? t("target.dataset") : t("target.schema")}
            fullWidth
            margin="normal"
            value={stSchema}
            onChange={(e) => setLocationEdit(e.target.value)}
            disabled={saveTarget.isPending}
            placeholder={
              connector === "bigquery" ? t("target.schemaPlaceholderBigquery") : t("target.schemaPlaceholder")
            }
            helperText={t("target.schemaHelp")}
          />

          {connections.isError && (
            <Alert severity="error" sx={{ mt: 1 }}>{t("target.connectionsLoadFailed")}</Alert>
          )}
          {editingTarget && (connectionChanged || locationChanged) && (
            <Alert severity="warning" sx={{ mt: 1 }}>{t("target.locationChangeWarning")}</Alert>
          )}
          {saveTarget.isError && (
            <Alert severity="error" sx={{ mt: 1 }}>
              {extractApiError(saveTarget.error, t(editingTarget ? "target.saveFailed" : "target.setFailed"))}
            </Alert>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={closeDialog} disabled={saveTarget.isPending}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            onClick={() => saveTarget.mutate()}
            disabled={!stName.trim() || !connection || connections.isError || saveTarget.isPending}
          >
            {saveTarget.isPending ? (
              <CircularProgress size={18} />
            ) : editingTarget ? (
              t("common.save")
            ) : (
              t("target.setTarget")
            )}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
