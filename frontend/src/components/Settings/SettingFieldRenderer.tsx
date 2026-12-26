import { useT } from "../../i18n";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  FormControl,
  FormHelperText,
  InputAdornment,
  InputLabel,
  MenuItem,
  Select,
  Slider,
  Stack,
  Switch,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import RestartAltIcon from "@mui/icons-material/RestartAlt";
import type { SystemSettingItem } from "../../api/client";
import CronScheduleField from "./CronScheduleField";
import { prettifyKey } from "./settingLabels";
import {
  buildValue,
  clampRatio,
  resolveControl,
  stringify,
  useSettingDraft,
  type ControlName,
} from "./settingDraft";

type Props = {
  item: SystemSettingItem;
  saving: boolean;
  isWriteBlocked: () => boolean;
  onSave: (value: unknown) => Promise<void>;
};

/**
 * Renders one setting row driven by its registry definition and
 * optional UI metadata (label, ui_group, ui_control, unit).
 *
 * The component chooses a control based on ``ui_control`` (fallback
 * derived from ``type``) and displays a human label with the raw
 * registry key hidden in an affordable secondary line. Description
 * is rendered inline so operators don't need to hover a tooltip.
 *
 * The editable value follows refreshed saved values (see settingDraft.ts);
 * Save stays disabled while an edit conflicts with a newer saved value.
 */
export default function SettingFieldRenderer({ item, saving, isWriteBlocked, onSave }: Props) {
  const t = useT();
  const control = resolveControl(item);
  const {
    draft, dirty, conflict, error, setError, update, resetToDefault, takeSavedValue, keepEdit,
  } = useSettingDraft(item, control);
  const friendlyLabel = item.label ?? prettifyKey(item.key);
  const description = (item.ui_help ?? item.description ?? "").trim();
  const readOnly = Boolean(item.env_var);

  const ERROR_MAP: Record<string, string> = {
    "value is required": t("settings.valueRequired"),
    "must be an integer": t("settings.mustBeInteger"),
    "must be a number": t("settings.mustBeNumber"),
    "invalid JSON": t("settings.invalidJson"),
  };

  function canSave() {
    return dirty && !conflict && !saving && !readOnly && !isWriteBlocked();
  }

  async function handleSave() {
    if (!canSave()) return;
    setError(null);
    try {
      const parsed = buildValue(item, control, draft);
      await onSave(parsed);
    } catch (e) {
      const msg = (e as Error).message;
      setError(ERROR_MAP[msg] ?? msg);
    }
  }

  const savedValueText =
    control === "switch"
      ? t(item.value ? "settings.enabled" : "settings.disabled")
      : stringify(item.value) || t("settings.none");

  return (
    <Box
      sx={{
        py: 1.5,
        px: 0.5,
        borderBottom: 1,
        borderColor: "divider",
        display: "grid",
        gridTemplateColumns: { xs: "1fr", md: "minmax(220px, 1fr) minmax(180px, 2fr) auto" },
        columnGap: 2.5,
        rowGap: 0.5,
        alignItems: "flex-start",
      }}
    >
      <Stack spacing={0.5}>
        <Stack direction="row" spacing={0.75} alignItems="center" flexWrap="wrap">
          <Typography variant="body2" sx={{ fontWeight: 600 }}>
            {friendlyLabel}
          </Typography>
          {item.restart_required && (
            <Tooltip title={t("settings.restartRequiredTooltip")}>
              <Chip
                size="small"
                color="warning"
                variant="outlined"
                icon={<RestartAltIcon />}
                label={t("settings.restartRequired")}
                sx={{ height: 20, fontSize: 11 }}
              />
            </Tooltip>
          )}
          {readOnly && (
            <Chip
              size="small"
              variant="outlined"
              label={t("settings.readOnlyEnv")}
              sx={{ height: 20, fontSize: 11 }}
            />
          )}
        </Stack>
        {description && (
          <Typography variant="caption" color="text.secondary">
            <bdi>{description}</bdi>
          </Typography>
        )}
        <Typography variant="caption" color="text.disabled" sx={{ fontSize: 11 }}>
          {t("settings.defaultValue")} <code>{stringify(item.default) || t("settings.none")}</code>
          {item.unit ? ` · ${item.unit}` : ""}
        </Typography>
      </Stack>

      <Box>
        {renderControl({
          item,
          control,
          text: draft.text,
          setText: (text) => update({ text }),
          bool: draft.bool,
          setBool: (bool) => update({ bool }),
          selectValue: draft.selectValue,
          setSelectValue: (selectValue) => update({ selectValue }),
          numericValue: draft.numericValue,
          setNumericValue: (numericValue) => update({ numericValue }),
          list: draft.list,
          setList: (list) => update({ list }),
          saving,
          readOnly,
          error,
          t,
        })}
        {error && CONTROLS_WITHOUT_HELPER.includes(control) && (
          <FormHelperText error role="alert">{error}</FormHelperText>
        )}
        {conflict && (
          <Alert
            severity="warning"
            sx={{ mt: 1 }}
            action={
              <Stack direction="row" spacing={0.5}>
                <Button color="inherit" size="small" onClick={takeSavedValue}>
                  {t("settings.useSavedValue")}
                </Button>
                <Button color="inherit" size="small" onClick={keepEdit}>
                  {t("settings.keepMyEdit")}
                </Button>
              </Stack>
            }
          >
            {t("settings.changedElsewhere", { value: savedValueText })}
          </Alert>
        )}
      </Box>

      <Stack direction="row" spacing={0.5}>
        <Button
          size="small"
          variant="outlined"
          onClick={resetToDefault}
          disabled={saving || readOnly}
        >
          {t("settings.reset")}
        </Button>
        <Button
          size="small"
          variant="contained"
          aria-label={t("settings.save")}
          onClick={handleSave}
          disabled={!canSave()}
        >
          {saving ? <CircularProgress size={14} /> : t("settings.save")}
        </Button>
      </Stack>
    </Box>
  );
}

