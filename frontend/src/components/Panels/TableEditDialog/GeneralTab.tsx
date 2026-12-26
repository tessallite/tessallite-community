import { useEffect, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  FormControl,
  InputLabel,
  Link,
  MenuItem,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { modelTablesApi, modelsApi, dimensionsApi, measuresApi } from "../../../api/client";
import { useTargetAvailability } from "../../../api/hooks";
import type { ModelTable, ModelTableUpdate } from "../../../api/types";
import type { RenamePreviewRow } from "./AttributeRenameDialog";
import AttributeRenameDialog from "./AttributeRenameDialog";
import { useT } from "../../../i18n";
import { extractApiError } from "../../../utils/extractApiError";
import { recordHistoryAction } from "../../Builder/emitDrawerHistory";
import { captureHistoryVisit } from "../../Builder/useHistoryVisit";

type TableTypeValue = NonNullable<ModelTableUpdate["table_type"]>;

interface Props {
  projectId: string;
  modelId: string;
  sourceId: string;
  table: ModelTable;
}

export default function GeneralTab({ projectId, modelId, sourceId, table }: Props) {
  const t = useT();
  const qc = useQueryClient();
  const availability = useTargetAvailability(projectId, modelId);
  const activeContext = useRef(availability.contextKey);
  activeContext.current = availability.contextKey;
  const [draft, setDraft] = useState<ModelTableUpdate>({});
  const aliasDraft = draft.alias ?? table.alias;
  const displayNameDraft = draft.display_name ?? table.display_name;
  const tableType = (table.table_type as TableTypeValue) || "unclassified";
  const typeDraft = draft.table_type ?? tableType;

  // Rename dialog state.
  const [renameOpen, setRenameOpen] = useState(false);
  const [renameRows, setRenameRows] = useState<RenamePreviewRow[]>([]);
  const [renameTaken, setRenameTaken] = useState<Set<string>>(new Set());
  const [oldAlias, setOldAlias] = useState<string>("");
  const [renameApplying, setRenameApplying] = useState(false);
  const [renameSuccess, setRenameSuccess] = useState(false);
  const [renameError, setRenameError] = useState<string | null>(null);
  const [renameContext, setRenameContext] = useState<string | null>(null);
  useEffect(() => {
    setRenameOpen(false);
    setRenameSuccess(false);
    setRenameError(null);
  }, [availability.contextKey]);

  const aliasTrim = aliasDraft.trim();
  const displayTrim = displayNameDraft.trim();
  const aliasChanged = !!aliasTrim && aliasTrim !== table.alias;
  const displayChanged = !!displayTrim && displayTrim !== table.display_name;
  const typeChanged = typeDraft !== tableType;
  const dirty = aliasChanged || displayChanged || typeChanged;

  function refreshTables() {
    return Promise.all([
      qc.invalidateQueries({ queryKey: ["modelTables", projectId, modelId, sourceId] }),
      qc.invalidateQueries({ queryKey: ["allModelTables", projectId, modelId] }),
    ]);
  }

  const saveMutation = useMutation({
    onMutate: () => {
      setRenameError(null);
      setRenameSuccess(false);
      return captureHistoryVisit();
    },
    mutationFn: async () => {
      availability.assertAvailable("table", table.id);
      const patch: ModelTableUpdate = {};
      if (typeChanged) patch.table_type = typeDraft;
      if (aliasChanged) patch.alias = aliasTrim;
      if (displayChanged) patch.display_name = displayTrim;
      if (Object.keys(patch).length === 0) return null;
      const contextKey = availability.contextKey;
      await modelTablesApi.update(projectId, modelId, sourceId, table.id, patch);
      return { patch, contextKey, previousAlias: table.alias, previousDisplayName: table.display_name };
    },
    onSuccess: async (result, _variables, visit) => {
      if (!result) return;
      const { patch, contextKey, previousAlias, previousDisplayName } = result;
      if (patch.display_name) {
        recordHistoryAction(visit, {
          type: "rename",
          tableId: table.id,
          sourceId,
          oldDisplayName: previousDisplayName,
          newDisplayName: patch.display_name,
        });
      }
      await Promise.all([
        refreshTables(),
        qc.invalidateQueries({ queryKey: ["joins", projectId, modelId] }),
        qc.invalidateQueries({ queryKey: ["dimensions", projectId, modelId] }),
        qc.invalidateQueries({ queryKey: ["measures", projectId, modelId] }),
      ]);
      setDraft({});

      // If alias changed, run the rename sweep.
      if (patch.alias) {
        try {
          availability.assertCurrent(contextKey);
          availability.assertAvailable("table", table.id);
          const preview = await modelTablesApi.renamePreview(
            projectId, modelId, sourceId, table.id, patch.alias,
          );
          availability.assertCurrent(contextKey);
          if (preview.length > 0) {
            // Build taken set: all model attr names excluding the candidates.
            const candidateIds = new Set(preview.map((r) => r.id));
            const [dims, meas] = await Promise.all([
              dimensionsApi.list(projectId, modelId),
              measuresApi.list(projectId, modelId),
            ]);
            availability.assertCurrent(contextKey);
            const taken = new Set<string>([
              ...dims.filter((d) => !candidateIds.has(d.id)).map((d) => d.name.toLowerCase()),
              ...meas.filter((m) => !candidateIds.has(m.id)).map((m) => m.name.toLowerCase()),
            ]);
            setRenameContext(contextKey);
            setOldAlias(previousAlias);
            setRenameRows(preview);
            setRenameTaken(taken);
            setRenameOpen(true);
          }
        } catch (error) {
          if (activeContext.current === contextKey) {
            setRenameError(t("tableEditGeneral.renamePreviewFailed", {
              error: extractApiError(error, t("errors.requestFailed")),
            }));
          }
        }
      }
    },
  });

  async function handleRenameApply(
    final: Array<{ type: string; id: string; name: string }>,
  ) {
    if (renameApplying || renameContext === null) return;
    // Filter to rows that actually changed.
    const changed = renameRows.flatMap((row) => {
      const update = final.find((item) => item.id === row.id && item.type === row.type);
      return update && update.name !== row.current_name
        ? [{ id: row.id, type: row.type, name: update.name }]
        : [];
    });
    if (changed.length === 0) {
      setRenameOpen(false);
      return;
    }
    setRenameApplying(true);
    setRenameError(null);
    try {
      availability.assertCurrent(renameContext);
      availability.assertAvailable("table", table.id);
      for (const row of changed) availability.assertAvailable(row.type, row.id);
      await modelsApi.bulkRenameAttributes(projectId, modelId, changed);
      qc.invalidateQueries({ queryKey: ["dimensions", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["measures", projectId, modelId] });
      if (activeContext.current === renameContext) {
        setRenameOpen(false);
        setRenameSuccess(true);
      }
    } catch (error) {
      if (activeContext.current === renameContext) {
        setRenameError(extractApiError(error, t("tableEditGeneral.renameFailed")));
      }
    } finally {
      setRenameApplying(false);
    }
  }

  async function handleRenameRevert() {
    if (renameApplying || renameContext === null) return;
    setRenameApplying(true);
    setRenameError(null);
    try {
      availability.assertCurrent(renameContext);
      availability.assertAvailable("table", table.id);
      await modelTablesApi.update(projectId, modelId, sourceId, table.id, { alias: oldAlias });
      await refreshTables();
      if (activeContext.current === renameContext) setRenameOpen(false);
    } catch (error) {
      if (activeContext.current === renameContext) {
        setRenameError(extractApiError(error, t("tableEditGeneral.revertFailed")));
      }
    } finally {
      setRenameApplying(false);
    }
  }

  return (
    <Stack component="fieldset" disabled={saveMutation.isPending || !availability.allows("table", table.id)} spacing={1.5} sx={{ mt: 1, border: 0, p: 0 }}>
      <Typography variant="caption" color="text.secondary">
        {t("tableEditGeneral.physicalLabel")} <span style={{ opacity: 0.7 }}>{table.physical_name}</span>
      </Typography>
      <TextField
        label={t("tableEditGeneral.aliasLabel")}
        size="small"
        fullWidth
        value={aliasDraft}
        onChange={(e) => setDraft((prev) => ({ ...prev, alias: e.target.value === table.alias ? undefined : e.target.value }))}
        helperText={t("tableEditGeneral.aliasHelperText")}
      />
      <TextField
        label={t("tableEditGeneral.displayNameLabel")}
        size="small"
        fullWidth
        value={displayNameDraft}
        onChange={(e) => setDraft((prev) => ({ ...prev, display_name: e.target.value === table.display_name ? undefined : e.target.value }))}
        helperText={t("tableEditGeneral.displayNameHelperText")}
      />
      <FormControl size="small" fullWidth disabled={saveMutation.isPending || !availability.allows("table", table.id)}>
        <InputLabel>{t("tableEditGeneral.typeLabel")}</InputLabel>
        <Select inputProps={{ "aria-label": t("tableEditGeneral.typeLabel") }}
          value={typeDraft}
          label={t("tableEditGeneral.typeLabel")}
          onChange={(e) => setDraft((prev) => ({ ...prev, table_type: e.target.value === tableType ? undefined : e.target.value as TableTypeValue }))}
        >
          <MenuItem value="fact">{t("tableEditGeneral.typeFact")}</MenuItem>
          <MenuItem value="dim_aggregate">{t("tableEditGeneral.typeDimAggregate")}</MenuItem>
          <MenuItem value="dim_detail">{t("tableEditGeneral.typeDimDetail")}</MenuItem>
          {/* The update API accepts only fact | dim_aggregate | dim_detail; a
              calendar is registered through Generate or Bind existing. Other
              values are shown only as the table's current type. */}
          {(tableType === "calendar" || typeDraft === "calendar") && (
            <MenuItem value="calendar">{t("tableEditGeneral.typeCalendar")}</MenuItem>
          )}
          {(tableType === "unclassified" || typeDraft === "unclassified") && (
            <MenuItem value="unclassified">{t("tableEditGeneral.typeUnclassified")}</MenuItem>
          )}
        </Select>
      </FormControl>
      <Typography variant="caption" color="text.secondary">
        {t("tableEditGeneral.typeHelperText")}{" "}
        <Link href="/help/modelling/dimension-aliases.html" target="_blank" rel="noopener">
          {t("tableEditGeneral.learnMore")}
        </Link>
      </Typography>
      {saveMutation.isError && (
        <Alert severity="error">
          {extractApiError(saveMutation.error, t("tableEditGeneral.saveFailed"))}
        </Alert>
      )}
      {!renameOpen && renameError && (
        <Alert severity="error" onClose={() => setRenameError(null)}>
          {renameError}
        </Alert>
      )}
      {renameSuccess && (
        <Alert severity="success" onClose={() => setRenameSuccess(false)}>
          {t("tableEditGeneral.renameSucceeded")}
        </Alert>
      )}
      <Box display="flex" justifyContent="flex-end">
        <Button
          variant="contained"
          size="small"
          onClick={() => saveMutation.mutate()}
          disabled={!availability.allows("table", table.id) || !dirty || saveMutation.isPending}
        >
          {saveMutation.isPending ? <CircularProgress size={16} /> : t("tableEditGeneral.saveButton")}
        </Button>
      </Box>

      <AttributeRenameDialog
        open={renameOpen}
        mode="alias-change"
        rows={renameRows}
        takenNames={renameTaken}
        applying={renameApplying}
        error={renameError}
        onApply={handleRenameApply}
        onKeep={() => {
          setRenameOpen(false);
          setRenameError(null);
        }}
        onRevert={handleRenameRevert}
      />
    </Stack>
  );
}
