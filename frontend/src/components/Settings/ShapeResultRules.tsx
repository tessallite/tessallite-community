import { FormControl, InputLabel, MenuItem, Select, Stack, Typography } from "@mui/material";
import { useT } from "../../i18n";
import {
  RESULT_RULE_CHARTS,
  resultRuleChart,
  setResultRule,
  type ShapeEntry,
} from "./shapesForm";

type Props = {
  entry: ShapeEntry;
  disabled: boolean;
  onChange: (updater: (entry: ShapeEntry) => ShapeEntry) => void;
};

/** Per-shape presentation overrides decided from the executed result. */
export default function ShapeResultRules({ entry, disabled, onChange }: Props) {
  const t = useT();
  return (
    <Stack spacing={1.5}>
      <Typography variant="subtitle2">{t("agent.shapes.resultRules.title")}</Typography>
      {Object.entries(RESULT_RULE_CHARTS).map(([when, charts]) => (
        <FormControl
          key={when}
          fullWidth
          disabled={disabled}
          sx={{ "& .MuiInputBase-root": { minHeight: 44 } }}
        >
          <InputLabel id={`qs-rule-${when}`} shrink>
            {t(`agent.shapes.resultRules.when.${when}`)}
          </InputLabel>
          <Select
            labelId={`qs-rule-${when}`}
            label={t(`agent.shapes.resultRules.when.${when}`)}
            value={resultRuleChart(entry, when)}
            displayEmpty
            notched
            onChange={(e) => {
              const chart = String(e.target.value);
              onChange((current) => setResultRule(current, when, chart));
            }}
          >
            <MenuItem value="">{t("agent.shapes.resultRules.keep")}</MenuItem>
            {charts.map((chart) => (
              <MenuItem key={chart} value={chart}>
                {t(`agent.shapes.charts.${chart}`)}
              </MenuItem>
            ))}
          </Select>
        </FormControl>
      ))}
      <Typography variant="caption" color="text.secondary">
        {t("agent.shapes.resultRules.help")}
      </Typography>
    </Stack>
  );
}
