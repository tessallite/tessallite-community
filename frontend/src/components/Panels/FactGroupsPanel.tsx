import { useMemo, useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  Checkbox,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";

import { factGroupsApi } from "../../api/client";
import { useT } from "../../i18n";
import {
  useAllModelTables,
  useFactGroups, useTargetAvailability,
  useSources,
} from "../../api/hooks";
import type {
  FactGroup,
  FactGroupCreate,
  FactGroupTableBindingCreate,
  FactGroupUpdate,
  ModelTable,
} from "../../api/types";
import { useBuilderStore } from "../../store/builderStore";
import FactGroupAssistant from "./FactGroupAssistant";
import { tableTypeName } from "../Builder/tableTypeLabels";
import { useConfirm } from "../Confirm";
import { extractApiError } from "../../utils/extractApiError";
import { impactAcknowledgementId, impactAcknowledgementMessage } from "../../utils/impactAcknowledgement";

type DialogMode = "create" | "edit";

interface FormState {
  name: string;
  slug: string;
  tableIds: string[];
}

const EMPTY: FormState = {
  name: "",
  slug: "",
  tableIds: [],
};

function groupToForm(group: FactGroup): FormState {
  return {
    name: group.name,
    slug: group.slug,
    tableIds: group.table_bindings.map((binding) => binding.model_table_id),
  };
}

function bindingsFromForm(form: FormState): FactGroupTableBindingCreate[] {
  return form.tableIds.map((modelTableId) => ({
    model_table_id: modelTableId,
  }));
}

function tableLabel(t: (key: string, vars?: Record<string, string | number>) => string, table: ModelTable): string {
  const type = tableTypeName(t, table.table_type);
  return t(table.alias_of_table_id ? "factGroups.tableLabelAlias" : "factGroups.tableLabel", {
    table: table.alias,
    type,
  });
}

export default function FactGroupsPanel() {
  const { projectId = "", modelId = "" } = useParams();
  const t = useT();
  const readOnly = useBuilderStore((state) => state.readOnly);
  const qc = useQueryClient();
  const availability = useTargetAvailability(projectId, modelId);
  const confirm = useConfirm();
  const sources = useSources(projectId, modelId);
  const tables = useAllModelTables(
    projectId,
    modelId,
    (sources.data ?? []).map((source) => source.id),
  );
  const groups = useFactGroups(projectId, modelId);
  const queryKey = ["factGroups", projectId, modelId];
  // A fact-group write changes the assistant's report and shared bindings.
  const refreshGroups = () =>
    Promise.all([
      qc.invalidateQueries({ queryKey }),
      qc.invalidateQueries({ queryKey: ["factGroupAssistant", projectId, modelId] }),
      qc.invalidateQueries({ queryKey: ["conformedDimensions", projectId, modelId] }),
    ]);

  const [dialogOpen, setDialogOpen] = useState(false);
  const [dialogMode, setDialogMode] = useState<DialogMode>("create");
  const [editId, setEditId] = useState<string | null>(null);
  const [form, setForm] = useState<FormState>(EMPTY);
  const [error, setError] = useState<string | null>(null);

  const tableOptions = useMemo(
    () => [...(tables.data ?? [])].sort((a, b) => a.alias.localeCompare(b.alias)),
    [tables.data],
  );
  const tablesById = useMemo(
    () => new Map(tableOptions.map((table) => [table.id, table])),
    [tableOptions],
  );

  const createMut = useMutation({
    mutationFn: (data: FactGroupCreate) => {
      data.table_bindings?.forEach((binding) => availability.assertAvailable("table", binding.model_table_id));
      return factGroupsApi.create(projectId, modelId, data);
    },
    onSuccess: () => {
      void refreshGroups();
      closeDialog();
    },
    onError: (err) => setError(extractApiError(err, t("factGroups.createFailed"))),
  });
  const updateMut = useMutation({
    mutationFn: async ({ id, data }: { id: string; data: FactGroupUpdate }) => {
      const prior = groups.data?.find((group) => group.id === id);
      const contextKey = availability.contextKey;
      const assertScope = () => {
        if (!prior && availability.scoped) availability.assertAvailable("table", undefined);
        [...(prior?.table_bindings ?? []), ...(data.table_bindings ?? [])]
          .forEach((binding) => availability.assertAvailable("table", binding.model_table_id));
      };
      assertScope();
      try {
        return await factGroupsApi.update(projectId, modelId, id, data);
      } catch (err) {
        // Taking a lookup table out of a group that composite measures use:
        // the service names the measures that become invalid and waits for a
        // confirmation before it applies the change.
        const warning = impactAcknowledgementMessage(err);
        const analysisId = impactAcknowledgementId(err);
        if (warning === null || analysisId === null) throw err;
        const confirmed = await confirm({
          title: t("factGroups.removeTableConfirmTitle"),
          message: warning,
          confirmLabel: t("factGroups.removeTableConfirmButton"),
        });
        if (!confirmed) return null;
      // Bug-11142: the scope is checked again after the confirmation dialog.
        availability.assertCurrent(contextKey);
        assertScope();
        return factGroupsApi.update(projectId, modelId, id, data, {
          impactAnalysisIds: [analysisId],
        });
      }
    },
    onSuccess: (result) => {
      // null: the modeller did not confirm; the dialog stays open, unchanged.
      if (result === null) return;
      void refreshGroups();
      void qc.invalidateQueries({ queryKey: ["measures", projectId, modelId] });
      void qc.invalidateQueries({ queryKey: ["dimensions", projectId, modelId] });
      closeDialog();
    },
    onError: (err) => setError(extractApiError(err, t("factGroups.updateFailed"))),
  });
  const deleteMut = useMutation({
    mutationFn: async (id: string) => {
      const group = groups.data?.find((group) => group.id === id);
      const contextKey = availability.contextKey;
      const assertScope = () => {
        availability.assertCurrent(contextKey);
        if (!group && availability.scoped) availability.assertAvailable("table", undefined);
        group?.table_bindings.forEach((binding) => availability.assertAvailable("table", binding.model_table_id));
      };
      assertScope();
      try {
        return await factGroupsApi.delete(projectId, modelId, id);
      } catch (err) {
        const warning = impactAcknowledgementMessage(err);
        const bindingIds = (err as { response?: { data?: { detail?: { fact_group_binding_ids?: string[] } } } })
          ?.response?.data?.detail?.fact_group_binding_ids;
        if (warning === null || !bindingIds?.length) throw err;
        const confirmed = await confirm({
          title: t("factGroups.deleteTitle"), message: warning, confirmLabel: t("common.delete"),
        });
        if (!confirmed) return null;
        assertScope();
        return factGroupsApi.delete(projectId, modelId, id, bindingIds);
      }
    },
    onSuccess: (result) => result === null ? undefined : refreshGroups(),
    onError: (err) => setError(extractApiError(err, t("factGroups.deleteFailed"))),
  });

  function openCreate() {
    setForm({ ...EMPTY });
    setDialogMode("create");
    setEditId(null);
    setError(null);
    setDialogOpen(true);
  }

  function openEdit(group: FactGroup) {
    if (!group.table_bindings.every((binding) => availability.allows("table", binding.model_table_id))) return;
    setForm(groupToForm(group));
    setDialogMode("edit");
    setEditId(group.id);
    setError(null);
    setDialogOpen(true);
  }

  function closeDialog() {
    setDialogOpen(false);
    setError(null);
  }

  function setTableChecked(tableId: string, checked: boolean) {
    if (!availability.allows("table", tableId)) return;
    setForm((current) => ({
      ...current,
      tableIds: checked
        ? [...new Set([...current.tableIds, tableId])]
        : current.tableIds.filter((id) => id !== tableId),
    }));
  }

  function handleSave() {
    if (!form.name.trim() || form.tableIds.length === 0) return;
    const data = {
      name: form.name.trim(),
      ...(form.slug.trim() ? { slug: form.slug.trim() } : {}),
      table_bindings: bindingsFromForm(form),
    };
    if (dialogMode === "create") {
      createMut.mutate(data);
    } else if (editId) {
      updateMut.mutate({ id: editId, data });
    }
  }

  async function handleDelete(group: FactGroup) {
    const contextKey = availability.contextKey;
    const ok = await confirm({
      title: t("factGroups.deleteTitle"),
      message: t("factGroups.deleteMessage", { name: group.name }),
      confirmLabel: t("common.delete"),
    });
    if (ok) {
      try { availability.assertCurrent(contextKey); deleteMut.mutate(group.id); }
      catch (err) { setError(err instanceof Error ? err.message : t("workingTarget.changed")); }
    }
  }

  const isLoading = groups.isLoading || tables.isLoading;
  const isPending = createMut.isPending || updateMut.isPending || deleteMut.isPending;
  const canSave = Boolean(form.name.trim() && form.tableIds.length > 0);

  return (
    <Box sx={{ p: 2, overflow: "auto" }}>
      <Box display="flex" alignItems="center" justifyContent="space-between" mb={1}>
        <Typography variant="subtitle1" fontWeight={700}>{t("factGroups.title")}</Typography>
        {!readOnly && (
          <Button size="small" startIcon={<AddIcon />} variant="contained" onClick={openCreate}>
            {t("factGroups.add")}
          </Button>
        )}
      </Box>
      <Typography variant="body2" color="text.secondary" mb={2}>
        {t("factGroups.help")}
      </Typography>
      {error && <Alert severity="error" sx={{ mb: 2 }}>{error}</Alert>}
      <FactGroupAssistant
        projectId={projectId}
        modelId={modelId}
        groups={groups.data ?? []}
        tablesById={tablesById}
        readOnly={readOnly}
        onEditGroup={openEdit}
      />
      {isLoading && <CircularProgress size={20} />}
      {groups.isError && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {extractApiError(groups.error, t("factGroups.loadFailed"))}
        </Alert>
      )}
      {!isLoading && !groups.isError && (groups.data ?? []).length === 0 && (
        <Typography variant="body2" color="text.secondary">{t("factGroups.empty")}</Typography>
      )}
      <Stack spacing={1.5}>
        {(groups.data ?? []).map((group) => {
          const memberLabels = group.table_bindings
            .map((binding) => tablesById.get(binding.model_table_id))
            .filter((table): table is ModelTable => Boolean(table))
            .map((table) => tableLabel(t, table));
          return (
            <Card key={group.id} variant="outlined" aria-disabled={!group.table_bindings.every((binding) => availability.allows("table", binding.model_table_id))}
              title={group.table_bindings.some((binding) => !availability.allows("table", binding.model_table_id)) ? t("workingTarget.unavailable") : ""}
              sx={{ filter: group.table_bindings.every((binding) => availability.allows("table", binding.model_table_id)) ? undefined : "grayscale(1)", opacity: group.table_bindings.every((binding) => availability.allows("table", binding.model_table_id)) ? 1 : 0.45 }}>
              <CardContent sx={{ py: 1.5, "&:last-child": { pb: 1.5 } }}>
                <Box display="flex" alignItems="center" justifyContent="space-between">
                  <Box>
                    <Typography variant="subtitle2">{group.name}</Typography>
                    <Typography variant="caption" color="text.secondary" fontFamily="monospace">
                      {group.slug}
                      {memberLabels.length ? ` · ${memberLabels.join(", ")}` : ""}
                    </Typography>
                  </Box>
                  {!readOnly && (
                    <Box display="flex" gap={0.5}>
                      <Button size="small" startIcon={<EditIcon />} disabled={!group.table_bindings.every((binding) => availability.allows("table", binding.model_table_id))} onClick={() => openEdit(group)}>{t("common.edit")}</Button>
                      <Button size="small" color="error" startIcon={<DeleteIcon />} disabled={!group.table_bindings.every((binding) => availability.allows("table", binding.model_table_id))} onClick={() => handleDelete(group)}>{t("common.delete")}</Button>
                    </Box>
                  )}
                </Box>
                <Typography variant="caption" color="text.secondary">
                  {t("factGroups.bindingCount", { count: group.table_bindings.length })}
                </Typography>
              </CardContent>
            </Card>
          );
        })}
      </Stack>

      <Dialog open={dialogOpen} onClose={closeDialog} maxWidth="sm" fullWidth>
        <DialogTitle>{dialogMode === "create" ? t("factGroups.createTitle") : t("factGroups.editTitle")}</DialogTitle>
        <DialogContent>
          {error && <Alert severity="error" sx={{ mb: 2 }}>{error}</Alert>}
          <TextField
            label={t("factGroups.name")}
            fullWidth
            margin="normal"
            value={form.name}
            onChange={(event) => setForm({ ...form, name: event.target.value })}
          />
          <TextField
            label={t("factGroups.slug")}
            fullWidth
            margin="normal"
            value={form.slug}
            onChange={(event) => setForm({ ...form, slug: event.target.value })}
            helperText={t("factGroups.slugHelp")}
          />
          <Typography variant="caption" color="text.secondary">{t("factGroups.assignedTables")}</Typography>
          <Stack>
            {tableOptions.map((table) => (
              <FormControlLabel
                key={table.id}
                control={
                  <Checkbox
                    checked={form.tableIds.includes(table.id)}
                    disabled={!availability.allows("table", table.id)}
                    onChange={(event) => setTableChecked(table.id, event.target.checked)}
                  />
                }
                label={tableLabel(t, table)}
              />
            ))}
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={closeDialog}>{t("common.cancel")}</Button>
          <Button variant="contained" disabled={!canSave || isPending || form.tableIds.some((id) => !availability.allows("table", id))} onClick={handleSave}>
            {isPending ? <CircularProgress size={16} /> : dialogMode === "create" ? t("common.create") : t("common.save")}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