// ---------------------------------------------------------------------------
// Control rendering
// ---------------------------------------------------------------------------

/** Controls without a helper line of their own; the row shows their error. */
const CONTROLS_WITHOUT_HELPER: ControlName[] = ["switch", "select-multi", "slider", "hour-of-day"];

const HOUR_OPTIONS = Array.from({ length: 24 }, (_, i) => ({
  value: i,
  label: `${String(i).padStart(2, "0")}:00 UTC`,
}));

function renderControl(args: {
  item: SystemSettingItem;
  control: ControlName;
  text: string;
  setText: (v: string) => void;
  bool: boolean;
  setBool: (v: boolean) => void;
  selectValue: string;
  setSelectValue: (v: string) => void;
  numericValue: number;
  setNumericValue: (v: number) => void;
  list: string[];
  setList: (v: string[]) => void;
  saving: boolean;
  readOnly: boolean;
  error: string | null;
  t: (key: string, vars?: Record<string, string>) => string;
}) {
  const {
    item, control, text, setText, bool, setBool, selectValue, setSelectValue,
    numericValue, setNumericValue, list, setList, saving, readOnly, error, t,
  } = args;
  const disabled = saving || readOnly;
  const fieldLabel = item.label ?? prettifyKey(item.key);

  switch (control) {
    case "switch":
      return (
        <Stack direction="row" spacing={1} alignItems="center">
          <Switch
            checked={bool}
            onChange={(e) => setBool(e.target.checked)}
            disabled={disabled}
          />
          <Typography variant="body2" color="text.secondary">
            {bool ? t("settings.enabled") : t("settings.disabled")}
          </Typography>
        </Stack>
      );

    case "select": {
      const choices = (item.ui_choices ?? []) as string[];
      return (
        <FormControl size="small" fullWidth error={Boolean(error)}>
          <InputLabel>{t("settings.value")}</InputLabel>
          <Select inputProps={{ "aria-label": fieldLabel }}
            label={t("settings.value")}
            value={selectValue}
            onChange={(e) => setSelectValue(String(e.target.value))}
            disabled={disabled}
          >
            {choices.map((c) => (
              <MenuItem key={c} value={c}>
                {c}
              </MenuItem>
            ))}
          </Select>
          {error && <FormHelperText>{error}</FormHelperText>}
        </FormControl>
      );
    }

    case "select-multi": {
      const choices = (item.ui_choices ?? []) as string[];
      return (
        <FormControl size="small" fullWidth error={Boolean(error)}>
          <InputLabel>{t("settings.value")}</InputLabel>
          <Select inputProps={{ "aria-label": t("settings.value") }}
            multiple
            label={t("settings.value")}
            value={list}
            onChange={(e) => {
              const v = e.target.value;
              setList(typeof v === "string" ? v.split(",") : (v as string[]));
            }}
            disabled={disabled}
            renderValue={(selected) => (selected as string[]).join(", ") || t("settings.none")}
          >
            {choices.map((c) => (
              <MenuItem key={c} value={c}>
                {c}
              </MenuItem>
            ))}
          </Select>
        </FormControl>
      );
    }

    case "cron":
      return (
        <CronScheduleField
          value={text}
          onChange={setText}
          disabled={disabled}
          error={error}
        />
      );

    case "slider": {
      const val = clampRatio(numericValue);
      return (
        <Stack direction="row" spacing={2} alignItems="center">
          <Slider
            value={val}
            min={0}
            max={1}
            step={0.01}
            onChange={(_, v) => setNumericValue(Array.isArray(v) ? v[0] : v)}
            disabled={disabled}
            valueLabelDisplay="auto"
            sx={{ flex: 1 }}
          />
          <TextField
            size="small"
            type="number"
            value={val}
            onChange={(e) => setNumericValue(Number(e.target.value))}
            disabled={disabled}
            inputProps={{ step: 0.01, min: 0, max: 1 }}
            sx={{ width: 96 }}
          />
        </Stack>
      );
    }

    case "hour-of-day":
      return (
        <FormControl size="small" fullWidth error={Boolean(error)}>
          <Select inputProps={{ "aria-label": t("settings.value") }}
            value={selectValue}
            onChange={(e) => setSelectValue(String(e.target.value))}
            disabled={disabled}
          >
            {HOUR_OPTIONS.map((h) => (
              <MenuItem key={h.value} value={String(h.value)}>
                {h.label}
              </MenuItem>
            ))}
          </Select>
        </FormControl>
      );

    case "number":
      return (
        <TextField
          size="small"
          fullWidth
          type="number"
          inputProps={{ "aria-label": fieldLabel }}
          value={text}
          onChange={(e) => setText(e.target.value)}
          disabled={disabled}
          error={Boolean(error)}
          helperText={error || undefined}
          InputProps={
            item.unit
              ? { endAdornment: <InputAdornment position="end">{item.unit}</InputAdornment> }
              : undefined
          }
        />
      );

    case "dict":
      return (
        <TextField
          size="small"
          fullWidth
          multiline
          minRows={3}
          value={text}
          onChange={(e) => setText(e.target.value)}
          disabled={disabled}
          error={Boolean(error)}
          helperText={error || t(item.type === "list[str]" ? "settings.jsonStringArray" : "settings.jsonObject")}
          sx={{ "& textarea": { fontFamily: "monospace", fontSize: 12 } }}
        />
      );

    case "url":
      return (
        <TextField
          size="small"
          fullWidth
          placeholder={t("settings.urlPlaceholder")}
          value={text}
          onChange={(e) => setText(e.target.value)}
          disabled={disabled}
          error={Boolean(error)}
          helperText={error || undefined}
        />
      );

    default:
      return (
        <TextField
          size="small"
          fullWidth
          value={text}
          onChange={(e) => setText(e.target.value)}
          disabled={disabled}
          error={Boolean(error)}
          helperText={error || undefined}
          InputProps={
            item.unit
              ? { endAdornment: <InputAdornment position="end">{item.unit}</InputAdornment> }
              : undefined
          }
        />
      );
  }
}
