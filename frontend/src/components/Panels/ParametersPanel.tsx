import { extractApiError } from "../../utils/extractApiError";
import { useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useT } from "../../i18n";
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
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";

import { parametersApi } from "../../api/client";
import type {
  ModelParameter,
  ModelParameterCreate,
  ModelParameterUpdate,
  ParamType,
} from "../../api/types";
import { useBuilderStore } from "../../store/builderStore";
import { useConfirm } from "../Confirm";
import { recordCreate, recordDelete, recordUpdate } from "../Builder/emitDrawerHistory";
import { captureHistoryVisit } from "../Builder/useHistoryVisit";

type DialogMode = "create" | "edit";

interface FormState {
  name: string;
  display_name: string;
  param_type: ParamType;
  default_value: string;
  allowed_values: string;
  description: string;
}

const EMPTY: FormState = {
  name: "@",
  display_name: "",
  param_type: "string",
  default_value: "",
  allowed_values: "",
  description: "",
};

const PARAM_TYPES: { value: ParamType; i18nKey: string }[] = [
  { value: "string", i18nKey: "parameters.typeString" },
  { value: "number", i18nKey: "parameters.typeNumber" },
  { value: "boolean", i18nKey: "parameters.typeBoolean" },
  { value: "multi_value", i18nKey: "parameters.typeMultiValue" },
  { value: "date_range", i18nKey: "parameters.typeDateRange" },
];

// F-029-04: mirror the backend `_PARAM_NAME_RE = ^@[A-Za-z_]\w*$` so `@1x` /
// `@region-code` fail inline instead of enabling Save then 422-ing.
export const PARAM_NAME_RE = /^@[A-Za-z_][\p{L}\p{N}_]*$/u;

// F-029-05: mirror the backend boolean token set (resolver._coerce). The old
// `v.toLowerCase() === "true"` stored `false` for a modeller who typed `yes`
// or `1` — the opposite of the intended default.
const BOOLEAN_TRUE = new Set(["true", "1", "yes"]);
const BOOLEAN_FALSE = new Set(["false", "0", "no"]);
const DECIMAL_VALUE = /^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]+)?$/i;

/** @internal exported for unit testing (Bug-7661 round-trip guard). */
export function parseDefaultValue(v: string, type: ParamType): unknown {
  if (!v.trim()) return undefined;
  if (type === "number") return v.trim();
  if (type === "boolean") {
    const n = v.trim().toLowerCase();
    if (BOOLEAN_TRUE.has(n)) return true;
    if (BOOLEAN_FALSE.has(n)) return false;
    return undefined; // invalid — gated by defaultValueError before Save
  }
  if (type === "multi_value") {
    // JSON is the lossless editor representation.  Keep accepting the
    // historical comma-separated spelling so existing authored parameters do
    // not become uneditable, but never rewrite a value containing commas or
    // quotes into a different array on the next save.
    try {
      const parsed: unknown = JSON.parse(v);
      if (Array.isArray(parsed)) return parsed;
    } catch {
      // Legacy comma-separated input; handled below.
    }
    return v.split(",").map((s) => s.trim());
  }
  if (type === "date_range") {
    try {
      const parsed: unknown = JSON.parse(v);
      if (
        typeof parsed === "object" &&
        parsed !== null &&
        typeof (parsed as Record<string, unknown>).from === "string" &&
        typeof (parsed as Record<string, unknown>).to === "string"
      ) {
        return {
          from: (parsed as Record<string, string>).from,
          to: (parsed as Record<string, string>).to,
        };
      }
      return undefined;
    } catch {
      return undefined;
    }
  }
  return v;
}

/** F-029-05: return an i18n key for an invalid default (or null when valid),
 *  so Save is blocked and the field shows a reason instead of silently storing
 *  a corrupted value. Matches the backend coercion contract. */
