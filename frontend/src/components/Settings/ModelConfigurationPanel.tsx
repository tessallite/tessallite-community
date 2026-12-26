import { useMemo, useState } from "react";
import { useT } from "../../i18n";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  InputAdornment,
  MenuItem,
  Stack,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import ClearIcon from "@mui/icons-material/Clear";
import { modelSettingsApi, type ModelSettingItem } from "../../api/client";
import CronScheduleField from "./CronScheduleField";
import { prettifyKey } from "./settingLabels";

export default function ModelConfigurationPanel({
  projectId,
  modelId,
  group,
}: {
  projectId: string;
  // Absent = the project's own settings (project-level defaults).
  modelId?: string;
  // The service's stable group id (ui_group_id), never the group's label.
  group: string;
}) {
  const t = useT();
  const qc = useQueryClient();
  const projectScope = !modelId;

  const settings = useQuery({
    queryKey: ["model-settings", projectId, modelId ?? "(project)"],
    queryFn: () => modelSettingsApi.list(projectId, modelId),
    enabled: Boolean(projectId),
  });

  const writeMutation = useMutation({
    mutationFn: ({ key, value }: { key: string; value: unknown }) =>
      modelSettingsApi.put(projectId, modelId, key, value),
    onSuccess: () => {
      // A project default changes every model's effective value, and a
      // model setting such as its currency is also carried on the model
      // itself (Model.display_currency), so refresh both.
      qc.invalidateQueries({ queryKey: ["model-settings", projectId] });
      qc.invalidateQueries({ queryKey: ["models", projectId] });
    },
  });

  const visible = useMemo(() => {
    const items = (settings.data?.items ?? []).filter((it) => it.ui_group_id === group);
    items.sort((a, b) => (a.label ?? a.key).localeCompare(b.label ?? b.key));
    return items;
  }, [settings.data, group]);

  if (!projectId) {
    return (
      <Alert severity="info" sx={{ m: 2 }}>
        {t("modelConfig.openModelToView")}
      </Alert>
    );
  }
  if (settings.isLoading) {
    return (
      <Box sx={{ p: 4, textAlign: "center" }}>
        <CircularProgress size={24} />
      </Box>
    );
  }
  if (settings.error) {
    return (
      <Alert severity="error" sx={{ m: 2 }}>
        {t("modelConfig.failedToLoad", { message: (settings.error as Error).message })}
      </Alert>
    );
  }

  return (
    <Box>
      <Alert severity="info" sx={{ mb: 1.5, fontSize: 12 }}>
        {t(projectScope ? "modelConfig.projectSettingsInfo" : "modelConfig.modelSettingsInfo")}
      </Alert>
      {writeMutation.error && (
        <Alert severity="error" sx={{ mb: 1.5, fontSize: 12 }}>
          {errorDetail(writeMutation.error)}
        </Alert>
      )}

      {visible.length === 0 ? (
        <Typography color="text.secondary">{t("modelConfig.noSettingsInGroup")}</Typography>
      ) : (
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: { xs: "1fr", md: "1fr 1fr" },
            gap: 2,
          }}
        >
          {visible.map((item) => (
            <Box
              // A saved or cleared value remounts the row, so the field shows
              // the stored value rather than the text typed before.
              key={`${item.key}:${stringify(item.own_value)}:${stringify(item.effective_value)}`}
              sx={{
                p: 1.5,
                border: 1,
                borderColor: "divider",
                borderRadius: 1,
              }}
            >
              <ModelOverrideRow
                item={item}
                saving={writeMutation.isPending}
                onSave={(value) =>
                  writeMutation.mutate({ key: item.key, value })
                }
                onClear={() =>
                  writeMutation.mutate({ key: item.key, value: null })
                }
              />
            </Box>
          ))}
        </Box>
      )}
    </Box>
  );
}

