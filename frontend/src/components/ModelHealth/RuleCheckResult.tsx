import { Typography } from "@mui/material";
import type { DataQualityRule } from "../../api/types";
import { useT } from "../../i18n";

export default function RuleCheckResult({ rule }: { rule: DataQualityRule }) {
  const t = useT();
  if (rule.last_check_error) {
    return (
      <>
        <Typography component="div" variant="body2" color="warning.main">
          {t("dataQuality.checkCouldNotRun")}
        </Typography>
        <Typography component="div" variant="caption">{rule.last_check_error}</Typography>
      </>
    );
  }
  return rule.last_violation_count ?? t(rule.last_checked_at
    ? "dataQuality.checkResultUnavailable"
    : "dataQuality.notChecked");
}
