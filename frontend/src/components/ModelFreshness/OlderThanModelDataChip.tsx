import { Chip, Tooltip } from "@mui/material";
import { useParams } from "react-router-dom";
import { useModel } from "../../api/hooks";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";
import { isOlderThanModelData } from "../../utils/modelDataFreshness";

/**
 * Bug-9023: marks an object whose own refresh is older than the model's
 * data-freshness date. Renders nothing otherwise. Informational only.
 */
export default function OlderThanModelDataChip({
  refreshedAt,
  projectId,
  modelId,
}: {
  refreshedAt: string | null | undefined;
  projectId?: string;
  modelId?: string;
}) {
  const t = useT();
  const params = useParams<{ projectId: string; modelId: string }>();
  const pid = projectId ?? params.projectId ?? "";
  const mid = modelId ?? params.modelId ?? "";
  const model = useModel(pid, mid);
  const modelDate = model.data?.trust_meta?.data_refreshed_at ?? null;
  if (!isOlderThanModelData(refreshedAt, modelDate)) return null;
  return (
    <Tooltip
      title={t("modelFreshness.olderTooltip", {
        time: formatDateTime(modelDate as string),
      })}
    >
      <Chip
        size="small"
        variant="outlined"
        label={t("modelFreshness.olderThanModel")}
        data-testid="older-than-model-data"
        sx={{ ml: 1 }}
      />
    </Tooltip>
  );
}
