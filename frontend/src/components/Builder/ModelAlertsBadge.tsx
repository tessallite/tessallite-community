import { Badge, IconButton, Tooltip } from "@mui/material";
import ReportProblemOutlinedIcon from "@mui/icons-material/ReportProblemOutlined";
import { useQuery } from "@tanstack/react-query";
import { alertsApi } from "../../api/client";
import { useBuilderStore } from "../../store/builderStore";
import { useT } from "../../i18n";

/**
 * Open model alerts in the Model Builder header. Reads the same count query
 * as Model Health (same cache key and refresh interval), so it adds no
 * polling of its own; a click opens Model Health.
 */
export default function ModelAlertsBadge({ projectId, modelId }: { projectId: string; modelId: string }) {
  const t = useT();
  const setMiniTab = useBuilderStore((s) => s.setMiniTab);
  const count = useQuery({
    queryKey: ["alerts", projectId, modelId, "count"],
    queryFn: () => alertsApi.count(projectId, modelId),
    refetchInterval: 30000,
    enabled: !!projectId && !!modelId,
  });
  const open = count.data?.total ?? 0;
  const label = t("builder.openAlertsTooltip", { count: String(open) });
  return (
    <Tooltip title={label}>
      <IconButton size="small" aria-label={label} data-testid="btn-model-alerts" onClick={() => setMiniTab("matrix")}>
        <Badge badgeContent={open} max={99} color="warning" overlap="circular">
          <ReportProblemOutlinedIcon fontSize="small" />
        </Badge>
      </IconButton>
    </Tooltip>
  );
}