export function defaultValueError(v: string, type: ParamType): string | null {
  if (!v.trim()) return null; // no default is allowed
  if (type === "number") {
    return DECIMAL_VALUE.test(v.trim()) ? null : "parameters.defaultValueNumberError";
  }
  if (type === "boolean") {
    const n = v.trim().toLowerCase();
    return BOOLEAN_TRUE.has(n) || BOOLEAN_FALSE.has(n)
      ? null
      : "parameters.defaultValueBooleanError";
  }
  if (type === "date_range") {
    let parsed: unknown;
    try {
      parsed = JSON.parse(v);
    } catch {
      return "parameters.defaultValueDateRangeError";
    }
    if (
      typeof parsed !== "object" ||
      parsed === null ||
      typeof (parsed as Record<string, unknown>).from !== "string" ||
      typeof (parsed as Record<string, unknown>).to !== "string"
    ) {
      return "parameters.defaultValueDateRangeError";
    }
    const keys = Object.keys(parsed as Record<string, unknown>);
    if (keys.some((key) => key !== "from" && key !== "to")) {
      return "parameters.defaultValueDateRangeError";
    }
  }
  if (type === "multi_value") {
    const parsed = parseDefaultValue(v, type);
    if (!Array.isArray(parsed)) return "parameters.defaultValueMultiValueError";
  }
  return null;
}

/** @internal exported for unit testing (Bug-7661 round-trip guard). */
export function formatDefaultValue(v: unknown, type?: ParamType): string {
  if (v === null || v === undefined) return "";
  // Type-aware JSON is the canonical representation for structured defaults.
  // The optional type keeps the old display helper source-compatible for
  // callers that only need a human-readable catalogue value.
  if (type === "multi_value" && Array.isArray(v)) return JSON.stringify(v);
  if (type === "date_range" && typeof v === "object") return JSON.stringify(v);
  if (Array.isArray(v)) return v.join(", ");
  if (typeof v === "object") return JSON.stringify(v);
  return String(v);
}

function parameterToForm(p: ModelParameter): FormState {
  return {
    name: p.name,
    display_name: p.display_name ?? "",
    param_type: p.param_type,
    default_value: formatDefaultValue(p.default_value, p.param_type),
    allowed_values: Array.isArray(p.allowed_values) ? p.allowed_values.join(", ") : "",
    description: p.description ?? "",
  };
}

function parameterToPayload(p: ModelParameter): Record<string, unknown> {
  return {
    name: p.name,
    display_name: p.display_name ?? null,
    param_type: p.param_type,
    default_value: p.default_value ?? null,
    allowed_values: p.allowed_values ?? null,
    description: p.description ?? null,
  };
}