function ModelOverrideRow({
  item,
  saving,
  onSave,
  onClear,
}: {
  item: ModelSettingItem;
  saving: boolean;
  onSave: (value: unknown) => void;
  onClear: () => void;
}) {
  const t = useT();
  const inheritedDisplay = stringify(item.effective_value);
  const hasOwn = item.own_value !== null && item.own_value !== undefined;
  const initial = hasOwn ? stringify(item.own_value) : "";
  const [draft, setDraft] = useState<string>(initial);
  const [boolDraft, setBoolDraft] = useState<boolean>(
    hasOwn ? Boolean(item.own_value) : Boolean(item.effective_value),
  );
  const [error, setError] = useState<string | null>(null);

  const friendlyLabel = item.label ?? prettifyKey(item.key);
  const description = (item.ui_help ?? item.description ?? "").trim();
  const control = item.ui_control ?? defaultControl(item.type);
  const dirty =
    control === "switch"
      ? boolDraft !== (hasOwn ? Boolean(item.own_value) : Boolean(item.effective_value))
      : draft !== initial;

  function handleSave() {
    setError(null);
    if (control === "switch") {
      onSave(boolDraft);
      return;
    }
    if (draft.trim() === "") {
      onClear();
      return;
    }
    try {
      onSave(parseValue(item.type, draft));
    } catch (e) {
      setError(t((e as Error).message));
    }
  }

  return (
    <Stack spacing={1}>
      <Stack direction="row" spacing={0.75} alignItems="center" flexWrap="wrap">
        <Typography variant="body2" sx={{ fontWeight: 600 }}>
          {friendlyLabel}
        </Typography>
        {hasOwn && (
          <Typography variant="caption" sx={{ color: "primary.main", fontWeight: 600, fontSize: 11 }}>
            {t("modelConfig.overridden")}
          </Typography>
        )}
      </Stack>
      {description && (
        <Typography variant="caption" color="text.secondary">
          <bdi>{description}</bdi>
        </Typography>
      )}
      <Typography variant="caption" color="text.disabled" sx={{ fontSize: 11 }}>
        {t("modelConfig.inherits")} <code>{inheritedDisplay || t("modelConfig.unset")}</code>
        {item.unit ? ` · ${item.unit}` : ""}
      </Typography>

      <Box>
        {control === "switch" ? (
          <Stack direction="row" spacing={1} alignItems="center">
            <Switch
              checked={boolDraft}
              onChange={(e) => setBoolDraft(e.target.checked)}
              disabled={saving}
            />
            <Typography variant="body2" color="text.secondary">
              {boolDraft ? t("modelConfig.enabled") : t("modelConfig.disabled")}
            </Typography>
          </Stack>
        ) : control === "cron" ? (
          <CronScheduleField
            value={draft || inheritedDisplay}
            onChange={setDraft}
            disabled={saving}
            error={error}
          />
        ) : control === "select" ? (
          <TextField
            select size="small" fullWidth value={draft} disabled={saving}
            onChange={(event) => setDraft(event.target.value)}
            error={Boolean(error)} helperText={error}
            inputProps={{ "aria-label": friendlyLabel }}
          >
            {draft && !(item.ui_choices ?? []).some((choice) =>
              (typeof choice === "object" && choice !== null
                ? String((choice as { value: unknown }).value) : String(choice)) === draft,
            ) && <MenuItem value={draft} disabled>{draft}</MenuItem>}
            {(item.ui_choices ?? []).map((choice) => {
              const option = typeof choice === "object" && choice !== null
                ? choice as { value: string; label: string }
                : { value: String(choice), label: String(choice) };
              return <MenuItem key={option.value} value={option.value}>
                {option.value === "" ? t("modelConfig.useModelTarget") : option.label}
              </MenuItem>;
            })}
          </TextField>
        ) : (
          <TextField
            size="small"
            fullWidth
            type={control === "number" || control === "slider" ? "number" : "text"}
            placeholder={inheritedDisplay || t("modelConfig.noInheritedValue")}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            disabled={saving}
            error={Boolean(error)}
            helperText={error || (hasOwn ? t("modelConfig.overridesProject") : t("modelConfig.blankInherit"))}
            InputProps={
              item.unit
                ? { endAdornment: <InputAdornment position="end">{item.unit}</InputAdornment> }
                : undefined
            }
          />
        )}
      </Box>

      <Stack direction="row" spacing={0.5} justifyContent="flex-end">
        {hasOwn && (
          <Button
            size="small"
            variant="outlined"
            onClick={onClear}
            disabled={saving}
            startIcon={<ClearIcon />}
          >
            {t("modelConfig.clear")}
          </Button>
        )}
        <Button
          size="small"
          variant="contained"
          onClick={handleSave}
          disabled={!dirty || saving}
        >
          {saving ? <CircularProgress size={14} /> : t("modelConfig.save")}
        </Button>
      </Stack>
    </Stack>
  );
}

// The API's validation message (for example an unknown currency code), not
// just the HTTP status line.
function errorDetail(error: unknown): string {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  return typeof detail === "string" ? detail : (error as Error).message;
}

function defaultControl(type: string): string {
  if (type === "bool") return "switch";
  if (type === "cron") return "cron";
  if (type === "int" || type === "float") return "number";
  return "text";
}

function stringify(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function parseValue(type: string, raw: string): unknown {
  if (type === "int") {
    const n = Number(raw);
    if (!Number.isFinite(n) || !Number.isInteger(n)) {
      throw new Error("modelConfig.mustBeInteger");
    }
    return n;
  }
  if (type === "float") {
    const n = Number(raw);
    if (!Number.isFinite(n)) throw new Error("modelConfig.mustBeNumber");
    return n;
  }
  if (type === "bool") return raw.trim().toLowerCase() === "true";
  if (type === "list[str]") {
    return raw
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
  }
  if (type === "dict") {
    try {
      return JSON.parse(raw);
    } catch {
      throw new Error("modelConfig.invalidJson");
    }
  }
  return raw;
}
