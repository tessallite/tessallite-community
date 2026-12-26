import { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  FormControlLabel,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { connectionsApi } from "../../../api/client";
import {
  type ExportBundle,
  type ImportResponse,
  importExportApi,
} from "../../../api/importExportApi";
import { parseDeployRefusalError } from "../../../api/versionsApi";
import { useT } from "../../../i18n";
import { extractApiError } from "../../../utils/extractApiError";
import JoinPopulationBlockedNotice from "../../Deploy/JoinPopulationBlockedNotice";
import ImportWarningAlerts from "../ImportWarningAlerts";
import {
  type ModelExportFile,
  MalformedExportFileError,
  compatibleConnections,
  readFileAsText,
  stubsFromExportFile,
} from "../helpers";
import type { ConnectionStub } from "../../../api/importExportApi";

type Props = {
  projectId: string;
  onImported?: (modelId: string) => void;
};

export default function ModelImportPanel({ projectId, onImported }: Props) {
  const t = useT();
  const qc = useQueryClient();
  const [exportFile, setExportFile] = useState<ModelExportFile | null>(null);
  const [parseError, setParseError] = useState<string | null>(null);
  const [targetSlug, setTargetSlug] = useState("");
  const [targetName, setTargetName] = useState("");
  const [deployImmediately, setDeployImmediately] = useState(false);
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [imported, setImported] = useState<ImportResponse | null>(null);

  const connectionsQ = useQuery({
    queryKey: ["connections", projectId],
    queryFn: () => connectionsApi.list(projectId),
  });

  // Derived when the file is chosen, so a file the import cannot read is
  // refused there with a message instead of failing while rendering.
  const [stubs, setStubs] = useState<ConnectionStub[]>([]);

  useEffect(() => {
    if (!connectionsQ.data) return;
    setMapping((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const [id, selected] of Object.entries(prev)) {
        const stub = stubs.find((s) => s.id === id);
        if (
          !stub ||
          !compatibleConnections(stub, connectionsQ.data).some(
            (c) => c.id === selected,
          )
        ) {
          delete next[id];
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [stubs, connectionsQ.data]);

  async function handleFile(e: React.ChangeEvent<HTMLInputElement>) {
    const f = e.target.files?.[0];
    // Clear the selection so choosing the same, corrected file reads it again.
    e.target.value = "";
    if (!f) return;
    importMut.reset();
    setMapping({});
    try {
      const text = await readFileAsText(f);
      const parsed = JSON.parse(text) as ModelExportFile;
      if (parsed.export_format !== "tessallite-model/v1") {
        throw new Error(t("importDialog.unrecognizedFormat", { format: parsed.export_format }));
      }
      setStubs(stubsFromExportFile(parsed));
      setExportFile(parsed);
      setParseError(null);
      setTargetSlug(parsed.model_slug || "");
      setTargetName(parsed.model_display_name || "");
    } catch (err) {
      setExportFile(null);
      setStubs([]);
      setParseError(
        err instanceof MalformedExportFileError
          ? t("importDialog.malformedCollection", { collection: err.collection })
          : err instanceof Error ? err.message : String(err),
      );
    }
  }

  const importMut = useMutation({
    mutationFn: () => {
      if (!exportFile) throw new Error("No bundle loaded");
      // Strip the on-disk-only connection stub list before sending the bundle
      // (Bug-6292): the API contract's ExportBundle has no such field.
      const bundle: ModelExportFile = { ...exportFile };
      delete bundle.connections_required;
      return importExportApi.importModel(projectId, {
        bundle: bundle as ExportBundle,
        target_project_id: projectId,
        target_slug: targetSlug || null,
        target_display_name: targetName || null,
        connection_mapping: mapping,
        connections_required: exportFile.connections_required ?? [],
        deploy_immediately: deployImmediately,
      });
    },
    onSuccess: (resp) => {
      qc.invalidateQueries({ queryKey: ["models", projectId] });
      // Aggregates that were not imported are shown before the dialog moves on.
      if (resp.warnings?.length) {
        setImported(resp);
        return;
      }
      onImported?.(resp.model_id);
    },
  });

  const allMapped = stubs.every((s) => {
    const selected = mapping[s.id];
    if (!selected || !connectionsQ.data) return false;
    return compatibleConnections(s, connectionsQ.data).some(
      (c) => c.id === selected,
    );
  });
  const canSubmit = Boolean(exportFile) && allMapped && !importMut.isPending;
  const deployRefusal = parseDeployRefusalError(importMut.error);

  if (imported) {
    return (
      <Stack spacing={2}>
        <Alert severity="success">
          {t("importDialog.modelImported", { name: imported.display_name })}
        </Alert>
        <ImportWarningAlerts warnings={imported.warnings ?? []} t={t} />
        <Box display="flex" justifyContent="flex-end">
          <Button
            variant="contained"
            onClick={() => onImported?.(imported.model_id)}
          >
            {t("importDialog.close")}
          </Button>
        </Box>
      </Stack>
    );
  }

  return (
    <Stack spacing={2}>
      <Typography variant="body2" color="text.secondary">
        {t("importDialog.modelDescription")}
      </Typography>
      <Button variant="outlined" component="label" disabled={importMut.isPending}>
        {t("importDialog.chooseModelFile")}
        <input
          type="file"
          accept="application/json,.json,.tessallite.json"
          hidden
          disabled={importMut.isPending}
          onChange={handleFile}
        />
      </Button>
      {parseError && <Alert severity="error">{parseError}</Alert>}

      {exportFile && (
        <>
          <TextField
            label={t("importDialog.slugLabel")}
            value={targetSlug}
            onChange={(e) => setTargetSlug(e.target.value)}
            helperText={t("importDialog.slugHelp")}
          />
          <TextField
            label={t("importDialog.displayNameLabel")}
            value={targetName}
            onChange={(e) => setTargetName(e.target.value)}
          />

          <Typography variant="subtitle2">{t("importDialog.rebindConnections")}</Typography>
          <Typography variant="body2" color="text.secondary">
            {t("importDialog.rebindDesc")}
          </Typography>
          {connectionsQ.isLoading && <CircularProgress size={20} />}
          {connectionsQ.data &&
            stubs.map((s) => {
              const compatible = compatibleConnections(s, connectionsQ.data);
              return (
                <Box
                  key={s.id}
                  sx={{
                    display: "grid",
                    gridTemplateColumns: "1fr 1fr",
                    gap: 1,
                  }}
                >
                  <Typography variant="body2" sx={{ alignSelf: "center" }}>
                    {s.role === "source" ? t("importDialog.sourceLabel") : t("importDialog.targetLabel")}:{" "}
                    {s.display_name || s.id}
                    {s.connection_type ? ` (${s.connection_type})` : ""}
                  </Typography>
                  <TextField
                    select
                    size="small"
                    value={mapping[s.id] || ""}
                    onChange={(e) =>
                      setMapping((m) => ({ ...m, [s.id]: e.target.value }))
                    }
                  >
                    {compatible.length === 0 && (
                      <MenuItem value="" disabled>
                        {t("importDialog.noCompatibleConn")}
                      </MenuItem>
                    )}
                    {compatible.map((c) => (
                      <MenuItem key={c.id} value={c.id}>
                        {c.display_name}
                      </MenuItem>
                    ))}
                  </TextField>
                </Box>
              );
            })}

          <FormControlLabel
            control={
              <Checkbox
                checked={deployImmediately}
                onChange={(_, v) => setDeployImmediately(v)}
              />
            }
            label={t("importDialog.deployImmediately")}
          />

          {deployRefusal ? (
            <JoinPopulationBlockedNotice detail={deployRefusal} />
          ) : importMut.isError ? (
            <Alert severity="error">
              {extractApiError(importMut.error, t("importDialog.importError"))}
            </Alert>
          ) : null}

          <Box display="flex" justifyContent="flex-end" pt={1}>
            <Button
              variant="contained"
              disabled={!canSubmit}
              onClick={() => importMut.mutate()}
            >
              {importMut.isPending ? (
                <CircularProgress size={18} color="inherit" />
              ) : (
                t("importDialog.importButton")
              )}
            </Button>
          </Box>
        </>
      )}
    </Stack>
  );
}