export default function ParametersPanel() {
  const { projectId = "", modelId = "" } = useParams();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const storeReadOnly = useBuilderStore((s) => s.readOnly);
  const canEdit = !storeReadOnly;  // Bug-8784: backend caller_can_author is authoritative
  const t = useT();

  const [dialogOpen, setDialogOpen] = useState(false);
  const [dialogMode, setDialogMode] = useState<DialogMode>("create");
  const [editing, setEditing] = useState<ModelParameter | null>(null);
  const [form, setForm] = useState<FormState>(EMPTY);
  const [error, setError] = useState<string | null>(null);

  const queryKey = ["parameters", projectId, modelId];

  const { data: params = [], isLoading, isError, error: loadError, refetch: refetchParameters } = useQuery({
    queryKey,
    queryFn: () => parametersApi.list(projectId, modelId),
    enabled: Boolean(projectId && modelId),
  });

  const createMut = useMutation({
    mutationFn: (data: ModelParameterCreate) =>
      parametersApi.create(projectId, modelId, data),
    onMutate: () => captureHistoryVisit(),
    onSuccess: (created, data, visit) => {
      // Bug-9395/F-026-10: parameter drawer writes participate in the same
      // model-scoped undo history as measures and dimensions.
      recordCreate(visit, "parameter", created.id, data as unknown as Record<string, unknown>);
      qc.invalidateQueries({ queryKey });
      closeDialog();
    },
    onError: (err) => setError(extractApiError(err, t("parameters.createError"))),
  });

  const updateMut = useMutation({
    mutationFn: ({ id, data }: { id: string; data: ModelParameterUpdate; prior: Record<string, unknown> }) =>
      parametersApi.update(projectId, modelId, id, data),
    onMutate: () => captureHistoryVisit(),
    onSuccess: (_updated, variables, visit) => {
      recordUpdate(visit, "parameter", variables.id, variables.prior, { ...variables.data });
      qc.invalidateQueries({ queryKey });
      closeDialog();
    },
    onError: (err) => setError(extractApiError(err, t("parameters.updateError"))),
  });

  const deleteMut = useMutation({
    mutationFn: ({ id }: { id: string; prior: Record<string, unknown> }) =>
      parametersApi.delete(projectId, modelId, id),
    onMutate: () => captureHistoryVisit(),
    onSuccess: (_deleted, variables, visit) => {
      recordDelete(visit, "parameter", variables.id, variables.prior);
      qc.invalidateQueries({ queryKey });
    },
  });

  function openCreate() {
    setForm(EMPTY);
    setDialogMode("create");
    setEditing(null);
    setError(null);
    setDialogOpen(true);
  }

  function openEdit(p: ModelParameter) {
    setForm(parameterToForm(p));
    setDialogMode("edit");
    setEditing(p);
    setError(null);
    setDialogOpen(true);
  }

  function closeDialog() {
    setDialogOpen(false);
    setError(null);
  }

  function handleSave() {
    const defaultVal = parseDefaultValue(form.default_value, form.param_type);
    const allowedVals = form.allowed_values.trim()
      ? form.allowed_values.split(",").map((s) => s.trim())
      : undefined;

    if (dialogMode === "create") {
      createMut.mutate({
        name: form.name,
        display_name: form.display_name || undefined,
        param_type: form.param_type,
        default_value: defaultVal,
        allowed_values: allowedVals,
        description: form.description || undefined,
      });
    } else if (editing) {
      const previous = parameterToForm(editing);
      const typeChanged = form.param_type !== previous.param_type;
      const data: ModelParameterUpdate = {
        ...(form.name !== previous.name ? { name: form.name } : {}),
        ...(form.display_name !== previous.display_name ? { display_name: form.display_name || null } : {}),
        ...(typeChanged ? { param_type: form.param_type } : {}),
        ...(typeChanged || form.default_value !== previous.default_value ? { default_value: defaultVal ?? null } : {}),
        ...(form.allowed_values !== previous.allowed_values ? { allowed_values: allowedVals ?? null } : {}),
        ...(form.description !== previous.description ? { description: form.description || null } : {}),
      };
      const fields = Object.keys(data);
      if (!fields.length) {
        closeDialog();
        return;
      }
      const oldValues = parameterToPayload(editing);
      const prior = Object.fromEntries(fields.map((field) => [field, oldValues[field]]));
      updateMut.mutate({ id: editing.id, data, prior });
    }
  }

  async function handleDelete(p: ModelParameter) {
    const ok = await confirm({
      title: t("parameters.deleteConfirmTitle"),
      message: t("parameters.deleteConfirmMessage", { name: p.name }),
      confirmLabel: t("common.delete"),
    });
    if (ok) deleteMut.mutate({ id: p.id, prior: parameterToPayload(p) });
  }

  const isPending = createMut.isPending || updateMut.isPending;
  // F-029-04: enforce the backend name grammar inline.
  const nameValid = form.name === editing?.name
    || (PARAM_NAME_RE.test(form.name) && Array.from(form.name).length <= 128);
  // F-029-05: block Save on a default that would be silently corrupted or 422.
  const defaultValErrorKey = defaultValueError(form.default_value, form.param_type);

  return (
    <Box sx={{ p: 2, overflow: "auto" }}>
      <Box display="flex" alignItems="center" justifyContent="space-between" mb={2}>
        <Typography variant="subtitle1" fontWeight={700}>
          {t("parameters.title")}
        </Typography>
        {canEdit && (
          <Button
            size="small"
            startIcon={<AddIcon />}
            variant="contained"
            onClick={openCreate}
          >
            {t("parameters.addButton")}
          </Button>
        )}
      </Box>

      <Typography variant="body2" color="text.secondary" mb={2}>
        {t("parameters.description")}
      </Typography>

      {isLoading && <CircularProgress size={20} />}
      {isError && (
        <Alert severity="error" sx={{ mb: 1 }} action={<Button color="inherit" onClick={() => void refetchParameters()}>{t("common.retry")}</Button>}>
          {extractApiError(loadError, t("parameters.loadFailed"))}
        </Alert>
      )}

      {deleteMut.isError && (
        <Alert severity="error" sx={{ mb: 1 }} onClose={() => deleteMut.reset()}>
          {extractApiError(deleteMut.error, t("parameters.deleteError"))}
        </Alert>
      )}

      {!isLoading && !isError && params.length === 0 && (
        <Typography variant="body2" color="text.secondary">
          {t("parameters.emptyMessage")}
        </Typography>
      )}

      <Stack spacing={1.5}>
        {params.map((p: ModelParameter) => (
          <Card key={p.id} variant="outlined">
            <CardContent sx={{ py: 1.5, "&:last-child": { pb: 1.5 } }}>
              <Box display="flex" alignItems="center" justifyContent="space-between">
                <Box>
                  <Typography variant="subtitle2" fontFamily="monospace">
                    {p.name}
                  </Typography>
                  {p.display_name && (
                    <Typography variant="caption" color="text.secondary">
                      {p.display_name}
                    </Typography>
                  )}
                </Box>
                <Box display="flex" alignItems="center" gap={0.5}>
                  <Chip label={p.param_type} size="small" variant="outlined" />
                  {canEdit && (
                    <>
                      <Button size="small" startIcon={<EditIcon />} onClick={() => openEdit(p)}>
                        {t("common.edit")}
                      </Button>
                      <Button
                        size="small"
                        startIcon={<DeleteIcon />}
                        disabled={deleteMut.isPending}
                        onClick={() => handleDelete(p)}
                      >
                        {t("common.delete")}
                      </Button>
                    </>
                  )}
                </Box>
              </Box>
              {p.description && (
                <Typography variant="body2" color="text.secondary" mt={0.5}>
                  <bdi>{p.description}</bdi>
                </Typography>
              )}
              <Box display="flex" gap={2} mt={1}>
                <Typography variant="caption" color="text.secondary">
                  {t("parameters.defaultLabel")}: <bdi>{p.default_value !== null ? formatDefaultValue(p.default_value, p.param_type) : t("parameters.noneValue")}</bdi>
                </Typography>
                {p.allowed_values && (
                  <Typography variant="caption" color="text.secondary">
                    {t("parameters.allowedLabel")}: <bdi>{Array.isArray(p.allowed_values) ? p.allowed_values.join(", ") : t("common.separator")}</bdi>
                  </Typography>
                )}
              </Box>
            </CardContent>
          </Card>
        ))}
      </Stack>

      <Dialog open={dialogOpen} onClose={closeDialog} maxWidth="sm" fullWidth>
        <DialogTitle>
          {dialogMode === "create" ? t("parameters.createDialogTitle") : t("parameters.editDialogTitle")}
        </DialogTitle>
        <DialogContent>
          {error && (
            <Alert severity="error" sx={{ mb: 2 }}>
              {error}
            </Alert>
          )}
          <TextField
            label={t("parameters.nameLabel")}
            fullWidth
            margin="normal"
            value={form.name}
            onChange={(e) => setForm({ ...form, name: e.target.value })}
            placeholder={t("parameters.namePlaceholder")}
            helperText={t("parameters.nameHelperText")}
            error={form.name.length > 0 && !nameValid}
          />
          <TextField
            label={t("parameters.displayNameLabel")}
            fullWidth
            margin="normal"
            value={form.display_name}
            onChange={(e) => setForm({ ...form, display_name: e.target.value })}
            placeholder={t("parameters.displayNamePlaceholder")}
          />
          <TextField
            select
            label={t("parameters.typeLabel")}
            fullWidth
            margin="normal"
            value={form.param_type}
            onChange={(e) => setForm({ ...form, param_type: e.target.value as ParamType })}
          >
            {PARAM_TYPES.map((pt) => (
              <MenuItem key={pt.value} value={pt.value}>
                {t(pt.i18nKey)}
              </MenuItem>
            ))}
          </TextField>
          <TextField
            label={t("parameters.defaultValueLabel")}
            fullWidth
            margin="normal"
            value={form.default_value}
            onChange={(e) => setForm({ ...form, default_value: e.target.value })}
            error={Boolean(defaultValErrorKey)}
            helperText={
              defaultValErrorKey
                ? t(defaultValErrorKey)
                : form.param_type === "date_range"
                  ? t("parameters.defaultValueDateRangeHelper")
                  : form.param_type === "multi_value"
                    ? t("parameters.defaultValueMultiHelper")
                    : undefined
            }
          />
          <TextField
            label={t("parameters.allowedValuesLabel")}
            fullWidth
            margin="normal"
            value={form.allowed_values}
            onChange={(e) => setForm({ ...form, allowed_values: e.target.value })}
            helperText={t("parameters.allowedValuesHelper")}
          />
          <TextField
            label={t("parameters.descriptionLabel")}
            fullWidth
            margin="normal"
            multiline
            rows={2}
            value={form.description}
            onChange={(e) => setForm({ ...form, description: e.target.value })}
          />
        </DialogContent>
        <DialogActions>
          <Button onClick={closeDialog}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            disabled={isPending || !nameValid || Boolean(defaultValErrorKey)}
            onClick={handleSave}
          >
            {isPending ? <CircularProgress size={16} /> : dialogMode === "create" ? t("common.create") : t("common.save")}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
