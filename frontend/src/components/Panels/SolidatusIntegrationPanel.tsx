import { useEffect, useRef, useState } from "react";
import { useParams } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";
import PlayArrowIcon from "@mui/icons-material/PlayArrow";
import PreviewIcon from "@mui/icons-material/Preview";
import CheckCircleIcon from "@mui/icons-material/CheckCircle";
import { solidatusApi } from "../../api/client";
import { extractApiError, extractApiErrorCode } from "../../utils/extractApiError";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";
import { useConfirm } from "../Confirm";
import type {
  SolidatusConnection,
  SolidatusExportPreviewResponse,
  SolidatusSyncRun,
} from "../../api/types";

type T = ReturnType<typeof useT>;
type Notice = { severity: "info" | "warning" | "error" | "success"; message: string } | null;

function statusLabel(t: T, status: string) {
  switch (status) {
    case "succeeded":
      return t("solidatus.statusSucceeded");
    case "failed":
      return t("solidatus.statusFailed");
    case "running":
      return t("solidatus.statusRunning");
    case "pending":
      return t("solidatus.statusPending");
    default:
      return t("solidatus.statusUnknown");
  }
}

function modeLabel(t: T, mode: string) {
  switch (mode) {
    case "dry_run":
      return t("solidatus.modeDryRun");
    case "push":
      return t("solidatus.modePush");
    default:
      return t("solidatus.modeUnknown");
  }
}

function StatusChip({ status, t }: { status: string; t: T }) {
  const color = status === "succeeded" ? "success" : status === "failed" ? "error" : "warning";
  return (
    <Chip
      size="small"
      label={statusLabel(t, status)}
      color={color as "success" | "error" | "warning"}
    />
  );
}

function warningMessages(preview: SolidatusExportPreviewResponse) {
  return preview.warnings
    .map((warning) => (typeof warning.message === "string" ? warning.message : null))
    .filter((message): message is string => Boolean(message));
}

export function SolidatusIntegrationPanel() {
  const { projectId, modelId } = useParams<{ projectId: string; modelId: string }>();
  return <SolidatusIntegrationPanelForModel key={`${projectId ?? ""}/${modelId ?? ""}`} />;
}

