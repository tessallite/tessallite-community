import { useRef, useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useT } from "../../i18n";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  MenuItem,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";
import { queryRouterApiClient, scratchpadApi } from "../../api/client";
import type {
  ScratchpadMeasure,
  ScratchpadMeasureCreate,
} from "../../api/types";
import { useConfirm } from "../Confirm";
import { useBuilderWorkingScope, useCompositeOperandDiscovery } from "../../api/hooks";
import { hasBlockingFieldCompatibility } from "./queryFieldCompatibility";
import { buildPivotSql } from "./MeasureQueryPanel/sql";
import PersonaPicker from "../Persona/PersonaPicker";
import ModelPersonaPickers from "../Persona/ModelPersonaPickers";
import { recordCountMeasure } from "./MeasureQueryPanel/measureColumns";

// The supported scratchpad data types — kept in sync with the server-side
// SCRATCHPAD_DATA_TYPES set in scratchpad_measures.py. Rendering a select over
// this fixed list prevents an unknown free-text value showing a raw i18n key
// (F-029-14).
const SCRATCHPAD_DATA_TYPES = [
  "numeric",
  "integer",
  "string",
  "boolean",
  "date",
  "timestamp",
] as const;

export default function ScratchpadPanel() {
  const { projectId, modelId } = useParams<{
    projectId: string;
    modelId: string;
  }>();
  const t = useT();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const home = useBuilderWorkingScope(projectId!, modelId!);
  const operandDiscovery = useCompositeOperandDiscovery(projectId!, modelId!, home);
  const working = useBuilderWorkingScope(projectId!, modelId!, operandDiscovery.retainedModelIds);
  const scoped = !!(working.personaId || working.factGroupId || Object.keys(working.modelPersonas).length || Object.keys(working.modelFactGroups).length);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editing, setEditing] = useState<ScratchpadMeasure | null>(null);
  const [form, setForm] = useState<ScratchpadMeasureCreate>({
    name: "",
    expression: "",
    data_type: "numeric",
    format: null,
    display_name: null,
  });

  const queryKey = ["scratchpad-measures", projectId, modelId];

  const measuresQuery = useQuery({
    queryKey,
    queryFn: () => scratchpadApi.list(projectId!, modelId!),
    enabled: Boolean(projectId && modelId),
  });

  function expressionSql(expression: string): string {
    if (!working.model.data) throw new Error(t("persona.scopeNotReady"));
    return buildPivotSql(working.model.data, [{
      ...recordCountMeasure(t), id: editing?.id ?? "_draft", name: "_v",
      expression, measure_type: "calculated", _scratchpad: true,
      _alias: "_v", _agg: "SUM", _baseName: "_v", _measureId: editing?.id ?? "_draft",
    }], [], []);
  }

  async function bindExpression(expression: string) {
    const result = await queryRouterApiClient.validate({
      model_id: modelId!, raw_query: expressionSql(expression), protocol: "jdbc", dialect: "postgres",
      persona_id: working.personaId, fact_group_id: working.factGroupId,
      model_personas: working.modelPersonas, model_fact_groups: working.modelFactGroups,
    }, working.personaId ?? undefined);
    if (result.ok !== true || hasBlockingFieldCompatibility(result.field_compatibility)) {
      throw new Error(result.errors?.join("; ") || t("workingTarget.unavailable"));
    }
  }

  const rowVerdicts = useQueries({ queries: (measuresQuery.data ?? []).map(m => ({
    queryKey: ["scratchpad-binding", working.contextKey, m.id, m.expression],
    enabled: scoped && working.ready,
    retry: false,
    queryFn: async () => { await bindExpression(m.expression); return working.contextKey; },
  })) });
  const rowReasons = new Map((measuresQuery.data ?? []).map((m, i) => [
    m.id, !scoped ? undefined
      : !working.ready || (!rowVerdicts[i]?.isError && rowVerdicts[i]?.data !== working.contextKey)
        ? t("workingTarget.waiting")
        : rowVerdicts[i]?.isError ? t("workingTarget.unavailable") : undefined,
  ]));
  const actionKey = JSON.stringify([working.contextKey, dialogOpen, editing?.id, form]);
  const current = useRef({key: actionKey, scope: working.contextKey, ready: !scoped || working.ready, rowReasons});
  current.current = {key: actionKey, scope: working.contextKey, ready: !scoped || working.ready, rowReasons};

  // Bug-11143: each refusal names its own cause.
  function assertWritable(key: string, id?: string) {
    if (!current.current.ready) throw new Error(t("workingTarget.waiting"));
    if (current.current.key !== key) throw new Error(t("workingTarget.changed"));
    const rowReason = id ? current.current.rowReasons.get(id) : undefined;
    if (rowReason) throw new Error(rowReason);
  }

  async function validateWrite(expression: string, key: string, id?: string) {
    assertWritable(key, id);
    if (scoped) await bindExpression(expression);
    assertWritable(key, id);
  }

  const createMut = useMutation({
    mutationFn: async (data: ScratchpadMeasureCreate) => {
      const key = actionKey;
      await validateWrite(data.expression, key);
      await scratchpadApi.create(projectId!, modelId!, data, ...(scoped ? [working.scope] : []));
      return key;
    },
    onSuccess: key => { qc.invalidateQueries({ queryKey }); if (current.current.key === key) closeDialog(); },
  });

  const updateMut = useMutation({
    mutationFn: async (args: { id: string; data: ScratchpadMeasureCreate }) => {
      const key = actionKey;
      await validateWrite(args.data.expression, key, args.id);
      await scratchpadApi.update(projectId!, modelId!, args.id, args.data, ...(scoped ? [working.scope] : []));
      return key;
    },
    onSuccess: key => { qc.invalidateQueries({ queryKey }); if (current.current.key === key) closeDialog(); },
  });

  const deleteMut = useMutation({
    mutationFn: async (args: {measure: ScratchpadMeasure; key: string}) => {
      await validateWrite(args.measure.expression, args.key, args.measure.id);
      return scratchpadApi.delete(projectId!, modelId!, args.measure.id);
    },
    onSuccess: () => qc.invalidateQueries({ queryKey }),
  });

  function openCreate() {
    if (scoped && !working.ready) return;
    setEditing(null);
    setForm({ name: "", expression: "", data_type: "numeric", format: null, display_name: null });
    setDialogOpen(true);
  }

  function openEdit(m: ScratchpadMeasure) {
    if (rowReasons.get(m.id)) return;
    setEditing(m);
    setForm({
      name: m.name,
      expression: m.expression,
      data_type: m.data_type,
      format: m.format,
      display_name: m.display_name,
    });
    setDialogOpen(true);
  }

  function closeDialog() {
    setDialogOpen(false);
    setEditing(null);
  }

  function handleSave() {
    if ((scoped && !working.ready) || (editing && rowReasons.get(editing.id))) return;
    if (editing) {
      updateMut.mutate({ id: editing.id, data: form });
    } else {
      createMut.mutate(form);
    }
  }

  async function handleDelete(m: ScratchpadMeasure) {
    const key = actionKey;
    if (rowReasons.get(m.id)) return;
    const ok = await confirm({
      title: t("scratchpad.deleteConfirmTitle"),
      message: t("scratchpad.deleteConfirmMessage", { name: m.display_name || m.name }),
    });
    if (ok && current.current.key === key && !current.current.rowReasons.get(m.id)) deleteMut.mutate({measure: m, key});
  }

  const error = createMut.error ?? updateMut.error ?? deleteMut.error;
  // Bug-8162: the server now REFUSES to save when it cannot reach the query
  // validator. That refusal must not read as "your expression is wrong" — the
  // expression was never judged. The server marks it with 503 (retryable);
  // anything else is a real verdict and keeps rendering the server's detail.
  const httpStatus =
    error && typeof error === "object" && "response" in error
      ? (error as { response?: { status?: number } }).response?.status
      : undefined;
  const serverErrorMsg =
    httpStatus === 503
      ? t("scratchpad.validatorUnavailable")
      : error && typeof error === "object" && "response" in error
        ? ((error as { response?: { data?: { detail?: string } } }).response?.data?.detail ?? t("scratchpad.saveFailed"))
        : error
          ? String(error)
          : null;
  const errorMsg = serverErrorMsg;

  return (
    <Box sx={{ p: 2 }}>
      <Box sx={{ display: "flex", alignItems: "center", mb: 2 }}>
        <Typography variant="h6" sx={{ flex: 1 }}>
          {t("scratchpad.title")}
        </Typography>
        <Button
          size="small"
          startIcon={<AddIcon />}
          variant="contained"
          onClick={openCreate}
          disabled={scoped && !working.ready}
        >
          {t("scratchpad.newButton")}
        </Button>
      </Box>
      {/* The working persona stays selectable while the scratchpad is in use. */}
      <Box sx={{ mb: 1.5, display: "flex", flexDirection: "column", gap: 1 }}>
        <PersonaPicker
          projectId={projectId!}
          modelId={modelId!}
          value={working.personaId}
          onChange={working.setPersonaId}
          factGroupValue={working.factGroupId}
          onFactGroupChange={working.setFactGroupId}
          principalKey={home.scope.principalKey}
          disabled={!home.scope.principalKey}
          forAudience
        />
        {!scoped && !home.loading && !home.homePersonaReady && (
          <Alert severity="warning">{t("persona.scopeNotReady")}</Alert>
        )}
      </Box>
      {operandDiscovery.foreignModelIds.length > 0 && (
        <Box sx={{ mb: 1.5 }}>
          <ModelPersonaPickers
            projectId={projectId!}
            modelIds={operandDiscovery.foreignModelIds}
            value={operandDiscovery.catalogue.modelPersonas}
            onChange={operandDiscovery.catalogue.setModelPersonas}
            factGroupValue={operandDiscovery.catalogue.modelFactGroups}
            onFactGroupChange={operandDiscovery.catalogue.setModelFactGroups}
            principalKey={home.scope.principalKey}
            disabled={!home.scope.principalKey}
          />
        </Box>
      )}

      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        {t("scratchpad.description")}
      </Typography>

      {scoped && !working.ready && <Alert severity="info">{t("persona.scopeNotReady")}</Alert>}
      {!dialogOpen && errorMsg && <Alert severity="error">{errorMsg}</Alert>}
      {measuresQuery.isLoading && (
        <Box sx={{ textAlign: "center", py: 4 }}>
          <CircularProgress size={24} />
        </Box>
      )}

      {measuresQuery.data && measuresQuery.data.length === 0 && (
        <Alert severity="info">
          {t("scratchpad.emptyMessage")}
        </Alert>
      )}

      {measuresQuery.data && measuresQuery.data.length > 0 && (
        <TableContainer>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell>{t("scratchpad.nameHeader")}</TableCell>
                <TableCell>{t("scratchpad.expressionHeader")}</TableCell>
                <TableCell>{t("scratchpad.typeHeader")}</TableCell>
                <TableCell align="right">{t("scratchpad.actionsHeader")}</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {measuresQuery.data.map((m) => (
                <TableRow key={m.id} aria-disabled={!!rowReasons.get(m.id)} title={rowReasons.get(m.id)} sx={{opacity: rowReasons.get(m.id) ? 0.5 : 1}}>
                  <TableCell>
                    <Typography variant="body2" fontWeight={600}>
                      {m.display_name || m.name}
                    </Typography>
                    {m.display_name && (
                      <Typography variant="caption" color="text.secondary">
                        {m.name}
                      </Typography>
                    )}
                  </TableCell>
                  <TableCell>
                    <Typography
                      variant="body2"
                      sx={{ fontFamily: "monospace", fontSize: 12 }}
                    >
                      {m.expression}
                    </Typography>
                  </TableCell>
                  <TableCell>{t(`scratchpad.dataType.${m.data_type}`)}</TableCell>
                  <TableCell align="right">
                    <Tooltip title={rowReasons.get(m.id) ?? t("scratchpad.editTooltip")}>
                      <span><IconButton size="small" disabled={!!rowReasons.get(m.id)} onClick={() => openEdit(m)}>
                        <EditIcon fontSize="small" />
                      </IconButton></span>
                    </Tooltip>
                    <Tooltip title={rowReasons.get(m.id) ?? t("scratchpad.deleteTooltip")}>
                      <span><IconButton size="small" disabled={!!rowReasons.get(m.id)} onClick={() => handleDelete(m)}>
                        <DeleteIcon fontSize="small" />
                      </IconButton></span>
                    </Tooltip>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      <Dialog open={dialogOpen} onClose={closeDialog} maxWidth="sm" fullWidth>
        <DialogTitle>
          {editing ? t("scratchpad.editDialogTitle") : t("scratchpad.createDialogTitle")}
        </DialogTitle>
        <DialogContent sx={{ display: "flex", flexDirection: "column", gap: 2, pt: "8px !important" }}>
          <TextField
            label={t("scratchpad.nameLabel")}
            size="small"
            required
            value={form.name}
            onChange={(e) => setForm({ ...form, name: e.target.value })}
            helperText={t("scratchpad.nameHelperText")}
          />
          <TextField
            label={t("scratchpad.displayNameLabel")}
            size="small"
            value={form.display_name ?? ""}
            onChange={(e) =>
              setForm({ ...form, display_name: e.target.value || null })
            }
          />
          <TextField
            label={t("scratchpad.expressionLabel")}
            size="small"
            required
            multiline
            minRows={2}
            value={form.expression}
            onChange={(e) => setForm({ ...form, expression: e.target.value })}
            helperText={t("scratchpad.expressionHelperText")}
            InputProps={{ sx: { fontFamily: "monospace", fontSize: 13 } }}
          />
          <TextField
            label={t("scratchpad.dataTypeLabel")}
            size="small"
            select
            value={form.data_type}
            onChange={(e) => setForm({ ...form, data_type: e.target.value })}
          >
            {SCRATCHPAD_DATA_TYPES.map((dt) => (
              <MenuItem key={dt} value={dt}>
                {t(`scratchpad.dataType.${dt}`)}
              </MenuItem>
            ))}
          </TextField>
          <TextField
            label={t("scratchpad.formatLabel")}
            size="small"
            value={form.format ?? ""}
            onChange={(e) =>
              setForm({ ...form, format: e.target.value || null })
            }
            helperText={t("scratchpad.formatHelperText")}
          />
          {errorMsg && <Alert severity="error">{errorMsg}</Alert>}
        </DialogContent>
        <DialogActions>
          <Button onClick={closeDialog}>{t("scratchpad.cancelButton")}</Button>
          <Button
            variant="contained"
            onClick={handleSave}
            disabled={
              (scoped && !working.ready) || !!(editing && rowReasons.get(editing.id)) ||
              !form.name.trim() ||
              !form.expression.trim() ||
              createMut.isPending ||
              updateMut.isPending
            }
          >
            {createMut.isPending || updateMut.isPending ? (
              <CircularProgress size={16} />
            ) : editing ? (
              t("scratchpad.saveButton")
            ) : (
              t("scratchpad.createButton")
            )}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
