import { useCallback, useState } from "react";
import { useT } from "../../i18n";
import { useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Chip,
  Checkbox,
  FormControlLabel,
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
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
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
import { llmConfigsApi } from "../../api/client";
import { defaultModelNameFor } from "../../api/systemDefaults";
import { useConfirm } from "../Confirm";
import { useLLMConfigs } from "../../api/hooks";
import type {
  LLMProviderConfig,
  LLMConnectionTestRequest,
  LLMConnectionTestResponse,
} from "../../api/types";

const PROVIDERS = [
  { value: "openai", label: "llmProvider.openai" },
  { value: "google", label: "llmProvider.google" },
  { value: "anthropic", label: "llmProvider.anthropic" },
  { value: "deepseek", label: "llmProvider.deepseek" },
  { value: "glm", label: "llmProvider.glm" },
  { value: "ollama", label: "llmProvider.ollama" },
];

interface ConfigFormState {
  provider: string;
  display_name: string;
  base_url: string;
  api_key: string;
  use_operator: boolean;
  model_name: string;
  max_tokens: number | null;
  temperature: number;
  timeout_seconds: number;
  anthropic_api_version: string;
  google_mode: string;
  google_project: string;
  google_location: string;
}

const EMPTY_FORM: ConfigFormState = {
  provider: "openai",
  display_name: "",
  base_url: "",
  api_key: "",
  use_operator: false,
  model_name: "",
  max_tokens: null,
  temperature: 0.2,
  timeout_seconds: 120,
  anthropic_api_version: "",
  google_mode: "",
  google_project: "",
  google_location: "",
};

function connectionSettings(form: ConfigFormState): LLMConnectionTestRequest {
  const config: Record<string, unknown> = form.use_operator ? { use_operator: true } : {};
  if (form.provider === "anthropic" && form.anthropic_api_version) {
    config.anthropic_api_version = form.anthropic_api_version;
  }
  if (form.provider === "google") {
    if (form.google_mode) config.google_mode = form.google_mode;
    if (form.google_project) config.google_project = form.google_project;
    if (form.google_location) config.google_location = form.google_location;
  }
  return {
    provider: form.provider,
    model_name: form.model_name,
    api_key: form.use_operator ? "" : form.api_key.trim(),
    base_url: form.use_operator ? undefined : (form.base_url.trim() || undefined),
    max_tokens: form.max_tokens,
    temperature: form.temperature,
    timeout_seconds: form.timeout_seconds,
    config,
  };
}

/**
 * Project-scoped LLM Provider Config CRUD.
 *
 * Renders a table of LLMProviderConfig rows for the given project with
 * Add / Edit / Delete / Test actions. The Anthropic API version field is
 * shown only when provider == "anthropic" and is stored in the per-row
 * ``config`` JSONB.
 */
export default function LLMConfigurationsPanel({ projectId }: { projectId: string }) {
  const t = useT();
  const qc = useQueryClient();
  const { data: configs, isLoading } = useLLMConfigs(projectId);

  const [dialogOpen, setDialogOpen] = useState(false);
  const [original, setOriginal] = useState<LLMProviderConfig | null>(null);
  const editId = original?.id;
  const [form, setForm] = useState<ConfigFormState>(EMPTY_FORM);
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [listTestId, setListTestId] = useState<string | null>(null);
  const [listTestResult, setListTestResult] = useState<{ id: string; result: LLMConnectionTestResponse } | null>(null);
  const [tested, setTestResult] = useState<{
    form: ConfigFormState;
    result: LLMConnectionTestResponse;
  } | null>(null);
  const testResult = tested?.form === form ? tested.result : null;
  const [testing, setTesting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const openCreate = useCallback(() => {
    setOriginal(null);
    setForm(EMPTY_FORM);
    setTestResult(null);
    setError(null);
    setDialogOpen(true);
  }, []);

  const openEdit = useCallback((cfg: LLMProviderConfig) => {
    setOriginal(cfg);
    setForm({
      provider: cfg.provider,
      use_operator: cfg.config?.use_operator === true,
      display_name: cfg.display_name,
      base_url: cfg.base_url ?? "",
      api_key: "",
      model_name: cfg.model_name,
      max_tokens: cfg.max_tokens,
      temperature: cfg.temperature,
      timeout_seconds: cfg.timeout_seconds,
      anthropic_api_version: String(
        (cfg.config?.anthropic_api_version ?? "") as string,
      ),
      google_mode: String((cfg.config?.google_mode ?? "") as string),
      google_project: String((cfg.config?.google_project ?? "") as string),
      google_location: String((cfg.config?.google_location ?? "") as string),
    });
    setTestResult(null);
    setError(null);
    setDialogOpen(true);
  }, []);

  const vertex = form.provider === "google" && form.google_mode === "vertex_ai";
  const canRetain = Boolean(
    original?.has_api_key &&
    !original.config?.use_operator &&
    !form.use_operator &&
    original.provider === form.provider &&
    (original.base_url ?? "") === form.base_url.trim() &&
    !(original.provider === "google" && original.config?.google_mode === "vertex_ai") &&
    !vertex,
  );
  const storedId = canRetain && !form.api_key.trim() ? editId : undefined;
  const missingAuth = vertex
    ? !form.google_project.trim() || !form.google_location.trim()
    : !form.use_operator && !storedId && !form.api_key.trim();

  const handleSave = useCallback(async () => {
    setSaving(true);
    setError(null);
    try {
      const { api_key, base_url, ...settings } = connectionSettings(form);
      const values = { ...settings, display_name: form.display_name };
      if (editId) {
        await llmConfigsApi.update(projectId, editId, {
          ...values,
          base_url: base_url ?? null,
          ...(form.use_operator || api_key ? { api_key } : {}),
        });
      } else {
        await llmConfigsApi.create(projectId, { ...values, api_key, base_url });
      }
      setListTestResult(null);
      qc.invalidateQueries({ queryKey: ["llmConfigs", projectId] });
      setDialogOpen(false);
    } catch (err: unknown) {
      const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      setError(typeof detail === "string" && detail ? detail : t("common.saveFailed"));
    } finally {
      setSaving(false);
    }
  }, [editId, form, qc, projectId, t]);

  const confirm = useConfirm();
  const handleDelete = useCallback(
    async (id: string, name?: string) => {
      const ok = await confirm({
        title: t("llm.deleteTitle"),
        message: t("llm.deleteConfirmMessage", { name: name ? ` the ${name}` : "" }),
        confirmLabel: t("llm.deleteConfirm"),
      });
      if (!ok) return;
      setDeleting(id);
      try {
        await llmConfigsApi.delete(projectId, id);
        qc.invalidateQueries({ queryKey: ["llmConfigs", projectId] });
      } finally {
        setDeleting(null);
      }
    },
    [confirm, qc, projectId],
  );

  const handleTest = useCallback(async () => {
    setTesting(true);
    setTestResult(null);
    try {
      const result = await llmConfigsApi.testAdhoc(projectId, {
        ...connectionSettings(form),
        ...(storedId ? { stored_config_id: storedId } : {}),
      });
      setTestResult({ form, result });
    } catch (err: unknown) {
      const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      const message = typeof detail === "string" && detail ? detail : t("llm.testFailed");
      setTestResult({ form, result: { success: false, message, latency_ms: null } });
    } finally {
      setTesting(false);
    }
  }, [form, projectId, storedId, t]);

  const handleListTest = useCallback(async (configId: string) => {
    setListTestId(configId);
    setListTestResult(null);
    try {
      const result = await llmConfigsApi.test(projectId, configId);
      setListTestResult({ id: configId, result });
    } catch (err: unknown) {
      const detail =
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
        t("llm.testFailed");
      setListTestResult({ id: configId, result: { success: false, message: detail, latency_ms: null } });
    } finally {
      setListTestId(null);
    }
  }, [projectId]);

  if (isLoading) return <CircularProgress size={24} />;

  return (
    <Box>
      <Box display="flex" alignItems="center" mb={1}>
        <Typography variant="subtitle2" fontWeight={600} flexGrow={1}>
          {t("llm.panelTitle")}
        </Typography>
        <Button size="small" variant="contained" startIcon={<AddIcon />} onClick={openCreate}>
          {t("llm.addConfig")}
        </Button>
      </Box>

      <TableContainer>
        <Table size="small">
          <TableHead>
            <TableRow sx={{ bgcolor: "grey.50" }}>
              <TableCell>{t("llm.nameHeader")}</TableCell>
              <TableCell>{t("llm.providerHeader")}</TableCell>
              <TableCell>{t("llm.modelHeader")}</TableCell>
              <TableCell align="right">{t("llm.maxTokensHeader")}</TableCell>
              <TableCell align="right">{t("llm.temperatureHeader")}</TableCell>
              <TableCell align="right">{t("llm.timeoutHeader")}</TableCell>
              <TableCell>{t("llm.apiKeyHeader")}</TableCell>
              <TableCell align="right">{t("llm.actionsHeader")}</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {(configs ?? []).map((cfg: LLMProviderConfig) => (
              <TableRow key={cfg.id}>
                <TableCell>{cfg.display_name}</TableCell>
                <TableCell>
                  <Chip label={cfg.provider} size="small" variant="outlined" />
                </TableCell>
                <TableCell sx={{ fontFamily: "monospace", fontSize: 12 }}>
                  {cfg.model_name}
                </TableCell>
                <TableCell align="right" sx={{ fontFamily: "monospace", fontSize: 12 }}>
                  {cfg.max_tokens?.toLocaleString() ?? t("llm.maxTokensProviderDefault")}
                </TableCell>
                <TableCell align="right" sx={{ fontFamily: "monospace", fontSize: 12 }}>
                  {cfg.temperature}
                </TableCell>
                <TableCell align="right" sx={{ fontFamily: "monospace", fontSize: 12 }}>
                  {cfg.timeout_seconds}s
                </TableCell>
                <TableCell>
                  <Typography variant="body2" sx={{ fontFamily: "monospace", fontSize: 12 }}>
                    {cfg.config?.use_operator === true ? t("llm.operatorSource")
                      : cfg.provider === "google" && cfg.config?.google_mode === "vertex_ai"
                        ? t("llm.googleModeVertexAi")
                        : cfg.has_api_key ? t("llm.projectSource") : t("llm.noKeyStored")}
                  </Typography>
                </TableCell>
                <TableCell align="right" sx={{ whiteSpace: "nowrap" }}>
                  <Tooltip title={t("llm.testConnectionTooltip")}>
                    <IconButton
                      size="small"
                      onClick={() => handleListTest(cfg.id)}
                      disabled={listTestId !== null}
                    >
                      {listTestId === cfg.id ? (
                        <CircularProgress size={16} />
                      ) : (
                        <PlayArrowIcon fontSize="small" />
                      )}
                    </IconButton>
                  </Tooltip>
                  <Tooltip title={t("llm.editTooltip")}>
                    <IconButton size="small" disabled={listTestId === cfg.id} onClick={() => openEdit(cfg)}>
                      <EditIcon fontSize="small" />
                    </IconButton>
                  </Tooltip>
                  <Tooltip title={t("llm.deleteTooltip")}>
                    <IconButton
                      size="small"
                      onClick={() => handleDelete(cfg.id, cfg.display_name)}
                      disabled={deleting === cfg.id}
                    >
                      {deleting === cfg.id ? (
                        <CircularProgress size={16} />
                      ) : (
                        <DeleteIcon fontSize="small" />
                      )}
                    </IconButton>
                  </Tooltip>
                  {listTestResult?.id === cfg.id && (
                    <Chip
                      size="small"
                      label={
                        listTestResult.result.success
                          ? <>{t("llm.testResultPrefix")}{listTestResult.result.latency_ms != null && <> (<bdi>{listTestResult.result.latency_ms.toFixed(0)} ms</bdi>)</>}</>
                          : listTestResult.result.message.slice(0, 40)
                      }
                      color={listTestResult.result.success ? "success" : "error"}
                      variant="outlined"
                      sx={{ ml: 0.5 }}
                      onDelete={() => setListTestResult(null)}
                    />
                  )}
                </TableCell>
              </TableRow>
            ))}
            {(configs ?? []).length === 0 && (
              <TableRow>
                <TableCell colSpan={8}>
                  <Typography variant="body2" color="text.secondary" textAlign="center">
                    {t("llm.noConfigs")}
                  </Typography>
                </TableCell>
              </TableRow>
            )}
          </TableBody>
        </Table>
      </TableContainer>

      <Dialog open={dialogOpen} onClose={() => setDialogOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>{editId ? t("llm.editTitle") : t("llm.addTitle")}</DialogTitle>
        <DialogContent>
          <Stack spacing={2} sx={{ mt: 1 }}>
            {error && <Alert severity="error">{error}</Alert>}

            <TextField
              label={t("llm.displayNameLabel")}
              size="small"
              value={form.display_name}
              onChange={(e) => setForm((f) => ({ ...f, display_name: e.target.value }))}
              fullWidth
            />

            <FormControl size="small" fullWidth>
              <InputLabel>{t("llm.providerLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("llm.providerLabel") }}
                value={form.provider}
                label={t("llm.providerLabel")}
                onChange={(e) =>
                  setForm((f) => ({
                    ...f,
                    provider: e.target.value,
                    use_operator: false,
                    api_key: "",
                    google_mode: "",
                    base_url: "",
                    model_name: defaultModelNameFor(e.target.value),
                  }))
                }
              >
                {PROVIDERS.map((p) => (
                  <MenuItem key={p.value} value={p.value}>
                    {t(p.label)}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>

            {!vertex && form.provider !== "ollama" && (
              <FormControlLabel
                control={<Checkbox checked={form.use_operator} onChange={(e) => {
                  const checked = e.target.checked;
                  setForm((f) => ({ ...f, use_operator: checked, api_key: "", base_url: "" }));
                }} />}
                label={t("llm.operatorBudget")}
              />
            )}
            {!vertex && (
              <TextField
                disabled={form.use_operator}
                label={t("llm.apiKeyLabel")}
                size="small"
                type="password"
                value={form.api_key}
                onChange={(e) => setForm((f) => ({ ...f, api_key: e.target.value }))}
                placeholder={canRetain ? "•••••••" : ""}
                helperText={
                  form.use_operator
                    ? undefined
                    : canRetain
                      ? t("llm.keyIsSet")
                      : t("llm.destinationKeyRequired")
                }
                fullWidth
              />
            )}

            {form.provider === "google" && (
              <>
                <FormControl size="small" fullWidth>
                  <InputLabel>{t("llm.googleModeLabel")}</InputLabel>
                  <Select inputProps={{ "aria-label": t("llm.googleModeLabel") }}
                    value={form.google_mode}
                    label={t("llm.googleModeLabel")}
                    onChange={(e) =>
                      setForm((f) => ({ ...f, api_key: "", google_mode: e.target.value, use_operator: false }))
                    }
                  >
                    <MenuItem value="">
                      {t("llm.googleModeApiKey")}
                    </MenuItem>
                    <MenuItem value="vertex_ai">
                      {t("llm.googleModeVertexAi")}
                    </MenuItem>
                  </Select>
                </FormControl>
                {form.google_mode === "vertex_ai" && (
                  <Stack direction="row" spacing={1}>
                    <TextField
                      label={t("llm.googleProjectLabel")}
                      size="small"
                      value={form.google_project}
                      onChange={(e) =>
                        setForm((f) => ({ ...f, google_project: e.target.value }))
                      }
                      required
                      helperText={t("llm.vertexProjectRequired")}
                      sx={{ flex: 2 }}
                    />
                    <TextField
                      label={t("llm.googleLocationLabel")}
                      size="small"
                      value={form.google_location}
                      onChange={(e) =>
                        setForm((f) => ({ ...f, google_location: e.target.value }))
                      }
                      required
                      helperText={t("llm.vertexLocationRequired")}
                      sx={{ flex: 1 }}
                    />
                  </Stack>
                )}
              </>
            )}

            {!form.use_operator && (form.provider !== "google" || Boolean(original?.provider === "google" && original.base_url)) && (
              <TextField
                label={t("llm.baseUrlLabel")}
                size="small"
                value={form.base_url}
                onChange={(e) => setForm((f) => ({ ...f, api_key: "", base_url: e.target.value }))}
                placeholder={form.provider === "ollama" ? t("llm.apiUrlPlaceholder") : ""}
                fullWidth
              />
            )}

            <TextField
              label={t("llm.modelNameLabel")}
              size="small"
              value={form.model_name}
              onChange={(e) => setForm((f) => ({ ...f, model_name: e.target.value }))}
              placeholder={defaultModelNameFor(form.provider)}
              fullWidth
            />

            {form.provider === "anthropic" && (
              <TextField
                label={t("llm.anthropicVersionLabel")}
                size="small"
                value={form.anthropic_api_version}
                onChange={(e) =>
                  setForm((f) => ({ ...f, anthropic_api_version: e.target.value }))
                }
                placeholder={t("llm.cutoffPlaceholder")}
                helperText={t("llm.anthropicVersionHelp")}
                fullWidth
              />
            )}

            <Stack direction="row" spacing={1}>
              <TextField
                label={t("llm.maxTokensLabel")}
                size="small"
                type="number"
                inputProps={{ min: 256, max: 131072, step: 1024 }}
                value={form.max_tokens ?? ""}
                placeholder={t("llm.maxTokensProviderDefault")}
                InputLabelProps={{ shrink: true }}
                onChange={(e) => setForm((f) => ({ ...f, max_tokens: e.target.value ? Number(e.target.value) : null }))}
                helperText={t("llm.maxTokensHelp")}
                sx={{ flex: 1 }}
              />
              <TextField
                label={t("llm.temperatureLabel")}
                size="small"
                type="number"
                inputProps={{ step: 0.1, min: 0, max: 2 }}
                value={form.temperature}
                onChange={(e) => setForm((f) => ({ ...f, temperature: Number(e.target.value) }))}
                helperText={t("llm.temperatureHelp")}
                sx={{ flex: 1 }}
              />
              <TextField
                label={t("llm.timeoutLabel")}
                size="small"
                type="number"
                inputProps={{ min: 10, max: 600, step: 10 }}
                value={form.timeout_seconds}
                onChange={(e) =>
                  setForm((f) => ({ ...f, timeout_seconds: Number(e.target.value) }))
                }
                helperText={t("llm.timeoutHelp")}
                sx={{ flex: 1 }}
              />
            </Stack>

            <Box>
              <Button
                variant="outlined"
                size="small"
                onClick={handleTest}
                disabled={testing || missingAuth || !form.model_name.trim()}
              >
                {testing ? (
                  <>
                    <CircularProgress size={14} sx={{ mr: 1 }} /> {t("llm.testing")}
                  </>
                ) : (
                  t("llm.testConnection")
                )}
              </Button>
              {testResult && (
                <Alert severity={testResult.success ? "success" : "error"} sx={{ mt: 1 }}>
                  {testResult.message}
                  {testResult.latency_ms != null && <> (<bdi>{testResult.latency_ms.toFixed(0)} ms</bdi>)</>}
                </Alert>
              )}
            </Box>
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDialogOpen(false)}>{t("llm.cancel")}</Button>
          <Button
            variant="contained"
            onClick={handleSave}
            disabled={
              saving ||
              !form.display_name ||
              !form.model_name.trim() ||
              missingAuth
            }
          >
            {saving ? t("llm.saving") : t("llm.save")}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