function SolidatusIntegrationPanelForModel() {
  const t = useT();
  const confirm = useConfirm();
  const { projectId, modelId } = useParams<{ projectId: string; modelId: string }>();

  const [configs, setConfigs] = useState<SolidatusConnection[]>([]);
  const [runs, setRuns] = useState<SolidatusSyncRun[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<Notice>(null);
  const [preview, setPreview] = useState<SolidatusExportPreviewResponse | null>(null);

  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [formName, setFormName] = useState("");
  const [formUrl, setFormUrl] = useState("");
  const [formToken, setFormToken] = useState("");
  const [formWorkspace, setFormWorkspace] = useState("");
  const [formModelRef, setFormModelRef] = useState("");

  const pid = projectId ?? "";
  const mid = modelId ?? "";
  // Bug-9156: this panel stays mounted when the user switches model, so every
  // result is checked against the model it was requested for.
  const scopeRef = useRef(`${pid}/${mid}`);
  scopeRef.current = `${pid}/${mid}`;

  async function refresh() {
    const scope = `${pid}/${mid}`;
    setLoading(true);
    setError(null);
    try {
      const [c, r] = await Promise.all([
        solidatusApi.listConfigs(pid, mid),
        solidatusApi.listRuns(pid, mid),
      ]);
      if (scopeRef.current !== scope) return;
      setConfigs(c);
      setRuns(r);
    } catch {
      if (scopeRef.current !== scope) return;
      setError(t("solidatus.loadFailed"));
    } finally {
      if (scopeRef.current === scope) setLoading(false);
    }
  }

  // A preview or notice describes the model it was produced for.
  useEffect(() => {
    setPreview(null);
    setNotice(null);
    refresh();
  }, [pid, mid]);

  function openCreate() {
    setEditingId(null);
    setFormName("");
    setFormUrl("");
    setFormToken("");
    setFormWorkspace("");
    setFormModelRef("");
    setDialogOpen(true);
  }

  function openEdit(c: SolidatusConnection) {
    setEditingId(c.id);
    setFormName(c.display_name);
    setFormUrl(c.base_url);
    setFormToken("");
    setFormWorkspace(c.workspace_id ?? "");
    setFormModelRef(c.model_ref ?? "");
    setDialogOpen(true);
  }

  async function saveConfig() {
    try {
      if (editingId) {
        const payload: Record<string, unknown> = {
          display_name: formName,
          base_url: formUrl,
        };
        if (formToken) payload.token = formToken;
        payload.workspace_id = formWorkspace || null;
        payload.model_ref = formModelRef || null;
        await solidatusApi.updateConfig(pid, mid, editingId, payload);
      } else {
        await solidatusApi.createConfig(pid, mid, {
          display_name: formName,
          base_url: formUrl,
          token: formToken,
          workspace_id: formWorkspace || null,
          model_ref: formModelRef || null,
        });
      }
      setDialogOpen(false);
      await refresh();
    } catch {
      setError(t("solidatus.saveFailed"));
    }
  }

  async function deleteConfig(c: { id: string; display_name: string }) {
    // Bug-7529: deleting a connection also removes its sync-run history and
    // mappings (ON DELETE CASCADE), so require a named confirmation that says
    // exactly what will be removed.
    const ok = await confirm({
      mode: "typed-name",
      title: t("solidatus.deleteConfirmTitle"),
      message: t("solidatus.deleteConfirmMessage", { connection: c.display_name }),
      confirmText: c.display_name,
      confirmLabel: t("solidatus.delete"),
    });
    if (!ok) return;
    try {
      await solidatusApi.deleteConfig(pid, mid, c.id);
      await refresh();
    } catch {
      setError(t("solidatus.deleteFailed"));
    }
  }

  // Bug-7720: is_active toggle.
  async function toggleActive(connection: SolidatusConnection) {
    try {
      await solidatusApi.updateConfig(pid, mid, connection.id, {
        is_active: !connection.is_active,
      } as Record<string, unknown>);
      await refresh();
    } catch {
      setError(t("solidatus.saveFailed"));
    }
  }

  async function runValidate(connection: SolidatusConnection) {
    setLoading(true);
    setNotice(null);
    try {
      const result = await solidatusApi.validate(pid, mid, {
        connection_id: connection.id,
      });
      setError(null);
      // Bug-7517: do not overwrite preview with fabricated zeros.
      const warnings = result.warnings ?? [];
      const warningSuffix =
        warnings.length > 0 ? ` ${warnings.join("; ")}` : "";
      // ok is tri-state: null => simulated (connector not contacted),
      // false => verified failure, true => verified pass. A simulated
      // result must never read as a green success.
      if (result.simulated || result.ok === null) {
        setNotice({
          severity: "info",
          message: t("solidatus.validationSimulated", { connection: connection.display_name }) + warningSuffix,
        });
      } else if (result.ok === false) {
        setNotice({
          severity: "warning",
          message: t("solidatus.validationReportedIssue", { connection: connection.display_name }) + warningSuffix,
        });
      } else {
        setNotice({
          severity: warnings.length > 0 ? "warning" : "success",
          message: t("solidatus.validationVerified", { connection: connection.display_name }) + warningSuffix,
        });
      }
    } catch {
      setError(t("solidatus.validateFailed"));
    } finally {
      setLoading(false);
    }
  }

  async function runPreview(connectionId: string) {
    const scope = scopeRef.current;
    setLoading(true);
    setNotice(null);
    try {
      const result = await solidatusApi.exportPreview(pid, mid, { connection_id: connectionId });
      if (scopeRef.current !== scope) return;
      setError(null);
      setPreview(result);
    } catch (err) {
      if (scopeRef.current !== scope) return;
      setPreview(null);
      setError(extractApiErrorCode(err) === "model_not_deployed"
        ? t("solidatus.modelNotDeployed")
        : extractApiError(err, t("solidatus.previewFailed")));
    } finally {
      setLoading(false);
    }
  }

  async function runDryRun(connection: SolidatusConnection) {
    setLoading(true);
    setNotice(null);
    try {
      const result = await solidatusApi.sync(pid, mid, {
        connection_id: connection.id,
        dry_run: true,
      });
      const translatedStatus = statusLabel(t, result.status);
      if (result.status === "failed" || result.error_message) {
        setNotice({
          severity: "error",
          message: t("solidatus.syncReportedFailure", {
            connection: connection.display_name,
            status: translatedStatus,
            error: result.error_message || t("solidatus.noErrorDetails"),
          }),
        });
        await refresh();
        return;
      }
      setNotice({
        severity: "info",
        message: t("solidatus.syncReportedStatus", {
          connection: connection.display_name,
          status: translatedStatus,
        }),
      });
      await refresh();
    } catch (err) {
      setError(extractApiErrorCode(err) === "solidatus_push_not_implemented"
        ? t("solidatus.pushUnavailable")
        : extractApiError(err, t("solidatus.syncFailed")));
    } finally {
      setLoading(false);
    }
  }

  return (
    <Box sx={{ p: 2 }}>
      <Stack direction="row" alignItems="center" justifyContent="space-between" mb={2}>
        <Typography variant="h6">{t("solidatus.title")}</Typography>
        <Button startIcon={<AddIcon />} onClick={openCreate} size="small">
          {t("solidatus.addConnection")}
        </Button>
      </Stack>

      <Alert severity="warning" sx={{ mb: 2 }}>
        {t("solidatus.stubWarning")}
      </Alert>

      {error && (
        <Alert severity="error" onClose={() => setError(null)} sx={{ mb: 2 }}>
          {error}
        </Alert>
      )}

      {notice && (
        <Alert severity={notice.severity} onClose={() => setNotice(null)} sx={{ mb: 2 }}>
          {notice.message}
        </Alert>
      )}

      {loading && <CircularProgress size={24} sx={{ mb: 2 }} />}

      {configs.length === 0 && !loading && (
        <Typography color="text.secondary" sx={{ mb: 2 }}>
          {t("solidatus.noConnections")}
        </Typography>
      )}

      {configs.map((c) => (
        <Card key={c.id} data-testid={`solidatus-connection-${c.id}`} sx={{ mb: 2 }}>
          <CardContent>
            <Stack direction="row" justifyContent="space-between" alignItems="flex-start" gap={2}>
              <Box>
                <Typography variant="subtitle1">{c.display_name}</Typography>
                <Typography variant="body2" color="text.secondary">{c.base_url}</Typography>
                <Stack direction="row" gap={0.5} mt={0.5} flexWrap="wrap">
                  {c.workspace_id && (
                    <Chip
                      size="small"
                      label={t("solidatus.workspaceChip", { value: c.workspace_id })}
                    />
                  )}
                  {!c.is_active && <Chip size="small" label={t("solidatus.inactive")} color="default" />}
                </Stack>
              </Box>
              <Stack direction="row" gap={0.5}>
                <Tooltip title={c.is_active ? t("solidatus.deactivate") : t("solidatus.activate")}>
                  <Button size="small" variant="text" onClick={() => toggleActive(c)}>
                    {c.is_active ? t("solidatus.deactivate") : t("solidatus.activate")}
                  </Button>
                </Tooltip>
                <Tooltip title={t("solidatus.edit")}>
                  <IconButton size="small" onClick={() => openEdit(c)}>
                    <EditIcon fontSize="small" />
                  </IconButton>
                </Tooltip>
                <Tooltip title={t("solidatus.delete")}>
                  <IconButton size="small" onClick={() => deleteConfig(c)}>
                    <DeleteIcon fontSize="small" />
                  </IconButton>
                </Tooltip>
              </Stack>
            </Stack>

            {c.is_active && (
              <Stack direction="row" gap={1} mt={1.5} flexWrap="wrap">
                <Button
                  variant="outlined"
                  startIcon={<CheckCircleIcon />}
                  onClick={() => runValidate(c)}
                  disabled={loading}
                  size="small"
                  color="secondary"
                >
                  {t("solidatus.testConnection")}
                </Button>
                <Button
                  variant="outlined"
                  startIcon={<PreviewIcon />}
                  onClick={() => runPreview(c.id)}
                  disabled={loading}
                  size="small"
                >
                  {t("solidatus.preview")}
                </Button>
                <Button
                  variant="outlined"
                  startIcon={<PlayArrowIcon />}
                  onClick={() => runDryRun(c)}
                  disabled={loading}
                  size="small"
                >
                  {t("solidatus.dryRun")}
                </Button>
                <Tooltip title={t("solidatus.livePushUnavailableHelp")}>
                  <span>
                    <Button
                      variant="contained"
                      startIcon={<PlayArrowIcon />}
                      disabled
                      size="small"
                    >
                      {t("solidatus.requestSyncUnavailable")}
                    </Button>
                  </span>
                </Tooltip>
              </Stack>
            )}
          </CardContent>
        </Card>
      ))}

      {preview && (
        <Card sx={{ mb: 2 }}>
          <CardContent>
            <Typography variant="subtitle2" gutterBottom>
              {t("solidatus.previewResult")}
            </Typography>
            <Stack direction="row" gap={2} flexWrap="wrap">
              <Chip label={t("solidatus.nodesCount", { count: preview.nodes_total })} />
              <Chip label={t("solidatus.edgesCount", { count: preview.edges_total })} />
            </Stack>
            {Object.keys(preview.by_type).length > 0 && (
              <Box mt={1.5}>
                <Typography variant="caption" color="text.secondary">
                  {t("solidatus.breakdownHeading")}
                </Typography>
                <Stack direction="row" gap={1} flexWrap="wrap" mt={0.5}>
                  {Object.entries(preview.by_type)
                    .sort(([a], [b]) => a.localeCompare(b))
                    .map(([nodeType, count]) => (
                      <Chip
                        key={nodeType}
                        size="small"
                        variant="outlined"
                        label={t("solidatus.typeCount", {
                          type: t(`solidatus.nodeType.${nodeType}`, undefined, "common.other"),
                          count,
                        })}
                      />
                    ))}
                </Stack>
              </Box>
            )}
            {warningMessages(preview).length > 0 && (
              <Stack gap={1} mt={1.5}>
                {warningMessages(preview).map((message) => (
                  <Alert key={message} severity="warning">
                    {message}
                  </Alert>
                ))}
              </Stack>
            )}
          </CardContent>
        </Card>
      )}

      {runs.length > 0 && (
        <>
          <Typography variant="subtitle2" gutterBottom>
            {t("solidatus.runHistory")}
          </Typography>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell>{t("solidatus.status")}</TableCell>
                <TableCell>{t("solidatus.mode")}</TableCell>
                <TableCell>{t("solidatus.nodes")}</TableCell>
                <TableCell>{t("solidatus.edges")}</TableCell>
                <TableCell>{t("solidatus.started")}</TableCell>
                <TableCell>{t("solidatus.details")}</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {runs.slice(0, 10).map((run) => (
                <TableRow key={run.id}>
                  <TableCell><StatusChip status={run.status} t={t} /></TableCell>
                  <TableCell>{modeLabel(t, run.mode)}</TableCell>
                  <TableCell>
                    {run.nodes_created > 0 && (
                      <Chip size="small" color="success" label={<bdi>+{run.nodes_created}</bdi>} sx={{ mr: 0.5 }} />
                    )}
                    {run.nodes_total}
                  </TableCell>
                  <TableCell>
                    {run.edges_created > 0 && (
                      <Chip size="small" color="success" label={<bdi>+{run.edges_created}</bdi>} sx={{ mr: 0.5 }} />
                    )}
                    {run.edges_total}
                  </TableCell>
                  <TableCell>{formatDateTime(run.started_at)}</TableCell>
                  <TableCell>{run.error_message}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </>
      )}

      <Dialog open={dialogOpen} onClose={() => setDialogOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>
          {editingId ? t("solidatus.editConnection") : t("solidatus.newConnection")}
        </DialogTitle>
        <DialogContent>
          <Stack gap={2} mt={1}>
            <TextField
              label={t("solidatus.displayName")}
              value={formName}
              onChange={(e) => setFormName(e.target.value)}
              fullWidth
              size="small"
            />
            <TextField
              label={t("solidatus.baseUrl")}
              value={formUrl}
              onChange={(e) => setFormUrl(e.target.value)}
              fullWidth
              size="small"
              placeholder={t("solidatus.baseUrlPlaceholder")}
            />
            <TextField
              label={t("solidatus.token")}
              value={formToken}
              onChange={(e) => setFormToken(e.target.value)}
              fullWidth
              size="small"
              type="password"
              placeholder={editingId ? t("solidatus.tokenUnchangedPlaceholder") : ""}
            />
            <TextField
              label={t("solidatus.workspaceId")}
              value={formWorkspace}
              onChange={(e) => setFormWorkspace(e.target.value)}
              fullWidth
              size="small"
            />
            <TextField
              label={t("solidatus.modelRef")}
              value={formModelRef}
              onChange={(e) => setFormModelRef(e.target.value)}
              fullWidth
              size="small"
            />
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDialogOpen(false)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            onClick={saveConfig}
            disabled={!formName || !formUrl || (!editingId && !formToken)}
          >
            {t("common.save")}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
