/**
 * Summarises the selected grain, measures and statistics during aggregate creation.
 */
import { useT } from "../i18n";
import {
  Alert,
  Box,
  Stack,
  Typography,
} from "@mui/material";
import CheckCircleIcon from "@mui/icons-material/CheckCircle";
import WarningIcon from "@mui/icons-material/Warning";
import type { Measure } from "../api/types";

interface Props {
  selectedDimensions: string[];
  selectedMeasures: Measure[];
  includeQuantiles: boolean;
  includeStats?: boolean;
}

export default function AggregateEstimate({
  selectedDimensions,
  selectedMeasures,
  includeQuantiles,
  includeStats = false,
}: Props) {
  const t = useT();
  const nonAdditive = selectedMeasures.filter((m) => !m.is_additive);
  const hasNonAdditive = nonAdditive.length > 0;

  const grainOk = selectedDimensions.length >= 1;
  const measureOk = selectedMeasures.length >= 1;

  return (
    <Box sx={{ p: 2, border: "1px solid", borderColor: "divider", borderRadius: 1, bgcolor: "grey.50" }}>
      <Stack spacing={1}>
        <Box display="flex" alignItems="center" gap={1}>
          {grainOk ? <CheckCircleIcon color="success" fontSize="small" /> : <WarningIcon color="warning" fontSize="small" />}
          <Typography variant="body2">
            {t("aggEstimate.grain", {
              dims:
                selectedDimensions.length > 0
                  ? selectedDimensions.join(", ")
                  : t("aggEstimate.noneSelected"),
            })}
          </Typography>
        </Box>

        <Box display="flex" alignItems="center" gap={1}>
          {measureOk ? <CheckCircleIcon color="success" fontSize="small" /> : <WarningIcon color="warning" fontSize="small" />}
          <Typography variant="body2">
            {t("aggEstimate.measures", {
              measures:
                selectedMeasures.length > 0
                  ? selectedMeasures.map((m) => m.name).join(", ")
                  : t("aggEstimate.noneSelected"),
            })}
          </Typography>
        </Box>

        {includeQuantiles && (
          <Box display="flex" alignItems="center" gap={1}>
            <CheckCircleIcon color="info" fontSize="small" />
            <Typography variant="body2">{t("aggEstimate.quantileNote")}</Typography>
          </Box>
        )}

        {includeStats && (
          <Box display="flex" alignItems="center" gap={1}>
            <CheckCircleIcon color="info" fontSize="small" />
            <Typography variant="body2">{t("aggEstimate.statsNote")}</Typography>
          </Box>
        )}
      </Stack>

      {hasNonAdditive && (
        <Alert severity="warning" icon={<WarningIcon />} sx={{ mt: 1.5 }}>
          {t("aggEstimate.exactGrainForNonAdditive", {
            measures: nonAdditive.map((m) => m.name).join(", "),
          })}
        </Alert>
      )}
    </Box>
  );
}
