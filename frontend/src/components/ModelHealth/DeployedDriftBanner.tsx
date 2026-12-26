import { Alert } from "@mui/material";
import { countDiffChanges, usePendingChanges } from "../../api/versionsApi";
import { useModelPolicyAccess } from "../../api/hooks";
import { useT } from "../../i18n";

/**
 * "Live differs from deployed" notice for Model Health. Reads the existing
 * pending-changes owner (one shared snapshot differ): unsaved edits plus saved
 * versions not yet deployed. Consumers keep querying the deployed version.
 */
export default function DeployedDriftBanner({ projectId, modelId }: { projectId: string; modelId: string }) {
  const t = useT();
  const canReadDefinition = useModelPolicyAccess(projectId, modelId) === true;
  const pending = usePendingChanges(projectId, modelId, canReadDefinition);
  const data = canReadDefinition ? pending.data : undefined;
  if (!data || data.saved_undeployed.deployed_version === null) return null;
  const unsavedDiff = data.unsaved.base_version_unavailable ? null : data.unsaved.diff;
  const unsaved = unsavedDiff === null ? null : countDiffChanges(unsavedDiff);
  const savedUndeployed = countDiffChanges(data.saved_undeployed.diff);
  if (unsaved === 0 && savedUndeployed === 0) return null;
  return (
    <Alert severity="warning" sx={{ mb: 2 }} data-testid="deployed-drift-banner">
      {t(unsaved === null ? "modelHealth.draftComparisonUnavailable" : "modelHealth.deployedDrift", {
        version: String(data.saved_undeployed.deployed_version),
        unsaved: unsaved === null ? "" : t("modelHealth.unsavedChanges", { count: unsaved }),
        saved: unsaved === null ? savedUndeployed : t("modelHealth.savedChanges", { count: savedUndeployed }),
      })}
    </Alert>
  );
}
