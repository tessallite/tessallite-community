import { useState } from "react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  List,
  ListItem,
  ListItemText,
  Stack,
  Typography,
} from "@mui/material";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  type YamlImportResponse,
  yamlExportApi,
} from "../../../api/importExportApi";
import { useT } from "../../../i18n";
import { extractApiError } from "../../../utils/extractApiError";
import { ImportConnectionField } from "../ImportParametersFields";
import ImportWarningAlerts from "../ImportWarningAlerts";

type Props = { projectId: string };

export default function YamlImportPanel({ projectId }: Props) {
  const t = useT();
  const [connectionId, setConnectionId] = useState<string>();
  const [file, setFile] = useState<File | null>(null);
  const [result, setResult] = useState<YamlImportResponse | null>(null);
  const queryClient = useQueryClient();

  const importMut = useMutation({
    mutationFn: (f: File) => yamlExportApi.importProject(projectId, f, connectionId),
    onSuccess: (data) => {
      setResult(data);
      queryClient.invalidateQueries({ queryKey: ["models"] });
    },
  });

  if (result) {
    return (
      <Box>
        <Alert severity={result.models_created ? "success" : "info"} sx={{ mb: 1 }}>
          {result.models_created === 0
            ? t("importDialog.yamlNoModelsImported")
            : t(
              "importDialog.yamlImported", { count: result.models_created, parsed: result.models_parsed },
            )}
        </Alert>
        {result.model_names.length > 0 && (
          <>
            <Typography variant="subtitle2" sx={{ mb: 0.5 }}>
              {t("importDialog.modelsFound")}
            </Typography>
            <List dense disablePadding>
              {result.model_names.map((name) => (
                <ListItem key={name} disableGutters sx={{ py: 0 }}>
                  <ListItemText primary={name} />
                </ListItem>
              ))}
            </List>
          </>
        )}
        {/* Bug-10257: structured warnings, rendered through the shared
            import-warning catalogue like every other importer. */}
        <ImportWarningAlerts warnings={result.warnings} t={t} />
      </Box>
    );
  }

  return (
    <Stack spacing={2}>
      <Typography variant="body2" color="text.secondary">
        {t("importDialog.yamlDescription")}
      </Typography>
      <Box>
        <Button variant="outlined" component="label">
          {file ? file.name : t("importDialog.chooseYamlFile")}
          <input
            type="file"
            accept=".zip"
            hidden
            onChange={(e) => {
              setFile(e.target.files?.[0] ?? null);
              setResult(null);
            }}
          />
        </Button>
      </Box>
      <ImportConnectionField
        projectId={projectId}
        value={connectionId}
        onChange={setConnectionId}
        defaultOption={t("importDialog.yamlUseFileConnection")}
        helperText={t("importDialog.yamlConnectionHelp")}
      />
      {importMut.isError && (
        <Alert severity="error">
          {extractApiError(importMut.error, t("importDialog.importError"))}
        </Alert>
      )}
      <Box display="flex" justifyContent="flex-end" pt={1}>
        <Button
          variant="contained"
          disabled={!file || importMut.isPending}
          onClick={() => file && importMut.mutate(file)}
        >
          {importMut.isPending ? (
            <CircularProgress size={18} color="inherit" />
          ) : (
            t("importDialog.importButton")
          )}
        </Button>
      </Box>
    </Stack>
  );
}
