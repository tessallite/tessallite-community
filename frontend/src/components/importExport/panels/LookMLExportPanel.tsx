import { useState } from "react";
import {
  Alert,
  CircularProgress,
  List,
  ListItem,
  ListItemButton,
  ListItemText,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useMutation, useQuery } from "@tanstack/react-query";
import { modelsApi } from "../../../api/client";
import { lookmlExportApi } from "../../../api/importExportApi";
import { lookerDefaultConnection } from "../../../config/deploymentConfig";
import { useT } from "../../../i18n";
import { extractApiError } from "../../../utils/extractApiError";

type Props = {
  projectId: string;
  onDone: () => void;
};

export default function LookMLExportPanel({ projectId, onDone }: Props) {
  const t = useT();
  const [connection, setConnection] = useState(() => lookerDefaultConnection());
  const { data: models, isLoading } = useQuery({
    queryKey: ["models", projectId],
    queryFn: () => modelsApi.list(projectId),
  });

  // F-020-04: the LookML emitter SKIPS calculated / time-variant measures Looker
  // cannot represent. The download used to close the dialog silently, so the
  // modeller never learned their Looker project is missing measure math. Show
  // the skipped-measure count and DO NOT auto-close when anything was skipped.
  const [warningCount, setWarningCount] = useState<number | null>(null);
  const exportMut = useMutation({
    mutationFn: (model: { id: string; slug: string }) =>
      lookmlExportApi.exportModel(projectId, model.id, connection.trim()),
    onSuccess: ({ blob, warningCount: n }, model) => {
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${model.slug}-lookml.zip`;
      a.click();
      URL.revokeObjectURL(url);
      if (n > 0) {
        setWarningCount(n); // keep the dialog open so the warning is seen
      } else {
        setWarningCount(null);
        onDone();
      }
    },
  });

  return (
    <Stack spacing={2}>
      <Typography variant="body2" color="text.secondary">
        {t("exportDialog.lookmlDescription")}
      </Typography>
      <Alert severity="info">
        {t("exportDialog.lookmlInfo")}
      </Alert>
      {/* Bug-7311: running the generated relations needs a default-off gateway setting. */}
      <Alert severity="warning">
        {t("exportDialog.lookmlGatewayPrerequisite")}
      </Alert>
      <TextField
        label={t("exportDialog.lookerConnectionLabel")}
        value={connection}
        onChange={(event) => setConnection(event.target.value)}
        helperText={t("exportDialog.lookerConnectionHelp")}
        fullWidth
      />
      {isLoading && <CircularProgress size={20} />}
      {models && models.length === 0 && (
        <Alert severity="info">{t("exportDialog.noModels")}</Alert>
      )}
      {models && models.length > 0 && (
        <List dense disablePadding>
          {models.map((model) => (
            <ListItem key={model.id} disableGutters disablePadding>
              <ListItemButton
                onClick={() => exportMut.mutate(model)}
                disabled={!connection.trim() || exportMut.isPending}
              >
                <ListItemText
                  primary={model.display_name}
                  secondary={t("exportDialog.lookerDeployedOnly", { slug: model.slug })}
                />
              </ListItemButton>
            </ListItem>
          ))}
        </List>
      )}
      {warningCount !== null && warningCount > 0 && (
        <Alert severity="warning" onClose={() => setWarningCount(null)}>
          {t("exportDialog.lookmlSkippedMeasures", { count: warningCount })}
        </Alert>
      )}
      {exportMut.isError && (
        <Alert severity="error">
          {extractApiError(exportMut.error, t("exportDialog.lookmlExportFailed"))}
        </Alert>
      )}
    </Stack>
  );
}
