import { FormControl, InputLabel, MenuItem, Select } from "@mui/material";
import { useT } from "../../i18n";

export interface FrequencyPreset {
  value: string;
  cron: string | null;
}

const PRESET_VALUES: Array<{ value: string; cron: string | null; key: string }> = [
  { value: "manual", key: "frequency.manualOnly", cron: null },
  { value: "every_6h", key: "frequency.every6h", cron: "0 */6 * * *" },
  { value: "every_12h", key: "frequency.every12h", cron: "0 */12 * * *" },
  { value: "daily_2am", key: "frequency.daily2am", cron: "0 2 * * *" },
  { value: "daily_5am", key: "frequency.daily5am", cron: "0 5 * * *" },
  { value: "weekly_mon", key: "frequency.weeklyMon", cron: "0 5 * * 1" },
];

export function cronToPreset(cron: string | null): string {
  if (!cron) return "manual";
  return PRESET_VALUES.find((p) => p.cron === cron)?.value ?? cron;
}

export function presetToCron(preset: string): string | null {
  const option = PRESET_VALUES.find((p) => p.value === preset);
  return option ? option.cron : preset;
}

export function cronToLabel(cron: string | null, t: ReturnType<typeof useT>): string {
  const preset = PRESET_VALUES.find((p) => p.cron === cron);
  return preset ? t(preset.key) : t("frequency.custom", { cron: cron ?? "" });
}

interface Props {
  value: string;
  onChange: (preset: string) => void;
  disabled?: boolean;
  size?: "small" | "medium";
}

export default function FrequencyPicker({ value, onChange, disabled, size = "small" }: Props) {
  const t = useT();

  return (
    <FormControl size={size} fullWidth disabled={disabled} data-testid="frequency-picker">
      <InputLabel>{t("frequency.rebuildFrequencyLabel")}</InputLabel>
      <Select inputProps={{ "aria-label": t("frequency.rebuildFrequencyLabel") }}
        value={value}
        label={t("frequency.rebuildFrequencyLabel")}
        onChange={(e) => onChange(e.target.value)}
        data-testid="frequency-picker-select"
      >
        {!PRESET_VALUES.some((p) => p.value === value) && (
          <MenuItem value={value}>{t("frequency.custom", { cron: value })}</MenuItem>
        )}
        {PRESET_VALUES.map((p) => (
          <MenuItem key={p.value} value={p.value}>
            {t(p.key as any)}
          </MenuItem>
        ))}
      </Select>
    </FormControl>
  );
}
