import { useState } from "react";
import {
  Autocomplete,
  Checkbox,
  FormControl,
  FormControlLabel,
  InputLabel,
  MenuItem,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";

import { useT } from "../../i18n";
import type { Dimension } from "../../api/types";
import type { BusinessTimeWindow, TimeWindowPreset } from "../../api/types_domains/kpis";
import { TIME_WINDOW_PRESETS } from "./businessDefinition";

type Props = {
  timeWindow: BusinessTimeWindow;
  onChange: (tw: BusinessTimeWindow) => void;
  timeDimensions: Dimension[];
  disabledReasons?: Record<string, string>;
};

export function KpiTimeWindowPicker({ timeWindow, onChange, timeDimensions, disabledReasons = {} }: Props) {
  const t = useT();

  function patch(p: Partial<BusinessTimeWindow>) {
    onChange({ ...timeWindow, ...p });
  }

  const selectedDim = timeDimensions.find((d) => d.id === timeWindow.dimension_id) ?? null;
  const isCustom = timeWindow.preset === "custom_range";
  // A bound that is not a plain date is a date expression (CURRENT_DATE,
  // DATE_TRUNC('month', now()) ...); the same two fields carry either.
  const isPlainDate = (v?: string) => !v || /^\d{4}-\d{2}-\d{2}$/.test(v);
  const [useExpressions, setUseExpressions] = useState(
    !isPlainDate(timeWindow.start) || !isPlainDate(timeWindow.end),
  );

  return (
    <Stack spacing={2}>
      <Typography variant="caption" color="text.secondary" display="block">
        {t("kpiBusiness.timeWindowSection")}
      </Typography>

      <Autocomplete
        size="small"
        options={timeDimensions}
        getOptionDisabled={row => !!disabledReasons[row.id]}
        getOptionLabel={(d) => d.display_name || d.name}
        value={selectedDim}
        onChange={(_, v) => { if (!v || !disabledReasons[v.id]) patch({ dimension_id: v?.id }); }}
        renderInput={(params) => (
          <TextField {...params} label={t("kpiBusiness.timeDimension")} />
        )}
        isOptionEqualToValue={(a, b) => a.id === b.id}
      />

      <FormControl size="small" fullWidth>
        <InputLabel>{t("kpiBusiness.timePreset")}</InputLabel>
        <Select inputProps={{ "aria-label": t("kpiBusiness.timePreset") }}
          label={t("kpiBusiness.timePreset")}
          value={timeWindow.preset ?? ""}
          onChange={(e) =>
            patch({
              preset: (e.target.value as TimeWindowPreset) || undefined,
              start: undefined,
              end: undefined,
            })
          }
        >
          <MenuItem value="">{t("kpiBusiness.noTimeWindow")}</MenuItem>
          {TIME_WINDOW_PRESETS.map((tw) => (
            <MenuItem key={tw.preset} value={tw.preset}>
              {t(tw.labelKey)}
            </MenuItem>
          ))}
        </Select>
      </FormControl>

      {isCustom && (
        <Stack spacing={1}>
          <Stack direction="row" spacing={1}>
            <TextField
              size="small"
              type={useExpressions ? "text" : "date"}
              label={t(useExpressions ? "kpiBusiness.startExpression" : "kpiBusiness.startDate")}
              placeholder={useExpressions ? "DATE_TRUNC('month', CURRENT_DATE)" : undefined}
              InputLabelProps={{ shrink: true }}
              value={timeWindow.start ?? ""}
              onChange={(e) => patch({ start: e.target.value || undefined })}
              sx={{ flex: 1 }}
            />
            <TextField
              size="small"
              type={useExpressions ? "text" : "date"}
              label={t(useExpressions ? "kpiBusiness.endExpression" : "kpiBusiness.endDate")}
              placeholder={useExpressions ? "CURRENT_DATE" : undefined}
              InputLabelProps={{ shrink: true }}
              value={timeWindow.end ?? ""}
              onChange={(e) => patch({ end: e.target.value || undefined })}
              sx={{ flex: 1 }}
            />
          </Stack>
          <FormControlLabel
            control={
              <Checkbox
                size="small"
                checked={useExpressions}
                onChange={(e) => {
                  setUseExpressions(e.target.checked);
                  if (!e.target.checked) {
                    patch({
                      start: isPlainDate(timeWindow.start) ? timeWindow.start : undefined,
                      end: isPlainDate(timeWindow.end) ? timeWindow.end : undefined,
                    });
                  }
                }}
              />
            }
            label={
              <Typography variant="body2">{t("kpiBusiness.useDateExpressions")}</Typography>
            }
          />
          {useExpressions && (
            <Typography variant="caption" color="text.secondary">
              {t("kpiBusiness.dateExpressionHelp")}
            </Typography>
          )}
        </Stack>
      )}

      {timeWindow.preset && (
        <FormControlLabel
          control={
            <Checkbox
              size="small"
              checked={timeWindow.include_incomplete_period ?? false}
              onChange={(e) => patch({ include_incomplete_period: e.target.checked })}
            />
          }
          label={
            <Typography variant="body2">
              {t("kpiBusiness.includeIncompletePeriod")}
            </Typography>
          }
        />
      )}
    </Stack>
  );
}
