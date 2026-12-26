import { Box, Typography } from "@mui/material";
import type { SavingFigure, WindowSavings } from "../../api/types";
import { useT } from "../../i18n";
import { formatDate } from "../../i18n/dates";

export function savingBaseline(
  figure: SavingFigure,
  t: ReturnType<typeof useT>,
): string {
  if (!figure.baseline_from || !figure.baseline_to) return "";
  const from = formatDate(figure.baseline_from);
  const to = formatDate(figure.baseline_to);
  return t("usageAnalytics.savingBaseline", {
    count: figure.matched_runs,
    dates: from === to ? from : `${from} – ${to}`,
    matched: figure.matched_runs,
  });
}

export function SavingFigures({
  savings,
  format,
}: {
  savings: WindowSavings | null | undefined;
  format: (value: number) => string;
}) {
  const t = useT();
  return (
    <>
      <Box>
        <Typography variant="caption" color="text.secondary" display="block">
          {t("usageAnalytics.measuredSaving")}
        </Typography>
        <Typography variant="body2">
          <bdi>{savings?.measured ? format(savings.measured.amount) : t("usageAnalytics.savingUnknown")}</bdi>
        </Typography>
        {savings?.measured && (
          <Typography variant="caption" color="text.secondary">
            {t("usageAnalytics.savingCoverage", {
              count: savings.accelerated_runs,
              matched: savings.measured.matched_runs,
              accelerated: savings.accelerated_runs,
            })}
          </Typography>
        )}
        {(savings?.measured || savings?.estimated) && (
          <Typography variant="caption" color="text.secondary" display="block">
            {t("usageAnalytics.savingPopulation")}
          </Typography>
        )}
      </Box>
      {savings?.estimated && (
        <Box>
          <Typography variant="caption" color="text.secondary" display="block">
            {t("usageAnalytics.estimatedSaving")}
          </Typography>
          <Typography variant="body2"><bdi>{format(savings.estimated.amount)}</bdi></Typography>
          <Typography variant="caption" color="text.secondary">
            {savingBaseline(savings.estimated, t)}
          </Typography>
        </Box>
      )}
    </>
  );
}
