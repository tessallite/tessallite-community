import {
  Alert,
  AlertTitle,
  Box,
  Button,
  List,
  ListItem,
  ListItemText,
  Typography,
} from "@mui/material";
import { useT } from "../../i18n";
import type {
  DeployRefusalDetail,
  FactGroupAssistantBlockedDetail,
  FactGroupAssistantBlockedItem,
} from "../../api/versionsApi";

/** Builder panel that resolves a refusal: joins or the fact-group assistant. */
export type DeployRefusalPanel = "joins" | "fact-groups";

type Props = {
  detail: DeployRefusalDetail;
  onOpenPanel?: (panel: DeployRefusalPanel) => void;
  onClose?: () => void;
};

function effectLabel(effect: number | null): string {
  return effect == null ? "—" : `${(effect * 100).toFixed(1)}%`;
}

/** Bug-10502: the fact-group refusal carries the server message and one
 * entry per blocking assistant item. Bug-14742: each item names its fact
 * group and tables; the assistant panel in the Model Builder shows the full
 * evidence. */
function FactGroupBlockedBody({ detail }: { detail: FactGroupAssistantBlockedDetail }) {
  const t = useT();
  function explanation(item: FactGroupAssistantBlockedItem) {
    const tables = item.table_names.join(", ");
    if (!tables.trim()) return null;
    if (item.kind === "fact_in_two_groups" && item.group_name?.trim()) {
      return t("factGroupAssistant.detail.fact_in_two_groups", { group: item.group_name, tables });
    }
    return t("deploy.factGroupBlockedItemTables", { tables });
  }

  return (
    <>
      <AlertTitle>{t("deploy.factGroupBlockedTitle")}</AlertTitle>
      <Typography variant="body2">{detail.message}</Typography>
      <List dense disablePadding aria-label={t("deploy.factGroupBlockedItems")}>
        {detail.items.map((item) => (
          <ListItem key={item.key} disableGutters sx={{ py: 0.25 }}>
            <ListItemText
              primary={t(`factGroupAssistant.kind.${item.kind}`, {
                group: item.group_name ?? t("factGroupAssistant.unnamedGroup"),
              })}
              secondary={explanation(item)}
            />
          </ListItem>
        ))}
      </List>
    </>
  );
}

/** Shared accessible rendering for every deploy caller's typed 409. */
export default function JoinPopulationBlockedNotice({
  detail,
  onOpenPanel,
  onClose,
}: Props) {
  const t = useT();
  const factGroups = detail.code === "FACT_GROUP_ASSISTANT_BLOCKED";
  const panel: DeployRefusalPanel = factGroups ? "fact-groups" : "joins";
  const actionLabel = factGroups
    ? t("deploy.openFactGroups")
    : t("deploy.openJoins");
  return (
    <Alert
      severity="error"
      role="alert"
      aria-live="assertive"
      data-testid="join-population-blocked-notice"
      onClose={onClose}
      sx={{ textAlign: "left" }}
    >
      {detail.code === "FACT_GROUP_ASSISTANT_BLOCKED" ? (
        <FactGroupBlockedBody detail={detail} />
      ) : (
        <>
          <AlertTitle>{t("deploy.joinPopulationBlockedTitle")}</AlertTitle>
          <Typography variant="body2">
            {t("deploy.joinPopulationBlockedSummary", {
              threshold: effectLabel(detail.threshold),
            })}
          </Typography>
          <List dense disablePadding aria-label={t("deploy.joinPopulationOffenders")}>
            {detail.joins.map((join) => (
              <ListItem key={join.join_id} disableGutters sx={{ py: 0.25 }}>
                <ListItemText
                  primary={join.join_label || t("deploy.joinPopulationUnknownJoin", {
                    id: join.join_id,
                  })}
                  secondary={t("deploy.joinPopulationOffenderDetail", {
                    effect: effectLabel(join.row_effect_ratio),
                    reason: join.reason || t("deploy.joinPopulationMeasuredReason"),
                  })}
                />
              </ListItem>
            ))}
          </List>
          <Typography variant="body2" sx={{ mt: 0.5 }}>
            {t("deploy.joinPopulationBlockedAction")}
          </Typography>
        </>
      )}
      {onOpenPanel && (
        <Box sx={{ mt: 1 }}>
          <Button
            size="small"
            variant="outlined"
            onClick={() => onOpenPanel(panel)}
            aria-label={actionLabel}
          >
            {actionLabel}
          </Button>
        </Box>
      )}
    </Alert>
  );
}
