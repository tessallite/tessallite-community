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
  type CubeImportResponse,
  cubeImportApi,
  type ImportParameters,
} from "../../../api/importExportApi";
import { useT } from "../../../i18n";
import { extractApiError } from "../../../utils/extractApiError";
import ImportWarningAlerts from "../ImportWarningAlerts";
import ImportParametersFields from "../ImportParametersFields";

type Props = { projectId: string };

export default function CubeImportPanel({ projectId }: Props) {
  const t = useT();
  const [file, setFile] = useState<File | null>(null);
  const [result, setResult] = useState<CubeImportResponse | null>(null);
  // F-020-03 / G-020-03: preview the loss/warning report before models exist.
  const [params, setParams] = useState<ImportParameters>({});
  const queryClient = useQueryClient();

  const previewMut = useMutation({
    mutationFn: async (f: File) => ({
      file: f,
      params,
      projectId,
      response: await cubeImportApi.importCube(projectId, f, true, params),
    }),
  });
  const previewData = previewMut.data;
  const preview = previewData && previewData.file === file && previewData.params === params
    && previewData.projectId === projectId ? previewData.response : null;
  const canImport = Boolean(preview?.model_names.length);

  const importMut = useMutation({
    mutationFn: (f: File) => cubeImportApi.importCube(projectId, f, false, params),
    onSuccess: (data) => {
      setResult(data);
      if (data.models_created > 0) {
        queryClient.invalidateQueries({ queryKey: ["models"] });
      }
    },
  });

  if (result) {
    return (
      <Box>
        {result.models_created === 0 ? (
          <Alert severity="warning" sx={{ mb: 1 }}>{t("importDialog.cubeNoModelsCreated")}</Alert>
        ) : (
          <Alert severity="success" sx={{ mb: 1 }}>
            {t("importDialog.cubeImported", { count: result.models_created, parsed: result.models_parsed })}
          </Alert>
        )}
        {result.models_created > 0 && result.model_names.length > 0 && (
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
        <ImportWarningAlerts warnings={result.warnings} t={t} />
      </Box>
    );
  }

  return (
    <Stack spacing={2}>
      <Typography variant="body2" color="text.secondary">
        {t("importDialog.cubeDescription")}
      </Typography>
      <Box>
        <Button variant="outlined" component="label" disabled={importMut.isPending}>
          {file ? file.name : t("importDialog.chooseCubeFile")}
          <input
            type="file"
            accept=".yml,.yaml,.zip"
            hidden
            onChange={(e) => {
              setFile(e.target.files?.[0] ?? null);
              setResult(null);
            }}
          />
        </Button>
      </Box>
      <ImportParametersFields projectId={projectId} value={params} onChange={setParams} />
      {(previewMut.isError || importMut.isError) && (
        <Alert severity="error">
          {extractApiError(previewMut.error || importMut.error, t("importDialog.importError"))}
        </Alert>
      )}
      {preview && (
        <Box>
          <Alert severity={canImport ? "info" : "warning"} sx={{ mb: 1 }}>
            {canImport ? t("importDialog.previewSummary", {
              parsed: preview.models_parsed,
              count: preview.models_parsed,
            }) : t("importDialog.cubeNoImportableModels")}
          </Alert>
          {preview.model_names.length > 0 && (
            <>
              <Typography variant="subtitle2" sx={{ mb: 0.5 }}>
                {t("importDialog.modelsFound")}
              </Typography>
              <List dense disablePadding>
                {preview.model_names.map((name) => (
                  <ListItem key={name} disableGutters sx={{ py: 0 }}>
                    <ListItemText primary={name} />
                  </ListItem>
                ))}
              </List>
            </>
          )}
          <ImportWarningAlerts warnings={preview.warnings} t={t} />
        </Box>
      )}
      <Box display="flex" justifyContent="flex-end" gap={1} pt={1}>
        <Button
          variant="outlined"
          disabled={!file || previewMut.isPending || importMut.isPending}
          onClick={() => file && previewMut.mutate(file)}
        >
          {previewMut.isPending ? (
            <CircularProgress size={18} color="inherit" />
          ) : (
            t("importDialog.previewButton")
          )}
        </Button>
        <Button
          variant="contained"
          disabled={!file || !canImport || importMut.isPending}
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
